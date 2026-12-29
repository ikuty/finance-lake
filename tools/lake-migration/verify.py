#!/usr/bin/env python3
"""移行元と目録を全件突き合わせる（移行計画9.1）。使い捨て。標準ライブラリだけで動く。

目録は`lake-catalog export`で書き出したファイル（gzipでもよい）を読む。移行元の1ファイルごとに、
サイズとsha256が目録と同じかを確かめる。zipに作り直したEDINETは、gzを展開した内容とzipのメンバーを比べる。

| 結果 | 意味 |
|---|---|
| ok | 目録にあり、内容が同じ |
| missing | 目録に無い |
| mismatch | 移行した記録があるのに、サイズかsha256が違う |
| superseded | 同じキーが、移行ではなく取り込みの内容になっている（移行元と違う）。中身を見て判断する |

missingかmismatchがあれば終了コード1。
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import logging
import sqlite3
import sys
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

import migrate

logger = logging.getLogger("verify")


class Catalog:
    """書き出した目録を、手元のSQLiteに入れて引く（数十万件をメモリに持たない）。"""

    def __init__(self, export: Path, work: Path) -> None:
        path = work / "verify.db"
        path.unlink(missing_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE objects (bucket TEXT, key TEXT, size_bytes INTEGER, sha256 TEXT, origin TEXT, legacy_path TEXT);
            CREATE TABLE members (bucket TEXT, key TEXT, member_path TEXT, size_bytes INTEGER, sha256 TEXT);
        """)
        ended = False
        opener = gzip.open if export.suffix == ".gz" else open
        with self.db, opener(export, "rt", encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                kind = row.pop("type")
                if kind == "end":
                    ended = True
                    continue
                table = "objects" if kind == "object" else "members"
                marks = ", ".join(f":{name}" for name in row)
                self.db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", row)
        if not ended:
            raise ValueError(f"export is truncated: {export}")
        self.db.executescript("""
            CREATE INDEX objects_key ON objects (bucket, key);
            CREATE INDEX members_key ON members (bucket, key, member_path);
        """)

    def object(self, bucket: str, key: str) -> tuple[int, str, str] | None:
        row = self.db.execute(
            "SELECT size_bytes, sha256, origin FROM objects WHERE bucket = ? AND key = ?", (bucket, key)
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    def by_legacy_path(self, path: str) -> tuple[str, str] | None:
        """移行元のパスから(bucket, key)。"""
        row = self.db.execute("SELECT bucket, key FROM objects WHERE legacy_path = ?", (path,)).fetchone()
        return None if row is None else (row[0], row[1])

    def index_legacy_paths(self) -> None:
        self.db.execute("CREATE INDEX IF NOT EXISTS objects_legacy ON objects (legacy_path)")

    def member(self, bucket: str, key: str, member_path: str) -> tuple[int, str] | None:
        row = self.db.execute(
            "SELECT size_bytes, sha256 FROM members WHERE bucket = ? AND key = ? AND member_path = ?",
            (bucket, key, member_path),
        ).fetchone()
        return None if row is None else (row[0], row[1])


@dataclass(frozen=True)
class Source:
    """移行元の1ファイル。"""

    path: str
    item: migrate.Item
    member: str | None  # zipに作り直したファイルなら、zipの中のパス


def sources(root: Path, only: str | None, ir: migrate.IrIndex, counts: collections.Counter[str]) -> Iterator[Source]:
    for path in migrate.walk(root, only):
        item = migrate.classify(path, ir, root)
        if isinstance(item, str):
            counts[item] += 1
        elif item.parts:
            yield Source(path, item, item.parts[0][1])
        else:
            yield Source(path, item, None)


@dataclass(frozen=True)
class Digest:
    size: int
    sha256: str


def digest(data: bytes) -> Digest:
    return Digest(len(data), hashlib.sha256(data).hexdigest())


def read(root: Path, source: Source) -> tuple[Source, Digest, Digest | None]:
    """ファイルそのままの値と、gzなら展開した値。"""
    data = (root / source.path).read_bytes()
    inner = None
    if source.member is not None:
        try:
            inner = digest(gzip.decompress(data))
        except (gzip.BadGzipFile, EOFError, zlib.error):
            pass  # 壊れたgzは、そのままの値で比べる
    return source, digest(data), inner


def check(catalog: Catalog, source: Source, raw: Digest, inner: Digest | None) -> str:
    item = source.item
    if source.member is None:
        where = catalog.by_legacy_path(source.path) or (item.bucket, item.key)
        found = catalog.object(*where)
        if found is None:
            return "missing"
        size, sha256, origin = found
        if (size, sha256) == (raw.size, raw.sha256):
            return "ok"
        return "mismatch" if origin == "migrated" else "superseded"
    # gzのまま置いたもの（repack_failed）はファイルで、それ以外はzipのメンバーで比べる。
    kept = catalog.by_legacy_path(source.path)
    if kept is not None:
        found = catalog.object(*kept)
        assert found is not None
        return "ok" if found[:2] == (raw.size, raw.sha256) else "mismatch"
    archive = catalog.object(item.bucket, item.key)
    if archive is None:
        return "missing"
    member = catalog.member(item.bucket, item.key, source.member)
    if inner is not None and member == (inner.size, inner.sha256):
        return "ok"
    if archive[2] != "repacked":
        return "superseded"
    return "missing" if member is None else "mismatch"


@dataclass
class Report:
    counts: collections.Counter[str] = field(default_factory=collections.Counter)
    bytes_checked: int = 0
    problems: dict[str, list[str]] = field(default_factory=lambda: {"missing": [], "mismatch": [], "superseded": []})

    @property
    def ok(self) -> bool:
        return not self.problems["missing"] and not self.problems["mismatch"]


def verify(root: Path, only: str | None, catalog: Catalog, *, workers: int = 4) -> Report:
    report = Report()
    ir = migrate.load_ir_manifest(root)
    catalog.index_legacy_paths()
    files = sources(root, only, ir, report.counts)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # mapは全部を先に投入するので、まとまりごとに渡す。
        while batch := list(islice(files, 1000)):
            for source, raw, inner in pool.map(lambda s: read(root, s), batch):
                result = check(catalog, source, raw, inner)
                report.counts[result] += 1
                report.bytes_checked += raw.size
                if result != "ok":
                    report.problems[result].append(source.path)
            checked = sum(report.counts[name] for name in ("ok", *report.problems))
            if checked % 10_000 < len(batch):
                logger.info(f"照合: {checked}件 直近: {batch[-1].path}")
    return report


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True, help="移行元")
    parser.add_argument("--export", type=Path, required=True, help="`lake-catalog export`の出力")
    parser.add_argument("--work", type=Path, required=True, help="作業用と結果の置き場")
    parser.add_argument("--only", help="1つのサービスのディレクトリだけ")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)

    args.work.mkdir(parents=True, exist_ok=True)
    report = verify(args.source, args.only, Catalog(args.export, args.work), workers=args.workers)
    for name in ("ok", "missing", "mismatch", "superseded", "excluded", "unknown"):
        print(f"{name}\t{report.counts[name]}")
    print(f"bytes_checked\t{report.bytes_checked}")
    for name, paths in report.problems.items():
        (args.work / f"{name}.txt").write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
        for path in paths[:10]:
            print(f"{name}: {path}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
