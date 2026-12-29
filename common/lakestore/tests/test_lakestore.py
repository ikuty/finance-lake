from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from lakestore import FsStore, ObjectExistsError, RunLog, S3Store, Store, check, open_store
from lakestore.runlog import RUNS_BUCKET


@pytest.fixture(autouse=True)
def isolated_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    """実行する人のAWSの設定を読まない。"""
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        for bucket in ("jquants", RUNS_BUCKET):
            c.create_bucket(Bucket=bucket)
        yield c


@pytest.fixture(params=["fs", "s3"])
def store(request: pytest.FixtureRequest, tmp_path: Path, client: Any) -> Store:
    if request.param == "fs":
        return FsStore(tmp_path, "jquants")
    return S3Store(client, "jquants")


def test_put_get_and_no_overwrite(store: Store) -> None:
    key = "2026/12/29/daily_quotes.json"
    assert not store.exists(key)
    stored = store.put(key, b"a")
    assert (stored.size_bytes, store.get(key), store.exists(key)) == (1, b"a", True)
    assert store.put(key, b"a") == stored
    with pytest.raises(ObjectExistsError):
        store.put(key, b"b")
    store.put(key, b"b", overwrite=True)
    assert store.get(key) == b"b"


@pytest.mark.parametrize("key", ["", "/a", "a/../b"])
def test_bad_key(store: Store, key: str) -> None:
    with pytest.raises(ValueError):
        store.put(key, b"a")


def test_open_store(tmp_path: Path) -> None:
    assert isinstance(open_store("jquants", tmp_path, {}), FsStore)
    s3 = {"LAKE_BACKEND": "s3", "LAKE_S3_ENDPOINT": "http://127.0.0.1:1", "LAKE_S3_ACCESS_KEY_ID": "test", "LAKE_S3_SECRET_ACCESS_KEY": "test"}
    assert isinstance(open_store("jquants", tmp_path, s3), S3Store)
    with pytest.raises(ValueError):
        open_store("jquants", tmp_path, {"LAKE_BACKEND": "nfs"})


def _records(client: Any) -> list[list[dict[str, Any]]]:
    out = []
    for item in client.list_objects_v2(Bucket=RUNS_BUCKET).get("Contents", []):
        body = client.get_object(Bucket=RUNS_BUCKET, Key=item["Key"])["Body"].read()
        out.append([json.loads(line) for line in body.decode().splitlines()])
    return out


def _add(run: RunLog, client: Any, key: str) -> None:
    stored = S3Store(client, "jquants").put(key, b"x")
    run.add(stored, source="jquants", doc_id=key, file_date="2026-12-28", kind="json")


def test_run_log(tmp_path: Path, client: Any) -> None:
    runs = S3Store(client, RUNS_BUCKET)
    with RunLog("jquants-dl", tmp_path, runs) as run:
        _add(run, client, "a.json")
    [[obj, summary]] = _records(client)
    assert (obj["type"], obj["key"], obj["origin"]) == ("object", "a.json", "fetched")
    assert (summary["status"], summary["object_count"], summary["target_dates"]) == ("success", 1, ["2026-12-28"])
    assert not list(tmp_path.rglob("*.jsonl"))


@pytest.mark.parametrize("by_exception", [True, False])
def test_run_log_failed(tmp_path: Path, client: Any, by_exception: bool) -> None:
    runs = S3Store(client, RUNS_BUCKET)
    with pytest.raises(KeyError) if by_exception else nullcontext():
        with RunLog("jquants-dl", tmp_path, runs) as run:
            if by_exception:
                raise KeyError("boom")
            run.fail()
    [[summary]] = _records(client)
    assert summary["status"] == "failed"


def test_leftover_of_a_killed_run_is_uploaded(tmp_path: Path, client: Any) -> None:
    runs = S3Store(client, RUNS_BUCKET)
    spool = tmp_path / "jquants-dl"
    spool.mkdir()
    line = json.dumps({"type": "object", "file_date": "2026-12-27", "key": "a.json"})
    (spool / "20261228T030000-aaaaaaaa.jsonl").write_text(line + '\n{"type": "obj', encoding="utf-8")
    RunLog("jquants-dl", tmp_path, runs).flush_leftovers()
    [[obj, summary]] = _records(client)
    assert obj["key"] == "a.json"
    assert (summary["status"], summary["object_count"], summary["started_at"]) == (
        "aborted",
        1,
        "2026-12-28T03:00:00+09:00",
    )
    assert not list(spool.glob("*.jsonl"))


def test_running_log_is_not_taken_over(tmp_path: Path, client: Any) -> None:
    runs = S3Store(client, RUNS_BUCKET)
    with RunLog("jquants-dl", tmp_path, runs):
        RunLog("jquants-dl", tmp_path, runs).flush_leftovers()
        assert _records(client) == []


def test_add_rejects_unknown_origin_and_use_outside_with(tmp_path: Path, client: Any) -> None:
    run = RunLog("jquants-dl", tmp_path, S3Store(client, RUNS_BUCKET))
    stored = S3Store(client, "jquants").put("a", b"x")
    with pytest.raises(ValueError):
        run.add(stored, source="jquants", doc_id="a", file_date="2026-12-28", kind="json", origin="?")
    with pytest.raises(RuntimeError):
        run.add(stored, source="jquants", doc_id="a", file_date="2026-12-28", kind="json")


def test_check_removes_its_bucket(client: Any) -> None:
    check.run(client)
    assert "lake-check" not in [b["Name"] for b in client.list_buckets()["Buckets"]]


def test_check_leaves_an_existing_bucket(client: Any) -> None:
    client.create_bucket(Bucket="lake-check")
    client.put_object(Bucket="lake-check", Key="keep", Body=b"x")
    with pytest.raises(RuntimeError):
        check.run(client)
    assert client.get_object(Bucket="lake-check", Key="keep")["Body"].read() == b"x"
