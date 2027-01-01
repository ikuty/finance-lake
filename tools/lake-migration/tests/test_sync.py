"""模擬のS3(moto)で、Mac Miniにだけある原本を写す。"""

from __future__ import annotations

import datetime
import gzip
import hashlib
import io
import json
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

import parallel
import sync
from lakestore.runlog import RUNS_BUCKET, RunLog
from lakestore.store import S3Store

DAY = "2026/01/05"
CSV = f"{DAY}/E01234/csv/S100ABCD"


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    for name, value in {
        "LAKE_S3_ENDPOINT": "https://s3.amazonaws.com", "LAKE_S3_ACCESS_KEY_ID": "k", "LAKE_S3_SECRET_ACCESS_KEY": "s",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
        for bucket in (*parallel.BUCKETS, RUNS_BUCKET):
            client.create_bucket(Bucket=bucket)
        yield client


def _zip(members: dict[str, bytes]) -> tuple[bytes, list[dict[str, Any]]]:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    rows = [
        {"member_path": n, "size_bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in members.items()
    ]
    return out.getvalue(), rows


def _ingest(client: Any, tmp_path: Path, objects: list[tuple[str, str, bytes, list[dict[str, Any]] | None]]) -> None:
    with RunLog("t", tmp_path / "spool", S3Store(client, RUNS_BUCKET)) as run:
        for bucket, key, data, members in objects:
            stored = S3Store(client, bucket).put(key, data, overwrite=True)
            run.add(stored, source=bucket, doc_id=key, file_date="2026-01-05", kind="x", members=members)


def _mac(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _response(doc_id: str, fetched: str) -> bytes:
    return json.dumps({"metadata": {"processDateTime": fetched}, "results": [{"docID": doc_id}]}).encode()


ARGS = ["--from", "2026-01-05", "--to", "2026-01-06"]
PDF = f"{DAY}/E01234/pdf/S100ABCD.pdf"


def _sync(root: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str]:
    code = sync.main(["--data", str(root), *ARGS, *extra])
    return code, capsys.readouterr().out


def _mac_data(root: Path) -> None:
    _mac(root, f"edinet-dl/raw/{PDF}", b"pdf")
    _mac(root, f"edinet-dl/raw/{CSV}/a.csv.gz", gzip.compress(b"a"))
    _mac(root, f"edinet-dl/raw/{CSV}/b.csv.gz", gzip.compress(b"b"))
    _mac(root, f"edinet-dl/raw/response/{DAY}/document_list.json", _response("S1", "04:00"))
    _mac(root, f"jquants-dl/raw/{DAY}/daily_quotes.json", b'{"mac": 1}')
    _mac(root, f"ir-disclosure-dl/raw/{DAY}/E01234/unknown.htm", b"<x/>")


def test_dry_run_lists_without_writing(s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "data"
    _mac_data(root)

    code, out = _sync(root, capsys, "--dry-run")

    assert code == 0
    assert "to send 4, differ 0, skipped 1" in out
    assert f"send: edinet/{CSV}.zip" in out and "skipped" in out and "unknown.htm" in out
    assert "Contents" not in s3.list_objects_v2(Bucket="edinet")
    assert "Contents" not in s3.list_objects_v2(Bucket=RUNS_BUCKET)


def test_sends_only_what_the_lake_does_not_have(s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "data"
    _mac_data(root)
    _ingest(s3, tmp_path, [("jquants", f"{DAY}/daily_quotes.json", b'{"lake": 1}', None)])

    code, out = _sync(root, capsys, "--work", str(tmp_path / "work"))

    assert code == 0
    assert "to send 3, differ 1" in out and "sent 3, failed 0" in out
    assert s3.get_object(Bucket="edinet", Key=PDF)["Body"].read() == b"pdf"
    with zipfile.ZipFile(io.BytesIO(s3.get_object(Bucket="edinet", Key=f"{CSV}.zip")["Body"].read())) as zf:
        assert sorted(zf.namelist()) == ["XBRL_TO_CSV/a.csv", "XBRL_TO_CSV/b.csv"]
    # 違う中身は上書きしない
    assert s3.get_object(Bucket="jquants", Key=f"{DAY}/daily_quotes.json")["Body"].read() == b'{"lake": 1}'
    # 送ったものは実行記録に載り、比較で同じになる
    again = _sync(root, capsys, "--work", str(tmp_path / "work"))[1]
    assert "to send 0, differ 1" in again


def test_does_not_add_a_response_for_a_day_the_lake_has(
    s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    _mac(root, f"edinet-dl/raw/response/{DAY}/document_list.json", _response("S1", "04:00"))
    _ingest(s3, tmp_path, [("edinet", f"response/{DAY}/20260105T030500000000.json", _response("S1", "03:05"), None)])

    assert "to send 0, differ 0" in _sync(root, capsys, "--dry-run")[1]


def test_reports_failures(
    s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    _mac(root, f"edinet-dl/raw/{PDF}", b"pdf")
    s3.put_object(Bucket="edinet", Key=PDF, Body=b"written without a record")

    code, out = _sync(root, capsys, "--work", str(tmp_path / "work"))

    assert code == 1
    assert "sent 0, failed 1" in out and "conflict" in out


def test_work_is_required_to_send(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        sync.main(["--data", str(tmp_path), *ARGS])
    with pytest.raises(SystemExit):
        sync.main(["--data", str(tmp_path), "--from", "2026-01-06", "--to", "2026-01-05", "--dry-run"])
