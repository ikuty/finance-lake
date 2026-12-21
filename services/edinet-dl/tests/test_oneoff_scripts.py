"""一度きり・手動実行のスクリプト(migrate_zip_to_gz / backfill_etf)と backfill_reit.main のテスト。
外部へは接続せず、取得関数とHTTPクライアントをフェイクに差し替える。"""

from __future__ import annotations

import gzip
import io
import json
import logging
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_etf  # noqa: E402
import backfill_reit  # noqa: E402
import fetch_documents  # noqa: E402
import migrate_zip_to_gz  # noqa: E402

LOGGER = logging.getLogger("t-oneoff")


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# --- migrate_zip_to_gz ---


def test_find_target_zips_lists_xbrl_then_csv_only(tmp_path: Path) -> None:
    d = tmp_path / "2026" / "08" / "13" / "E1"
    d.mkdir(parents=True)
    for n in ("S1_xbrl.zip", "S1_csv.zip", "S1_pdf.pdf", "other.zip"):
        (d / n).write_bytes(b"x")
    names = [p.name for p in migrate_zip_to_gz.find_target_zips(tmp_path)]
    assert names == ["S1_xbrl.zip", "S1_csv.zip"]


def test_migrate_one_extracts_gzips_and_removes_zip(tmp_path: Path) -> None:
    z = tmp_path / "S1_xbrl.zip"
    z.write_bytes(_zip_bytes({"a.xbrl": b"<x/>", "sub/b.txt": b"hello"}))
    ok, msg = migrate_zip_to_gz.migrate_one(z, dry_run=False)
    assert ok and msg.startswith("完了") and not z.exists()
    assert gzip.decompress((tmp_path / "S1_xbrl" / "a.xbrl.gz").read_bytes()) == b"<x/>"
    assert gzip.decompress((tmp_path / "S1_xbrl" / "sub" / "b.txt.gz").read_bytes()) == b"hello"


def test_migrate_one_dry_run_changes_nothing(tmp_path: Path) -> None:
    z = tmp_path / "S1_csv.zip"
    z.write_bytes(_zip_bytes({"a.csv": b"1"}))
    ok, msg = migrate_zip_to_gz.migrate_one(z, dry_run=True)
    assert ok and "[dry-run]" in msg and z.exists() and not (tmp_path / "S1_csv").exists()


def test_migrate_one_skips_when_destination_exists(tmp_path: Path) -> None:
    z = tmp_path / "S1_xbrl.zip"
    z.write_bytes(_zip_bytes({"a": b"1"}))
    (tmp_path / "S1_xbrl").mkdir()
    ok, msg = migrate_zip_to_gz.migrate_one(z, dry_run=False)
    assert ok and msg.startswith("skip") and z.exists()


def test_migrate_one_keeps_zip_when_it_is_corrupt(tmp_path: Path) -> None:
    z = tmp_path / "S1_xbrl.zip"
    z.write_bytes(b"not a zip")
    ok, msg = migrate_zip_to_gz.migrate_one(z, dry_run=False)
    assert not ok and "元のzipは削除しない" in msg and z.exists()
    assert not (tmp_path / "S1_xbrl").exists()


def test_migrate_main_reports_failures_with_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "good_xbrl.zip").write_bytes(_zip_bytes({"a": b"1"}))
    (tmp_path / "bad_csv.zip").write_bytes(b"broken")
    monkeypatch.setattr(sys, "argv", ["migrate_zip_to_gz", str(tmp_path)])
    with pytest.raises(SystemExit) as e:
        migrate_zip_to_gz.main()
    err = capsys.readouterr().err
    assert e.value.code == 1 and "成功 1/2件" in err and "bad_csv.zip" in err
    assert (tmp_path / "good_xbrl").is_dir() and (tmp_path / "bad_csv.zip").exists()


def test_migrate_main_succeeds_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "S1_xbrl.zip").write_bytes(_zip_bytes({"a": b"1"}))
    monkeypatch.setattr(sys, "argv", ["migrate_zip_to_gz", str(tmp_path)])
    migrate_zip_to_gz.main()
    assert "成功 1/1件" in capsys.readouterr().err
    migrate_zip_to_gz.main()  # 2回目は対象0件
    assert "対象zipファイル数: 0" in capsys.readouterr().err


def test_migrate_main_uses_env_data_dir_and_rejects_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "nope"))
    monkeypatch.setattr(sys, "argv", ["migrate_zip_to_gz"])
    with pytest.raises(SystemExit) as e:
        migrate_zip_to_gz.main()
    assert e.value.code == 1 and "DATA_DIRが存在しません" in capsys.readouterr().err


def test_migrate_main_dry_run_keeps_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "S1_xbrl.zip").write_bytes(_zip_bytes({"a": b"1"}))
    monkeypatch.setattr(sys, "argv", ["migrate_zip_to_gz", "--dry-run", str(tmp_path)])
    migrate_zip_to_gz.main()
    assert (tmp_path / "S1_xbrl.zip").exists()


# --- backfill_etf / backfill_reit ---


def _write_list(data_dir: Path, file_date: str, results: list[dict[str, Any]]) -> None:
    y, m, d = file_date.split("-")
    p = data_dir / "response" / y / m / d / "document_list.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"results": results}), encoding="utf-8")


def test_find_etf_docs_matches_only_confirmed_keys_and_filter(tmp_path: Path) -> None:
    _write_list(tmp_path, "2026-04-24", [
        {"docID": "S1", "edinetCode": "E09096", "fundCode": "G11332"},
        {"docID": "S2", "edinetCode": "E09096", "fundCode": "GOTHER"},
        {"docID": "S3", "edinetCode": "E00001", "fundCode": None},
        {"docID": "S4", "edinetCode": "E09097", "fundCode": "G2"},
    ])
    keys = {("E09096", "G11332"), ("E09097", "G2")}
    assert [(d, x["docID"]) for d, x in backfill_etf.find_etf_docs(tmp_path, keys, None)] == [
        ("2026-04-24", "S1"), ("2026-04-24", "S4")]
    assert [x["docID"] for _, x in backfill_etf.find_etf_docs(tmp_path, keys, "E09097")] == ["S4"]


def test_find_etf_docs_returns_empty_without_responses(tmp_path: Path) -> None:
    assert backfill_etf.find_etf_docs(tmp_path, {("E1", "G1")}, None) == []


class _Client:
    closed = False

    def close(self) -> None:
        _Client.closed = True


@pytest.fixture
def backfill_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "l.log"))
    monkeypatch.setenv("REQUEST_DELAY", "0")
    monkeypatch.setenv("EDINET_API_KEY", "key")
    _Client.closed = False
    calls: dict[str, Any] = {"docs": [], "fail": set()}

    def fake_download(client: object, doc: dict[str, Any], file_date: str, data_dir: Path, api_key: str,
                      delay: float, stats: fetch_documents.RunStats, logger: logging.Logger,
                      enabled_types: set[int]) -> bool:
        calls["docs"].append((file_date, doc["docID"], api_key, tuple(sorted(enabled_types))))
        stats.downloaded_count += 1
        return doc["docID"] not in calls["fail"]

    monkeypatch.setattr(fetch_documents, "setup_logger", lambda p: LOGGER)
    monkeypatch.setattr(fetch_documents, "force_ipv4", lambda: None)
    monkeypatch.setattr(fetch_documents, "EdinetHttpClient", _Client)
    monkeypatch.setattr(fetch_documents, "download_doc_files", fake_download)
    return calls


def test_backfill_etf_main_downloads_confirmed_etf_docs(
    tmp_path: Path, backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_list(tmp_path, "2026-04-24", [
        {"docID": "S1", "edinetCode": "E09096", "fundCode": "G11332"},
        {"docID": "S2", "edinetCode": "E09096", "fundCode": "GX"},
    ])
    backfill_env["fail"].add("S1")
    monkeypatch.setattr(fetch_documents, "load_etf_fund_keys", lambda: {("E09096", "G11332")})
    monkeypatch.setattr(sys, "argv", ["backfill_etf"])
    with caplog.at_level(logging.INFO, logger="t-oneoff"):
        backfill_etf.main()
    assert backfill_env["docs"] == [("2026-04-24", "S1", "key", (1, 2, 5))] and _Client.closed
    assert "失敗1件" in caplog.text and "確認済みETF: 1件" in caplog.text


def test_backfill_etf_main_logs_progress_every_50_docs_and_filters_by_edinet_code(
    tmp_path: Path, backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_list(tmp_path, "2026-04-24", [{"docID": f"S{i}", "edinetCode": "E1", "fundCode": "G"} for i in range(50)]
                + [{"docID": "Sx", "edinetCode": "E2", "fundCode": "G"}])
    monkeypatch.setattr(fetch_documents, "load_etf_fund_keys", lambda: {("E1", "G"), ("E2", "G")})
    monkeypatch.setattr(sys, "argv", ["backfill_etf", "--edinet-code", "E1"])
    with caplog.at_level(logging.INFO, logger="t-oneoff"):
        backfill_etf.main()
    assert len(backfill_env["docs"]) == 50 and "進捗 50/50件" in caplog.text


def test_backfill_etf_main_closes_client_when_download_raises(
    tmp_path: Path, backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_list(tmp_path, "2026-04-24", [{"docID": "S1", "edinetCode": "E1", "fundCode": "G"}])
    monkeypatch.setattr(fetch_documents, "load_etf_fund_keys", lambda: {("E1", "G")})

    def boom(*a: object, **k: object) -> bool:
        raise RuntimeError("x")

    monkeypatch.setattr(fetch_documents, "download_doc_files", boom)
    monkeypatch.setattr(sys, "argv", ["backfill_etf"])
    with pytest.raises(RuntimeError):
        backfill_etf.main()
    assert _Client.closed


def test_backfill_reit_main_downloads_reit_docs_and_counts_failures(
    tmp_path: Path, backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_list(tmp_path, "2026-04-24", [
        {"docID": "R1", "edinetCode": "E24347", "formCode": "07B000"},
        {"docID": "R2", "edinetCode": "E24348", "formCode": "07B000"},
        {"docID": "C1", "edinetCode": "E00012", "formCode": "030000"},
    ])
    backfill_env["fail"].add("R2")
    monkeypatch.setattr(sys, "argv", ["backfill_reit"])
    with caplog.at_level(logging.INFO, logger="t-oneoff"):
        backfill_reit.main()
    assert [d[1] for d in backfill_env["docs"]] == ["R1", "R2"] and _Client.closed
    assert "失敗1件" in caplog.text


def test_backfill_reit_main_edinet_code_filter_and_progress(
    tmp_path: Path, backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_list(tmp_path, "2026-04-24", [{"docID": f"R{i}", "edinetCode": "E1", "formCode": "07B000"} for i in range(50)]
                + [{"docID": "Rx", "edinetCode": "E2", "formCode": "07B000"}])
    monkeypatch.setattr(sys, "argv", ["backfill_reit", "--edinet-code", "E1"])
    with caplog.at_level(logging.INFO, logger="t-oneoff"):
        backfill_reit.main()
    assert len(backfill_env["docs"]) == 50 and "進捗 50/50件" in caplog.text


def test_main_requires_api_key(backfill_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDINET_API_KEY")
    monkeypatch.setattr(sys, "argv", ["backfill_etf"])
    with pytest.raises(RuntimeError, match="EDINET_API_KEY"):
        backfill_etf.main()
    assert backfill_env["docs"] == []
