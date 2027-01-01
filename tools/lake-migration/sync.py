#!/usr/bin/env python3
"""切り替えのときに、Mac Miniにだけある原本をikutylakeへ写す（移行計画9.2の手順1）。移行が終わったら消す。

指定した期間（原本の日付）の日付のディレクトリだけを読み、`parallel.py`で「only_mac」になるものを
`migrate.py`と同じ方法で送る（EDINETのgzは書類ごとのzipにする）。ikutylakeに既にあるものは、
中身が違っても触らない（`differ`として表示する）。移行元は読むだけ。

`--dry-run`は送るものを表示するだけで、読み取り専用の鍵で動く。送るときは移行用の鍵
（finance-infraの`lake-migrate`）が要る。

環境変数: LAKE_S3_ENDPOINT・LAKE_S3_REGION・LAKE_S3_ACCESS_KEY_ID・LAKE_S3_SECRET_ACCESS_KEY
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import lake_check
import migrate
import parallel
from lakestore.runlog import RUNS_BUCKET
from lakestore.store import S3Client, S3Store, s3_client

CHUNK = 500
WORKERS = 4  # 移行元はHDDなので控えめにする


def compare(client: S3Client, root: Path, start: datetime.date, end: datetime.date) -> parallel.Comparison:
    lake = lake_check.S3Lake(client)
    with tempfile.TemporaryDirectory() as work:
        result = lake_check.Result()
        index = lake_check.load(lake, Path(work) / "index.db", result)
        if result.bad_records:  # 欠けた一覧で「無い」と判断しない。
            raise RuntimeError(f"unreadable run records: {result.bad_records[:10]}")
        comparison = parallel.Comparison(index, lake, start, end)
        comparison.run(root, start, end)
        index.db.close()
    return comparison


def plan(root: Path, only_mac: dict[parallel.Where, list[Path]]) -> tuple[list[migrate.Item], list[str]]:
    """(送るもの, 送らないファイルとその理由)。"""
    ir = migrate.load_ir_manifest(root)
    items: list[migrate.Item] = []
    skipped: list[str] = []
    for _, paths in sorted(only_mac.items()):
        item: migrate.Item | None = None
        for path in paths:
            relative = path.relative_to(root).as_posix()
            found = migrate.classify(relative, ir, root)
            if isinstance(found, str):
                skipped.append(f"{found}: {relative}")
            elif item is None:
                item = found
            else:  # 同じ書類のgz
                item = replace(item, parts=item.parts + found.parts)
        if item is not None:
            items.append(item)
    return items, skipped


def send(client: S3Client, root: Path, items: list[migrate.Item], work: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """(失敗した(パス, 理由), gzのまま置いた書類)。"""
    names = (*parallel.BUCKETS, RUNS_BUCKET)
    stores = {name: S3Store(client, name) for name in names}
    work.mkdir(parents=True, exist_ok=True)
    state = migrate.State(work / "sync.db")
    failed: list[tuple[str, str]] = []
    unpacked: list[str] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for i in range(0, len(items), CHUNK):
            chunk_failed, chunk_unpacked = migrate.send_chunk(
                root, items[i:i + CHUNK], stores, work / "spool", state, pool
            )
            failed += chunk_failed
            unpacked += chunk_unpacked
    return failed, unpacked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, required=True, help="Mac Miniのdata/")
    parser.add_argument("--from", dest="start", type=datetime.date.fromisoformat, required=True, help="原本の日付")
    parser.add_argument("--to", dest="end", type=datetime.date.fromisoformat, required=True, help="この日を含む")
    parser.add_argument("--work", type=Path, help="状態ファイルと記録の置き場（移行元の外）。送るときに要る")
    parser.add_argument("--dry-run", action="store_true", help="送るものを表示するだけ")
    parser.add_argument("--limit", type=int, default=50, help="表示する件数")
    args = parser.parse_args(argv)
    if args.end < args.start:
        parser.error("--to is before --from")
    if not args.dry_run and args.work is None:
        parser.error("--work is required unless --dry-run")

    client = s3_client(os.environ)
    comparison = compare(client, args.data, args.start, args.end)
    items, skipped = plan(args.data, comparison.only_mac)
    differ = [f"differ: {where}" for result, where in sorted(comparison.report.problems) if result == "differ"]

    print(f"{args.start} - {args.end}: to send {len(items)}, differ {len(differ)}, skipped {len(skipped)}")
    for line in ([f"send: {item.bucket}/{item.key}" for item in items] if args.dry_run else [])[: args.limit]:
        print(line)
    for line in (differ + skipped)[: args.limit]:
        print(line)
    if args.dry_run:
        return 0
    failed, unpacked = send(client, args.data, items, args.work)
    print(f"sent {len(items) - len(failed)}, failed {len(failed)}, kept as gz {len(unpacked)}")
    for path, why in failed[: args.limit]:
        print(f"failed: {path}: {why}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
