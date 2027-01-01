"""模擬のS3(moto)に取り込みと同じ実行記録を作り、Mac Mini側のファイルと突き合わせる。"""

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
from lakestore.runlog import RUNS_BUCKET, RunLog
from lakestore.store import S3Store

DAY = "2026/01/05"
OUTSIDE = "2026/01/09"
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


def _run(root: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str]:
    code = parallel.main(["--data", str(root), "--from", "2026-01-05", "--to", "2026-01-06", *extra])
    return code, capsys.readouterr().out


def test_same_content_is_reported_same(s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "data"
    archive, members = _zip({"XBRL_TO_CSV/a.csv": b"a", "XBRL_TO_CSV/b.csv": b"b"})
    _ingest(s3, tmp_path, [
        ("edinet", f"{CSV}.zip", archive, members),
        ("edinet", f"{DAY}/E01234/pdf/S100ABCD.pdf", b"pdf", None),
        # 一覧APIの応答は取得のたびに別のキー。最後のものと比べる。
        ("edinet", f"response/{DAY}/20260105T040000000000.json", _response("old", "1"), None),
        ("edinet", f"response/{DAY}/20260106T040000000000.json", _response("new", "2"), None),
        ("jquants", f"{DAY}/daily_quotes.json", b'{"data": [1, 2]}', None),
        ("jpx-daily-pdf", "monthly-ohlc/2026/01/stq_monthly.pdf", b"m", None),
        ("jpx-daily-pdf", f"detailed-daily/{OUTSIDE}/stq.pdf", b"out of range", None),
    ])
    _mac(root, f"edinet-dl/raw/{CSV}/a.csv.gz", gzip.compress(b"a"))
    _mac(root, f"edinet-dl/raw/{CSV}/b.csv.gz", gzip.compress(b"b"))
    _mac(root, f"edinet-dl/raw/{DAY}/E01234/pdf/S100ABCD.pdf", b"pdf")
    _mac(root, f"edinet-dl/raw/response/{DAY}/document_list.json", _response("new", "3"))
    _mac(root, f"edinet-dl/raw/response/{DAY}/document_list.json.bak-20260105", b"ignored")
    _mac(root, f"jquants-dl/raw/{DAY}/daily_quotes.json", b'{"data":[1,2]}')
    _mac(root, "jpx-daily-pdf-dl/raw/monthly-ohlc/2026/01/stq_monthly.pdf", b"m")
    _mac(root, f"jpx-daily-pdf-dl/raw/detailed-daily/{OUTSIDE}/stq.pdf", b"different but out of range")

    code, out = _run(root, capsys)

    assert code == 0, out
    assert "edinet\t3\t0\t0\t0" in out
    assert "jquants\t1\t0\t0\t0" in out
    assert "jpx-daily-pdf\t1\t0\t0\t0" in out


def test_differences_are_listed(s3: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "data"
    archive, members = _zip({"XBRL_TO_CSV/a.csv": b"a", "XBRL_TO_CSV/extra.csv": b"x"})
    broken, broken_members = _zip({"XBRL_TO_CSV/a.csv": b"a"})
    _ingest(s3, tmp_path, [
        ("edinet", f"{CSV}.zip", archive, members),
        ("edinet", f"{DAY}/E01234/csv/S100BROK.zip", broken, broken_members),
        ("ir-disclosure", f"{DAY}/E01234/a.pdf", b"lake", None),
        ("ir-disclosure", f"{DAY}/E01234/a.json", b"{not json", None),
        ("ir-disclosure", f"{DAY}/E01234/only-lake.pdf", b"l", None),
    ])
    _mac(root, f"edinet-dl/raw/{CSV}/a.csv.gz", gzip.compress(b"a"))
    _mac(root, f"edinet-dl/raw/{DAY}/E01234/csv/S100BROK/a.csv.gz", b"not gzip")
    _mac(root, f"edinet-dl/raw/{DAY}/E01234/csv/S100NONE/a.csv.gz", gzip.compress(b"a"))
    _mac(root, f"ir-disclosure-dl/raw/{DAY}/E01234/a.pdf", b"mac")
    _mac(root, f"ir-disclosure-dl/raw/{DAY}/E01234/a.json", b'{"a": 1}')
    _mac(root, f"mufg-corporate-actions/raw/{DAY}/bunkatu.html", b"only mac")

    code, out = _run(root, capsys)

    assert code == 1
    assert "edinet\t0\t2\t1\t0" in out
    assert "ir-disclosure\t0\t2\t0\t1" in out
    assert "mufg-corporate-actions\t0\t0\t1\t0" in out
    assert f"only_lake: ir-disclosure/{DAY}/E01234/only-lake.pdf" in out
    assert f"only_mac: edinet/{DAY}/E01234/csv/S100NONE.zip" in out

    code, out = _run(root, capsys, "--limit", "1")
    assert "... 6 more" in out


def test_stops_on_unreadable_records_and_bad_range(s3: Any, tmp_path: Path) -> None:
    s3.put_object(Bucket=RUNS_BUCKET, Key="t/2026/01/05/20260105T000000-x.jsonl", Body=b"{")
    assert parallel.main(["--data", str(tmp_path), "--from", "2026-01-05", "--to", "2026-01-05"]) == 2
    with pytest.raises(SystemExit):
        parallel.main(["--data", str(tmp_path), "--from", "2026-01-05", "--to", "2026-01-04"])


def test_in_range_uses_the_month_for_monthly_files() -> None:
    start, end = datetime.date(2026, 1, 5), datetime.date(2026, 1, 6)
    assert parallel.in_range("jpx-daily-pdf", "monthly-ohlc/2026/01/stq_monthly.pdf", start, end)
    assert not parallel.in_range("jpx-daily-pdf", "monthly-ohlc/2025/12/stq_monthly.pdf", start, end)
    assert not parallel.in_range("edinet", "no-date.json", start, end)
