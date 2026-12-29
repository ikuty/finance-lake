#!/usr/bin/env python3
"""TDnet（release.tdnet.info）の日次適時開示一覧を監視し、対象銘柄
（seed/edinet_common_stock_issuers.csv、普通株式発行体 + seed/edinet_reit_issuers.csv、
不動産REIT62社、2026-10-11追加・docs/reit_support_design.md参照）の決算短信・
業績予想の修正を検知する。検知した開示については、東証上場会社情報サービス
（www2.jpx.co.jp）から対応するPDFを直接取得する（TDnet自体のPDFは二次利用が
禁止されているため使わない。設計の詳細はdocs/jpx_disclosure_design.md参照）。
REITの決算短信には構造化タグ（1口当たり指標等）を持つiXBRLファイルも付随するため、
これもPDFと同じ場所に取得する。

このリポジトリはファイルの取得・格納（レイク層）に特化する。書類の解釈（パース）
は後段の別リポジトリ（finance-dwh）の責務とし、ここでは扱わない。

Usage:
    python3 run_daily.py                    # 前日からTDNET_DAYS_WINDOW日分を対象に日次実行
    python3 run_daily.py --date 2026-08-07  # 単発日付を対象に実行（検証用）
    python3 run_daily.py --days 7 --force   # 直近7日分を対象に、取得済みの日付も再取得
    python3 run_daily.py --skip-pdf         # TDnet検知のみ行い、PDF取得は行わない

設定は環境変数から読む(Dockerの--env-fileを想定):
    DB_PATH              省略時 /data/ir_disclosure.db
    DATA_DIR             省略時 /data/raw
    LOG_PATH             省略時 /data/logs/ir-disclosure-dl.log
    SEED_CSV_PATH        省略時 /app/seed/edinet_common_stock_issuers.csv
    REIT_SEED_CSV_PATH   省略時 /app/seed/edinet_reit_issuers.csv
    TDNET_DAYS_WINDOW    省略時 2。--days未指定時に日次実行で遡る日数
    REQUEST_DELAY        省略時 2.0 (秒)。JPX上場会社情報サービスへの銘柄ごとの
                         リクエスト間隔（ボット対策は実機確認上見られないが、
                         節度あるアクセスのため間隔を空ける）
    TIME_BUDGET_SECONDS  省略時 5400 (90分)。電源枠を使い切らないための安全弁
                         （edinet-dlと同じ設計、詳細はそちらのCLAUDE.md参照）
    SLACK_WEBHOOK_URL    省略可。設定時のみ実行結果をSlackへ通知する
    S3_BUCKET_NAME       省略可。設定時のみ実行状況レポートをS3へアップロードし、
                         公開URLをSlack通知に含める
"""
from __future__ import annotations

import argparse
import csv
import datetime
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path

import boto3
from lakestore import Lake, open_lake

import db
import jpx_disclosure_client
import manifest
import status_report
import tdnet_client
from http_client import RetryingHttpClient

DEFAULT_DB_PATH = "/data/ir_disclosure.db"
DEFAULT_DATA_DIR = "/data/raw"
DEFAULT_LOG_PATH = "/data/logs/ir-disclosure-dl.log"
DEFAULT_SEED_CSV_PATH = "/app/seed/edinet_common_stock_issuers.csv"
DEFAULT_REIT_SEED_CSV_PATH = "/app/seed/edinet_reit_issuers.csv"
DEFAULT_TDNET_DAYS_WINDOW = 2
DEFAULT_REQUEST_DELAY = 2.0
DEFAULT_TIME_BUDGET_SECONDS = 90 * 60
DEFAULT_S3_REGION = "ap-northeast-1"
S3_REPORT_KEY = "ir-disclosure-dl/run_report.html"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5


@dataclass
class RunStats:
    tdnet_days_processed: list[str] = field(default_factory=list)
    tdnet_days_failed: dict[str, str] = field(default_factory=dict)
    new_events: int = 0
    pdf_downloaded: int = 0
    pdf_skipped: int = 0
    pdf_error: int = 0
    pdf_pending_retry: int = 0


# JPX上場会社情報サービスへの掲載がTDnetの開示から1日以上遅れるケースが実機確認済み
# （2026-09-29）。この日数を超えてもJPX側に対応する開示が見つからない/取得できない
# 場合のみ、最終的にskipped/errorとして確定記録し、再試行対象から外す。それより短い
# 間は意図的にDBへ何も記録しない（record_pdf_downloadを呼ばない）ことで、
# db.pending_tdnet_eventsが「pdf_downloadsに行が無いイベント」を対象にする既存の
# 仕組みにそのまま乗せ、翌日以降のprocess_pdf_downloadsで自動的に再試行させる。
MAX_PENDING_RETRY_DAYS = 7


def _should_give_up(event: sqlite3.Row) -> bool:
    event_date = datetime.date.fromisoformat(event["event_date"])
    age_days = (tdnet_client.today_jst() - event_date).days
    return age_days >= MAX_PENDING_RETRY_DAYS


def setup_logger(log_path: str) -> logging.Logger:
    logger = logging.getLogger("ir-disclosure-dl")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def load_seed_companies(conn: sqlite3.Connection, csv_path: Path) -> int:
    count = 0
    with csv_path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sec_code = row["sec_code"].strip()
            jpx_code = sec_code[:4]
            db.upsert_company(conn, row["edinet_code"].strip(), sec_code, jpx_code, row["filer_name"].strip())
            count += 1
    conn.commit()
    return count


def date_hierarchy_dir(base_dir: Path, date_str: str) -> Path:
    """日付文字列(YYYY-MM-DD)をyyyy/mm/ddの3階層ディレクトリに分解する
    （edinet-dlと同じ設計、1年365個のディレクトリがbase_dir直下にフラットに
    並ぶのを避けるため）。"""
    year, month, day = date_str.split("-")
    return base_dir / year / month / day


def save_atomic(path: Path, data: bytes) -> None:
    """一時ファイルへ書き、fsyncしてから名前を置き換える。fsync無しで置き換えると、電源断・
    クラッシュのときに「名前はあるが中身が0バイト」のファイルが残り得る（2026-10-11、
    セントラル・リート(3488)のREIT決算短信16書類のPDF・iXBRL・JSONが0バイトで残り、
    「ファイルがあればスキップ」の再実行でも取り直されなかった）。置き換え後は親ディレクトリも
    fsyncして、名前の変更自体も永続化する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / (path.name + ".tmp")
    with open(tmp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def has_content(path: Path) -> bool:
    """ファイルが存在し、かつ中身が空でないか。0バイトのファイルは「取得済み」とみなさない
    （過去の電源断等で残ったものを、バックフィルの再実行で取り直すため）。"""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def build_pdf_metadata(
    event: sqlite3.Row, sec_code: str, match: jpx_disclosure_client.JpxDisclosure
) -> dict[str, str]:
    """PDFと同じ場所に置くメタデータJSONの中身を組み立てる。edinet-dlの
    document_list.jsonと同じ理由（PDFのファイル名だけでは銘柄・開示種別が
    分からず、後段がこのサービス固有のSQLite進捗DBを読む設計にもしたくない
    ため、レイクのファイルをglobするだけで判別できるようにする）。"""
    return {
        "edinet_code": event["edinet_code"],
        "sec_code": sec_code,
        "company_name": event["company_name"],
        "disclosure_kind": event["disclosure_kind"],
        "tdnet_event_date": event["event_date"],
        "tdnet_kj_time": event["kj_time"],
        "tdnet_title": event["title"],
        "jpx_disclosure_date": match.disclosure_date,
        "jpx_title": match.title,
        "pdf_url": match.pdf_url,
        "ixbrl_url": match.ixbrl_url,
    }


def document_key(event_date: str, edinet_code: str, filename: str) -> str:
    """S3のキー。今の`raw/`以下の相対パスと同じ。"""
    year, month, day = event_date.split("-")
    return f"{year}/{month}/{day}/{edinet_code}/{filename}"


def save_to_s3(
    lake: Lake,
    client: jpx_disclosure_client.HttpClientLike,
    event: sqlite3.Row,
    sec_code: str,
    match: jpx_disclosure_client.JpxDisclosure,
) -> str:
    """1書類をS3へ置き、PDFのキーを返す。PDFとiXBRLを両方取れてから置く（片方だけの書類を
    目録に載せない）。メタデータは目録の行になる（PDFの記録のwriter_meta）。移行期間はJSONも置く。
    再試行で同じキーに書くことがあるので、今のファイル保存と同じく上書きする。"""
    event_date, edinet_code = event["event_date"], event["edinet_code"]
    basename = match.pdf_url.rsplit("/", 1)[-1]
    stem = basename.rsplit(".", 1)[0]
    body = jpx_disclosure_client.download_pdf(client, match.pdf_url)
    files = []
    if match.ixbrl_url:
        ixbrl_body = jpx_disclosure_client.download_ixbrl(client, match.ixbrl_url)
        files.append((match.ixbrl_url.rsplit("/", 1)[-1], ixbrl_body, "ixbrl"))
    metadata = build_pdf_metadata(event, sec_code, match)
    files.append((basename, body, "pdf"))
    files.append((f"{stem}.json", json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"), "json"))
    for filename, data, kind in files:
        lake.put(
            document_key(event_date, edinet_code, filename),
            data,
            source="ir-disclosure",
            doc_id=stem,
            file_date=event_date,
            entity_code=edinet_code,
            kind=kind,
            writer_meta=metadata if kind == "pdf" else None,
            overwrite=True,
        )
    return document_key(event_date, edinet_code, basename)


def process_tdnet_watch(
    conn: sqlite3.Connection,
    client: tdnet_client.HttpClientLike,
    dates: list[datetime.date],
    force: bool,
    stats: RunStats,
    logger: logging.Logger,
) -> None:
    for d in dates:
        date_str = d.isoformat()
        if not force and db.already_done_tdnet(conn, date_str):
            continue
        try:
            n = tdnet_client.run_for_date(conn, client, date_str)
            stats.tdnet_days_processed.append(date_str)
            stats.new_events += n
            logger.info(f"{date_str}: TDnet検知 {n}件")
        except Exception as e:
            db.store_tdnet_progress(conn, date_str, "error", 0, str(e))
            stats.tdnet_days_failed[date_str] = str(e)
            logger.error(f"{date_str}: TDnet取得エラー ({e})")


def process_pdf_downloads(
    conn: sqlite3.Connection,
    client: jpx_disclosure_client.HttpClientLike,
    data_dir: Path,
    delay: float,
    stats: RunStats,
    logger: logging.Logger,
    lake: Lake | None = None,
) -> None:
    pending = db.pending_tdnet_events(conn)
    logger.info(f"PDF取得対象: {len(pending)}件")

    # 同一銘柄が同日に複数件の開示を出すケース（実機確認、2026-09-27:
    # 北海電力(95090)が同日同種別で2件の別文書を提出）があるため、銘柄単位で
    # グルーピングしてJPXページの取得を1回にまとめ、かつ既に他のイベントへ
    # 割り当て済みのPDFを同じ銘柄内で二重に割り当てないようにする。
    events_by_sec_code: dict[str, list[sqlite3.Row]] = {}
    for event in pending:
        row = conn.execute(
            "SELECT sec_code FROM companies WHERE edinet_code = ?", (event["edinet_code"],)
        ).fetchone()
        sec_code = row[0] if row else None
        if sec_code is None:
            logger.error(f"event_id={event['id']}: companiesにsec_codeが見つかりません")
            continue
        events_by_sec_code.setdefault(sec_code, []).append(event)

    for sec_code, events in events_by_sec_code.items():
        try:
            html = jpx_disclosure_client.fetch_company_page(client, sec_code)
            disclosures = jpx_disclosure_client.parse_kessan_disclosures(html)
        except Exception as e:
            for event in events:
                if _should_give_up(event):
                    db.record_pdf_download(conn, event["id"], None, None, "", "error", None, str(e))
                    stats.pdf_error += 1
                    logger.error(
                        f"event_id={event['id']} {event['company_name']}: "
                        f"JPXページ取得失敗、再試行上限({MAX_PENDING_RETRY_DAYS}日)に達したため確定 ({e})"
                    )
                else:
                    stats.pdf_pending_retry += 1
                    logger.warning(
                        f"event_id={event['id']} {event['company_name']}: JPXページ取得失敗、翌日再試行 ({e})"
                    )
            time.sleep(delay)
            continue

        used_pdf_urls: set[str] = set()
        for event in events:
            try:
                match = jpx_disclosure_client.select_matching_disclosure(
                    disclosures, event["event_date"], event["disclosure_kind"],
                    event_title=event["title"], exclude_pdf_urls=used_pdf_urls,
                )
                if match is None:
                    if _should_give_up(event):
                        db.record_pdf_download(
                            conn, event["id"], None, None, "", "skipped", None,
                            f"JPX上場会社情報サービス側に対応する開示が見つからないまま"
                            f"{MAX_PENDING_RETRY_DAYS}日経過したため確定",
                        )
                        stats.pdf_skipped += 1
                    else:
                        stats.pdf_pending_retry += 1
                        logger.info(
                            f"event_id={event['id']} {event['company_name']}: "
                            "JPX上場会社情報サービス側に未掲載、翌日再試行"
                        )
                    continue

                if lake is not None and lake.as_is:
                    saved = save_to_s3(lake, client, event, sec_code, match)
                else:
                    body = jpx_disclosure_client.download_pdf(client, match.pdf_url)
                    basename = match.pdf_url.rsplit("/", 1)[-1]
                    dest = date_hierarchy_dir(data_dir, event["event_date"]) / event["edinet_code"] / basename
                    save_atomic(dest, body)

                    # REIT（投資法人）の決算短信にはiXBRL（inline XBRL）HTMLファイルが付随する
                    # （2026-10-11追加、docs/reit_support_design.md参照）。PDFと同じ場所に
                    # そのままのファイル名で保存する。取得失敗時はPDFも含めてイベント全体を
                    # 再試行対象にする（下のexceptブロックに委ねる、部分的な成功を記録しない）。
                    if match.ixbrl_url:
                        ixbrl_body = jpx_disclosure_client.download_ixbrl(client, match.ixbrl_url)
                        ixbrl_basename = match.ixbrl_url.rsplit("/", 1)[-1]
                        save_atomic(dest.parent / ixbrl_basename, ixbrl_body)

                    metadata = build_pdf_metadata(event, sec_code, match)
                    metadata_json = json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
                    save_atomic(dest.with_suffix(".json"), metadata_json)
                    # 後段の取り込み済み判定用の書き込み記録（manifest.py参照）。失敗したら例外として
                    # 扱い、このイベントを翌日の再試行に回す（取り直しで同じ行がもう一度追記されても、後の行が正）。
                    written = [dest.name, dest.with_suffix(".json").name]
                    if match.ixbrl_url:
                        written.append(match.ixbrl_url.rsplit("/", 1)[-1])
                    manifest.append_entries(
                        manifest.manifest_dir_for(data_dir),
                        [manifest.make_entry(event["event_date"], event["edinet_code"], dest.stem, metadata, written)],
                    )
                    saved = str(dest)

                db.record_pdf_download(
                    conn, event["id"], match.disclosure_date, match.title, match.pdf_url,
                    "downloaded", saved, None,
                )
                used_pdf_urls.add(match.pdf_url)
                stats.pdf_downloaded += 1
            except Exception as e:
                if _should_give_up(event):
                    db.record_pdf_download(
                        conn, event["id"], None, None, "", "error", None, str(e),
                    )
                    stats.pdf_error += 1
                    logger.error(
                        f"event_id={event['id']} {event['company_name']}: "
                        f"PDF取得失敗、再試行上限({MAX_PENDING_RETRY_DAYS}日)に達したため確定 ({e})"
                    )
                else:
                    stats.pdf_pending_retry += 1
                    logger.warning(
                        f"event_id={event['id']} {event['company_name']}: PDF取得失敗、翌日再試行 ({e})"
                    )
        time.sleep(delay)


def build_slack_message(stats: RunStats) -> str:
    lines = ["✅ ir-disclosure-dl 日次実行"]
    if stats.tdnet_days_failed:
        lines[0] = f"❌ ir-disclosure-dl 日次実行 一部失敗 ({len(stats.tdnet_days_failed)}日)"
        for date_str, message in stats.tdnet_days_failed.items():
            lines.append(f"TDnet失敗: {date_str} ({message})")
    lines.append(f"TDnet処理日数: {len(stats.tdnet_days_processed)}日 / 新規検知: {stats.new_events}件")
    lines.append(
        f"PDF取得: 成功{stats.pdf_downloaded}件 / 未一致(確定){stats.pdf_skipped}件 / "
        f"失敗(確定){stats.pdf_error}件 / 再試行待ち{stats.pdf_pending_retry}件"
    )
    return "\n".join(lines)


def send_slack_notification(webhook_url: str, message: str, logger: logging.Logger) -> None:
    try:
        payload = json.dumps({"text": message, "unfurl_links": False, "unfurl_media": False}).encode("utf-8")
        req = urllib.request.Request(
            webhook_url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as e:
        logger.error(f"Slack通知の送信に失敗しました: {e}")


def upload_report_to_s3(db_path: Path, logger: logging.Logger) -> str | None:
    bucket = os.environ.get("S3_BUCKET_NAME")
    if not bucket:
        return None
    region = os.environ.get("AWS_DEFAULT_REGION", DEFAULT_S3_REGION)
    try:
        html, _summary = status_report.generate_report_html(db_path)
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=bucket, Key=S3_REPORT_KEY, Body=html.encode("utf-8"), ContentType="text/html; charset=utf-8",
        )
        return f"http://{bucket}.s3-website-{region}.amazonaws.com/{S3_REPORT_KEY}"
    except Exception as e:
        logger.error(f"実行状況レポートのS3アップロードに失敗しました: {e}")
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    default_days = int(os.environ.get("TDNET_DAYS_WINDOW", DEFAULT_TDNET_DAYS_WINDOW))
    parser.add_argument("--date", type=str, help="単発日付 YYYY-MM-DD（検証用、--daysより優先）")
    parser.add_argument("--days", type=int, default=default_days, help="前日から遡って何日分を対象にするか")
    parser.add_argument("--force", action="store_true", help="TDnet取得済みの日付も再取得する")
    parser.add_argument("--skip-pdf", action="store_true", help="TDnet検知のみ行い、PDF取得は行わない")
    args = parser.parse_args()

    db_path = Path(os.environ.get("DB_PATH", DEFAULT_DB_PATH))
    data_dir = Path(os.environ.get("DATA_DIR", DEFAULT_DATA_DIR))
    log_path = os.environ.get("LOG_PATH", DEFAULT_LOG_PATH)
    seed_csv_path = Path(os.environ.get("SEED_CSV_PATH", DEFAULT_SEED_CSV_PATH))
    reit_seed_csv_path = Path(os.environ.get("REIT_SEED_CSV_PATH", DEFAULT_REIT_SEED_CSV_PATH))
    delay = float(os.environ.get("REQUEST_DELAY", DEFAULT_REQUEST_DELAY))
    time_budget_seconds = float(os.environ.get("TIME_BUDGET_SECONDS", DEFAULT_TIME_BUDGET_SECONDS))
    slack_webhook_url = os.environ.get("SLACK_WEBHOOK_URL")

    logger = setup_logger(log_path)
    conn = db.init_db(db_path)
    data_dir.mkdir(parents=True, exist_ok=True)

    n_seed = load_seed_companies(conn, seed_csv_path)
    n_reit_seed = load_seed_companies(conn, reit_seed_csv_path)
    logger.info(f"seed取り込み: {n_seed}社（普通株式）+ {n_reit_seed}社（REIT）")

    if args.date:
        dates = [datetime.date.fromisoformat(args.date)]
    else:
        last_complete_day = tdnet_client.last_complete_day_jst()
        dates = [last_complete_day - datetime.timedelta(days=i) for i in range(args.days)][::-1]

    stats = RunStats()
    client = RetryingHttpClient()
    run_started = time.monotonic()
    try:
        with open_lake("ir-disclosure-dl", "ir-disclosure", data_dir) as lake:
            process_tdnet_watch(conn, client, dates, args.force, stats, logger)

            if not args.skip_pdf:
                elapsed = time.monotonic() - run_started
                if elapsed < time_budget_seconds:
                    process_pdf_downloads(conn, client, data_dir, delay, stats, logger, lake)
                else:
                    logger.info("時間予算に達したためPDF取得は次回以降に持ち越し")
            if stats.tdnet_days_failed or stats.pdf_error:
                lake.fail()
    finally:
        client.close()

    message = build_slack_message(stats)
    if lake.record_error:
        message += f"\n⚠️ 実行記録の送信に失敗（次の実行で送る）: {lake.record_error}"
    logger.info("summary: " + message.replace("\n", " / "))

    report_url = upload_report_to_s3(db_path, logger)
    if report_url:
        message = message + "\n\n📊 実行状況レポート: " + report_url
        logger.info(f"実行状況レポートをアップロードしました: {report_url}")

    if slack_webhook_url:
        send_slack_notification(slack_webhook_url, message, logger)

    try:
        free_bytes = shutil.disk_usage(data_dir).free
        logger.info(f"空き容量: {free_bytes / (1024**3):.1f}GB")
    except OSError:
        pass

    if lake.record_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
