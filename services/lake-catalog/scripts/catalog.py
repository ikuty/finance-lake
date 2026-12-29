#!/usr/bin/env python3
"""目録ジョブ（lake-catalog）。各サービスの実行記録をDuckLakeへ取り込み、定期照合をする。

設計は docs/lake_server_migration_plan.md の6章・7章。1日1回、取り込みサービスの後に動かす。

1. `lake-runs`のうち未取り込みの実行記録を表へ入れる（約2万件ごとのトランザクション）。
2. 目録の一部（既定1/30）を読み直してsha256を照合し、不一致を`scrub_results`へ入れる。
3. 最後に自分の実行の行を`lake.runs`へ入れる（dwhはこの行を待つ）。

引数`export`は、目録の内容を標準出力へ書き出すだけ（取り込みも照合もしない）。

DuckLakeには主キーや一意制約が無いので、重複しないことはこのコードで保つ。書き手はこのジョブだけ。

環境変数:
    CATALOG_ATTACH     必須。例: ducklake:postgres:dbname=ducklake host=127.0.0.1 user=ducklake_writer
                       （パスワードはPGPASSWORD）
    CATALOG_DATA_PATH  省略時 s3://lake-catalog/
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
import secrets
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Any, Protocol

import duckdb

from lakestore.runlog import JST, RUNS_BUCKET
from lakestore.store import DEFAULT_REGION, s3_client

SERVICE = "lake-catalog"
CATALOG = "lc"
DEFAULT_DATA_PATH = "s3://lake-catalog/"
DEFAULT_SCRUB_DIVISOR = 30
CHUNK = 1024 * 1024
BATCH_OBJECTS = 20_000

logger = logging.getLogger(SERVICE)

TABLES = {
    "runs": "run_id VARCHAR NOT NULL, service VARCHAR NOT NULL, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, "
    "status VARCHAR, target_dates VARCHAR[], object_count INTEGER, record_key VARCHAR, ingested_at TIMESTAMPTZ",
    "documents": "source VARCHAR NOT NULL, doc_id VARCHAR NOT NULL, file_date DATE, entity_code VARCHAR, "
    "writer_meta VARCHAR, first_seen_run_id VARCHAR",
    "objects": "bucket VARCHAR NOT NULL, key VARCHAR NOT NULL, source VARCHAR, doc_id VARCHAR, kind VARCHAR, "
    "size_bytes BIGINT, sha256 VARCHAR, fetched_at TIMESTAMPTZ, run_id VARCHAR, origin VARCHAR, "
    "legacy_path VARCHAR, is_latest BOOLEAN",
    "object_members": "bucket VARCHAR NOT NULL, key VARCHAR NOT NULL, member_path VARCHAR, size_bytes BIGINT, "
    "sha256 VARCHAR",
    "scrub_results": "checked_at TIMESTAMPTZ, bucket VARCHAR, key VARCHAR, expected_sha256 VARCHAR, "
    "actual_sha256 VARCHAR",
}


class Lake(Protocol):
    """目録ジョブがレイクから読むもの。"""

    def run_record_keys(self) -> list[str]: ...

    def chunks(self, bucket: str, key: str) -> Iterator[bytes] | None:
        """オブジェクトの中身。無ければNone。"""
        ...


class S3Lake:
    def __init__(self, client: Any) -> None:
        self.client = client

    def run_record_keys(self) -> list[str]:
        keys: list[str] = []
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=RUNS_BUCKET):
            keys.extend(item["Key"] for item in page.get("Contents", []))
        return keys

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


@dataclass
class Result:
    records: int = 0
    objects: int = 0
    scrubbed: int = 0
    mismatches: list[str] = field(default_factory=list)
    bad_records: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.bad_records


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def connect(env: Mapping[str, str]) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect()
    conn.execute("LOAD ducklake")
    data_path = env.get("CATALOG_DATA_PATH", DEFAULT_DATA_PATH)
    if data_path.startswith("s3://"):
        conn.execute("LOAD httpfs")
        endpoint = urllib.parse.urlsplit(env["LAKE_S3_ENDPOINT"])
        conn.execute(
            "CREATE SECRET lake_s3 (TYPE s3, URL_STYLE 'path', "
            f"KEY_ID {_quote(env['LAKE_S3_ACCESS_KEY_ID'])}, SECRET {_quote(env['LAKE_S3_SECRET_ACCESS_KEY'])}, "
            f"ENDPOINT {_quote(endpoint.netloc)}, REGION {_quote(env.get('LAKE_S3_REGION', DEFAULT_REGION))}, "
            f"USE_SSL {'true' if endpoint.scheme == 'https' else 'false'})"
        )
    if env["CATALOG_ATTACH"].startswith("ducklake:postgres:"):
        conn.execute("LOAD postgres")
    conn.execute(f"ATTACH {_quote(env['CATALOG_ATTACH'])} AS {CATALOG} (DATA_PATH {_quote(data_path)})")
    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {CATALOG}.lake")
    for name, columns in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {CATALOG}.lake.{name} ({columns})")
    conn.execute(f"USE {CATALOG}.lake")
    return conn


def parse_record(data: bytes) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """実行記録を(runの行, objectの行)にする。形が違えば例外。"""
    lines = [json.loads(line) for line in data.decode("utf-8").splitlines()]
    runs = [r for r in lines if r["type"] == "run"]
    objects = [r for r in lines if r["type"] == "object"]
    if len(runs) != 1 or len(runs) + len(objects) != len(lines) or any(r["v"] != 1 for r in lines):
        raise ValueError("unexpected record lines")
    return runs[0], objects


def _insert(conn: duckdb.DuckDBPyConnection, table: str, rows: Sequence[Sequence[Any]]) -> None:
    """まとめて入れる。1行ずつの挿入は件数が多いと遅く、メモリも使うので、一時ファイルを読ませる。"""
    if not rows:
        return
    columns = [(str(r[0]), str(r[1])) for r in conn.execute(f"DESCRIBE {table}").fetchall()]
    types = ", ".join(f"{_quote(name)}: {_quote(kind)}" for name, kind in columns)
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", encoding="utf-8") as f:
        for row in rows:
            record = dict(zip((name for name, _ in columns), row, strict=True))
            f.write(json.dumps(record, ensure_ascii=False, default=_json_value) + "\n")
        f.flush()
        conn.execute(
            f"INSERT INTO {table} SELECT * FROM read_json({_quote(f.name)}, "
            f"format = 'newline_delimited', columns = {{{types}}})"
        )


def _json_value(value: object) -> str:
    if isinstance(value, datetime.date):
        return value.isoformat()
    raise TypeError(f"not serializable: {type(value).__name__}")


def _read(lake: Lake, bucket: str, key: str) -> bytes:
    chunks = lake.chunks(bucket, key)
    if chunks is None:
        raise FileNotFoundError(f"{bucket}/{key}")
    return b"".join(chunks)


def ingest(
    conn: duckdb.DuckDBPyConnection, lake: Lake, now: datetime.datetime, result: Result,
    batch_objects: int = BATCH_OBJECTS,
) -> None:
    """未取り込みの実行記録を入れる。同じ(bucket, key)は、後の実行の内容で置き換える。

    過去分の移行のように件数が多いときに全部をメモリに持たないよう、約`batch_objects`件ごとに
    別のトランザクションで確定する。記録は丸ごと確定するので、途中で落ちても次の実行が続きから入れる。
    """
    done = {row[0] for row in conn.execute("SELECT record_key FROM runs WHERE record_key IS NOT NULL").fetchall()}
    # キーの末尾はrun_id（開始時刻が先頭）なので、実行の順に並ぶ。
    pending = sorted((k for k in lake.run_record_keys() if k not in done), key=lambda k: k.rsplit("/", 1)[-1])
    batch = Batch()
    for record_key in pending:
        try:
            run, rows = parse_record(_read(lake, RUNS_BUCKET, record_key))
            batch.add(record_key, run, rows, now)
        except (ValueError, KeyError, TypeError, FileNotFoundError) as e:
            logger.error(f"実行記録を読めない: {record_key} ({e})")
            result.bad_records.append(record_key)
            continue
        if len(batch.objects) >= batch_objects:
            _commit(conn, batch, result)
            batch = Batch()
    _commit(conn, batch, result)


@dataclass
class Batch:
    runs: list[list[Any]] = field(default_factory=list)
    documents: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    def add(self, record_key: str, run: dict[str, Any], rows: list[dict[str, Any]], now: datetime.datetime) -> None:
        run_row = [
            run["run_id"], run["service"], run["started_at"], run["finished_at"], run["status"],
            run["target_dates"], run["object_count"], record_key, now,
        ]
        # 形が違う記録は、どの行も入れない。
        parsed = [(
            (row["bucket"], row["key"]),
            {name: row[name] for name in (
                "source", "doc_id", "file_date", "entity_code", "writer_meta", "kind", "size_bytes",
                "sha256", "fetched_at", "run_id", "origin", "legacy_path", "members",
            )},
        ) for row in rows]
        self.runs.append(run_row)
        for object_key, row in parsed:
            self.objects[object_key] = row
            doc = self.documents.setdefault((row["source"], row["doc_id"]), dict(row))
            if row["writer_meta"] is not None:
                doc["writer_meta"] = row["writer_meta"]


def _commit(conn: duckdb.DuckDBPyConnection, batch: Batch, result: Result) -> None:
    if not batch.runs:
        return
    runs, documents, objects = batch.runs, batch.documents, batch.objects
    conn.execute("BEGIN")
    _insert(conn, "runs", runs)
    conn.execute("CREATE OR REPLACE TEMP TABLE new_keys (bucket VARCHAR, key VARCHAR)")
    _insert(conn, "new_keys", list(objects))
    conn.execute("CREATE OR REPLACE TEMP TABLE new_docs (source VARCHAR, doc_id VARCHAR, file_date DATE, "
                 "entity_code VARCHAR, writer_meta VARCHAR, run_id VARCHAR)")
    _insert(conn, "new_docs", [
        (source, doc_id, d["file_date"], d["entity_code"],
         None if d["writer_meta"] is None else json.dumps(d["writer_meta"], ensure_ascii=False), d["run_id"])
        for (source, doc_id), d in documents.items()
    ])
    conn.execute("UPDATE documents SET writer_meta = n.writer_meta FROM new_docs n WHERE documents.source = n.source "
                 "AND documents.doc_id = n.doc_id AND n.writer_meta IS NOT NULL")
    conn.execute("INSERT INTO documents SELECT * FROM new_docs n WHERE NOT EXISTS "
                 "(SELECT 1 FROM documents d WHERE d.source = n.source AND d.doc_id = n.doc_id)")
    for table in ("objects", "object_members"):
        conn.execute(f"DELETE FROM {table} WHERE EXISTS "
                     f"(SELECT 1 FROM new_keys n WHERE n.bucket = {table}.bucket AND n.key = {table}.key)")
    _insert(conn, "objects", [
        (bucket, key, o["source"], o["doc_id"], o["kind"], o["size_bytes"], o["sha256"], o["fetched_at"],
         o["run_id"], o["origin"], o["legacy_path"], False)
        for (bucket, key), o in objects.items()
    ])
    _insert(conn, "object_members", [
        (bucket, key, m["member_path"], m["size_bytes"], m["sha256"])
        for (bucket, key), o in objects.items() for m in o["members"] or []
    ])
    # 一覧APIの応答は同じ日に何度も取るので、最後に取ったものが最新。ほかは全部が最新
    # （EDINETの1書類にはCSVとXBRLのzipがある）。
    conn.execute("""
        CREATE OR REPLACE TEMP TABLE latest AS
        SELECT bucket, key, row_number() OVER (
                   PARTITION BY source, doc_id, kind, CASE WHEN doc_id LIKE 'response/%' THEN '' ELSE key END
                   ORDER BY fetched_at DESC, key DESC) = 1 AS is_latest
        FROM objects WHERE (source, doc_id) IN (SELECT source, doc_id FROM new_docs)
    """)
    conn.execute("UPDATE objects SET is_latest = l.is_latest FROM latest l "
                 "WHERE objects.bucket = l.bucket AND objects.key = l.key AND objects.is_latest <> l.is_latest")
    conn.execute("COMMIT")
    result.records += len(runs)
    result.objects += len(objects)


def scrub(
    conn: duckdb.DuckDBPyConnection, lake: Lake, now: datetime.datetime, divisor: int, result: Result
) -> None:
    """キーを日ごとの組に分け、今日の組を読み直してsha256を照合する（divisor日で一巡）。"""
    if divisor <= 0:
        return
    rows = conn.execute(
        # md5_numberはUHUGEINT。整数の引数のままだとDOUBLEで割られ、偶数の組しか出ない。
        "SELECT bucket, key, sha256 FROM objects "
        "WHERE md5_number(bucket || '/' || key) % CAST(? AS UHUGEINT) = CAST(? AS UHUGEINT) ORDER BY 1, 2",
        [divisor, now.date().toordinal() % divisor],
    ).fetchall()
    for bucket, key, expected in rows:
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
            _insert(conn, "scrub_results", [(now, bucket, key, expected, actual)])


def export(conn: duckdb.DuckDBPyConnection, out: IO[str]) -> None:
    """全オブジェクトとzipのメンバーを1行1JSONで書き出す（移行の全件照合で使う）。"""
    for kind, query in (
        ("object", "SELECT bucket, key, size_bytes, sha256, origin, legacy_path FROM objects"),
        ("member", "SELECT bucket, key, member_path, size_bytes, sha256 FROM object_members"),
    ):
        cursor = conn.execute(query)
        names = [column[0] for column in cursor.description or []]
        while rows := cursor.fetchmany(10_000):
            for row in rows:
                out.write(json.dumps({"type": kind, **dict(zip(names, row, strict=True))}, ensure_ascii=False) + "\n")
    out.write(json.dumps({"type": "end"}) + "\n")  # 途中で切れたファイルを見分ける


def run(conn: duckdb.DuckDBPyConnection, lake: Lake, divisor: int, now: datetime.datetime) -> Result:
    result = Result()
    run_id = f"{now:%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
    ingest(conn, lake, now, result)
    conn.execute("BEGIN")
    scrub(conn, lake, now, divisor, result)
    # dwhが待つ「今日の取り込みが終わった」行。最後に入れる。
    _insert(conn, "runs", [[
        run_id, SERVICE, now, datetime.datetime.now(JST), "success" if result.ok else "failed",
        [now.date().isoformat()], result.objects, None, now,
    ]])
    # 小さいParquetを月に1回まとめる。古いスナップショットやファイルの削除はしない。
    conn.execute("COMMIT")
    if now.day == 1:
        conn.execute(f"CALL ducklake_merge_adjacent_files('{CATALOG}')")
    return result


def build_slack_message(result: Result) -> str:
    lines = ["✅ lake-catalog 成功" if result.ok else "❌ lake-catalog 失敗"]
    lines.append(f"取り込み: 実行記録{result.records}件 / オブジェクト{result.objects}件")
    lines.append(f"照合: {result.scrubbed}件 / 不一致{len(result.mismatches)}件")
    lines += [f"不一致: {name}" for name in result.mismatches[:10]]
    lines += [f"読めない記録: {name}" for name in result.bad_records[:10]]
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
    if list(args) == ["export"]:  # 読むだけ。結果は標準出力へ（ログは標準エラー）。
        export(connect(env), sys.stdout)
        return
    if args:
        sys.exit(f"unknown arguments: {list(args)}")
    webhook = env.get("SLACK_WEBHOOK_URL")
    try:
        conn = connect(env)
        result = run(
            conn, S3Lake(s3_client(env)), int(env.get("SCRUB_DIVISOR", DEFAULT_SCRUB_DIVISOR)),
            datetime.datetime.now(JST).replace(microsecond=0),
        )
    except Exception as e:
        if webhook:
            # 例外の文には接続文字列が入りうるので、型だけを送る（詳細はjournal）。
            send_slack_notification(webhook, f"❌ lake-catalog 失敗 ({type(e).__name__})")
        raise
    message = build_slack_message(result)
    logger.info(message.replace("\n", " / "))
    if webhook:
        send_slack_notification(webhook, message)
    if not result.ok:
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
