"""backfill_tanshin.py の取得の流れ(backfill_company / run / main)。外部のJPXへは接続せず、
jpx_disclosure_client の取得関数をフェイクに差し替えて確認する。"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_tanshin as bt  # noqa: E402
from backfill_reit import BackfillStats  # noqa: E402
import jpx_disclosure_client as jpx  # noqa: E402

LOGGER = logging.getLogger("t")
COMPANY = {"edinet_code": "E00001", "sec_code": "13010", "filer_name": "テスト株式会社"}
COMPANY2 = {"edinet_code": "E00002", "sec_code": "13020", "filer_name": "テスト2株式会社"}


def _d(date: str, name: str, ixbrl: bool = False, title: str = "2025年3月期 決算短信〔日本基準〕（連結）") -> jpx.JpxDisclosure:
    return jpx.JpxDisclosure(
        disclosure_date=date,
        title=title,
        pdf_url=f"https://www2.jpx.co.jp/disc/13010/{name}.pdf",
        ixbrl_url=f"https://www2.jpx.co.jp/disc/13010/{name}-ixbrl.htm" if ixbrl else None,
    )


class FakeClient:
    closed = False

    def close(self) -> None:
        FakeClient.closed = True


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_pdf(client: object, url: str) -> bytes:
        calls.append("pdf:" + url.rsplit("/", 1)[-1])
        return b"%PDF"

    def fake_ixbrl(client: object, url: str) -> bytes:
        calls.append("ixbrl")
        return b"<html/>"

    monkeypatch.setattr(jpx, "download_pdf", fake_pdf)
    monkeypatch.setattr(jpx, "download_ixbrl", fake_ixbrl)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return calls


def _patch_disclosures(monkeypatch: pytest.MonkeyPatch, items: list[jpx.JpxDisclosure]) -> None:
    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: items)


def _company(tmp_path: Path, since: str = "2024-03-01", with_ixbrl: bool = False, dry_run: bool = False,
             company: dict[str, str] = COMPANY, stats: BackfillStats | None = None,
             guard: bt.AbortGuard | None = None) -> tuple[bool, BackfillStats]:
    stats = stats or BackfillStats()
    ok = bt.backfill_company(
        None, company, tmp_path / "staging", tmp_path / "raw", since, with_ixbrl, dry_run, 0.0,  # type: ignore[arg-type]
        stats, LOGGER, guard or bt.AbortGuard(),
    )
    return ok, stats


def _dest(tmp_path: Path, y: str, m: str, d: str, name: str) -> Path:
    return tmp_path / "staging" / y / m / d / "E00001" / name


def test_downloads_pdf_and_writes_metadata_json_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])
    ok, stats = _company(tmp_path)
    assert ok and stats.kessan_found == 1 and stats.kessan_downloaded == 1
    assert downloads == ["pdf:140120250512000001.pdf"]
    pdf = _dest(tmp_path, "2025", "05", "12", "140120250512000001.pdf")
    meta = json.loads(pdf.with_suffix(".json").read_text(encoding="utf-8"))
    assert pdf.read_bytes() == b"%PDF"
    assert meta["edinet_code"] == "E00001" and meta["disclosure_kind"] == "kessan_tanshin"
    assert meta["source"] == "tanshin_backfill" and meta["jpx_disclosure_date"] == "2025/05/12"


def test_ixbrl_is_downloaded_only_with_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001", ixbrl=True)])
    _company(tmp_path)
    assert downloads == ["pdf:140120250512000001.pdf"]
    downloads.clear()
    _patch_disclosures(monkeypatch, [_d("2025/05/13", "140120250513000002", ixbrl=True)])
    _company(tmp_path, with_ixbrl=True)
    assert downloads == ["pdf:140120250513000002.pdf", "ixbrl"]
    assert _dest(tmp_path, "2025", "05", "13", "140120250513000002-ixbrl.htm").exists()


def test_disclosures_before_since_and_supplements_are_not_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]
) -> None:
    items = [
        _d("2023/05/12", "140120230512000001"),  # since より前
        _d("2025/05/12", "140120250512000002", title="2025年3月期 決算短信補足資料"),  # 補足資料は対象外
        _d("2025/05/12", "140120250512000003"),
    ]
    _patch_disclosures(monkeypatch, items)
    _, stats = _company(tmp_path)
    assert stats.kessan_found == 1 and downloads == ["pdf:140120250512000003.pdf"]


def test_forecast_revision_kind_fetches_only_revisions_and_labels_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]
) -> None:
    items = [
        _d("2026/06/17", "140120260617000001", title="2026年4月期 決算短信（REIT）"),
        _d("2026/09/18", "140120260918000002", title="2026年10月期の運用状況及び分配金の予想の修正に関するお知らせ"),
        _d("2026/09/18", "140120260918000003", title="資産の譲渡に関するお知らせ"),
    ]
    _patch_disclosures(monkeypatch, items)
    stats = BackfillStats()
    ok = bt.backfill_company(
        None, COMPANY, tmp_path / "staging", tmp_path / "raw", "2026-06-01", False, False, 0.0,  # type: ignore[arg-type]
        stats, LOGGER, bt.AbortGuard(), kind="forecast_revision",
    )
    assert ok and stats.kessan_found == 1 and downloads == ["pdf:140120260918000002.pdf"]
    meta = json.loads(_dest(tmp_path, "2026", "09", "18", "140120260918000002.json").read_text(encoding="utf-8"))
    assert meta["disclosure_kind"] == "forecast_revision"


def test_existing_in_staging_or_raw_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    items = [_d("2025/05/12", "140120250512000001"), _d("2025/05/13", "140120250513000002")]
    _patch_disclosures(monkeypatch, items)
    staged = _dest(tmp_path, "2025", "05", "12", "140120250512000001.pdf")
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"%PDF")
    raw = tmp_path / "raw" / "2025" / "05" / "13" / "E00001" / "140120250513000002.pdf"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(b"%PDF")
    _, stats = _company(tmp_path)
    assert stats.kessan_skipped_existing == 2 and stats.kessan_downloaded == 0 and downloads == []


def test_zero_byte_existing_file_is_downloaded_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])
    staged = _dest(tmp_path, "2025", "05", "12", "140120250512000001.pdf")
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"")
    _, stats = _company(tmp_path)
    assert stats.kessan_downloaded == 1 and staged.read_bytes() == b"%PDF"


def test_dry_run_downloads_nothing_and_counts_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001", ixbrl=True)])
    ok, stats = _company(tmp_path, dry_run=True)
    assert ok and stats.kessan_found == 1 and stats.kessan_downloaded == 0 and downloads == []
    assert not (tmp_path / "staging").exists()


def test_download_failure_is_counted_and_company_is_not_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]
) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001"), _d("2025/05/13", "140120250513000002")])

    def flaky(client: object, url: str) -> bytes:
        if url.endswith("140120250512000001.pdf"):
            raise RuntimeError("接続エラー")
        return b"%PDF"

    monkeypatch.setattr(jpx, "download_pdf", flaky)
    ok, stats = _company(tmp_path)
    assert not ok and stats.kessan_failed == 1 and stats.kessan_downloaded == 1
    # 失敗した書類は、PDFもメタデータJSONも残さない(次回の再実行で取り直せる)
    assert not _dest(tmp_path, "2025", "05", "12", "140120250512000001.json").exists()


def test_rate_limit_failures_abort_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    items = [_d("2025/05/1%d" % i, f"14012025051{i}00000{i}") for i in range(3)]
    _patch_disclosures(monkeypatch, items)

    def blocked(client: object, url: str) -> bytes:
        raise RuntimeError("HTTPエラー status=429")

    monkeypatch.setattr(jpx, "download_pdf", blocked)
    with pytest.raises(bt.BackfillAborted):
        _company(tmp_path, guard=bt.AbortGuard(consecutive_limit=2))


def test_company_page_failure_is_recorded_in_guard_and_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str]) -> None:
    def boom(client: object, sec_code: str) -> str:
        raise RuntimeError("status=503")

    monkeypatch.setattr(jpx, "fetch_company_page", boom)
    guard = bt.AbortGuard()
    with pytest.raises(RuntimeError):
        _company(tmp_path, guard=guard)
    assert guard.failures == 1


# --- run ---

@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeClient.closed = False
    monkeypatch.setattr(bt, "RetryingHttpClient", FakeClient)


def _run(tmp_path: Path, companies: list[dict[str, str]], dry_run: bool = False, budget: float = 3600.0) -> BackfillStats:
    return bt.run(companies, tmp_path / "staging", tmp_path / "raw", "2024-03-01", False, dry_run, 0.0, budget, LOGGER)


def test_run_saves_progress_and_skips_completed_companies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None
) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])
    stats = _run(tmp_path, [COMPANY])
    assert stats.companies_processed == 1 and stats.kessan_downloaded == 1 and FakeClient.closed
    assert bt.load_progress(tmp_path / "staging")["E00001"] == {"found": 1, "downloaded": 1, "skipped": 0}
    downloads.clear()
    stats2 = _run(tmp_path, [COMPANY])
    assert stats2.companies_processed == 0 and downloads == []


def test_run_does_not_mark_company_with_failures_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None
) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])
    monkeypatch.setattr(jpx, "download_pdf", lambda client, url: (_ for _ in ()).throw(RuntimeError("接続エラー")))
    stats = _run(tmp_path, [COMPANY])
    assert stats.kessan_failed == 1 and stats.companies_processed == 1
    assert "E00001" not in bt.load_progress(tmp_path / "staging")


def test_run_dry_run_does_not_save_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None
) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])
    _run(tmp_path, [COMPANY], dry_run=True)
    assert not (tmp_path / "staging").exists()


def test_run_records_company_page_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None
) -> None:
    def fetch(client: object, sec_code: str) -> str:
        if sec_code == COMPANY["sec_code"]:
            raise RuntimeError("会社ページなし")
        return ""

    monkeypatch.setattr(jpx, "fetch_company_page", fetch)
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [_d("2025/05/12", "140120250512000001")])
    stats = _run(tmp_path, [COMPANY, COMPANY2])
    assert stats.companies_failed == {"E00001": "会社ページなし"} and stats.companies_processed == 1


def test_run_stops_at_time_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None) -> None:
    _patch_disclosures(monkeypatch, [])
    stats = _run(tmp_path, [COMPANY, COMPANY2], budget=0.0)
    assert stats.companies_processed == 0


def test_run_closes_client_when_aborted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, downloads: list[str], fake_client: None) -> None:
    _patch_disclosures(monkeypatch, [_d("2025/05/12", "140120250512000001")])

    def blocked(client: object, url: str) -> bytes:
        raise RuntimeError("status=429")

    monkeypatch.setattr(jpx, "download_pdf", blocked)
    guard = bt.AbortGuard(consecutive_limit=1)
    with pytest.raises(bt.BackfillAborted):
        bt.run([COMPANY], tmp_path / "staging", tmp_path / "raw", "2024-03-01", False, False, 0.0, 3600.0, LOGGER, guard)
    assert FakeClient.closed
    assert "E00001" not in bt.load_progress(tmp_path / "staging")


# --- main ---

SEED = "edinet_code,sec_code,filer_name\nE00001,13010,テスト株式会社\nE00002,13020,テスト2株式会社\n"


@pytest.fixture
def main_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    seed = tmp_path / "seed.csv"
    seed.write_text(SEED, encoding="utf-8")
    monkeypatch.setenv("STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log" / "bf.log"))
    monkeypatch.setenv("SEED_CSV_PATH", str(seed))
    monkeypatch.setenv("REQUEST_DELAY", "0")
    monkeypatch.setattr(bt, "setup_logger", lambda path: LOGGER)
    return tmp_path


def test_main_exits_when_sec_code_is_not_in_seed(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["backfill_tanshin", "--sec-code", "99999"])
    with pytest.raises(SystemExit) as e:
        bt.main()
    assert e.value.code == 1


def test_main_passes_selected_company_and_options_to_run(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(companies: list[dict[str, str]], data_dir: Path, raw_dir: Path, since: str, with_ixbrl: bool,
                 dry_run: bool, delay: float, budget: float, logger: logging.Logger,
                 kind: str = "kessan_tanshin") -> BackfillStats:
        seen.update(codes=[c["sec_code"] for c in companies], since=since, with_ixbrl=with_ixbrl, dry_run=dry_run,
                    data_dir=data_dir, kind=kind)
        return BackfillStats(companies_failed={"E00002": "x"})

    monkeypatch.setattr(bt, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["backfill_tanshin", "--sec-code", "13020", "--since", "2025-01-01", "--with-ixbrl", "--dry-run"])
    bt.main()
    assert seen == {"codes": ["13020"], "since": "2025-01-01", "with_ixbrl": True, "dry_run": True,
                    "data_dir": main_env / "staging", "kind": "kessan_tanshin"}


def test_main_passes_kind_to_run(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(*args: object, kind: str = "kessan_tanshin", **kwargs: object) -> BackfillStats:
        seen["kind"] = kind
        return BackfillStats()

    monkeypatch.setattr(bt, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["backfill_tanshin", "--kind", "forecast_revision"])
    bt.main()
    assert seen == {"kind": "forecast_revision"}


def test_main_refuses_forecast_revision_into_default_staging_dir(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 決算短信と進捗ファイルを共有すると、決算短信で完了済みの会社が飛ばされるため
    monkeypatch.setenv("STAGING_DIR", bt.DEFAULT_STAGING_DIR)
    monkeypatch.setattr(bt, "run", lambda *a, **k: pytest.fail("runは呼ばれない"))
    monkeypatch.setattr(sys, "argv", ["backfill_tanshin", "--kind", "forecast_revision"])
    with pytest.raises(SystemExit) as e:
        bt.main()
    assert e.value.code == 1


def test_main_exit_code_when_aborted(main_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def aborted(*args: object, **kwargs: object) -> BackfillStats:
        raise bt.BackfillAborted("レート制限")

    monkeypatch.setattr(bt, "run", aborted)
    monkeypatch.setattr(sys, "argv", ["backfill_tanshin"])
    with pytest.raises(SystemExit) as e:
        bt.main()
    assert e.value.code == bt.EXIT_ABORTED
