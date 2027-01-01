#!/usr/bin/env python3
"""並行運転の突き合わせ（移行計画の段階4）。読み取りだけ。移行が終わったら消す。

指定した期間（原本の日付）について、Mac Miniの`data/`と、ikutylakeのRustFS（実行記録）を比べる。
Mac Miniは日付のディレクトリだけを読む（HDD全体は走査しない）。

| 比べ方 | 対象 |
|---|---|
| sha256 | PDF・TIF・iXBRL・HTMLなど |
| gzを展開した内容とzipのメンバー | EDINETのCSV・XBRL |
| JSONとして読んだ内容 | JSON（sha256が違うとき） |
| 最後に取った応答の`results` | EDINETの一覧API |

| 結果 | 意味 |
|---|---|
| same | 両方にあり、内容が同じ |
| differ | 両方にあり、内容が違う |
| only_mac | Mac Miniだけにある |
| only_lake | ikutylakeだけにある |

same以外があれば終了コード1。

環境変数: LAKE_S3_ENDPOINT・LAKE_S3_REGION・LAKE_S3_ACCESS_KEY_ID・LAKE_S3_SECRET_ACCESS_KEY
"""
from __future__ import annotations

import argparse
import collections
import datetime
import gzip
import hashlib
import json
import os
import re
import sys
import tempfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lake_check
from lakestore.store import s3_client

# サービスのディレクトリ → (バケット, raw/の下で日付の並びを持つディレクトリ)
DAY_ROOTS = {
    "edinet-dl": ("edinet", ("", "response/")),
    "ir-disclosure-dl": ("ir-disclosure", ("",)),
    "jpx-daily-pdf-dl": ("jpx-daily-pdf", ("detailed-daily/", "legacy-daily/")),
    "jquants-dl": ("jquants", ("",)),
    "mufg-corporate-actions": ("mufg-corporate-actions", ("",)),
}
MONTHLY = "monthly-ohlc/"
BUCKETS = tuple(bucket for bucket, _ in DAY_ROOTS.values())

_KEY_DATE = re.compile(r"(?:^|/)(\d{4})/(\d{2})/(\d{2})/")
_KEY_MONTH = re.compile(rf"^{MONTHLY}(\d{{4}})/(\d{{2}})/")
_EDINET_GZ = re.compile(r"(\d{4}/\d{2}/\d{2}/E\d{5}/(csv|xbrl)/[^/]+)/(.+)\.gz")
_ZIP_PREFIX = {"csv": "XBRL_TO_CSV/", "xbrl": ""}  # 展開のときに外した接頭辞
_RESPONSE = re.compile(r"response/(\d{4}/\d{2}/\d{2})/[^/]+\.json(\.bak-[^/]+)?")

Where = tuple[str, str]  # (バケット, キー)。一覧APIの応答は日付ごとに1つにまとめる。


def in_range(bucket: str, key: str, start: datetime.date, end: datetime.date) -> bool:
    if bucket == "jpx-daily-pdf" and (m := _KEY_MONTH.match(key)):
        month = (int(m[1]), int(m[2]))
        return (start.year, start.month) <= month <= (end.year, end.month)
    m = _KEY_DATE.search(key)
    return m is not None and start <= datetime.date(int(m[1]), int(m[2]), int(m[3])) <= end


def _days(start: datetime.date, end: datetime.date) -> Iterator[datetime.date]:
    for offset in range((end - start).days + 1):
        yield start + datetime.timedelta(days=offset)


def mac_files(root: Path, start: datetime.date, end: datetime.date) -> Iterator[tuple[str, str, Path]]:
    """(バケット, raw/からの相対パス, ファイル)。"""
    for service, (bucket, prefixes) in DAY_ROOTS.items():
        raw = root / service / "raw"
        dirs = [raw / f"{prefix}{day:%Y/%m/%d}" for prefix in prefixes for day in _days(start, end)]
        if service == "jpx-daily-pdf-dl":
            months = sorted({f"{day:%Y/%m}" for day in _days(start, end)})
            dirs += [raw / f"{MONTHLY}{month}" for month in months]
        for directory in dirs:
            for path in sorted(directory.rglob("*")):
                if path.is_file() and path.suffix not in (".lock", ".tmp", ".part") and ".bak-" not in path.name:
                    yield bucket, path.relative_to(raw).as_posix(), path


@dataclass
class Report:
    counts: collections.Counter[tuple[str, str]] = field(default_factory=collections.Counter)
    problems: list[tuple[str, str]] = field(default_factory=list)  # (結果, バケット/キー)

    def add(self, result: str, where: Where) -> None:
        self.counts[where[0], result] += 1
        if result != "same":
            self.problems.append((result, f"{where[0]}/{where[1]}"))


def _json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except ValueError:
        return data  # 壊れたJSONは、そのままのバイト列で比べる


def _results(data: bytes) -> Any:
    """一覧APIの応答は、取得した時刻などの違いを除いて書類の一覧だけを比べる。"""
    body = _json(data)
    return body.get("results", body) if isinstance(body, dict) else body


class Comparison:
    def __init__(self, index: lake_check.Index, lake: lake_check.Lake, start: datetime.date, end: datetime.date) -> None:
        self.db = index.db
        self.lake = lake
        self.report = Report()
        # Mac Miniにだけあるものと、そのファイル（sync.pyが送る）。
        self.only_mac: dict[Where, list[Path]] = {}
        # 期間内のikutylake側。値は実際のキー（一覧APIの応答は最後に取ったもの）。
        self.keys: dict[Where, str] = {}
        for bucket, key in self.db.execute("SELECT bucket, key FROM objects ORDER BY key").fetchall():
            if bucket in BUCKETS and in_range(bucket, key, start, end):
                self.keys[self._where(bucket, key)] = key

    @staticmethod
    def _where(bucket: str, key: str) -> Where:
        if bucket == "edinet" and (m := _RESPONSE.fullmatch(key)):
            return bucket, f"response/{m[1]}/document_list.json"
        return bucket, key

    def _read(self, bucket: str, key: str) -> bytes:
        chunks = self.lake.chunks(bucket, key)
        if chunks is None:
            raise FileNotFoundError(f"recorded but missing: {bucket}/{key}")
        return b"".join(chunks)

    def _file(self, where: Where, path: Path) -> str:
        bucket, key = where[0], self.keys[where]
        data = path.read_bytes()
        (sha256,) = self.db.execute("SELECT sha256 FROM objects WHERE bucket = ? AND key = ?", (bucket, key)).fetchone()
        if hashlib.sha256(data).hexdigest() == sha256:
            return "same"
        if path.suffix != ".json":
            return "differ"
        parse = _results if where[1].startswith("response/") else _json
        return "same" if parse(data) == parse(self._read(bucket, key)) else "differ"

    def _zip(self, where: Where, files: list[tuple[str, Path]]) -> str:
        """展開済みのgzと、zipのメンバー（名前と内容）が過不足なく同じか。"""
        members = dict(
            self.db.execute("SELECT member_path, sha256 FROM members WHERE bucket = ? AND key = ?", where).fetchall()
        )
        mine: dict[str, str] = {}
        for name, path in files:
            try:
                mine[name] = hashlib.sha256(gzip.decompress(path.read_bytes())).hexdigest()
            except (gzip.BadGzipFile, EOFError, zlib.error):
                return "differ"
        return "same" if mine == members else "differ"

    def run(self, root: Path, start: datetime.date, end: datetime.date) -> Report:
        plain: dict[Where, Path] = {}
        zips: dict[Where, list[tuple[str, Path]]] = collections.defaultdict(list)
        for bucket, relative, path in mac_files(root, start, end):
            m = _EDINET_GZ.fullmatch(relative) if bucket == "edinet" else None
            # gzのまま移した書類（repack_failed）は、ファイルとして比べる。
            if m and (bucket, relative) not in self.keys:
                zips[bucket, f"{m[1]}.zip"].append((_ZIP_PREFIX[m[2]] + m[3], path))
            else:
                plain[bucket, relative] = path
        for where, path in plain.items():
            if where not in self.keys:
                self.only_mac[where] = [path]
            self.report.add(self._file(where, path) if where in self.keys else "only_mac", where)
        for where, files in zips.items():
            if where not in self.keys:
                self.only_mac[where] = [path for _, path in files]
            self.report.add(self._zip(where, files) if where in self.keys else "only_mac", where)
        for where in sorted(set(self.keys) - set(plain) - set(zips)):
            self.report.add("only_lake", where)
        return self.report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, required=True, help="Mac Miniのdata/")
    parser.add_argument("--from", dest="start", type=datetime.date.fromisoformat, required=True, help="原本の日付")
    parser.add_argument("--to", dest="end", type=datetime.date.fromisoformat, required=True, help="この日を含む")
    parser.add_argument("--limit", type=int, default=50, help="same以外を表示する件数")
    args = parser.parse_args(argv)
    if args.end < args.start:
        parser.error("--to is before --from")

    lake = lake_check.S3Lake(s3_client(os.environ))
    with tempfile.TemporaryDirectory() as work:
        result = lake_check.Result()
        index = lake_check.load(lake, Path(work) / "index.db", result)
        if result.bad_records:  # 欠けた一覧で比べない。
            print(f"unreadable run records: {result.bad_records[:10]}", file=sys.stderr)
            return 2
        report = Comparison(index, lake, args.start, args.end).run(args.data, args.start, args.end)
        index.db.close()

    print(f"{args.start} - {args.end}")
    print("bucket\tsame\tdiffer\tonly_mac\tonly_lake")
    for bucket in BUCKETS:
        counts = [report.counts[bucket, name] for name in ("same", "differ", "only_mac", "only_lake")]
        print("\t".join([bucket, *map(str, counts)]))
    for name, where in sorted(report.problems)[: args.limit]:
        print(f"{name}: {where}")
    if len(report.problems) > args.limit:
        print(f"... {len(report.problems) - args.limit} more")
    return 1 if report.problems else 0


if __name__ == "__main__":
    sys.exit(main())
