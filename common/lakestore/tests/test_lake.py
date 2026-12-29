from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from lakestore import open_lake
from lakestore.runlog import RUNS_BUCKET


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield {
            "LAKE_BACKEND": "s3",
            "LAKE_S3_ENDPOINT": "https://s3.us-east-1.amazonaws.com",
            "LAKE_S3_ACCESS_KEY_ID": "test", "LAKE_S3_SECRET_ACCESS_KEY": "test",
        }


def _create(*buckets: str) -> Any:
    client = boto3.client("s3", region_name="us-east-1")
    for bucket in buckets:
        client.create_bucket(Bucket=bucket)
    return client


def _put(lake: Any, key: str = "a.json") -> None:
    lake.put(key, b"x", source="jquants", doc_id="a", file_date="2026-12-28", kind="json")


def _summaries(client: Any) -> list[dict[str, Any]]:
    out = []
    for item in client.list_objects_v2(Bucket=RUNS_BUCKET).get("Contents", []):
        body = client.get_object(Bucket=RUNS_BUCKET, Key=item["Key"])["Body"].read()
        out.append(json.loads(body.decode().splitlines()[-1]))
    return out


def test_fs_writes_the_file_and_no_record(tmp_path: Path) -> None:
    with open_lake("jquants-dl", "jquants", tmp_path / "raw", {}) as lake:
        _put(lake)
        lake.fail()
        assert lake.exists("a.json")
        assert not lake.as_is
    assert (tmp_path / "raw" / "a.json").read_bytes() == b"x"
    assert not (tmp_path / "spool").exists()


@pytest.mark.parametrize("fail", [False, True])
def test_s3_records_the_run(tmp_path: Path, env: dict[str, str], fail: bool) -> None:
    client = _create("jquants", RUNS_BUCKET)
    with open_lake("jquants-dl", "jquants", tmp_path / "raw", env) as lake:
        assert lake.as_is
        _put(lake)
        if fail:
            lake.fail()
    [summary] = _summaries(client)
    assert (summary["status"], summary["object_count"]) == ("failed" if fail else "success", 1)
    assert lake.record_error is None


def test_s3_exception_is_recorded_and_raised(tmp_path: Path, env: dict[str, str]) -> None:
    client = _create("jquants", RUNS_BUCKET)
    with pytest.raises(KeyError):
        with open_lake("jquants-dl", "jquants", tmp_path / "raw", env):
            raise KeyError("boom")
    assert [s["status"] for s in _summaries(client)] == ["failed"]


def test_s3_unsent_records_stay_and_are_sent_next_time(tmp_path: Path, env: dict[str, str]) -> None:
    client = _create("jquants")  # lake-runsが無い
    with open_lake("jquants-dl", "jquants", tmp_path / "raw", env) as lake:
        _put(lake)
    assert lake.record_error
    with open_lake("jquants-dl", "jquants", tmp_path / "raw", env) as again:
        _put(again, "b.json")
    assert again.record_error
    _create(RUNS_BUCKET)
    with open_lake("jquants-dl", "jquants", tmp_path / "raw", env):
        pass
    assert len(_summaries(client)) == 3
    assert not list((tmp_path / "spool").rglob("*.jsonl"))
