"""実行記録はRunLogで作り、目録はローカルファイルのDuckLakeに作る（S3・PostgreSQLは使わない）。"""

from __future__ import annotations

import datetime
import hashlib
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

import catalog
from lakestore import FsStore, RunLog
from lakestore.runlog import JST, RUNS_BUCKET

NOW = datetime.datetime(2026, 12, 28, 5, 0, tzinfo=JST)


@pytest.fixture(scope="session", autouse=True)
def extension() -> None:
    duckdb.connect().execute("INSTALL ducklake")


class DirLake:
    """バケットをディレクトリにしたレイク。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def store(self, bucket: str) -> FsStore:
        return FsStore(self.root / bucket, bucket)

    def run_record_keys(self) -> list[str]:
        base = self.root / RUNS_BUCKET
        return [p.relative_to(base).as_posix() for p in base.rglob("*.jsonl")]

    def chunks(self, bucket: str, key: str) -> Iterator[bytes] | None:
        path = self.root / bucket / key
        return iter([path.read_bytes()]) if path.is_file() else None


@pytest.fixture
def lake(tmp_path: Path) -> DirLake:
    return DirLake(tmp_path / "lake")


@pytest.fixture
def conn(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    return catalog.connect(
        {"CATALOG_ATTACH": f"ducklake:{tmp_path}/c.ducklake", "CATALOG_DATA_PATH": f"{tmp_path}/data"}
    )


def write_run(lake: DirLake, tmp_path: Path, items: list[tuple[str, bytes, dict[str, Any]]]) -> None:
    with RunLog("edinet-dl", tmp_path / "spool", lake.store(RUNS_BUCKET)) as run:
        for key, data, extra in items:
            stored = lake.store("edinet").put(key, data, overwrite=True)
            fields: dict[str, Any] = {"source": "edinet", "doc_id": "D1", "file_date": "2026-12-27", "kind": "zip"}
            run.add(stored, **(fields | extra))


def one(conn: duckdb.DuckDBPyConnection, sql: str) -> Any:
    return conn.execute(sql).fetchall()


def test_ingest_is_idempotent_and_replaces_rewritten_keys(
    lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    members = [{"member_path": "a.csv", "size_bytes": 1, "sha256": "x"}]
    write_run(lake, tmp_path, [("d1.zip", b"old", {"members": members, "writer_meta": {"t": "決算"}})])
    result = catalog.run(conn, lake, 0, NOW)
    assert (result.records, result.objects, result.ok) == (1, 1, True)
    assert catalog.run(conn, lake, 0, NOW).records == 0  # 2回目は入れない
    write_run(lake, tmp_path, [("d1.zip", b"new!", {"members": members})])
    assert catalog.run(conn, lake, 0, NOW).records == 1
    assert one(conn, "SELECT key, size_bytes, is_latest FROM objects") == [("d1.zip", 4, True)]
    assert one(conn, "SELECT count(*) FROM object_members") == [(1,)]
    assert one(conn, "SELECT doc_id, writer_meta FROM documents") == [("D1", '{"t": "決算"}')]
    assert one(conn, "SELECT count(*) FROM runs WHERE service = 'edinet-dl'") == [(2,)]
    assert one(conn, "SELECT status, count(*) FROM runs WHERE service = 'lake-catalog' GROUP BY 1") == [("success", 3)]


def test_latest_is_the_last_fetched_object(lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    extra = {"doc_id": "response/2026-12-27", "kind": "json"}
    write_run(lake, tmp_path, [("r/1.json", b"1", extra), ("r/2.json", b"2", extra)])
    catalog.run(conn, lake, 0, NOW)
    write_run(lake, tmp_path, [("r/3.json", b"3", extra)])
    catalog.run(conn, lake, 0, NOW)
    assert one(conn, "SELECT key FROM objects WHERE is_latest") == [("r/3.json",)]


def test_scrub_covers_everything_in_one_cycle(
    lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    write_run(lake, tmp_path, [(f"{i}.zip", b"data", {"doc_id": str(i)}) for i in range(20)])
    catalog.run(conn, lake, 0, NOW)
    (lake.root / "edinet" / "3.zip").write_bytes(b"rot!")
    (lake.root / "edinet" / "4.zip").unlink()
    results = [catalog.run(conn, lake, 3, NOW + datetime.timedelta(days=i)) for i in range(3)]
    assert sum(r.scrubbed for r in results) == 20
    assert sorted(m for r in results for m in r.mismatches) == ["edinet/3.zip", "edinet/4.zip"]
    assert one(conn, "SELECT key, expected_sha256, actual_sha256 IS NULL FROM scrub_results ORDER BY key") == [
        ("3.zip", hashlib.sha256(b"data").hexdigest(), False),
        ("4.zip", hashlib.sha256(b"data").hexdigest(), True),
    ]
    assert "failed" in {row[0] for row in one(conn, "SELECT status FROM runs WHERE service = 'lake-catalog'")}


def test_broken_record_is_reported_and_others_go_in(
    lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    write_run(lake, tmp_path, [("a.zip", b"a", {})])
    lake.store(RUNS_BUCKET).put("x/2026/12/27/20261227T000000-bad.jsonl", b"not json\n")
    result = catalog.run(conn, lake, 0, NOW)
    assert (result.records, len(result.bad_records), result.ok) == (1, 1, False)
    assert "読めない記録" in catalog.build_slack_message(result)


def test_monthly_merge_runs(lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [("a.zip", b"a", {})])
    assert catalog.run(conn, lake, 0, NOW.replace(day=1)).ok


class _Body:
    def iter_chunks(self, size: int) -> Iterator[bytes]:
        return iter([b"ab"])


class _Client:
    def get_paginator(self, name: str) -> _Client:
        return self

    def paginate(self, Bucket: str) -> list[dict[str, Any]]:
        return [{"Contents": [{"Key": "a"}]}, {}]

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        from botocore.exceptions import ClientError

        if Key != "a":
            status = 404 if Key == "none" else 403
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")
        return {"Body": _Body()}


def test_s3_lake() -> None:
    pytest.importorskip("botocore")
    s3 = catalog.S3Lake(_Client())
    assert s3.run_record_keys() == ["a"]
    assert list(s3.chunks("b", "a") or []) == [b"ab"]
    assert s3.chunks("b", "none") is None
    with pytest.raises(Exception):
        s3.chunks("b", "denied")


@pytest.mark.parametrize("ok", [True, False])
def test_main(monkeypatch: pytest.MonkeyPatch, ok: bool) -> None:
    sent: list[str] = []
    result = catalog.Result(bad_records=[] if ok else ["k"])
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(catalog, "connect", lambda env: None)
    monkeypatch.setattr(catalog, "s3_client", lambda env: None)
    monkeypatch.setattr(catalog, "run", lambda *a: result)
    monkeypatch.setattr(catalog, "send_slack_notification", lambda u, m: sent.append(m))
    if ok:
        catalog.main()
    else:
        with pytest.raises(SystemExit):
            catalog.main()
    assert len(sent) == 1


def test_main_reports_only_the_error_type(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def boom(env: object) -> None:
        raise RuntimeError("password=secret")

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(catalog, "connect", boom)
    monkeypatch.setattr(catalog, "send_slack_notification", lambda u, m: sent.append(m))
    with pytest.raises(RuntimeError):
        catalog.main()
    assert sent == ["❌ lake-catalog 失敗 (RuntimeError)"]


def test_slack_failure_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise OSError("x")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    catalog.send_slack_notification("https://hooks.example/x", "m")


def test_ingest_commits_in_batches_and_resumes(
    lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        write_run(lake, tmp_path, [(f"d{i}.zip", b"x", {"doc_id": f"D{i}", "writer_meta": {"t": "決算"}})])
    real = catalog._commit
    calls: list[int] = []

    def commit_once(c: duckdb.DuckDBPyConnection, batch: catalog.Batch, result: catalog.Result) -> None:
        calls.append(len(batch.objects))
        if len(calls) == 2:
            raise RuntimeError("stopped")
        real(c, batch, result)

    monkeypatch.setattr(catalog, "_commit", commit_once)
    with pytest.raises(RuntimeError):
        catalog.ingest(conn, lake, NOW, catalog.Result(), batch_objects=1)
    assert one(conn, "SELECT count(*) FROM objects") == [(1,)]
    monkeypatch.setattr(catalog, "_commit", real)
    result = catalog.Result()
    catalog.ingest(conn, lake, NOW, result, batch_objects=1)
    assert (result.records, result.objects) == (2, 2)
    assert one(conn, "SELECT count(*), count(DISTINCT key) FROM objects") == [(3, 3)]
    assert one(conn, "SELECT DISTINCT writer_meta FROM documents") == [('{"t": "決算"}',)]


def test_scrub_visits_every_object_exactly_once_per_cycle(
    lake: DirLake, conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    write_run(lake, tmp_path, [(f"d{i}.zip", b"x", {"doc_id": f"D{i}"}) for i in range(60)])
    catalog.ingest(conn, lake, NOW, catalog.Result())
    counts = []
    # 組の数は偶数にする（割り算がDOUBLEになると、偶数のときだけ使われない組ができる）。
    for day in range(6):
        result = catalog.Result()
        catalog.scrub(conn, lake, NOW + datetime.timedelta(days=day), 6, result)
        counts.append(result.scrubbed)
    assert sum(counts) == 60 and all(counts)
