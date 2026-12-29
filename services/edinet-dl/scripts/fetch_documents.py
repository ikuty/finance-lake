#!/usr/bin/env python3
"""EDINET書類一覧API (https://api.edinet-fsa.go.jp/api/v2/documents.json) を
日付単位で呼び出し、書類本体（XBRL/PDF/CSV）を取得して生データのまま保存する。
取得状況は日付ごとにSQLite(fetch_progress)へ記録する。

このリポジトリはファイルの取得・格納（レイク層）に特化する。書類メタデータの
列展開・検索用インデックス作成、及び中身の解釈（パース）は後段の別リポジトリの
責務とし、ここでは扱わない。設計の詳細は docs/file_download_design.md を参照。

実行モードは2通り:
  - 初回バックフィル(手動): --start-date/--end-date で過去10年分程度を指定
  - 日次更新(cron): --daysを省略（環境変数DAYS_WINDOW、既定3日分の遡り窓で実行）

中断・再開可能な設計(fetch_progressテーブルで日付ごとの取得済み状態を記録)。--daysの
窓を1日より広く取ることで、電源障害等でジョブが実行されなかった日や、一時的な失敗で
errorになった日も、後続の実行で自動的に再試行される。

「今日」はJSTで評価する（`today_jst()`、2026-08-31修正）。edinet-dl.timerはJST 04:01:30
（=UTC前日19:01:30）に発火するため、`datetime.date.today()`（システムTZ依存、コンテナは
通常UTC）を使うとDAYS_WINDOWの対象期間が常に1日ずれてしまう。

DAYS_WINDOWの対象期間の終端は「今日」ではなく**前日**（`last_complete_day_jst()`、
2026-09-03修正）。日次ジョブは営業開始前のJST 04:01:30に実行されるため、「今日」を
対象に含めても一覧APIは常に0件を返す。この0件がfetch_progressに`done`として確定記録
されると、`already_done()`により当日の本当のデータ（その日の営業時間中に提出される分）
が翌日以降も二度と自動取得されなくなる不具合があった。

対象は secCode が設定されている書類（上場企業）、formCode が '07B'/'10B'
（REIT＝投資法人の有報・半期報告書、2026-10-11追加。REITはsecCodeが常にnullのため別途
判定する。詳細は`is_reit_form_code`・services/ir-disclosure-dl/docs/reit_support_design.md
参照）、または(edinetCode, fundCode)が`seed/edinet_etf_fund_issuers.csv`の確認済み
ETF(上場投資信託)一覧に含まれる書類（2026-10-17追加）のいずれか。

ETF対応について: 投資信託（ordinance_code='030'、formCode '04A'/'07A'/'10A'）は、EDINET
書類一覧APIのsecCodeが常に null になる（REITと同じ構造的欠落）のに加え、1つのedinetCode
（運用会社）配下に多数のfundCode（個別ファンド）が存在し、非上場ファンドが大半を占める
（実機確認: 国内投資信託全体で87社5,410fundCode、JPX上場ETFは417本のみ）。REITと異なり
XBRL本体のDEI項目（証券コード、DEI）も運用会社によっては一貫して未設定（実機確認:
大和・ブラックロック・ニッセイ等の主要運用会社は0%、Global X・野村等は一部のみ）なため、
fundCode単体での構造的な判別は不可能。このため、JPXの公式ETF一覧とEDINETのファンド名称
DEIタグ（こちらは運用会社に依らず100%取得できることを実機確認）をテキスト照合して
確認した(edinetCode, fundCode)ペアのみを対象にする、確認済みリスト方式を採る
（REITのform_code判定のような構造的フィルタが使えないため、ir-disclosure-dlの
edinet_reit_issuers.csvと同じ「個別確認済みリスト」パターンを踏襲）。調査手法の詳細は
`docs/etf_fund_support_design.md`参照。type=1(XBRL)・type=2(PDF)・
type=5(CSV化XBRL)の3形式のうち、--csv/--pdf/--xbrlで指定したものだけを取得する
（いずれも未指定なら全形式が対象、後方互換のデフォルト）。XBRL・CSVはEDINETから
zip形式で返るが、DWH等での後利用を考慮し、展開した上で中身の各ファイルを個別に
gzip圧縮して data/{yyyy}/{mm}/{dd}/{edinetCode}/{type}/{docID}/ 配下に保存する
（PDFは元々zipではないため単一ファイルのまま
data/{yyyy}/{mm}/{dd}/{edinetCode}/pdf/{docID}.pdf に保存）。日付をyyyy/mm/ddの3階層に
分けるのは、1年365個・10年3650個のディレクトリがdata_dir直下にフラットに並ぶのを避ける
ため（2026-09-02決定）。個々のファイル（PDF）・ディレクトリ（XBRL/CSV）は存在チェックに
よる冪等性を持ち、DBに進捗テーブルは持たない（fetch_progressは日付単位のみ）。

書類一覧APIの生レスポンス（secCode等で絞り込む前の全件）も、日毎に1ファイル
data/response/{yyyy}/{mm}/{dd}/document_list.json として加工せず保存する。書類本体だけでは
失われるメタデータ（docTypeCode・filerName・submitDateTime等）を、後段がEDINET APIへ
再アクセスせずに参照できるようにするため。

EDINET APIへのHTTP接続はKeep-Aliveで使い回す（`EdinetHttpClient`、2026-09-01導入）。
1日あたり数百回同一ホストへ通信するため、リクエストごとの新規TCP+TLSハンドシェイクの
積み重ねが所要時間の大半を占めていた。

Usage:
    python3 fetch_documents.py                    # DAYS_WINDOW日分（既定3日）を対象に日次実行
    python3 fetch_documents.py --start-date 2016-08-13 --end-date 2026-08-13
    python3 fetch_documents.py --days 7 --force   # 取得済みの日付も再取得
    python3 fetch_documents.py --csv --pdf        # CSV・PDFのみ取得（XBRLは対象外）

設定は環境変数から読む(Dockerの --env-file を想定):
    EDINET_API_KEY       必須。EDINET APIキー
    DB_PATH              省略時 /data/edinet_index.db
    DATA_DIR             省略時 /data/raw。書類本体の保存先ルート
    LOG_PATH             省略時 /data/logs/edinet-dl.log
    REQUEST_DELAY        省略時 1.2 (秒)
    DAYS_WINDOW          省略時 3。--days未指定時に日次実行で遡る日数
    TIME_BUDGET_SECONDS  省略時 5400 (90分)。実行開始からこの秒数を超えたら、
                         残りの対象日を処理せず打ち切る（電源枠を使い切らないための
                         安全弁。中断された日はfetch_progress未更新のまま残り、
                         次回実行で自動的に再試行される。2026-09-19追加）
    SLACK_WEBHOOK_URL    省略可。設定時のみ実行結果をSlackへ通知する
    S3_BUCKET_NAME       省略可。設定時のみバックフィル進捗レポートをS3へアップロード
                         し、公開URLをSlack通知に含める（2026-09-08追加。詳細は
                         docs/file_download_design.md「バックフィル進捗レポートの
                         公開（S3）」参照）
    AWS_ACCESS_KEY_ID・AWS_SECRET_ACCESS_KEY・AWS_DEFAULT_REGION
                         boto3が自動で読む標準の環境変数名（本スクリプトは直接読まない）
"""
from __future__ import annotations

import argparse
import csv
import datetime
import gzip
import hashlib
import http.client
import io
import json
import logging
import os
import shutil
import socket
import sqlite3
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterator, Protocol

import boto3
from lakestore import Lake, open_lake

import backfill_report

JST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULT_DB_PATH = "/data/edinet_index.db"
DEFAULT_DATA_DIR = "/data/raw"
DEFAULT_LOG_PATH = "/data/logs/edinet-dl.log"
DEFAULT_DELAY = 1.2
# バックフィル進捗レポートのアップロード先（S3、任意）。バケットのリージョンは
# AWS_DEFAULT_REGION（boto3が自動で読む）と一致させる。jpx-daily-pdf-dlと同じ
# バケットを使うが、キーで名前空間を分ける（2026-09-08追加）。
DEFAULT_S3_REGION = "ap-northeast-1"
S3_REPORT_KEY = "edinet-dl/backfill_report.html"
DEFAULT_DAYS_WINDOW = 3
# 電源枠(Mac Mini実機で2時間)を使い切らないための時間予算(2026-09-19導入)。
# 429で欠損していた過去日の再取得バックログが数百日規模になり得るため、日次実行の
# 1回だけで電源枠を使い切ると後続のfinance-dwh側の変換ジョブに割り当てる時間が
# 無くなる。既定90分は「電源枠2時間のうち前半をedinet-dlに割り当てる」という運用上の
# 目安（他のlake層サービス・DWH変換の所要時間を差し引いた余裕）。
DEFAULT_TIME_BUDGET_SECONDS = 90 * 60
SUSPICIOUS_DROP_RATIO = 0.5  # 一覧APIの結果件数が旧記録の半分未満なら退避対象（2026-09-04導入）
LOG_MAX_BYTES = 5 * 1024 * 1024  # 5MB
LOG_BACKUP_COUNT = 5  # 最大5世代 ≒ 合計25MB程度
PROGRESS_LOG_INTERVAL_DOCS = 20  # 日内の処理進捗ログを出す間隔（件数）
PROGRESS_LOG_INTERVAL_SECONDS = 30.0  # 日内の処理進捗ログを出す間隔（秒、いずれか早い方）

API_HOST = "api.edinet-fsa.go.jp"
LIST_API_PATH = "/api/v2/documents.json"
DOC_API_PATH = "/api/v2/documents"
USER_AGENT = "Mozilla/5.0 (compatible; edinet-dl/1.0)"

# 書類取得APIのtype番号 -> ファイル名/ディレクトリ名のサフィックス
TYPE_SUFFIX: dict[int, str] = {1: "xbrl", 2: "pdf", 5: "csv"}
# zip形式で返るtype（展開して中身を個別にgzip圧縮する対象）。type=2(PDF)は元々zipでない。
ARCHIVE_TYPES = {1, 5}
# 展開時にzip内部のパスから取り除く接頭辞。CSV(type=5)は常に"XBRL_TO_CSV/"という単一の
# ラッパーフォルダしか持たないため、フラットな構造にする（件数によらず常に除去する）。
# XBRL(type=1)は"XBRL/PublicDoc/"・"XBRL/AuditDoc/"という意味のある階層を持つため除去しない。
ARCHIVE_STRIP_PREFIX: dict[int, str] = {5: "XBRL_TO_CSV/"}
# 書類一覧APIのフラグ項目名 -> 対応する書類取得APIのtype番号
FLAG_TYPE: list[tuple[str, int]] = [
    ("xbrlFlag", 1),
    ("pdfFlag", 2),
    ("csvFlag", 5),
]


class RateLimitedError(RuntimeError):
    pass


@dataclass
class RunStats:
    """1回の実行のサマリ。Slack通知用に集計するだけの一時的な構造で、永続化はしない。"""

    start: datetime.date
    end: datetime.date
    days_processed: list[str] = field(default_factory=list)
    days_failed: dict[str, str] = field(default_factory=dict)
    downloaded_count: int = 0
    downloaded_bytes: int = 0
    rate_limit_retries: int = 0
    malformed_response_retries: int = 0
    stopped_by_time_budget: bool = False
    days_remaining: int = 0


def force_ipv4() -> None:
    """socket.getaddrinfoの名前解決結果をIPv4のみに限定する。IPv6のRouter Advertisement
    ベースの経路がまれに一時的に消える現象（ENETUNREACH、2026-08-27・28に実機で複数回観測）
    を回避するための対策（2026-08-28導入）。stdlibのみで完結する標準的な手法。"""
    original_getaddrinfo = socket.getaddrinfo

    def getaddrinfo_ipv4_only(
        host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        return original_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)

    socket.getaddrinfo = getaddrinfo_ipv4_only


def load_api_key() -> str:
    key = os.environ.get("EDINET_API_KEY")
    if not key:
        raise RuntimeError("環境変数 EDINET_API_KEY が設定されていません")
    return key


def setup_logger(log_path: str) -> logging.Logger:
    logger = logging.getLogger("edinet-dl")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger  # 同一プロセス内で複数回呼ばれても二重登録しない（テスト等）

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fetch_progress (
            fileDate TEXT PRIMARY KEY,
            status TEXT,       -- 'done' | 'error'
            docCount INTEGER,
            message TEXT,
            fetchedAt TEXT
        )
    """)
    conn.commit()
    return conn


def already_done(conn: sqlite3.Connection, date_str: str) -> bool:
    row = conn.execute(
        "SELECT status FROM fetch_progress WHERE fileDate = ?", (date_str,)
    ).fetchone()
    return row is not None and row[0] == "done"


def store_progress(
    conn: sqlite3.Connection, date_str: str, status: str, doc_count: int, message: str | None
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO fetch_progress (fileDate, status, docCount, message, fetchedAt) "
        "VALUES (?, ?, ?, ?, ?)",
        (date_str, status, doc_count, message, datetime.datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()


class _HTTPResponseLike(Protocol):
    """EdinetHttpClientが要求する最小限のレスポンスインターフェース
    （http.client.HTTPResponseの構造的部分型）。テストではこれを満たすフェイクに差し替える。"""

    status: int

    def read(self) -> bytes: ...


class _HTTPConnectionLike(Protocol):
    """EdinetHttpClientが要求する最小限の接続インターフェース
    （http.client.HTTPSConnectionの構造的部分型）。テストではこれを満たすフェイクに差し替える。"""

    def request(self, method: str, url: str, body: Any = None, headers: dict[str, str] = ...) -> None: ...
    def getresponse(self) -> _HTTPResponseLike: ...
    def close(self) -> None: ...


class EdinetHttpClient:
    """api.edinet-fsa.go.jpへのHTTP接続をKeep-Aliveで使い回すクライアント（2026-09-01導入）。
    urllib.request.urlopen()は呼び出しごとに新規にTCP+TLSハンドシェイクを行うが、本ジョブは
    1日あたり数百回同一ホストへ通信するため、接続確立コストの積み重ねが所要時間の大半を
    占めていた（2026-09-01計測: 1リクエストあたり0.1〜0.18秒のうち大半が接続確立コストと
    推定。詳細はdocs/file_download_design.md参照）。stdlibの http.client のみで完結する
    （新規依存なし）。同一実行内の一覧取得API・書類取得APIすべてで1本の接続を使い回す
    （Slack通知は別ホストのため対象外、従来通りurllib.requestを使う）。"""

    def __init__(self, host: str = API_HOST, timeout: float = 30) -> None:
        self._host = host
        self._timeout = timeout
        self._conn: _HTTPConnectionLike | None = None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get(self, path: str, stats: RunStats, max_retries: int = 5) -> bytes:
        """共通のHTTPフェッチ+リトライ。429・ネットワークエラー/タイムアウト・5xxはリトライ対象
        （最大5回、指数バックオフ）、それ以外の4xxは即座に失敗とする（再試行しても無駄なため）。
        接続がサーバ側のアイドルタイムアウト等で切れていた場合は、closeした上で次の試行時に
        自動的に再接続する。"""
        attempt = 0
        while True:
            attempt += 1
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection(self._host, timeout=self._timeout)
                self._conn.request("GET", path, headers={"User-Agent": USER_AGENT})
                resp = self._conn.getresponse()
                body = resp.read()
            except (http.client.HTTPException, OSError) as e:
                self.close()
                if attempt > max_retries:
                    raise RuntimeError(f"{path}: ネットワークエラーが続くためリトライ上限に達しました ({e})") from e
                time.sleep(min(60, 2**attempt))
                continue

            if resp.status == 429 or 500 <= resp.status < 600:
                if resp.status == 429:
                    stats.rate_limit_retries += 1
                if attempt > max_retries:
                    raise RateLimitedError(f"{path}: リトライ上限に達しました (status={resp.status})")
                time.sleep(min(60, 2**attempt))
                continue

            if resp.status >= 400:
                raise RuntimeError(f"{path}: HTTPエラー status={resp.status}")

            return body


def fetch_day(
    client: EdinetHttpClient, date_str: str, api_key: str, stats: RunStats, max_retries: int = 5
) -> dict[str, Any]:
    path = f"{LIST_API_PATH}?date={date_str}&type=2&Subscription-Key={api_key}"
    attempt = 0
    while True:
        attempt += 1
        body = client.get(path, stats, max_retries=max_retries)
        data: dict[str, Any] = json.loads(body.decode("utf-8"))
        metadata = data.get("metadata")
        if metadata is not None:
            status = str(metadata.get("status", "200"))
            message = str(metadata.get("message", "unknown error"))
        else:
            # metadataキーが無い場合、EDINET本体ではなくAPI Gateway等の手前の層からの
            # エラー応答("statusCode"キー、例: {"statusCode": "429", "message":
            # "Too Many Requests"})である可能性を疑う。実機で発生・確認済み: この形の
            # レスポンスは従来検知されずそのまま保存され、過去の一括バックフィル時に
            # 491日分のdocument_list.jsonが欠損する障害になった(2026-09-19判明)。
            status = str(data.get("statusCode", "200"))
            message = str(data.get("message", "unknown error"))

        if status == "429":
            stats.rate_limit_retries += 1
            if attempt > max_retries:
                raise RateLimitedError(f"{date_str}: 429が続くためリトライ上限に達しました")
            time.sleep(min(60, 2**attempt))
            continue

        if status not in ("200", "OK"):
            raise RuntimeError(f"{date_str}: EDINET APIエラー status={status} message={message}")

        if "results" not in data:
            # statusが200/OK相当でもresultsキーが無ければ、想定外のレスポンス形。
            # 中身が空のまま「成功」として保存されるのを防ぐため、ここで確実に失敗させる。
            raise RuntimeError(f"{date_str}: 想定外のレスポンス形(resultsキーが無い): {body[:200]!r}")

        return data


_ZIP_MAGIC = b"PK"
_PDF_MAGIC = b"%PDF"


def _looks_like_expected_format(body: bytes, type_code: int) -> bool:
    """type_codeごとに期待される先頭バイト（マジックバイト）を持つかを確認する。
    HTTPステータスは200でも、中身がAPI Gateway等のエラー応答(JSON等)である
    ケースを検知するため(fetch_day()のmetadata/statusCode検知と同根の問題。
    2026-09-20実機で発生・確認済み: 個別ファイルダウンロードAPIでもこの形の
    レスポンスが検知されずそのままzip展開/保存され、"File is not a zip file"等の
    失敗になっていた)。未知のtype(将来の追加)は検証をスキップし常にTrueを返す。"""
    if type_code in ARCHIVE_TYPES:
        return body[:2] == _ZIP_MAGIC
    if type_code == 2:
        return body[:4] == _PDF_MAGIC
    return True


def _edinet_error_status(body: bytes) -> str | None:
    """レスポンスがEDINET APIのエラーエンベロープ（{"metadata": {"status": "404", ...}}）
    であれば、そのstatus文字列を返す。該当しなければNoneを返す。HTTPステータス自体は
    200でも、書類が見つからない等の理由でこの形のエラーが返ることがある（2026-10-11
    実機確認: REITの一部の古い書類で発生、原因不明だがEDINET側の恒久的な欠落と推定—
    同日・同じ一覧に載っている他社の書類は正常に取得できるため、この一覧APIレスポンス
    自体や認証の問題ではない）。_looks_like_expected_format()のマジックバイト不一致
    検知だけでは「恒久的に存在しない」と「一時的に壊れたレスポンス」を区別できず、
    5回リトライ(指数バックオフで最大60秒超)してから諦めるため無駄に時間がかかる。
    fetch_day()のmetadata.status検知と同根の問題。"""
    if not body.startswith(b"{"):
        return None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    status = data.get("metadata", {}).get("status")
    if status in ("200", "OK"):
        return None
    return status if isinstance(status, str) else None


def fetch_document_file(
    client: EdinetHttpClient, doc_id: str, type_code: int, api_key: str, stats: RunStats, max_retries: int = 5
) -> bytes:
    path = f"{DOC_API_PATH}/{doc_id}?type={type_code}&Subscription-Key={api_key}"
    attempt = 0
    while True:
        attempt += 1
        body = client.get(path, stats, max_retries=max_retries)

        error_status = _edinet_error_status(body)
        if error_status is not None:
            raise RuntimeError(f"{doc_id} type={type_code}: EDINET APIエラー status={error_status}: {body[:200]!r}")

        if _looks_like_expected_format(body, type_code):
            return body
        stats.malformed_response_retries += 1
        if attempt > max_retries:
            raise RuntimeError(
                f"{doc_id} type={type_code}: 想定外の形式のレスポンスが続くため"
                f"リトライ上限に達しました: {body[:200]!r}"
            )
        time.sleep(min(60, 2**attempt))


def date_hierarchy_dir(base_dir: Path, file_date: str) -> Path:
    """日付文字列(YYYY-MM-DD)をyyyy/mm/ddの3階層ディレクトリに分解する。1年365個・
    10年3650個のディレクトリがbase_dir直下にフラットに並ぶのを避けるため
    （2026-09-02決定）。"""
    year, month, day = file_date.split("-")
    return base_dir / year / month / day


def list_response_path(data_dir: Path, file_date: str) -> Path:
    """書類一覧APIの生レスポンスの保存先。書類本体（{yyyy}/{mm}/{dd}/{edinetCode}/...)とは
    別の data_dir/response/ 配下にまとめる。日毎に1ファイル、後段が同APIを再度呼ばずに
    docID・edinetCode・secCode・filerName・docTypeCode等のメタデータへアクセスできるように
    するため（書類本体のみでは失われる情報）。"""
    return date_hierarchy_dir(data_dir / "response", file_date) / "document_list.json"


def save_list_response(data_dir: Path, file_date: str, data: dict[str, Any]) -> None:
    """一覧APIのレスポンス（secCode等で絞り込む前の全件）を加工せずJSONのまま保存する。
    日次実行のたびに最新の内容で上書きする（同日内に後から提出される書類もあるため）。

    ただし、既存の記録がある場合に件数が大幅に減っていたら（旧件数の
    SUSPICIOUS_DROP_RATIO未満）、上書きする前に旧ファイルを{path}.bak-{タイムスタンプ}
    として退避する。一覧APIが200 OKのまま一時的に空・少件数のレスポンスを返すことが
    実際にあった（2026-09-04、2026-04-16のバックフィル再実行時に確認。1回目・2回目は
    対象0件、3回目でようやく本来の51件を取得できた）ため、原因調査用の証跡を残す。
    現時点では観察のみで、リトライ・確定判定のロジックは変更していない。"""
    path = list_response_path(data_dir, file_date)
    new_count = len(data.get("results", []))

    if path.exists():
        try:
            old_count = len(json.loads(path.read_text(encoding="utf-8")).get("results", []))
        except (json.JSONDecodeError, OSError):
            old_count = 0
        if old_count > 0 and new_count < old_count * SUSPICIOUS_DROP_RATIO:
            timestamp = datetime.datetime.now(JST).strftime("%Y%m%dT%H%M%S")
            shutil.copy2(path, path.with_name(f"{path.name}.bak-{timestamp}"))

    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    save_atomic(path, body)


def doc_output_path(data_dir: Path, file_date: str, edinet_code: str, doc_id: str, type_code: int) -> Path:
    """type別のディレクトリ（xbrl/csv/pdf）を最上位にし、その下にdocIDで分ける。
    type=1(XBRL)/5(CSV)は展開後の格納先ディレクトリ（{type}/{docID}/）、type=2(PDF)は
    単一ファイルのパス（{type}/{docID}.pdf）を返す。docID階層を挟むのは、同一企業・同一日に
    複数docIDがある場合に、展開後のファイル名（manifest_PublicDoc.xml等）が衝突するのを
    防ぐため。"""
    type_dir = date_hierarchy_dir(data_dir, file_date) / edinet_code / TYPE_SUFFIX[type_code]
    if type_code in ARCHIVE_TYPES:
        return type_dir / doc_id
    return type_dir / f"{doc_id}.pdf"


def list_response_key(file_date: str, fetched_at: datetime.datetime) -> str:
    """S3では取得のたびに別のキーにする（上書きも退避も要らない）。最新は目録が指す。"""
    year, month, day = file_date.split("-")
    return f"response/{year}/{month}/{day}/{fetched_at:%Y%m%dT%H%M%S%f}.json"


def document_key(file_date: str, edinet_code: str, doc_id: str, type_code: int) -> str:
    """S3のキー。zipで届くtypeは展開せず`{docID}.zip`のまま置く。"""
    year, month, day = file_date.split("-")
    extension = "zip" if type_code in ARCHIVE_TYPES else "pdf"
    return f"{year}/{month}/{day}/{edinet_code}/{TYPE_SUFFIX[type_code]}/{doc_id}.{extension}"


def zip_members(zip_bytes: bytes) -> list[dict[str, Any]]:
    """zipの中身の一覧（目録用）。全メンバーを読むので、壊れたzipはここで例外になる。"""
    members: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            data = zf.read(info)
            members.append(
                {"member_path": info.filename, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            )
    return members


def put_list_response(lake: Lake, file_date: str, data: dict[str, Any]) -> None:
    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    lake.put(
        list_response_key(file_date, datetime.datetime.now(JST)),
        body,
        source="edinet",
        doc_id=f"response/{file_date}",
        file_date=file_date,
        kind="json",
    )


def save_atomic(path: Path, data: bytes) -> None:
    """一時ファイル→renameでアトミックに保存する。中断時に壊れたファイルが残らないようにする。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / (path.name + ".tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, path)


def extract_and_gzip(zip_bytes: bytes, dest_dir: Path, strip_prefix: str = "") -> tuple[int, int]:
    """zipのバイト列を展開し、中身の各ファイルを個別にgzip圧縮してdest_dir配下に保存する
    （DWH等での後利用を考慮し、zipのまま保存せず展開・個別圧縮する）。strip_prefixを指定
    すると、zip内部のパスからその接頭辞を除去してから保存する（冗長なラッパーフォルダを
    フラット化するため）。一時ディレクトリに書き込んでからdest_dirへrenameすることで、
    中断・失敗時に不完全な状態が残らないようにする。戻り値は(展開したファイル数, 書き込んだ
    合計バイト数)。"""
    tmp_dir = dest_dir.parent / (dest_dir.name + ".tmp")
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)
    try:
        file_count = 0
        total_bytes = 0
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                data = zf.read(info.filename)
                name = info.filename
                if strip_prefix and name.startswith(strip_prefix):
                    name = name[len(strip_prefix):]
                out_path = tmp_dir / (name + ".gz")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with gzip.open(out_path, "wb") as f:
                    f.write(data)
                file_count += 1
                total_bytes += out_path.stat().st_size
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_dir, dest_dir)
        return file_count, total_bytes
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def download_doc_files(
    client: EdinetHttpClient,
    doc: dict[str, Any],
    date_str: str,
    data_dir: Path,
    api_key: str,
    delay: float,
    stats: RunStats,
    logger: logging.Logger,
    enabled_types: set[int],
    lake: Lake | None = None,
) -> bool:
    """対象docIDの、フラグが立っておりenabled_typesに含まれるtypeをダウンロードする。
    既に存在するファイルはスキップする。全て成功（またはスキップ）すればTrue、1件でも
    失敗すればFalseを返す。

    lakeがS3のときは、届いたzip・PDFをそのまま置く。それ以外は今どおりdata_dirへ
    （zipは展開して1ファイルずつgzip）。"""
    s3 = lake if lake is not None and lake.as_is else None
    doc_id = doc["docID"]
    edinet_code = doc["edinetCode"]
    ok = True
    for flag_name, type_code in FLAG_TYPE:
        if type_code not in enabled_types:
            continue
        if doc.get(flag_name) != "1":
            continue
        dest = doc_output_path(data_dir, date_str, edinet_code, doc_id, type_code)
        key = document_key(date_str, edinet_code, doc_id, type_code)
        try:
            if s3.exists(key) if s3 is not None else dest.exists():
                continue
        except Exception as e:
            ok = False
            logger.error(f"{date_str} {doc_id} edinetCode={edinet_code} type={type_code}: 確認に失敗 ({e})")
            continue
        try:
            body = fetch_document_file(client, doc_id, type_code, api_key, stats)
            if s3 is not None:
                members = zip_members(body) if type_code in ARCHIVE_TYPES else None
                s3.put(
                    key,
                    body,
                    source="edinet",
                    doc_id=doc_id,
                    file_date=date_str,
                    entity_code=edinet_code,
                    kind="zip" if type_code in ARCHIVE_TYPES else "pdf",
                    members=members,
                )
                # 件数は今と比べられるように、zipは中のファイル数で数える。
                stats.downloaded_count += 1 if members is None else len(members)
                stats.downloaded_bytes += len(body)
            elif type_code in ARCHIVE_TYPES:
                strip_prefix = ARCHIVE_STRIP_PREFIX.get(type_code, "")
                file_count, written_bytes = extract_and_gzip(body, dest, strip_prefix=strip_prefix)
                stats.downloaded_count += file_count
                stats.downloaded_bytes += written_bytes
            else:
                save_atomic(dest, body)
                stats.downloaded_count += 1
                stats.downloaded_bytes += len(body)
        except Exception as e:
            ok = False
            logger.error(f"{date_str} {doc_id} edinetCode={edinet_code} type={type_code}: ダウンロード失敗 ({e})")
        finally:
            time.sleep(delay)
    return ok


def is_reit_form_code(form_code: str | None) -> bool:
    """REIT（投資法人）の有報・訂正有報・半期報告書・訂正半期報告書のformCodeか判定する。

    REITは書類一覧APIのsecCodeが常にnullになる（2026-10-11実機確認）ため、secCode
    絞り込みだけでは一度もレイクに取得されない。formCode先頭3文字 '07B'（有報/訂正有報）
    '10B'（半期報告書/訂正半期報告書）がREIT固有の値（Mac Mini実データ全件をordinance_code
    ='030'でformCode別に集計して確認、'07A'は投資信託・ミューチュアルファンドでREITでは
    ない）。詳細はservices/ir-disclosure-dl/docs/reit_support_design.md参照。
    """
    return form_code is not None and form_code[:3] in ("07B", "10B")


def _resolve_etf_fund_seed_path() -> Path:
    """seed/edinet_etf_fund_issuers.csvの格納先を解決する。

    Dockerイメージでは fetch_documents.py 自身が WORKDIR(/app) 直下にCOPYされ、
    seed/ もその直下の兄弟ディレクトリになる（Dockerfile参照）ため
    `script_dir/seed/...` を使う。一方リポジトリを直接チェックアウトして実行する場合
    （動作確認・backfill_etf.py等）は `services/edinet-dl/scripts/fetch_documents.py`
    と `services/edinet-dl/seed/` がscripts/の1つ上の階層の兄弟ディレクトリになる
    （2026-10-17発見: 当初script_dir直下決め打ちで、リポジトリ直接実行時に
    seedが見つからずキーが0件になる不具合があった）。前者を優先し、無ければ後者を試す。
    """
    script_dir = Path(__file__).resolve().parent
    docker_layout = script_dir / "seed" / "edinet_etf_fund_issuers.csv"
    if docker_layout.exists():
        return docker_layout
    return script_dir.parent / "seed" / "edinet_etf_fund_issuers.csv"


# seed/edinet_etf_fund_issuers.csv の格納先。
ETF_FUND_SEED_PATH = _resolve_etf_fund_seed_path()


def load_etf_fund_keys(path: Path = ETF_FUND_SEED_PATH) -> set[tuple[str, str]]:
    """確認済みETF(上場投資信託)の(edinetCode, fundCode)一覧を読み込む。

    投資信託はREITと異なりformCode単体では非上場ファンドと区別できない（本ファイル冒頭
    「ETF対応について」参照）ため、JPXのETF一覧とDEIファンド名称タグの照合で個別に確認した
    (edinetCode, fundCode)ペアのみをseed/edinet_etf_fund_issuers.csvの確認済みリストとして
    持つ。ファイルが無ければ空集合を返す（テスト環境等でseedを用意していない場合に備える）。
    """
    if not path.exists():
        return set()
    keys: set[tuple[str, str]] = set()
    with path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            keys.add((row["edinet_code"], row["fund_code"]))
    return keys


def is_etf_fund(edinet_code: str | None, fund_code: str | None, etf_fund_keys: set[tuple[str, str]]) -> bool:
    """確認済みETFの(edinetCode, fundCode)かどうかを判定する。"""
    return edinet_code is not None and fund_code is not None and (edinet_code, fund_code) in etf_fund_keys


def process_day(
    conn: sqlite3.Connection,
    client: EdinetHttpClient,
    date_str: str,
    api_key: str,
    data_dir: Path,
    delay: float,
    stats: RunStats,
    logger: logging.Logger,
    log_path: str,
    enabled_types: set[int],
    etf_fund_keys: set[tuple[str, str]] | None = None,
    lake: Lake | None = None,
) -> int:
    """対象日の一覧取得〜書類本体ダウンロード〜fetch_progress更新までを行う。
    戻り値はsecCode絞り込み後の対象件数。"""
    if etf_fund_keys is None:
        etf_fund_keys = set()
    day_start = time.monotonic()
    data = fetch_day(client, date_str, api_key, stats)
    if lake is not None and lake.as_is:
        put_list_response(lake, date_str, data)
    else:
        save_list_response(data_dir, date_str, data)
    all_results = data.get("results", [])
    targets = [
        r
        for r in all_results
        if r.get("secCode")
        or is_reit_form_code(r.get("formCode"))
        or is_etf_fund(r.get("edinetCode"), r.get("fundCode"), etf_fund_keys)
    ]
    logger.info(f"{date_str}: 一覧{len(all_results)}件 / 対象{len(targets)}件")

    failed_doc_ids: list[str] = []
    day_start_downloaded_count = stats.downloaded_count
    last_progress_at = time.monotonic()
    for i, doc in enumerate(targets, start=1):
        ok = download_doc_files(
            client, doc, date_str, data_dir, api_key, delay, stats, logger, enabled_types, lake
        )
        if not ok:
            failed_doc_ids.append(doc["docID"])

        now = time.monotonic()
        if i % PROGRESS_LOG_INTERVAL_DOCS == 0 or now - last_progress_at >= PROGRESS_LOG_INTERVAL_SECONDS:
            files_so_far = stats.downloaded_count - day_start_downloaded_count
            logger.info(f"{date_str}: 進捗 {i}/{len(targets)}件処理済み（ダウンロード{files_so_far}ファイル）")
            last_progress_at = now

    elapsed = time.monotonic() - day_start
    logger.info(
        f"{date_str}: 完了 (成功{len(targets) - len(failed_doc_ids)}件 / "
        f"失敗{len(failed_doc_ids)}件, {elapsed:.1f}秒)"
    )

    if failed_doc_ids:
        message = f"{len(failed_doc_ids)}/{len(targets)} files failed (see {log_path})"
        store_progress(conn, date_str, "error", len(targets), message)
        stats.days_failed[date_str] = message
    else:
        store_progress(conn, date_str, "done", len(targets), None)

    stats.days_processed.append(date_str)
    return len(targets)


def date_range(start: datetime.date, end: datetime.date) -> Iterator[datetime.date]:
    d = start
    while d <= end:
        yield d
        d += datetime.timedelta(days=1)


def today_jst() -> datetime.date:
    """JSTでの「今日」を返す。datetime.date.today()はコンテナのシステムTZ（通常UTC）に
    依存するため使わない。edinet-dl.timerはJST 04:01:30（=UTC前日19:01:30）に発火するため、
    UTCで日付を評価すると常にJSTより1日古い日付になり、DAYS_WINDOWの対象期間が1日ずれる
    （2026-08-31発見）。固定オフセットで計算するため、tzdataパッケージは不要。"""
    return datetime.datetime.now(JST).date()


def last_complete_day_jst() -> datetime.date:
    """取得対象として安全な「最後の完結した日」＝前日を返す。日次ジョブはJST 04:01:30
    （その日の営業開始前）に実行されるため、「今日」を対象に含めても一覧APIは常に0件を
    返す。この0件が`fetch_progress`に`done`としてそのまま確定記録されてしまうと、
    `already_done()`により当日の本当のデータ（その日の営業時間中に提出される分）が
    翌日以降も二度と自動取得されなくなる（2026-09-03発見）。"""
    return today_jst() - datetime.timedelta(days=1)


def run(
    conn: sqlite3.Connection,
    client: EdinetHttpClient,
    api_key: str,
    start: datetime.date,
    end: datetime.date,
    delay: float,
    force: bool,
    data_dir: Path,
    logger: logging.Logger,
    log_path: str,
    enabled_types: set[int],
    time_budget_seconds: float = DEFAULT_TIME_BUDGET_SECONDS,
    lake: Lake | None = None,
) -> RunStats:
    dates = list(date_range(start, end))
    todo = [d for d in dates if force or not already_done(conn, d.isoformat())]
    stats = RunStats(start=start, end=end)
    type_names = ",".join(TYPE_SUFFIX[t] for t in sorted(enabled_types))
    etf_fund_keys = load_etf_fund_keys()
    logger.info(
        f"対象期間: {start} 〜 {end}（{len(dates)}日間）/ 未取得: {len(todo)}日 / "
        f"force={force} / 対象type: {type_names} / 時間予算: {time_budget_seconds:.0f}秒 / "
        f"確認済みETF: {len(etf_fund_keys)}件"
    )

    run_started = time.monotonic()

    for i, d in enumerate(todo):
        elapsed = time.monotonic() - run_started
        if elapsed >= time_budget_seconds:
            stats.stopped_by_time_budget = True
            stats.days_remaining = len(todo) - i
            logger.info(
                f"時間予算({time_budget_seconds:.0f}秒)に達したため中断"
                f"（残り{stats.days_remaining}日は次回以降に持ち越し）"
            )
            break

        date_str = d.isoformat()
        try:
            process_day(
                conn, client, date_str, api_key, data_dir, delay, stats, logger, log_path, enabled_types, etf_fund_keys,
                lake,
            )
        except RateLimitedError as e:
            logger.error(f"[{i + 1}/{len(todo)}] {date_str}: 中断 ({e})")
            break
        except Exception as e:
            store_progress(conn, date_str, "error", 0, str(e))
            stats.days_failed[date_str] = str(e)
            logger.error(f"[{i + 1}/{len(todo)}] {date_str}: エラー ({e})")

        if i < len(todo) - 1:
            time.sleep(delay)

    logger.info(
        f"完了。処理{len(stats.days_processed)}日 / "
        f"ダウンロード成功{stats.downloaded_count}件 / 失敗{len(stats.days_failed)}日"
    )
    return stats


def format_bytes(n: int) -> str:
    mb = n / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.1f}GB"
    return f"{mb:.1f}MB"


def build_slack_message(stats: RunStats, free_bytes: int) -> str:
    free_gb = free_bytes / (1024**3)
    period = f"{stats.start} 〜 {stats.end}"
    n_days = len(stats.days_processed)

    if stats.days_failed:
        n_failed = len(stats.days_failed)
        lines = [
            f"❌ edinet-dl 日次実行 失敗 ({n_failed}/{n_days}日)",
            f"期間: {period} ({n_days}日処理、うち{n_failed}日失敗)",
        ]
        for date_str, message in stats.days_failed.items():
            lines.append(f"失敗: {date_str} ({message})")
    else:
        lines = [
            "✅ edinet-dl 日次実行 成功",
            f"期間: {period} ({n_days}日処理)",
        ]

    if stats.stopped_by_time_budget:
        lines.append(f"⏱️ 時間予算に達したため中断（残り{stats.days_remaining}日は次回以降に持ち越し）")

    lines.append(f"ダウンロード: {stats.downloaded_count}件 / {format_bytes(stats.downloaded_bytes)}")
    lines.append(f"429発生: {stats.rate_limit_retries}回")
    if stats.malformed_response_retries:
        lines.append(f"想定外レスポンス(要リトライ): {stats.malformed_response_retries}回")
    lines.append(f"空き容量: {free_gb:.1f}GB")
    return "\n".join(lines)


def send_slack_notification(webhook_url: str, message: str, logger: logging.Logger) -> None:
    """Slackへの通知失敗はログに記録するのみで、例外は上げない（ジョブ全体の成否に影響
    させない）。unfurl_links/unfurl_mediaを無効化する（有効のままだとメッセージに含まれる
    URLの大きなプレビューカードが表示され、テキスト部分が視覚的に埋もれてしまうことを
    jpx-daily-pdf-dlで実機確認済み、2026-09-08）。"""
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
    """バックフィル進捗レポート（backfill_report.py）を生成し、S3へアップロードする。
    アップロードしたオブジェクトの公開URL（静的サイトホスティング経由）を返す。
    `S3_BUCKET_NAME`が未設定、またはアップロードに失敗した場合はNoneを返す。
    失敗はログに記録するのみで、例外は上げない（ジョブ全体の成否に影響させない、
    Slack通知と同じ設計。jpx-daily-pdf-dlと同じ実装、2026-09-08追加）。"""
    bucket = os.environ.get("S3_BUCKET_NAME")
    if not bucket:
        return None

    region = os.environ.get("AWS_DEFAULT_REGION", DEFAULT_S3_REGION)
    try:
        html, _summary = backfill_report.generate_report_html(db_path)
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=bucket, Key=S3_REPORT_KEY,
            Body=html.encode("utf-8"), ContentType="text/html; charset=utf-8",
        )
        return f"http://{bucket}.s3-website-{region}.amazonaws.com/{S3_REPORT_KEY}"
    except Exception as e:
        logger.error(f"バックフィルレポートのS3アップロードに失敗しました: {e}")
        return None


def compute_enabled_types(xbrl: bool, pdf: bool, csv: bool) -> set[int]:
    """--xbrl/--pdf/--csvのフラグから対象typeの集合を決める。いずれも未指定（すべてFalse）
    なら全形式が対象（後方互換のデフォルト）。1つでも指定されていれば、指定されたものだけが
    対象になる。"""
    if not (xbrl or pdf or csv):
        return {1, 2, 5}
    enabled_types: set[int] = set()
    if xbrl:
        enabled_types.add(1)
    if pdf:
        enabled_types.add(2)
    if csv:
        enabled_types.add(5)
    return enabled_types


def main() -> None:
    force_ipv4()
    default_days = int(os.environ.get("DAYS_WINDOW", DEFAULT_DAYS_WINDOW))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--days", type=int, default=default_days,
        help=f"前日から遡って何日分を対象にするか（省略時は環境変数DAYS_WINDOW、既定{default_days}）",
    )
    parser.add_argument("--start-date", type=str, help="開始日 YYYY-MM-DD（指定時は--daysより優先）")
    parser.add_argument("--end-date", type=str, help="終了日 YYYY-MM-DD（省略時は前日）")
    parser.add_argument("--force", action="store_true", help="取得済みの日付も再取得する")
    parser.add_argument("--xbrl", action="store_true", help="XBRL(type=1)を対象にする")
    parser.add_argument("--pdf", action="store_true", help="PDF(type=2)を対象にする")
    parser.add_argument("--csv", action="store_true", help="CSV(type=5)を対象にする")
    args = parser.parse_args()

    enabled_types = compute_enabled_types(args.xbrl, args.pdf, args.csv)

    last_complete_day = last_complete_day_jst()
    if args.start_date:
        start = datetime.date.fromisoformat(args.start_date)
        end = datetime.date.fromisoformat(args.end_date) if args.end_date else last_complete_day
    elif args.days:
        end = last_complete_day
        start = last_complete_day - datetime.timedelta(days=args.days - 1)
    else:
        parser.error("--days か --start-date のいずれかを指定してください")

    api_key = load_api_key()
    db_path = Path(os.environ.get("DB_PATH", DEFAULT_DB_PATH))
    data_dir = Path(os.environ.get("DATA_DIR", DEFAULT_DATA_DIR))
    log_path = os.environ.get("LOG_PATH", DEFAULT_LOG_PATH)
    delay = float(os.environ.get("REQUEST_DELAY", DEFAULT_DELAY))
    time_budget_seconds = float(os.environ.get("TIME_BUDGET_SECONDS", DEFAULT_TIME_BUDGET_SECONDS))
    slack_webhook_url = os.environ.get("SLACK_WEBHOOK_URL")

    logger = setup_logger(log_path)
    conn = init_db(db_path)
    data_dir.mkdir(parents=True, exist_ok=True)

    client = EdinetHttpClient()
    try:
        with open_lake("edinet-dl", "edinet", data_dir) as lake:
            stats = run(
                conn, client, api_key, start, end, delay, args.force, data_dir, logger, log_path, enabled_types,
                time_budget_seconds=time_budget_seconds, lake=lake,
            )
            if stats.days_failed:
                lake.fail()
    finally:
        client.close()

    try:
        free_bytes = shutil.disk_usage(data_dir).free
    except OSError:
        free_bytes = 0

    message = build_slack_message(stats, free_bytes)
    if lake.record_error:
        message += f"\n⚠️ 実行記録の送信に失敗（次の実行で送る）: {lake.record_error}"
    logger.info("summary: " + message.replace("\n", " / "))

    report_url = upload_report_to_s3(db_path, logger)
    if report_url:
        message = message + "\n\n📊 バックフィル進捗レポート: " + report_url
        logger.info(f"バックフィルレポートをアップロードしました: {report_url}")

    if slack_webhook_url:
        send_slack_notification(slack_webhook_url, message, logger)

    if lake.record_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
