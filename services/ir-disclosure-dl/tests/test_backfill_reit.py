"""backfill_reit.py: 0バイトのファイルを「取得済み」とみなさず取り直すことの確認
(2026-10-11、セントラル・リート(3488)の16書類が0バイトで残り、再実行でスキップされた)。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_reit  # noqa: E402
import jpx_disclosure_client as jpx  # noqa: E402

COMPANY = {"edinet_code": "E33700", "sec_code": "34880", "filer_name": "セントラル・リート投資法人"}
MATCH = jpx.JpxDisclosure(
    disclosure_date="2021/10/13",
    title="2021年8月期 決算短信（ＲＥＩＴ）",
    pdf_url="https://www2.jpx.co.jp/disc/34880/140120211013410309.pdf",
    ixbrl_url="https://www2.jpx.co.jp/disc/34880/081220211013410309-ixbrl.htm",
)


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_pdf(client: object, url: str) -> bytes:
        calls.append("pdf")
        return b"%PDF"

    def fake_ixbrl(client: object, url: str) -> bytes:
        calls.append("ixbrl")
        return b"<html/>"

    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [MATCH])
    monkeypatch.setattr(jpx, "download_pdf", fake_pdf)
    monkeypatch.setattr(jpx, "download_ixbrl", fake_ixbrl)
    return calls


def _run(data_dir: Path) -> backfill_reit.BackfillStats:
    stats = backfill_reit.BackfillStats()
    backfill_reit.backfill_company(None, COMPANY, data_dir, 0, stats, logging.getLogger("t"))  # type: ignore[arg-type]
    return stats


def _dest_dir(data_dir: Path) -> Path:
    return data_dir / "2021" / "10" / "13" / "E33700"


def test_downloads_when_nothing_exists(tmp_path: Path, patched: list[str]) -> None:
    stats = _run(tmp_path)
    assert stats.kessan_downloaded == 1 and patched == ["pdf", "ixbrl"]


def test_skips_when_pdf_and_json_have_content(tmp_path: Path, patched: list[str]) -> None:
    _run(tmp_path)
    patched.clear()
    stats = _run(tmp_path)
    assert stats.kessan_skipped_existing == 1 and stats.kessan_downloaded == 0 and patched == []


def test_redownloads_zero_byte_files(tmp_path: Path, patched: list[str]) -> None:
    d = _dest_dir(tmp_path)
    d.mkdir(parents=True)
    for name in ("140120211013410309.pdf", "140120211013410309.json", "081220211013410309-ixbrl.htm"):
        (d / name).write_bytes(b"")
    stats = _run(tmp_path)
    assert stats.kessan_downloaded == 1 and stats.kessan_skipped_existing == 0
    assert (d / "140120211013410309.pdf").read_bytes() == b"%PDF"
    assert (d / "140120211013410309.json").stat().st_size > 0


def test_treats_ixbrl_row_as_kessan_tanshin_even_if_title_lacks_the_word(
    tmp_path: Path, patched: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = jpx.JpxDisclosure(
        disclosure_date="2024/01/24",
        title="2023年11月期 決算期(REIT)",
        pdf_url="https://www2.jpx.co.jp/disc/89770/140120240124500001.pdf",
        ixbrl_url="https://www2.jpx.co.jp/disc/89770/081220240124500001-ixbrl.htm",
    )
    no_ixbrl = jpx.JpxDisclosure(
        disclosure_date="2024/01/24",
        title="第37期決算説明会用資料",
        pdf_url="https://www2.jpx.co.jp/disc/89770/140120240124500002.pdf",
    )
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [odd, no_ixbrl])
    stats = _run(tmp_path)
    assert stats.kessan_found == 1 and stats.kessan_downloaded == 1
    assert (tmp_path / "2024" / "01" / "24" / "E33700" / "140120240124500001.pdf").exists()
