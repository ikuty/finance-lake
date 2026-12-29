"""S3に置くときの保存（届いた形のまま）。S3の代わりにメモリの置き場を使う。"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_documents as fd  # noqa: E402
from lakestore import Lake, StoredObject  # noqa: E402

LOGGER = logging.getLogger("t-edinet-s3")
DOC = {"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340", "pdfFlag": "1", "csvFlag": "1"}


class MemoryStore:
    def __init__(self, broken: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.broken = broken

    def exists(self, key: str) -> bool:
        if self.broken:
            raise OSError("s3 down")
        return key in self.objects

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def put(self, key: str, data: bytes, *, overwrite: bool = False) -> StoredObject:
        self.objects[key] = data
        return StoredObject("edinet", key, len(data), hashlib.sha256(data).hexdigest())


def make_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("XBRL_TO_CSV/a.csv", "x,y")
    return buffer.getvalue()


def download(
    lake: Lake, data_dir: Path, monkeypatch: pytest.MonkeyPatch, bodies: dict[int, bytes]
) -> tuple[bool, fd.RunStats]:
    import datetime

    monkeypatch.setattr(fd, "fetch_document_file", lambda c, d, type_code, k, s: bodies[type_code])
    today = datetime.date(2026, 12, 28)
    stats = fd.RunStats(start=today, end=today)
    client = fd.EdinetHttpClient()
    ok = fd.download_doc_files(client, DOC, "2026-12-28", data_dir, "key", 0, stats, LOGGER, {2, 5}, lake)
    return ok, stats


def test_keys() -> None:
    assert fd.document_key("2026-12-28", "E00001", "S1", 5) == "2026/12/28/E00001/csv/S1.zip"
    assert fd.document_key("2026-12-28", "E00001", "S1", 2) == "2026/12/28/E00001/pdf/S1.pdf"


def test_zip_is_stored_as_received(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryStore()
    body = make_zip()
    ok, stats = download(Lake(store), tmp_path, monkeypatch, {2: b"%PDF-x", 5: body})
    assert ok
    assert store.objects == {
        "2026/12/28/E00001/pdf/S100AAAA.pdf": b"%PDF-x",
        "2026/12/28/E00001/csv/S100AAAA.zip": body,
    }
    assert (stats.downloaded_count, stats.downloaded_bytes) == (2, len(body) + 6)
    assert not list(tmp_path.iterdir())
    assert fd.zip_members(body) == [
        {"member_path": "XBRL_TO_CSV/a.csv", "size_bytes": 3, "sha256": hashlib.sha256(b"x,y").hexdigest()}
    ]
    ok, stats = download(Lake(store), tmp_path, monkeypatch, {})  # 2回目は取りに行かない
    assert ok and stats.downloaded_count == 0


def test_broken_zip_is_not_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryStore()
    ok, _ = download(Lake(store), tmp_path, monkeypatch, {2: b"%PDF-x", 5: b"PK broken"})
    assert not ok
    assert list(store.objects) == ["2026/12/28/E00001/pdf/S100AAAA.pdf"]


def test_unreachable_store_fails_the_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ok, stats = download(Lake(MemoryStore(broken=True)), tmp_path, monkeypatch, {})
    assert not ok and stats.downloaded_count == 0


def test_every_list_response_gets_its_own_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryStore()
    data: dict[str, Any] = {"results": []}
    monkeypatch.setattr(fd, "fetch_day", lambda c, d, k, s: data)
    conn: sqlite3.Connection = fd.init_db(tmp_path / "i.db")
    import datetime

    stats = fd.RunStats(start=datetime.date(2026, 12, 28), end=datetime.date(2026, 12, 28))
    for _ in range(2):
        fd.process_day(
            conn, fd.EdinetHttpClient(), "2026-12-28", "key", tmp_path / "raw", 0, stats, LOGGER, "log", {2},
            lake=Lake(store),
        )
    keys = sorted(store.objects)
    assert len(keys) == 2 and all(k.startswith("response/2026/12/28/") for k in keys)
    assert json.loads(store.objects[keys[0]]) == data
    assert not (tmp_path / "raw").exists()
