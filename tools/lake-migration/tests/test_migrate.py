"""模擬のS3（moto）へ移し、実際のlake-catalogで取り込むところまで通す。"""

from __future__ import annotations

import datetime
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import duckdb
import pytest
from moto import mock_aws

import catalog
import migrate
from lakestore.runlog import JST

BUCKETS = ("edinet", "jpx-daily-pdf", "ir-disclosure", "jquants", "mufg-corporate-actions", "jquants-validate", "lake-runs")
FILES = {
    "edinet-dl/raw/2026/01/05/E01234/pdf/S100ABCD.pdf": b"edinet-pdf",
    "edinet-dl/raw/response/2026/01/05/document_list.json": b"new list",
    "edinet-dl/raw/response/2026/01/05/document_list.json.bak-20260105T120000": b"old list",
    "ir-disclosure-dl/raw/2026/01/05/E01234/140120260105.pdf": b"ir-pdf",
    "ir-disclosure-dl/raw/2026/01/05/E01234/140120260105.json": b'{"title": "x"}',
    "ir-disclosure-dl/raw/2026/01/05/E01234/ixbrl-0000.htm": b"<html>",
    "jpx-daily-pdf-dl/raw/detailed-daily/2026/01/05/stq.pdf": b"d",
    "jpx-daily-pdf-dl/raw/legacy-daily/1990/01/05/stq.tif": b"t",
    "jpx-daily-pdf-dl/raw/monthly-ohlc/2026/01/stq_monthly.pdf": b"m",
    "jquants-dl/raw/2026/01/05/daily_quotes.json": b"q",
    "mufg-corporate-actions/raw/2026/01/05/bunkatu.html": b"b",
    "jquants-validate/fins_summary/2026-01-05.json": b"f",
}
NOT_COPIED = {
    "edinet-dl/raw/2026/01/05/E01234/csv/S100ABCD/a.csv.gz": "repack",
    "edinet-dl/raw/2026/01/05/E01234/xbrl/S100ABCD/XBRL/PublicDoc/a.xbrl.gz": "repack",
    "edinet-dl/edinet_index.db": "excluded",
    "edinet-dl/logs/edinet-dl.log": "excluded",
    "ir-disclosure-dl/staging/tanshin/x.json": "excluded",
    "finance_dwh.duckdb": "excluded",
    "jquants-dl/raw/2026/01/05/unexpected.bin": "unknown",
}


@pytest.fixture(scope="session", autouse=True)
def extension() -> None:
    duckdb.connect().execute("INSTALL ducklake")


@pytest.fixture(autouse=True)
def aws(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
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
        for bucket in BUCKETS:
            client.create_bucket(Bucket=bucket)
        yield client


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    for path, data in (FILES | dict.fromkeys(NOT_COPIED, b"z")).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    entry = {
        "v": 1, "date": "2026-01-05", "edinet_code": "E01234", "docid": "140120260105",
        "files": ["140120260105.pdf", "140120260105.json", "ixbrl-0000.htm"], "meta": {"title": "決算短信"},
    }
    manifest = root / "ir-disclosure-dl/manifest/raw-2026-01.jsonl"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    old = datetime.datetime(2026, 1, 5, 4, 0, tzinfo=JST).timestamp()
    os.utime(root / "edinet-dl/raw/response/2026/01/05/document_list.json.bak-20260105T120000", (old, old))
    os.utime(root / "edinet-dl/raw/response/2026/01/05/document_list.json", (old + 3600, old + 3600))
    return root


def ingest(client: Any, tmp_path: Path) -> duckdb.DuckDBPyConnection:
    conn = catalog.connect({"CATALOG_ATTACH": f"ducklake:{tmp_path}/c.ducklake", "CATALOG_DATA_PATH": f"{tmp_path}/lc"})
    result = catalog.Result()
    catalog.ingest(conn, catalog.S3Lake(client), datetime.datetime(2026, 12, 30, tzinfo=JST), result)
    assert result.bad_records == []
    return conn


def test_dry_run_only_counts(source: Path, tmp_path: Path, aws: Any) -> None:
    assert migrate.main(["--source", str(source), "--work", str(tmp_path / "w"), "--dry-run"]) == 0
    assert (tmp_path / "w/unknown.txt").read_text().split() == ["jquants-dl/raw/2026/01/05/unexpected.bin"]
    assert "Contents" not in aws.list_objects_v2(Bucket="edinet")
    assert not (tmp_path / "w/migrate.db").exists()


def test_copies_records_and_resumes(source: Path, tmp_path: Path, aws: Any) -> None:
    args = ["--source", str(source), "--work", str(tmp_path / "w"), "--chunk", "5"]
    assert migrate.main([*args, "--limit", "4"]) == 0
    assert migrate.main(args) == 0
    conn = ingest(aws, tmp_path)
    rows = conn.execute("SELECT legacy_path, bucket, key, origin FROM objects").fetchall()
    assert sorted(r[0] for r in rows) == sorted(FILES)
    assert {r[3] for r in rows} == {"migrated"}
    for legacy_path, bucket, key, _ in rows:
        assert aws.get_object(Bucket=bucket, Key=key)["Body"].read() == FILES[legacy_path]
    # iXBRLはPDFと同じ書類になり、メタデータはmanifestから入る。
    assert conn.execute("SELECT doc_id, writer_meta FROM documents WHERE source = 'ir-disclosure'").fetchall() == [
        ("140120260105", '{"title": "決算短信"}')
    ]
    # 一覧APIの応答は、元の更新時刻が新しい方が最新。
    assert conn.execute("SELECT legacy_path FROM objects WHERE doc_id = 'response/2026-01-05' AND is_latest").fetchall() == [
        ("edinet-dl/raw/response/2026/01/05/document_list.json",)
    ]
    runs = len(aws.list_objects_v2(Bucket="lake-runs")["Contents"])
    assert migrate.main(args) == 0  # 送り終えた分は送らない
    assert len(aws.list_objects_v2(Bucket="lake-runs")["Contents"]) == runs


def test_conflict_is_reported_and_not_recorded(source: Path, tmp_path: Path, aws: Any) -> None:
    aws.put_object(Bucket="jquants", Key="2026/01/05/daily_quotes.json", Body=b"fetched later")
    args = ["--source", str(source), "--work", str(tmp_path / "w"), "--only", "jquants-dl"]
    assert migrate.main(args) == 1
    assert "conflict" in (tmp_path / "w/failed.txt").read_text()
    assert migrate.main(args) == 1  # 次も試す
    assert aws.get_object(Bucket="jquants", Key="2026/01/05/daily_quotes.json")["Body"].read() == b"fetched later"
