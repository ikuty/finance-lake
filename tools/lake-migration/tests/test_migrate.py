"""模擬のS3（moto）へ移し、実際のlake-catalogで取り込むところまで通す。"""

from __future__ import annotations

import datetime
import gzip
import io
import json
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import duckdb
import pytest
from moto import mock_aws

import catalog
import migrate
import verify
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


CSV_DIR = "edinet-dl/raw/2026/01/05/E01234/csv/S100ABCD"
XBRL_DIR = "edinet-dl/raw/2026/01/05/E01234/xbrl/S100ABCD"
GZ = {
    f"{CSV_DIR}/jpcrp.csv.gz": b"a,b\n" * 100,
    f"{CSV_DIR}/jpaud.csv.gz": b"c\n",
    f"{XBRL_DIR}/XBRL/PublicDoc/x.xbrl.gz": b"<xbrl/>",
    f"{XBRL_DIR}/XBRL/PublicDoc/images/i.jpg.gz": b"jpg",
    f"{XBRL_DIR}/XBRL/AuditDoc/a.htm.gz": b"<html>",
}


def write_gz(root: Path, files: dict[str, bytes]) -> None:
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(gzip.compress(data))


def test_repacks_gz_files_into_one_zip_per_document(source: Path, tmp_path: Path, aws: Any) -> None:
    write_gz(source, GZ)
    args = ["--source", str(source), "--work", str(tmp_path / "w"), "--only", "edinet-dl", "--chunk", "2"]
    assert migrate.main(args) == 0

    def members(key: str) -> dict[str, bytes]:
        with zipfile.ZipFile(io.BytesIO(aws.get_object(Bucket="edinet", Key=key)["Body"].read())) as zf:
            return {name: zf.read(name) for name in zf.namelist()}

    assert members("2026/01/05/E01234/csv/S100ABCD.zip") == {
        "XBRL_TO_CSV/jpaud.csv": b"c\n", "XBRL_TO_CSV/jpcrp.csv": b"a,b\n" * 100,
    }
    assert sorted(members("2026/01/05/E01234/xbrl/S100ABCD.zip")) == [
        "XBRL/AuditDoc/a.htm", "XBRL/PublicDoc/images/i.jpg", "XBRL/PublicDoc/x.xbrl",
    ]
    conn = ingest(aws, tmp_path)
    assert conn.execute(
        "SELECT legacy_path, origin, is_latest FROM objects WHERE kind = 'zip' ORDER BY 1"
    ).fetchall() == [(CSV_DIR, "repacked", True), (XBRL_DIR, "repacked", True)]
    assert conn.execute("SELECT count(*) FROM object_members").fetchall() == [(5,)]

    # 記録を送る前に落ちた場合と同じ状況（状態ファイルが無い）でやり直しても、同じzipになり衝突しない。
    (tmp_path / "w/migrate.db").unlink()
    assert migrate.main(args) == 0


def test_broken_gz_is_kept_as_gz(source: Path, tmp_path: Path, aws: Any) -> None:
    write_gz(source, {f"{CSV_DIR}/ok.csv.gz": b"fine"})
    (source / f"{CSV_DIR}/broken.csv.gz").write_bytes(b"not gzip")
    args = ["--source", str(source), "--work", str(tmp_path / "w"), "--only", "edinet-dl"]
    assert migrate.main(args) == 0
    assert "BadGzipFile" in (tmp_path / "w/repack_failed.txt").read_text()
    key = "2026/01/05/E01234/csv/S100ABCD/broken.csv.gz"
    assert aws.get_object(Bucket="edinet", Key=key)["Body"].read() == b"not gzip"
    conn = ingest(aws, tmp_path)
    rows = conn.execute("SELECT kind, origin, is_latest FROM objects WHERE origin = 'repack_failed'").fetchall()
    assert rows == [("gz", "repack_failed", True)] * 2
    meta = conn.execute("SELECT writer_meta FROM documents WHERE doc_id = 'S100ABCD'").fetchall()
    assert "BadGzipFile" in meta[0][0]


def test_zip_verification_detects_differences() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("a", b"1")
    with pytest.raises(migrate.Mismatch, match="names"):
        migrate.verify_zip(out.getvalue(), [])
    with pytest.raises(migrate.Mismatch, match="content"):
        migrate.verify_zip(out.getvalue(), [{"member_path": "a", "size_bytes": 1, "sha256": "0"}])


def export_catalog(conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> Path:
    path = tmp_path / "export.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        catalog.export(conn, f)
    return path


def test_verify_matches_every_source_file(
    source: Path, tmp_path: Path, aws: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    write_gz(source, GZ)
    (source / f"{CSV_DIR}/broken.csv.gz").write_bytes(b"not gzip")
    other = "edinet-dl/raw/2026/01/05/E01234/csv/S100WXYZ/a.csv.gz"
    write_gz(source, {other: b"fine"})
    assert migrate.main(["--source", str(source), "--work", str(tmp_path / "w")]) == 0
    conn = ingest(aws, tmp_path)
    export = export_catalog(conn, tmp_path)
    args = ["--source", str(source), "--export", str(export), "--work", str(tmp_path / "v")]
    assert verify.main(args) == 0
    out = capsys.readouterr().out
    assert f"ok\t{len(FILES) + len(GZ) + 2}\n" in out
    assert "unknown\t1\n" in out

    # 移行元が後で変わった、目録から抜けた、取り込みで置き換わった。
    (source / "jquants-dl/raw/2026/01/05/daily_quotes.json").write_bytes(b"changed")
    write_gz(source, {other: b"changed"})
    write_gz(source, {f"{CSV_DIR}/added.csv.gz": b"new"})
    conn.execute("DELETE FROM objects WHERE key LIKE '%monthly%'")
    conn.execute("UPDATE objects SET origin = 'fetched', sha256 = 'x', legacy_path = NULL WHERE bucket = 'mufg-corporate-actions'")
    export_catalog(conn, tmp_path)
    assert verify.main(args) == 1
    assert (tmp_path / "v/missing.txt").read_text().split() == [
        f"{CSV_DIR}/added.csv.gz", "jpx-daily-pdf-dl/raw/monthly-ohlc/2026/01/stq_monthly.pdf",
    ]
    assert (tmp_path / "v/mismatch.txt").read_text().split() == [other, "jquants-dl/raw/2026/01/05/daily_quotes.json"]
    assert (tmp_path / "v/superseded.txt").read_text().split() == ["mufg-corporate-actions/raw/2026/01/05/bunkatu.html"]


def test_verify_rejects_a_truncated_export(tmp_path: Path) -> None:
    path = tmp_path / "export.jsonl"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="truncated"):
        verify.Catalog(path, tmp_path)


def test_export_command_writes_to_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CATALOG_ATTACH", f"ducklake:{tmp_path}/c.ducklake")
    monkeypatch.setenv("CATALOG_DATA_PATH", f"{tmp_path}/lc")
    catalog.main(["export"])
    assert capsys.readouterr().out == '{"type": "end"}\n'
    with pytest.raises(SystemExit):
        catalog.main(["nope"])
