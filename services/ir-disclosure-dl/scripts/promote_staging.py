#!/usr/bin/env python3
"""backfill_tanshin.py がステージングに取得した決算短信を、指定した月だけ raw/ へ昇格する。

raw/ に日付フォルダが出ると、DWHの夜間transformがバックログ取り込みを始めるため、
取得が全社分そろった月を、取り込む直前にまとめて昇格する（finance-dwh Issue #94）。

昇格の単位は <日付>/<edinet_code>/ ディレクトリ（同一ファイルシステム上のrenameで、
各社分は原子的）。raw側に同じ <edinet_code> ディレクトリが既にある場合は、ディレクトリごとは動かさず、
raw側に無い書類（docid）だけを1件ずつ移す。同じ書類のファイルが1つでもraw側にあれば、その書類は
上書きせずスキップする（冪等。再実行しても安全）。2026-12-22までは既存ディレクトリを丸ごと
スキップしていたため、同じ日に決算短信と予想の修正を出した会社の修正が昇格されなかった。
上書きしないのは、raw 側の書類を正とし、再実行しても結果が変わらないようにするため。既存の日付に
書類を足してよいのは、finance-dwh が日付ごとに「レイクの書類（目録）のdocidがlandingにそろって
いるか」で取り込み済みを判定し（finance-dwh #113・#209）、足した書類を目録に追記すればその日だけ
取り込み直すため。目録への追記を省くと finance-dwh はこの追加に気づかない。昇格後、空になったステージングの日付フォルダは削除する。
昇格した書類は manifest/（後段の取り込み済み判定用の書き込み記録、manifest.py）にも追記する。

既定では、_progress.json の完了社数が seed の全社数に満たないと昇格しない
（取得が途中の月を昇格すると、残りが二度と拾われない問題が起きるため）。
--allow-incomplete で無効化できる。

Usage:
    python3 promote_staging.py --month 2026-05 --dry-run
    python3 promote_staging.py --month 2026-05 --month 2026-04

環境変数: STAGING_DIR(/data/staging/tanshin) RAW_DIR(/data/raw) SEED_CSV_PATH(/app/seed/edinet_common_stock_issuers.csv)
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import manifest
from backfill_tanshin import DEFAULT_RAW_DIR, DEFAULT_STAGING_DIR, load_progress, load_tanshin_companies

DEFAULT_SEED_CSV_PATH = "/app/seed/edinet_common_stock_issuers.csv"
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


@dataclass
class PromoteStats:
    promoted: int = 0
    skipped_existing: int = 0
    dates: int = 0
    merged_docs: int = 0


def _merge_into_existing(company_dir: Path, dest: Path, date: str, raw_dir: Path, dry_run: bool) -> int:
    """raw側に既にある <日付>/<edinet_code>/ へ、まだ無い書類だけを移す。移した書類の数を返す。

    書類の単位はメタデータJSONを持つもの（manifest.entries_in_company_dirと同じ。JSONが無い書類は
    書きかけとして動かさない）。JSONは完了印なので最後に移す。
    """
    moved: list[manifest.Entry] = []
    for entry in manifest.entries_in_company_dir(company_dir, date):
        files = [str(f) for f in entry["files"]]
        if any((dest / f).exists() for f in files):
            continue
        if not dry_run:
            for f in sorted(files, key=lambda n: n.endswith(".json")):
                (company_dir / f).rename(dest / f)
        moved.append(entry)
    if moved and not dry_run:
        manifest.append_entries(manifest.manifest_dir_for(raw_dir), moved)
        if not any(company_dir.iterdir()):
            company_dir.rmdir()
    return len(moved)


def promote_month(staging_dir: Path, raw_dir: Path, month: str, dry_run: bool) -> PromoteStats:
    year, mm = month.split("-")
    stats = PromoteStats()
    month_dir = staging_dir / year / mm
    if not month_dir.is_dir():
        return stats
    for day_dir in sorted(p for p in month_dir.iterdir() if p.is_dir()):
        stats.dates += 1
        for company_dir in sorted(p for p in day_dir.iterdir() if p.is_dir()):
            dest = raw_dir / year / mm / day_dir.name / company_dir.name
            if dest.exists():
                merged = _merge_into_existing(company_dir, dest, f"{year}-{mm}-{day_dir.name}", raw_dir, dry_run)
                if merged:
                    stats.merged_docs += merged
                else:
                    stats.skipped_existing += 1
                continue
            stats.promoted += 1
            if dry_run:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            company_dir.rename(dest)
            # 後段の取り込み済み判定用の書き込み記録（manifest.py参照）。ここで失敗すると、
            # 昇格済みの分が目録に載らない（次回の昇格では既存としてスキップされる）。
            # その場合は `manifest.py verify` が「raw/ にあって目録に無い」として検出する。
            manifest.append_entries(
                manifest.manifest_dir_for(raw_dir),
                manifest.entries_in_company_dir(dest, f"{year}-{mm}-{day_dir.name}"),
            )
        if not dry_run and not any(day_dir.iterdir()):
            day_dir.rmdir()
    if not dry_run and month_dir.is_dir() and not any(month_dir.iterdir()):
        month_dir.rmdir()
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--month", action="append", required=True, help="昇格する月 YYYY-MM（複数指定可）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-incomplete", action="store_true", help="取得が全社分そろっていなくても昇格する")
    args = parser.parse_args()

    for m in args.month:
        if not _MONTH_RE.match(m):
            parser.error(f"--month は YYYY-MM 形式: {m}")

    staging_dir = Path(os.environ.get("STAGING_DIR", DEFAULT_STAGING_DIR))
    raw_dir = Path(os.environ.get("RAW_DIR", DEFAULT_RAW_DIR))
    seed = Path(os.environ.get("SEED_CSV_PATH", DEFAULT_SEED_CSV_PATH))

    if not args.allow_incomplete:
        total = len(load_tanshin_companies(seed))
        done = len(load_progress(staging_dir))
        if done < total:
            print(f"取得が未完了です（完了{done}/{total}社）。--allow-incomplete で強制できます", file=sys.stderr)
            sys.exit(2)

    for month in sorted(args.month):
        s = promote_month(staging_dir, raw_dir, month, args.dry_run)
        label = "[dry-run] " if args.dry_run else ""
        print(
            f"{label}{month}: 日付{s.dates}日 昇格{s.promoted}社分 既存の会社へ追加{s.merged_docs}件 "
            f"既存スキップ{s.skipped_existing}"
        )


if __name__ == "__main__":
    main()
