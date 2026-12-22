"""manifest.py(raw/ への書き込み記録)と、書き手(run_daily・backfill_reit・promote_staging)からの追記。"""

from __future__ import annotations

import datetime
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_reit  # noqa: E402
import db  # noqa: E402
import jpx_disclosure_client as jpx  # noqa: E402
import manifest  # noqa: E402
import promote_staging  # noqa: E402
import run_daily  # noqa: E402

IXBRL = "081220260917537732_tse-anrejpsm-32690-20260917332690-ixbrl.htm"


def put_doc(
    raw: Path, date: str, code: str, docid: str, kind: str = "kessan_tanshin",
    ixbrl: str | None = None, pdf: bool = True, json_ok: bool = True,
) -> dict[str, Any]:
    y, m, d = date.split("-")
    company = raw / y / m / d / code
    company.mkdir(parents=True, exist_ok=True)
    if pdf:
        (company / f"{docid}.pdf").write_bytes(b"%PDF")
    meta: dict[str, Any] = {
        "edinet_code": code,
        "disclosure_kind": kind,
        "ixbrl_url": f"https://www2.jpx.co.jp/disc/32690/{ixbrl}" if ixbrl else None,
    }
    if ixbrl:
        (company / ixbrl).write_bytes(b"<html/>")
    (company / f"{docid}.json").write_text(json.dumps(meta, ensure_ascii=False) if json_ok else "{broken")
    return meta


def mdir() -> Path:
    return manifest.manifest_dir_for(Path("/unused/raw"))


# --- 置き場所 ---------------------------------------------------------------------


def test_manifest_dir_defaults_to_sibling_of_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MANIFEST_DIR")
    assert manifest.manifest_dir_for(Path("/data/raw")) == Path("/data/manifest")


def test_manifest_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANIFEST_DIR", str(tmp_path / "m"))
    assert manifest.manifest_dir_for(Path("/data/raw")) == tmp_path / "m"


# --- 走査 ---------------------------------------------------------------------------


def test_scan_lists_documents_with_their_files(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    meta_a = put_doc(raw, "2026-09-17", "E00012", "docA")
    meta_r = put_doc(raw, "2026-09-17", "E24347", "docR", ixbrl=IXBRL)
    put_doc(raw, "2026-09-18", "E00013", "docNoPdf", pdf=False)
    put_doc(raw, "2026-09-18", "E00014", "docBroken", json_ok=False)
    y, m, d = "2026", "09", "18"
    (raw / y / m / d / "E00015").mkdir()
    (raw / y / m / d / "E00015" / "docHalf.pdf").write_bytes(b"%PDF")  # JSON無し=書きかけ
    (raw / "_tmp" / "01" / "01" / "E1").mkdir(parents=True)  # 年でないディレクトリは見ない
    (raw / "2026" / "09" / "17" / "stray.json").write_text("{}")  # 日付直下のファイルは書類でない

    entries = {e["docid"]: e for e in manifest.scan(raw)}

    assert set(entries) == {"docA", "docR", "docNoPdf"}
    assert entries["docA"] == manifest.make_entry("2026-09-17", "E00012", "docA", meta_a, ["docA.pdf", "docA.json"])
    assert entries["docR"]["files"] == sorted(["docR.pdf", "docR.json", IXBRL])
    assert entries["docR"]["meta"] == meta_r
    assert entries["docNoPdf"]["files"] == ["docNoPdf.json"]


def test_scan_ignores_unreadable_company_dir(tmp_path: Path) -> None:
    assert manifest.entries_in_company_dir(tmp_path / "missing", "2026-01-01") == []
    assert manifest.scan(tmp_path / "missing") == []


def test_scan_ignores_json_that_is_not_an_object(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    put_doc(raw, "2026-09-17", "E1", "docA")
    (raw / "2026/09/17/E1/docA.json").write_text("[1, 2]")
    assert manifest.scan(raw) == []


# --- 追記・読み込み -------------------------------------------------------------------


def test_append_groups_by_month_and_last_line_wins(tmp_path: Path) -> None:
    md = tmp_path / "m"
    e1 = manifest.make_entry("2026-09-17", "E1", "d1", {"k": "old"}, ["d1.json"])
    e2 = manifest.make_entry("2026-10-01", "E2", "d2", {}, ["d2.json"])
    manifest.append_entries(md, [e1, e2])
    manifest.append_entries(md, [manifest.make_entry("2026-09-17", "E1", "d1", {"k": "new"}, ["d1.json"])])
    manifest.append_entries(md, [])

    assert sorted(p.name for p in md.glob("raw-*.jsonl")) == ["raw-2026-09.jsonl", "raw-2026-10.jsonl"]
    got = manifest.read_manifest(md)
    assert got[("2026-09-17", "E1", "d1")]["meta"] == {"k": "new"}
    assert got[("2026-10-01", "E2", "d2")] == e2


def test_read_manifest_skips_broken_lines(tmp_path: Path) -> None:
    md = tmp_path / "m"
    manifest.append_entries(md, [manifest.make_entry("2026-09-17", "E1", "d1", {}, ["d1.json"])])
    with open(md / "raw-2026-09.jsonl", "a") as f:
        f.write('{"date": "2026-09-18", "edinet_co')  # 電源断で書きかけの最終行
        f.write("\n[]\n")
    assert list(manifest.read_manifest(md)) == [("2026-09-17", "E1", "d1")]


# --- 作り直し・照合 ------------------------------------------------------------------


def test_rebuild_writes_months_and_built_marker_and_removes_stale(tmp_path: Path) -> None:
    raw, md = tmp_path / "raw", tmp_path / "m"
    put_doc(raw, "2026-09-17", "E1", "docA")
    put_doc(raw, "2026-10-01", "E2", "docB")
    manifest.append_entries(md, [manifest.make_entry("2025-01-05", "E9", "gone", {}, ["gone.json"])])
    now = datetime.datetime(2026, 12, 21, tzinfo=datetime.timezone.utc)

    assert manifest.rebuild(raw, md, now=now) == 2

    assert sorted(p.name for p in md.glob("raw-*.jsonl")) == ["raw-2026-09.jsonl", "raw-2026-10.jsonl"]
    built = json.loads((md / manifest.BUILT_FILENAME).read_text())
    assert built == {"v": 1, "built_at": now.isoformat(), "entries": 2, "months": 2}
    assert manifest.verify(raw, md).ok


def test_verify_reports_missing_extra_and_changed(tmp_path: Path) -> None:
    raw, md = tmp_path / "raw", tmp_path / "m"
    put_doc(raw, "2026-09-17", "E1", "docA")
    put_doc(raw, "2026-09-17", "E2", "docB")
    manifest.rebuild(raw, md)
    put_doc(raw, "2026-09-18", "E3", "docNew")  # 目録に載らずに増えた
    (raw / "2026/09/17/E1/docA.pdf").unlink()  # 手作業でファイルが消えた
    for p in (raw / "2026/09/17/E2").iterdir():
        p.unlink()

    d = manifest.verify(raw, md)

    assert d.missing == [("2026-09-18", "E3", "docNew")]
    assert d.extra == [("2026-09-17", "E2", "docB")]
    assert d.changed == [("2026-09-17", "E1", "docA")]
    assert not d.ok


def test_main_verify_and_rebuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    raw = tmp_path / "raw"
    put_doc(raw, "2026-09-17", "E1", "docA")
    monkeypatch.setenv("DATA_DIR", str(raw))

    assert manifest.main(["verify"]) == 1
    out = capsys.readouterr().out
    assert "_built.json がありません" in out and "raw/ にあって目録に無い: 1件" in out

    assert manifest.main(["rebuild"]) == 0
    assert "1件" in capsys.readouterr().out
    assert manifest.main(["verify"]) == 0
    assert "一致しています" in capsys.readouterr().out


def test_main_verify_truncates_long_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    raw = tmp_path / "raw"
    for i in range(25):
        put_doc(raw, "2026-09-17", f"E{i:02d}", f"doc{i}")
    monkeypatch.setenv("DATA_DIR", str(raw))
    assert manifest.main(["verify"]) == 1
    assert "...ほか5件" in capsys.readouterr().out


# --- 書き手からの追記 -----------------------------------------------------------------


def test_run_daily_download_appends_entry_matching_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_run_daily import _FakeJpxClientReit

    conn = db.init_db(tmp_path / "test.db")
    db.upsert_company(conn, "E24347", "32690", "3269", "アドバンス・レジデンス投資法人")
    db.insert_tdnet_event(
        conn, "2026-09-17", "15:00", "32690", "E24347", "アドバンス・レジデンス投資法人",
        "2026年07月期決算短信（REIT）", "kessan_tanshin",
    )
    conn.commit()
    monkeypatch.setattr(jpx, "download_pdf", lambda client, url: b"%PDF-fake")
    monkeypatch.setattr(jpx, "download_ixbrl", lambda client, url: b"<html/>")
    raw = tmp_path / "raw"

    run_daily.process_pdf_downloads(conn, _FakeJpxClientReit(), raw, 0.0, run_daily.RunStats(), logging.getLogger("t"))

    recorded = manifest.read_manifest(mdir())
    assert list(recorded) == [("2026-09-17", "E24347", "140120260917537732")]
    assert recorded[("2026-09-17", "E24347", "140120260917537732")]["files"] == sorted(
        ["140120260917537732.pdf", "140120260917537732.json", IXBRL]
    )
    assert manifest.diff(manifest.scan(raw), recorded).ok


def test_run_daily_manifest_failure_leaves_event_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_run_daily import _FakeJpxClientReit

    conn = db.init_db(tmp_path / "test.db")
    db.upsert_company(conn, "E24347", "32690", "3269", "アドバンス・レジデンス投資法人")
    db.insert_tdnet_event(
        conn, "2026-09-17", "15:00", "32690", "E24347", "アドバンス・レジデンス投資法人",
        "2026年07月期決算短信（REIT）", "kessan_tanshin",
    )
    conn.commit()
    monkeypatch.setattr(jpx, "download_pdf", lambda client, url: b"%PDF-fake")
    monkeypatch.setattr(jpx, "download_ixbrl", lambda client, url: b"<html/>")

    def boom(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manifest, "append_entries", boom)
    stats = run_daily.RunStats()
    run_daily.process_pdf_downloads(conn, _FakeJpxClientReit(), tmp_path / "raw", 0.0, stats, logging.getLogger("t"))

    # 取得失敗と同じ扱い(再試行の期限内なら翌日再試行、期限切れならerrorで確定)。取得済みにはしない
    assert stats.pdf_downloaded == 0 and stats.pdf_pending_retry + stats.pdf_error == 1
    assert manifest.read_manifest(mdir()) == {}


def test_backfill_reit_appends_entry_matching_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    match = jpx.JpxDisclosure(
        disclosure_date="2021/10/13",
        title="2021年8月期 決算短信（ＲＥＩＴ）",
        pdf_url="https://www2.jpx.co.jp/disc/34880/140120211013410309.pdf",
        ixbrl_url="https://www2.jpx.co.jp/disc/34880/081220211013410309-ixbrl.htm",
    )
    monkeypatch.setattr(jpx, "fetch_company_page", lambda client, sec_code: "")
    monkeypatch.setattr(jpx, "parse_kessan_disclosures", lambda html: [match])
    monkeypatch.setattr(jpx, "download_pdf", lambda client, url: b"%PDF")
    monkeypatch.setattr(jpx, "download_ixbrl", lambda client, url: b"<html/>")
    raw = tmp_path / "raw"
    company = {"edinet_code": "E33700", "sec_code": "34880", "filer_name": "セントラル・リート投資法人"}

    backfill_reit.backfill_company(None, company, raw, 0, backfill_reit.BackfillStats(), logging.getLogger("t"))  # type: ignore[arg-type]

    recorded = manifest.read_manifest(mdir())
    assert list(recorded) == [("2021-10-13", "E33700", "140120211013410309")]
    assert manifest.diff(manifest.scan(raw), recorded).ok


def test_promote_appends_promoted_documents(tmp_path: Path) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    put_doc(st, "2026-05-10", "E1", "docA")
    put_doc(st, "2026-05-10", "E2", "docB")
    put_doc(raw, "2026-05-10", "E2", "docOld")  # 既にrawにある会社には、無い書類だけを足す（docOldは追記しない）

    promote_staging.promote_month(st, raw, "2026-05", dry_run=False)

    recorded = manifest.read_manifest(mdir())
    assert sorted(recorded) == [("2026-05-10", "E1", "docA"), ("2026-05-10", "E2", "docB")]


def test_promote_dry_run_appends_nothing(tmp_path: Path) -> None:
    st, raw = tmp_path / "st", tmp_path / "raw"
    put_doc(st, "2026-05-10", "E1", "docA")
    promote_staging.promote_month(st, raw, "2026-05", dry_run=True)
    assert manifest.read_manifest(mdir()) == {}
