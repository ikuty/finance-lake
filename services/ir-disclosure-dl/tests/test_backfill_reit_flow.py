"""backfill_reit.py の実行の流れ(run / main)と、シードの読み込み・メタデータ・日付の変換。"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_reit as br  # noqa: E402
import jpx_disclosure_client as jpx  # noqa: E402

LOGGER = logging.getLogger("t")
COMPANY = {"edinet_code": "E33700", "sec_code": "34880", "filer_name": "セントラル・リート投資法人"}
COMPANY2 = {"edinet_code": "E14207", "sec_code": "89770", "filer_name": "阪急阪神リート投資法人"}


def _match(name: str, title: str = "2021年8月期 決算短信（ＲＥＩＴ）") -> jpx.JpxDisclosure:
    return jpx.JpxDisclosure(
        disclosure_date="2021/10/13", title=title, pdf_url=f"https://www2.jpx.co.jp/disc/34880/{name}.pdf",
        ixbrl_url=None,
    )


class FakeClient:
    closed = False

    def close(self) -> None:
        FakeClient.closed = True


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeClient.closed = False
    monkeypatch.setattr(br, "RetryingHttpClient", FakeClient)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(jpx, "download_pdf", lambda client, url: b"%PDF")


def test_disclosure_date_to_iso_pads_month_and_day() -> None:
    assert br.disclosure_date_to_iso("2021/10/13") == "2021-10-13"
    assert br.disclosure_date_to_iso("2021/1/3") == "2021-01-03"


def test_load_reit_companies_strips_values(tmp_path: Path) -> None:
    seed = tmp_path / "seed.csv"
    seed.write_text("edinet_code,sec_code,filer_name\n E33700 , 34880 , セントラル・リート投資法人 \n", encoding="utf-8")
    assert br.load_reit_companies(seed) == [COMPANY]


def test_build_metadata_marks_the_source() -> None:
    meta = br.build_metadata(COMPANY, _match("140120211013410309"))
    assert meta["source"] == "reit_backfill" and meta["edinet_code"] == "E33700"
    assert meta["disclosure_kind"] == "kessan_tanshin" and meta["pdf_url"].endswith("140120211013410309.pdf")  # type: ignore[union-attr]


def test_download_failure_is_counted_and_other_disclosures_continue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [_match("140120211013000001"), _match("140120211013000002")])

    def flaky(client: object, url: str) -> bytes:
        if url.endswith("000001.pdf"):
            raise RuntimeError("接続エラー")
        return b"%PDF"

    monkeypatch.setattr(jpx, "download_pdf", flaky)
    stats = br.BackfillStats()
    br.backfill_company(None, COMPANY, tmp_path, 0.0, stats, LOGGER)  # type: ignore[arg-type]
    assert stats.kessan_failed == 1 and stats.kessan_downloaded == 1
    d = tmp_path / "2021" / "10" / "13" / "E33700"
    assert not (d / "140120211013000001.json").exists() and (d / "140120211013000002.json").exists()


def test_non_tanshin_titles_are_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [_match("140120211013000001", title="第20期 資産運用報告")])
    stats = br.BackfillStats()
    br.backfill_company(None, COMPANY, tmp_path, 0.0, stats, LOGGER)  # type: ignore[arg-type]
    assert stats.kessan_found == 0 and stats.kessan_downloaded == 0


def test_run_records_company_page_failure_and_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fetch(client: object, sec_code: str) -> str:
        if sec_code == COMPANY["sec_code"]:
            raise RuntimeError("会社ページなし")
        return ""

    monkeypatch.setattr(jpx, "fetch_company_page", fetch)
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [_match("140120211013000001")])
    stats = br.run([COMPANY, COMPANY2], tmp_path, 0.0, 3600.0, LOGGER)
    assert stats.companies_failed == {"E33700": "会社ページなし"}
    assert stats.companies_processed == 1 and stats.kessan_downloaded == 1 and FakeClient.closed


def test_run_stops_at_time_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [])
    stats = br.run([COMPANY, COMPANY2], tmp_path, 0.0, 0.0, LOGGER)
    assert stats.companies_processed == 0 and FakeClient.closed


SEED = "edinet_code,sec_code,filer_name\nE33700,34880,セントラル・リート投資法人\nE14207,89770,阪急阪神リート投資法人\n"


@pytest.fixture
def main_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    seed = tmp_path / "seed.csv"
    seed.write_text(SEED, encoding="utf-8")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log" / "bf.log"))
    monkeypatch.setenv("REIT_SEED_CSV_PATH", str(seed))
    monkeypatch.setenv("REQUEST_DELAY", "0")
    monkeypatch.setattr(br, "setup_logger", lambda path: LOGGER)
    return tmp_path


def test_main_exits_when_sec_code_is_not_in_seed(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["backfill_reit", "--sec-code", "99999"])
    with pytest.raises(SystemExit) as e:
        br.main()
    assert e.value.code == 1


def test_main_runs_only_the_selected_company(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(companies: list[dict[str, str]], data_dir: Path, delay: float, budget: float,
                 logger: logging.Logger) -> br.BackfillStats:
        seen.update(codes=[c["sec_code"] for c in companies], data_dir=data_dir, delay=delay)
        return br.BackfillStats(companies_failed={"E14207": "x"})

    monkeypatch.setattr(br, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["backfill_reit", "--sec-code", "89770"])
    br.main()
    assert seen == {"codes": ["89770"], "data_dir": main_env / "raw", "delay": 0.0}


def test_setup_logger_creates_log_directory_and_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("backfill-reit")
    for h in list(logger.handlers):
        logger.removeHandler(h)
    log_path = tmp_path / "logs" / "bf.log"
    first = br.setup_logger(str(log_path))
    n = len(first.handlers)
    second = br.setup_logger(str(log_path))
    assert log_path.parent.exists() and second is first and len(second.handlers) == n == 2
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
