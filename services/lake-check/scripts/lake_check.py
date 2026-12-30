#!/usr/bin/env python3
"""照合ジョブ（lake-check）。実行記録を読み、レイクの原本が記録どおりかを確かめる。

設計は docs/lake_server_migration_plan.md の6章・7章。1日1回、取り込みサービスの後に動かす。
レイクはデータベースを持たない。実行記録（`lake-runs`）を毎回全部読んで、手元の一時SQLiteに
「キーごとの最新の記録」を作る。

1. 原本の一部（既定1/30）を読み直してsha256を照合する。
2. 毎月1日は、原本のバケットの一覧と記録を突き合わせる（記録に無い原本、原本の無い記録）。
3. 最後に`lake-runs/_status/{日付}.json`を置く（dwhはこの印を待つ）。

引数`audit`は2を毎日でなくてもすぐ行う。`export`は記録上の全オブジェクトを標準出力へ書き出すだけ。

環境変数:
    LAKE_S3_ENDPOINT・LAKE_S3_REGION・LAKE_S3_ACCESS_KEY_ID・LAKE_S3_SECRET_ACCESS_KEY
    SCRUB_DIVISOR      省略時 30（1日に1/30ずつ照合する。0で照合しない）
    SLACK_WEBHOOK_URL  省略可
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import sqlite3
import sys
import tempfile
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

from lakestore.runlog import JST, RUNS_BUCKET
from lakestore.store import s3_client

SERVICE = "lake-check"
RAW_BUCKETS = ("edinet", "jpx-daily-pdf", "ir-disclosure", "jquants", "mufg-corporate-actions", "jquants-validate")
STATUS_PREFIX = "_status/"
DEFAULT_SCRUB_DIVISOR = 30
AUDIT_DAY = 1
CHUNK = 1024 * 1024

logger = logging.getLogger(SERVICE)


class Lake(Protocol):
    """照合ジョブがレイクに対して行う操作。"""

    def run_record_keys(self) -> list[str]: ...

    def chunks(self, bucket: str, key: str) -> Iterator[bytes] | None:
        """オブジェクトの中身。無ければNone。"""
        ...

    def object_keys(self, bucket: str) -> Iterator[str]: ...

    def put_status(self, key: str, data: bytes) -> None: ...


class S3Lake:
    def __init__(self, client: Any) -> None:
        self.client = client

    def object_keys(self, bucket: str) -> Iterator[str]:
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                yield item["Key"]

    def run_record_keys(self) -> list[str]:
        return [k for k in self.object_keys(RUNS_BUCKET) if k.endswith(".jsonl") and not k.startswith("_")]

    def chunks(self, bucket: str, key: str) -> Iterator[bytes] | None:
        from botocore.exceptions import ClientError

        try:
            body = self.client.get_object(Bucket=bucket, Key=key)["Body"]
        except ClientError as e:
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return None
            raise
        chunks: Iterator[bytes] = body.iter_chunks(CHUNK)
        return chunks

    def put_status(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=RUNS_BUCKET, Key=key, Body=data)


@dataclass
class Result:
    records: int = 0
    objects: int = 0
    scrubbed: int = 0
    audited: bool = False
    mismatches: list[str] = field(default_factory=list)
    unrecorded: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    bad_records: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.mismatches or self.unrecorded or self.missing or self.bad_records)


class Index:
    """実行記録から作る「キーごとの最新の記録」。件数が多いので一時ファイルのSQLiteに置く。"""

    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE objects (bucket TEXT, key TEXT, size_bytes INTEGER, sha256 TEXT, origin TEXT,
                                  legacy_path TEXT, PRIMARY KEY (bucket, key));
            CREATE TABLE members (bucket TEXT, key TEXT, member_path TEXT, size_bytes INTEGER, sha256 TEXT);
            CREATE INDEX members_key ON members (bucket, key);
        """)

    def add(self, data: bytes) -> None:
        """実行記録1つを入れる。同じキーは後から入れた内容になる。形が違えば例外で、何も入れない。"""
        lines = [json.loads(line) for line in data.decode("utf-8").splitlines()]
        rows = [r for r in lines if r["type"] == "object"]
        if sum(r["type"] == "run" for r in lines) != 1 or len(rows) + 1 != len(lines) or any(r["v"] != 1 for r in lines):
            raise ValueError("unexpected record lines")
        with self.db:
            for row in rows:
                where = (row["bucket"], row["key"])
                self.db.execute(
                    "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?)",
                    (*where, row["size_bytes"], row["sha256"], row["origin"], row["legacy_path"]),
                )
                self.db.execute("DELETE FROM members WHERE bucket = ? AND key = ?", where)
                self.db.executemany(
                    "INSERT INTO members VALUES (?, ?, ?, ?, ?)",
                    [(*where, m["member_path"], m["size_bytes"], m["sha256"]) for m in row["members"] or []],
                )


def load(lake: Lake, path: Path, result: Result) -> Index:
    index = Index(path)
    # キーの末尾はrun_id（開始時刻が先頭）なので、実行の順に並ぶ。
    for record_key in sorted(lake.run_record_keys(), key=lambda k: k.rsplit("/", 1)[-1]):
        try:
            chunks = lake.chunks(RUNS_BUCKET, record_key)
            if chunks is None:
                raise FileNotFoundError(record_key)
            index.add(b"".join(chunks))
            result.records += 1
        except (ValueError, KeyError, TypeError, FileNotFoundError, sqlite3.Error) as e:
            logger.error(f"実行記録を読めない: {record_key} ({e})")
            result.bad_records.append(record_key)
    result.objects = index.db.execute("SELECT count(*) FROM objects").fetchone()[0]
    return index


def scrub_group(bucket: str, key: str, divisor: int) -> int:
    return int.from_bytes(hashlib.md5(f"{bucket}/{key}".encode(), usedforsecurity=False).digest(), "big") % divisor


def scrub(index: Index, lake: Lake, now: datetime.datetime, divisor: int, result: Result) -> None:
    """キーを日ごとの組に分け、今日の組を読み直してsha256を照合する（divisor日で一巡）。"""
    if divisor <= 0:
        return
    today = now.date().toordinal() % divisor
    for bucket, key, expected in index.db.execute("SELECT bucket, key, sha256 FROM objects ORDER BY 1, 2"):
        if scrub_group(bucket, key, divisor) != today:
            continue
        chunks = lake.chunks(bucket, key)
        actual = None
        if chunks is not None:
            digest = hashlib.sha256()
            for chunk in chunks:
                digest.update(chunk)
            actual = digest.hexdigest()
        result.scrubbed += 1
        if actual != expected:
            result.mismatches.append(f"{bucket}/{key}")


def audit(index: Index, lake: Lake, result: Result) -> None:
    """バケットの一覧と記録を突き合わせる。原本を置いた直後、記録を書く前に落ちた分が見つかる。"""
    result.audited = True
    recorded_buckets = {row[0] for row in index.db.execute("SELECT DISTINCT bucket FROM objects")}
    for bucket in sorted(recorded_buckets | set(RAW_BUCKETS)):
        recorded = {row[0] for row in index.db.execute("SELECT key FROM objects WHERE bucket = ?", (bucket,))}
        for key in lake.object_keys(bucket):
            if key in recorded:
                recorded.remove(key)
            else:
                result.unrecorded.append(f"{bucket}/{key}")
        result.missing.extend(f"{bucket}/{key}" for key in sorted(recorded))


def export(index: Index, out: IO[str]) -> None:
    """全オブジェクトとzipのメンバーを1行1JSONで書き出す（移行の全件照合で使う）。"""
    for kind, query in (
        ("object", "SELECT bucket, key, size_bytes, sha256, origin, legacy_path FROM objects"),
        ("member", "SELECT bucket, key, member_path, size_bytes, sha256 FROM members"),
    ):
        cursor = index.db.execute(query)
        names = [column[0] for column in cursor.description]
        for row in cursor:
            out.write(json.dumps({"type": kind, **dict(zip(names, row, strict=True))}, ensure_ascii=False) + "\n")
    out.write(json.dumps({"type": "end"}) + "\n")  # 途中で切れたファイルを見分ける


def status_record(result: Result, now: datetime.datetime) -> dict[str, Any]:
    return {
        "v": 1,
        "date": now.date().isoformat(),
        "checked_at": now.isoformat(),
        "status": "success" if result.ok else "failed",
        "records": result.records,
        "objects": result.objects,
        "scrubbed": result.scrubbed,
        "mismatches": len(result.mismatches),
        "audited": result.audited,
        "unrecorded": len(result.unrecorded),
        "missing": len(result.missing),
        "bad_records": len(result.bad_records),
    }


def run(lake: Lake, divisor: int, now: datetime.datetime, *, force_audit: bool = False) -> Result:
    result = Result()
    with tempfile.TemporaryDirectory() as work:
        index = load(lake, Path(work) / "index.db", result)
        scrub(index, lake, now, divisor, result)
        if force_audit or now.day == AUDIT_DAY:
            audit(index, lake, result)
        index.db.close()
    # dwhが待つ「今日の確認が終わった」印。最後に置く。
    key = f"{STATUS_PREFIX}{now.date().isoformat()}.json"
    lake.put_status(key, json.dumps(status_record(result, now)).encode("utf-8"))
    return result


def build_slack_message(result: Result) -> str:
    lines = ["✅ lake-check 成功" if result.ok else "❌ lake-check 失敗"]
    lines.append(f"実行記録{result.records}件 / オブジェクト{result.objects}件")
    lines.append(f"照合: {result.scrubbed}件 / 不一致{len(result.mismatches)}件")
    if result.audited:
        lines.append(f"一覧との突き合わせ: 記録に無い{len(result.unrecorded)}件 / 原本が無い{len(result.missing)}件")
    for label, names in (
        ("不一致", result.mismatches), ("記録に無い", result.unrecorded),
        ("原本が無い", result.missing), ("読めない記録", result.bad_records),
    ):
        lines += [f"{label}: {name}" for name in names[:10]]
    return "\n".join(lines)


def send_slack_notification(webhook_url: str, message: str) -> None:
    try:
        payload = json.dumps({"text": message, "unfurl_links": False, "unfurl_media": False}).encode("utf-8")
        request = urllib.request.Request(
            webhook_url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            response.read()
    except Exception as e:
        logger.error(f"Slack通知の送信に失敗しました: {e}")


def main(args: Sequence[str] = ()) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env = os.environ
    if list(args) not in ([], ["audit"], ["export"]):
        sys.exit(f"unknown arguments: {list(args)}")
    if list(args) == ["export"]:  # 読むだけ。結果は標準出力へ（ログは標準エラー）。
        with tempfile.TemporaryDirectory() as work:
            result = Result()
            index = load(S3Lake(s3_client(env)), Path(work) / "index.db", result)
            if result.bad_records:  # 欠けた一覧を渡さない。
                sys.exit(f"unreadable run records: {result.bad_records[:10]}")
            export(index, sys.stdout)
            index.db.close()
        return
    webhook = env.get("SLACK_WEBHOOK_URL")
    try:
        result = run(
            S3Lake(s3_client(env)), int(env.get("SCRUB_DIVISOR", DEFAULT_SCRUB_DIVISOR)),
            datetime.datetime.now(JST).replace(microsecond=0), force_audit=list(args) == ["audit"],
        )
    except Exception as e:
        if webhook:
            # 例外の文には接続先などが入りうるので、型だけを送る（詳細はjournal）。
            send_slack_notification(webhook, f"❌ lake-check 失敗 ({type(e).__name__})")
        raise
    message = build_slack_message(result)
    logger.info(message.replace("\n", " / "))
    if webhook:
        send_slack_notification(webhook, message)
    if not result.ok:
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
