from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import promote_staging as ps  # noqa: E402


def _mk(root: Path, date: str, code: str) -> None:
    y, m, d = date.split("-")
    f = root / y / m / d / code / "a.pdf"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x")


def test_promote_moves_only_requested_month_and_is_idempotent(tmp_path: Path) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    _mk(st, "2026-05-10", "E1")
    _mk(st, "2026-05-10", "E2")
    _mk(st, "2026-06-01", "E3")
    s = ps.promote_month(st, raw, "2026-05", dry_run=False)
    assert s.promoted == 2
    assert (raw / "2026/05/10/E1/a.pdf").exists()
    assert not (st / "2026/05").exists()
    assert (st / "2026/06/01/E3/a.pdf").exists()  # 他の月は残る
    assert ps.promote_month(st, raw, "2026-05", dry_run=False).promoted == 0


def test_existing_destination_is_not_overwritten(tmp_path: Path) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    _mk(st, "2026-05-10", "E1")
    _mk(raw, "2026-05-10", "E1")
    s = ps.promote_month(st, raw, "2026-05", dry_run=False)
    assert s.skipped_existing == 1 and s.promoted == 0
    assert (st / "2026/05/10/E1/a.pdf").exists()


def _doc(root: Path, date: str, code: str, docid: str, kind: str = "forecast_revision") -> Path:
    y, m, d = date.split("-")
    company = root / y / m / d / code
    company.mkdir(parents=True, exist_ok=True)
    (company / f"{docid}.pdf").write_bytes(b"%PDF")
    (company / f"{docid}.json").write_text(
        json.dumps({"edinet_code": code, "disclosure_kind": kind, "ixbrl_url": None}), encoding="utf-8"
    )
    return company


def test_new_documents_are_added_to_an_existing_company_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 同じ日に決算短信（raw済み）と配当予想の修正（ステージング）を出した会社
    st, raw = tmp_path / "st", tmp_path / "raw"
    monkeypatch.setenv("MANIFEST_DIR", str(tmp_path / "manifest"))
    _doc(raw, "2026-11-11", "E1", "T1", kind="kessan_tanshin")
    _doc(st, "2026-11-11", "E1", "R1")
    s = ps.promote_month(st, raw, "2026-11", dry_run=False)
    assert (s.promoted, s.merged_docs, s.skipped_existing) == (0, 1, 0)
    assert (raw / "2026/11/11/E1/R1.pdf").exists() and (raw / "2026/11/11/E1/R1.json").exists()
    assert (raw / "2026/11/11/E1/T1.pdf").exists()
    assert not (st / "2026/11").exists()
    lines = (tmp_path / "manifest" / "raw-2026-11.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["docid"] for x in lines] == ["R1"]
    # 再実行しても何も起きない
    assert ps.promote_month(st, raw, "2026-11", dry_run=False) == ps.PromoteStats()


def test_document_already_in_raw_is_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    monkeypatch.setenv("MANIFEST_DIR", str(tmp_path / "manifest"))
    _doc(raw, "2026-11-11", "E1", "R1")
    (raw / "2026/11/11/E1/R1.pdf").write_bytes(b"raw")
    _doc(st, "2026-11-11", "E1", "R1")
    _doc(st, "2026-11-11", "E1", "R2")
    s = ps.promote_month(st, raw, "2026-11", dry_run=False)
    assert (s.merged_docs, s.skipped_existing) == (1, 0)
    assert (raw / "2026/11/11/E1/R1.pdf").read_bytes() == b"raw"
    assert (st / "2026/11/11/E1/R1.pdf").exists()  # 重なる書類はステージングに残る
    assert (raw / "2026/11/11/E1/R2.json").exists()


def test_merge_dry_run_moves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    monkeypatch.setenv("MANIFEST_DIR", str(tmp_path / "manifest"))
    _doc(raw, "2026-11-11", "E1", "T1", kind="kessan_tanshin")
    _doc(st, "2026-11-11", "E1", "R1")
    assert ps.promote_month(st, raw, "2026-11", dry_run=True).merged_docs == 1
    assert (st / "2026/11/11/E1/R1.json").exists() and not (raw / "2026/11/11/E1/R1.json").exists()
    assert not (tmp_path / "manifest").exists()


def test_dry_run_moves_nothing(tmp_path: Path) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    _mk(st, "2026-05-10", "E1")
    assert ps.promote_month(st, raw, "2026-05", dry_run=True).promoted == 1
    assert (st / "2026/05/10/E1/a.pdf").exists() and not raw.exists()


# --- main ---

_SEED = "edinet_code,sec_code,filer_name\nE1,10010,A社\nE2,10020,B社\n"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    st, raw = tmp_path / "st", tmp_path / "raw"
    seed = tmp_path / "seed.csv"
    seed.write_text(_SEED, encoding="utf-8")
    monkeypatch.setenv("STAGING_DIR", str(st))
    monkeypatch.setenv("RAW_DIR", str(raw))
    monkeypatch.setenv("SEED_CSV_PATH", str(seed))
    return st, raw


def _complete(st: Path, codes: list[str]) -> None:
    st.mkdir(parents=True, exist_ok=True)
    (st / "_progress.json").write_text(
        json.dumps({"since": "2024-03-01", "companies": {c: {"found": 1, "downloaded": 1, "skipped": 0} for c in codes}}),
        encoding="utf-8",
    )


def test_main_refuses_to_promote_when_backfill_is_incomplete(
    env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    st, raw = env
    _mk(st, "2026-05-10", "E1")
    _complete(st, ["E1"])  # seed は2社、完了は1社
    monkeypatch.setattr(sys, "argv", ["promote_staging", "--month", "2026-05"])
    with pytest.raises(SystemExit) as e:
        ps.main()
    assert e.value.code == 2 and "取得が未完了" in capsys.readouterr().err
    assert (st / "2026/05/10/E1/a.pdf").exists() and not raw.exists()


def test_main_allow_incomplete_promotes_anyway(
    env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    st, raw = env
    _mk(st, "2026-05-10", "E1")
    monkeypatch.setattr(sys, "argv", ["promote_staging", "--month", "2026-05", "--allow-incomplete"])
    ps.main()
    assert (raw / "2026/05/10/E1/a.pdf").exists()
    assert "2026-05: 日付1日 昇格1社分 既存の会社へ追加0件 既存スキップ0" in capsys.readouterr().out


def test_main_promotes_months_in_order_when_complete(
    env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    st, raw = env
    _complete(st, ["E1", "E2"])
    _mk(st, "2026-04-02", "E1")
    _mk(st, "2026-05-10", "E2")
    monkeypatch.setattr(sys, "argv", ["promote_staging", "--month", "2026-05", "--month", "2026-04"])
    ps.main()
    lines = capsys.readouterr().out.strip().splitlines()
    assert [ln.split(":")[0] for ln in lines] == ["2026-04", "2026-05"]  # 古い月から
    assert (raw / "2026/04/02/E1/a.pdf").exists() and (raw / "2026/05/10/E2/a.pdf").exists()


def test_main_dry_run_labels_output_and_moves_nothing(
    env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    st, raw = env
    _complete(st, ["E1", "E2"])
    _mk(st, "2026-05-10", "E1")
    monkeypatch.setattr(sys, "argv", ["promote_staging", "--month", "2026-05", "--dry-run"])
    ps.main()
    assert capsys.readouterr().out.startswith("[dry-run] 2026-05")
    assert (st / "2026/05/10/E1/a.pdf").exists() and not raw.exists()


def test_main_rejects_malformed_month(env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["promote_staging", "--month", "2026-5"])
    with pytest.raises(SystemExit) as e:
        ps.main()
    assert e.value.code == 2


def test_promote_month_returns_zero_stats_for_missing_month(tmp_path: Path) -> None:
    s = ps.promote_month(tmp_path / "st", tmp_path / "raw", "2026-05", dry_run=False)
    assert (s.promoted, s.skipped_existing, s.dates) == (0, 0, 0)
