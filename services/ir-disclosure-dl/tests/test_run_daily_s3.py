"""S3に置くときの保存。S3の代わりにメモリの置き場を使う。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import jpx_disclosure_client  # noqa: E402
import run_daily  # noqa: E402
from lakestore import Lake, StoredObject  # noqa: E402

PDF_URL = "https://example/140120261228500001.pdf"
IXBRL_URL = "https://example/tse-x-ixbrl.htm"
EVENT: Any = {
    "edinet_code": "E00001",
    "company_name": "テスト投資法人",
    "disclosure_kind": "kessan_tanshin",
    "event_date": "2026-12-28",
    "kj_time": "15:00",
    "title": "決算短信",
}


class MemoryStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def exists(self, key: str) -> bool:
        return key in self.objects

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def put(self, key: str, data: bytes, *, overwrite: bool = False) -> StoredObject:
        assert overwrite
        self.objects[key] = data
        return StoredObject("ir-disclosure", key, len(data), hashlib.sha256(data).hexdigest())


def match(ixbrl_url: str | None) -> jpx_disclosure_client.JpxDisclosure:
    return jpx_disclosure_client.JpxDisclosure(
        disclosure_date="2026-12-28", title="決算短信", pdf_url=PDF_URL, ixbrl_url=ixbrl_url
    )


def test_stores_pdf_ixbrl_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jpx_disclosure_client, "download_pdf", lambda c, u: b"%PDF")
    monkeypatch.setattr(jpx_disclosure_client, "download_ixbrl", lambda c, u: b"<html>")
    store = MemoryStore()
    key = run_daily.save_to_s3(Lake(store), object(), EVENT, "12340", match(IXBRL_URL))  # type: ignore[arg-type]
    base = "2026/12/28/E00001/"
    assert key == base + "140120261228500001.pdf"
    assert sorted(store.objects) == [
        base + "140120261228500001.json", key, base + "tse-x-ixbrl.htm"
    ]
    assert json.loads(store.objects[base + "140120261228500001.json"])["pdf_url"] == PDF_URL


def test_nothing_is_stored_when_ixbrl_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(client: object, url: str) -> bytes:
        raise RuntimeError("down")

    monkeypatch.setattr(jpx_disclosure_client, "download_pdf", lambda c, u: b"%PDF")
    monkeypatch.setattr(jpx_disclosure_client, "download_ixbrl", boom)
    store = MemoryStore()
    with pytest.raises(RuntimeError):
        run_daily.save_to_s3(Lake(store), object(), EVENT, "12340", match(IXBRL_URL))  # type: ignore[arg-type]
    assert not store.objects
