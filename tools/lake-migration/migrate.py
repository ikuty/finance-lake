#!/usr/bin/env python3
"""過去分のレイク（今の`data/`の形）をRustFSへ移す（移行計画9.1）。使い捨て。

1ファイルごとに: 読んでsha256を計算 → 検査値付きでPUT → HEADで確認（lakestore）→ 実行記録に
`origin=migrated`と`legacy_path`を書く。`--chunk`件ごとに実行記録を`lake-runs`へ送り、送れた分を
状態ファイル（SQLite）に記録する。中断しても同じコマンドで続きから進む。目録へはlake-catalogが入れる。

EDINETのCSV・XBRL（展開して1ファイルずつgzipにしたもの）はzipに作り直すので、ここでは扱わない。

環境変数: LAKE_S3_ENDPOINT・LAKE_S3_REGION・LAKE_S3_ACCESS_KEY_ID・LAKE_S3_SECRET_ACCESS_KEY
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lakestore.runlog import JST, RUNS_BUCKET, RunLog
from lakestore.store import ObjectExistsError, S3Store, Store, StoredObject, s3_client

SERVICE = "migrate"
logger = logging.getLogger(SERVICE)

_YMD = r"(\d{4})/(\d{2})/(\d{2})"
_IR_DIR = re.compile(rf"ir-disclosure-dl/raw/{_YMD}/(E\d{{5}})/([^/]+)")
_EDINET_PDF = re.compile(rf"edinet-dl/raw/{_YMD}/(E\d{{5}})/pdf/([^/]+)\.pdf")
_EDINET_GZ = re.compile(rf"edinet-dl/raw/{_YMD}/E\d{{5}}/(csv|xbrl)/[^/]+/.+\.gz")
_EDINET_LIST = re.compile(rf"edinet-dl/raw/response/{_YMD}/document_list\.json(\.bak-[^/]+)?")
_JPX = re.compile(rf"jpx-daily-pdf-dl/raw/(detailed-daily|legacy-daily)/{_YMD}/stq\.(pdf|tif)")
_JPX_MONTHLY = re.compile(r"jpx-daily-pdf-dl/raw/monthly-ohlc/(\d{4})/(\d{2})/stq_monthly\.pdf")
_JQUANTS = re.compile(rf"jquants-dl/raw/{_YMD}/(daily_quotes|listed_master)\.json")
_MUFG = re.compile(rf"mufg-corporate-actions/raw/{_YMD}/(bunkatu|gensi|syougou_henkou)\.html")
_VALIDATE = re.compile(r"jquants-validate/fins_summary/(\d{4}-\d{2}-\d{2})\.json")
# レイクの原本ではないもの（移行計画9.1の表）。進捗SQLiteは別に写し、manifestは中身を目録に入れる。
_EXCLUDED = re.compile(
    r"[^/]+/logs/.*|[^/]+/[^/]+\.db(-wal|-shm)?|ir-disclosure-dl/(staging|manifest)/.*|.*\.lock|finance_dwh\.duckdb"
)

IrIndex = Mapping[tuple[str, str, str], tuple[str, Mapping[str, Any]]]


@dataclass(frozen=True)
class Item:
    path: str  # 移行元の相対パス（目録のlegacy_path）
    bucket: str
    key: str
    source: str
    doc_id: str
    file_date: str
    kind: str
    entity_code: str | None = None
    writer_meta: Mapping[str, Any] | None = None


def load_ir_manifest(root: Path) -> IrIndex:
    """(日付, edinet_code, ファイル名) → (docid, メタデータ)。同じ書類の行は後が正。"""
    docs: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for path in sorted((root / "ir-disclosure-dl" / "manifest").glob("raw-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            docs[(entry["date"], entry["edinet_code"], entry["docid"])] = entry
    return {
        (date, code, name): (docid, entry["meta"])
        for (date, code, docid), entry in docs.items()
        for name in entry["files"]
    }


def classify(path: str, ir: IrIndex, root: Path) -> Item | str:
    """移すものはItem。移さないものは理由（"excluded"・"repack"・"unknown"）。

    更新時刻は一覧APIの応答でだけ読む（全ファイルでstatすると、HDDでは数十分かかる）。
    """
    if m := _EDINET_PDF.fullmatch(path):
        y, mo, d, code, doc = m.groups()
        return Item(path, "edinet", path.removeprefix("edinet-dl/raw/"), "edinet", doc, f"{y}-{mo}-{d}", "pdf", code)
    if _EDINET_GZ.fullmatch(path):
        return "repack"
    if m := _EDINET_LIST.fullmatch(path):
        y, mo, d, _ = m.groups()
        # 今の取り込みは取得のたびに別のキーにする。元の更新時刻を取得時刻として使う（再実行しても同じ）。
        taken = datetime.datetime.fromtimestamp((root / path).stat().st_mtime, JST)
        key = f"response/{y}/{mo}/{d}/{taken:%Y%m%dT%H%M%S%f}.json"
        return Item(path, "edinet", key, "edinet", f"response/{y}-{mo}-{d}", f"{y}-{mo}-{d}", "json")
    if m := _IR_DIR.fullmatch(path):
        y, mo, d, code, name = m.groups()
        date = f"{y}-{mo}-{d}"
        stem, _, suffix = name.rpartition(".")
        kind = {"pdf": "pdf", "json": "json", "htm": "ixbrl", "html": "ixbrl"}.get(suffix)
        if kind is None:
            return "unknown"
        found = ir.get((date, code, name))
        if found is None and kind == "ixbrl":
            return "unknown"  # どの書類のiXBRLか分からない
        docid = found[0] if found else stem
        meta = found[1] if found and kind == "pdf" else None
        key = path.removeprefix("ir-disclosure-dl/raw/")
        return Item(path, "ir-disclosure", key, "ir-disclosure", docid, date, kind, code, meta)
    if m := _JPX.fullmatch(path):
        fmt, y, mo, d, ext = m.groups()
        date = f"{y}-{mo}-{d}"
        key = path.removeprefix("jpx-daily-pdf-dl/raw/")
        return Item(path, "jpx-daily-pdf", key, "jpx-daily-pdf", f"{fmt}/{date}", date, ext)
    if m := _JPX_MONTHLY.fullmatch(path):
        y, mo = m.groups()
        key = path.removeprefix("jpx-daily-pdf-dl/raw/")
        return Item(path, "jpx-daily-pdf", key, "jpx-daily-pdf", f"monthly-ohlc/{y}-{mo}", f"{y}-{mo}-01", "pdf")
    for pattern, service, source, kind in (
        (_JQUANTS, "jquants-dl", "jquants", "json"),
        (_MUFG, "mufg-corporate-actions", "mufg-corporate-actions", "html"),
    ):
        if m := pattern.fullmatch(path):
            y, mo, d, name = m.groups()
            date = f"{y}-{mo}-{d}"
            return Item(path, source, path.removeprefix(f"{service}/raw/"), source, f"{date}/{name}", date, kind)
    if m := _VALIDATE.fullmatch(path):
        key = path.removeprefix("jquants-validate/")
        return Item(path, "jquants-validate", key, "jquants-validate", key.removesuffix(".json"), m[1], "json")
    return "excluded" if _EXCLUDED.fullmatch(path) else "unknown"


def walk(root: Path, only: str | None) -> Iterator[str]:
    """移行元のファイルの相対パス（順序は毎回同じ）。"""
    for current, dirs, files in os.walk(root / only if only else root):
        dirs.sort()
        for name in sorted(files):
            yield Path(current, name).relative_to(root).as_posix()


class State:
    """送り終えたファイル。実行記録を送れた分だけを書く。"""

    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS done (path TEXT PRIMARY KEY, sha256 TEXT, size_bytes INTEGER)")

    def done(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT path FROM done")}

    def add(self, rows: list[tuple[str, str, int]]) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO done VALUES (?, ?, ?)", rows)


Uploaded = tuple[Item, StoredObject, datetime.datetime]


def upload(root: Path, stores: Mapping[str, Store], item: Item) -> Uploaded | tuple[Item, str]:
    try:
        path = root / item.path
        fetched_at = datetime.datetime.fromtimestamp(path.stat().st_mtime, JST).replace(microsecond=0)
        stored = stores[item.bucket].put(item.key, path.read_bytes())
    except ObjectExistsError:
        return item, "conflict"  # 同じキーに違う中身がある（並行して取り込んだ分など）
    except Exception as e:  # 1件の失敗で全体を止めない
        return item, f"{type(e).__name__}: {e}"
    return item, stored, fetched_at


def send_chunk(
    root: Path, items: list[Item], stores: Mapping[str, Store], spool: Path, state: State, pool: ThreadPoolExecutor
) -> list[tuple[str, str]]:
    """1回分を送る。失敗した(パス, 理由)を返す。"""
    failed: list[tuple[str, str]] = []
    done: list[tuple[str, str, int]] = []
    with RunLog(SERVICE, spool, stores[RUNS_BUCKET], sync_each=False) as run:
        for result in pool.map(lambda i: upload(root, stores, i), items):
            if len(result) == 2:
                failed.append((result[0].path, result[1]))
                continue
            item, stored, fetched_at = result
            run.add(
                stored, source=item.source, doc_id=item.doc_id, file_date=item.file_date, kind=item.kind,
                entity_code=item.entity_code, writer_meta=item.writer_meta, origin="migrated",
                legacy_path=item.path, fetched_at=fetched_at,
            )
            done.append((item.path, stored.sha256, stored.size_bytes))
        if failed:
            run.fail()
    state.add(done)  # RunLogの終了（記録の送信）に成功してから
    return failed


@dataclass
class Summary:
    counts: collections.Counter[str]
    failed: list[tuple[str, str]]
    unknown: list[str]


def migrate(
    root: Path, only: str | None, state: State | None, spool: Path, stores: Callable[[], Mapping[str, Store]],
    *, chunk: int = 5000, workers: int = 8, limit: int | None = None,
) -> Summary:
    """stateがNoneなら分類して数えるだけ（--dry-run）。"""
    summary = Summary(collections.Counter(), [], [])
    ir = load_ir_manifest(root)
    done = state.done() if state else set()
    opened = stores() if state else {}
    queued = 0
    batch: list[Item] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def flush() -> None:
            assert state is not None
            failed = send_chunk(root, batch, opened, spool, state, pool)
            summary.failed.extend(failed)
            summary.counts["failed"] += len(failed)
            summary.counts["sent"] += len(batch) - len(failed)
            logger.info(f"送信: {summary.counts['sent']}件（失敗{summary.counts['failed']}件） 直近: {batch[-1].path}")
            batch.clear()

        for path in walk(root, only):
            found = classify(path, ir, root)
            if isinstance(found, str):
                summary.counts[found] += 1
                if found == "unknown":
                    summary.unknown.append(path)
                continue
            if found.path in done:
                summary.counts["already"] += 1
                continue
            if limit is not None and queued >= limit:
                continue
            queued += 1
            summary.counts[f"copy:{found.bucket}"] += 1
            if state is not None:
                batch.append(found)
                if len(batch) >= chunk:
                    flush()
        if batch:
            flush()
    return summary


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True, help="移行元（`data/`か、その凍結コピー）")
    parser.add_argument("--work", type=Path, required=True, help="状態ファイルと記録の置き場（移行元の外）")
    parser.add_argument("--only", help="1つのサービスのディレクトリだけ（例: jpx-daily-pdf-dl）")
    parser.add_argument("--limit", type=int, help="この件数だけ送る（試しに流すとき）")
    parser.add_argument("--chunk", type=int, default=5000)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true", help="分類して数えるだけ。接続しない")
    args = parser.parse_args(argv)

    args.work.mkdir(parents=True, exist_ok=True)
    state = None if args.dry_run else State(args.work / "migrate.db")

    def stores() -> Mapping[str, Store]:
        client = s3_client(os.environ)
        names = ("edinet", "jpx-daily-pdf", "ir-disclosure", "jquants", "mufg-corporate-actions",
                 "jquants-validate", RUNS_BUCKET)
        return {name: S3Store(client, name) for name in names}

    summary = migrate(
        args.source, args.only, state, args.work / "spool", stores,
        chunk=args.chunk, workers=args.workers, limit=args.limit,
    )
    for name, count in sorted(summary.counts.items()):
        print(f"{name}\t{count}")
    # 一覧は長くなりうるので、全部はファイルに書く。
    for label, lines in (("unknown", summary.unknown), ("failed", [f"{p}\t{why}" for p, why in summary.failed])):
        (args.work / f"{label}.txt").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        for line in lines[:10]:
            print(f"{label}: {line}")
    return 1 if summary.failed else 0


if __name__ == "__main__":
    sys.exit(main())
