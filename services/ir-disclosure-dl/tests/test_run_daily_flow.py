"""run_daily.py の外部とのやり取り(Slack通知・S3アップロード)・PDF取得の失敗の扱い・main の流れ。
外部へは接続せず、urllib・boto3・取得関数をフェイクに差し替えて確認する。"""

from __future__ import annotations

import datetime
import json
import logging
import shutil
import sqlite3
import sys
import urllib.request
from pathlib import Path
from typing import Any

import boto3
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import db  # noqa: E402
import jpx_disclosure_client  # noqa: E402
import run_daily  # noqa: E402
import status_report  # noqa: E402
import tdnet_client  # noqa: E402

LOGGER = logging.getLogger("t")


# --- setup_logger ---

def test_setup_logger_creates_log_directory_and_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("ir-disclosure-dl")
    for h in list(logger.handlers):
        logger.removeHandler(h)
    log_path = tmp_path / "logs" / "run.log"
    first = run_daily.setup_logger(str(log_path))
    n = len(first.handlers)
    second = run_daily.setup_logger(str(log_path))
    assert log_path.parent.exists() and second is first and len(second.handlers) == n == 2
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


# --- send_slack_notification ---

class _Resp:
    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return b"ok"


def test_send_slack_notification_posts_json_message(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> _Resp:
        seen.update(url=req.full_url, method=req.get_method(), body=json.loads(bytes(req.data) if isinstance(req.data, bytes) else b"{}"),
                    ctype=req.get_header("Content-type"), timeout=timeout)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    run_daily.send_slack_notification("https://hooks.example/x", "こんにちは", LOGGER)
    assert seen["url"] == "https://hooks.example/x" and seen["method"] == "POST"
    assert seen["body"] == {"text": "こんにちは", "unfurl_links": False, "unfurl_media": False}
    assert seen["ctype"] == "application/json" and seen["timeout"] == 10


def test_send_slack_notification_failure_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(req: object, timeout: float) -> _Resp:
        raise OSError("接続できません")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level(logging.ERROR, logger="t"):
        run_daily.send_slack_notification("https://hooks.example/x", "msg", LOGGER)
    assert "Slack通知の送信に失敗" in caplog.text


# --- upload_report_to_s3 ---

class _FakeS3:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> None:
        if self.fail:
            raise RuntimeError("AccessDenied")
        self.calls.append(kwargs)


def test_upload_report_is_skipped_without_bucket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    assert run_daily.upload_report_to_s3(tmp_path / "x.db", LOGGER) is None


def test_upload_report_puts_html_and_returns_website_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeS3()
    monkeypatch.setenv("S3_BUCKET_NAME", "bkt")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr(status_report, "generate_report_html", lambda p: ("<html>日本語</html>", "summary"))
    monkeypatch.setattr(boto3, "client", lambda name: fake)
    url = run_daily.upload_report_to_s3(tmp_path / "x.db", LOGGER)
    assert url == "http://bkt.s3-website-us-east-1.amazonaws.com/ir-disclosure-dl/run_report.html"
    assert fake.calls == [{"Bucket": "bkt", "Key": "ir-disclosure-dl/run_report.html",
                           "Body": "<html>日本語</html>".encode("utf-8"), "ContentType": "text/html; charset=utf-8"}]


def test_upload_report_uses_default_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S3_BUCKET_NAME", "bkt")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setattr(status_report, "generate_report_html", lambda p: ("<html/>", ""))
    monkeypatch.setattr(boto3, "client", lambda name: _FakeS3())
    url = run_daily.upload_report_to_s3(tmp_path / "x.db", LOGGER)
    assert url is not None and "s3-website-ap-northeast-1" in url


def test_upload_report_failure_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("S3_BUCKET_NAME", "bkt")
    monkeypatch.setattr(status_report, "generate_report_html", lambda p: ("<html/>", ""))
    monkeypatch.setattr(boto3, "client", lambda name: _FakeS3(fail=True))
    with caplog.at_level(logging.ERROR, logger="t"):
        assert run_daily.upload_report_to_s3(tmp_path / "x.db", LOGGER) is None
    assert "S3アップロードに失敗" in caplog.text


# --- process_pdf_downloads の失敗の扱い ---

_JPX_HTML = """
<tr id="1101_0">
    <td align="center">2026/09/25</td>
    <td ><div class="txtLink2"><div class="txtLink2_InnerDiv">
        <a href="/disc/95090/140120260916537214.pdf" target="linkWin9_1">業績予想(連結)の修正に関するお知らせ</a>
    </div></div></td>
</tr>
"""


class _JpxClient:
    html = _JPX_HTML

    def __init__(self) -> None:
        self.page_fetches = 0

    def get(self, url: str) -> bytes:
        self.page_fetches += 1  # 会社ページ1回の取得につき、検索ページのGETが1回
        return b""

    def post_form(self, url: str, fields: dict[str, str], referer: str | None = None) -> bytes:
        return self.html.encode("utf-8")


def _insert_event(conn: sqlite3.Connection, event_date: str, kj_time: str = "16:00",
                  edinet_code: str = "E04500", with_company: bool = True) -> None:
    if with_company:
        db.upsert_company(conn, "E04500", "95090", "9509", "北海電力")
    db.insert_tdnet_event(
        conn, event_date, kj_time, "95090", edinet_code, "北海電力",
        "業績予想(連結)の修正に関するお知らせ", "forecast_revision",
    )
    conn.commit()


def _process(conn: sqlite3.Connection, client: object, tmp_path: Path, today: datetime.date) -> run_daily.RunStats:
    stats = run_daily.RunStats()
    run_daily.process_pdf_downloads(conn, client, tmp_path / "raw", 0.0, stats, LOGGER)  # type: ignore[arg-type]
    return stats


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> datetime.date:
    d = datetime.date(2026, 9, 29)
    monkeypatch.setattr(tdnet_client, "today_jst", lambda: d)
    return d


def test_event_without_company_is_not_processed(tmp_path: Path, today: datetime.date) -> None:
    conn = db.init_db(tmp_path / "t.db")
    _insert_event(conn, "2026-09-28", edinet_code="E99999", with_company=False)
    client = _JpxClient()
    stats = _process(conn, client, tmp_path, today)
    assert client.page_fetches == 0 and stats.pdf_downloaded == 0 and stats.pdf_pending_retry == 0


def test_page_fetch_error_after_retry_window_is_recorded_as_error(tmp_path: Path, today: datetime.date) -> None:
    class _Fails(_JpxClient):
        def post_form(self, url: str, fields: dict[str, str], referer: str | None = None) -> bytes:
            raise RuntimeError("接続エラー")

    conn = db.init_db(tmp_path / "t.db")
    _insert_event(conn, "2026-09-20")  # 9日前: 再試行の上限(7日)を超えている
    stats = _process(conn, _Fails(), tmp_path, today)
    assert stats.pdf_error == 1 and stats.pdf_pending_retry == 0
    assert db.pending_tdnet_events(conn) == []


def test_download_error_within_retry_window_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: datetime.date
) -> None:
    def boom(client: object, url: str) -> bytes:
        raise RuntimeError("PDFが取れない")

    monkeypatch.setattr(jpx_disclosure_client, "download_pdf", boom)
    conn = db.init_db(tmp_path / "t.db")
    _insert_event(conn, "2026-09-25")
    stats = _process(conn, _JpxClient(), tmp_path, today)
    assert stats.pdf_pending_retry == 1 and stats.pdf_error == 0
    assert len(db.pending_tdnet_events(conn)) == 1
    assert not (tmp_path / "raw").exists()


def test_download_error_after_retry_window_is_recorded_as_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: datetime.date
) -> None:
    def boom(client: object, url: str) -> bytes:
        raise RuntimeError("PDFが取れない")

    monkeypatch.setattr(jpx_disclosure_client, "download_pdf", boom)
    class _OldDisclosure(_JpxClient):
        html = _JPX_HTML.replace("2026/09/25", "2026/09/20")

    conn = db.init_db(tmp_path / "t.db")
    _insert_event(conn, "2026-09-20")
    stats = _process(conn, _OldDisclosure(), tmp_path, today)
    assert stats.pdf_error == 1 and db.pending_tdnet_events(conn) == []


def test_company_page_is_fetched_once_for_several_events_of_the_same_company(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: datetime.date
) -> None:
    monkeypatch.setattr(jpx_disclosure_client, "download_pdf", lambda client, url: b"%PDF")
    conn = db.init_db(tmp_path / "t.db")
    _insert_event(conn, "2026-09-25", "16:00")
    _insert_event(conn, "2026-09-25", "16:30")
    client = _JpxClient()
    stats = _process(conn, client, tmp_path, today)
    assert client.page_fetches == 1 and stats.pdf_downloaded + stats.pdf_pending_retry == 2


# --- main ---

class _FakeHttpClient:
    closed = False

    def close(self) -> None:
        _FakeHttpClient.closed = True


@pytest.fixture
def main_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seed = tmp_path / "seed.csv"
    seed.write_text("edinet_code,sec_code,filer_name\nE04500,95090,北海電力\n", encoding="utf-8")
    reit = tmp_path / "reit.csv"
    reit.write_text("edinet_code,sec_code,filer_name\nE33700,34880,セントラル・リート\n", encoding="utf-8")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log" / "run.log"))
    monkeypatch.setenv("SEED_CSV_PATH", str(seed))
    monkeypatch.setenv("REIT_SEED_CSV_PATH", str(reit))
    monkeypatch.setenv("REQUEST_DELAY", "0")
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TIME_BUDGET_SECONDS", raising=False)
    _FakeHttpClient.closed = False
    calls: dict[str, Any] = {"tdnet_dates": [], "pdf": 0, "slack": [], "upload": 0}

    def fake_run_for_date(conn: object, client: object, date_str: str) -> int:
        calls["tdnet_dates"].append(date_str)
        return 2

    def fake_pdf(conn: object, client: object, data_dir: Path, delay: float, stats: run_daily.RunStats,
                 logger: logging.Logger,
                 lake: object = None) -> None:
        calls["pdf"] += 1
        stats.pdf_downloaded += 1

    monkeypatch.setattr(run_daily, "setup_logger", lambda path: LOGGER)
    monkeypatch.setattr(run_daily, "RetryingHttpClient", _FakeHttpClient)
    monkeypatch.setattr(tdnet_client, "run_for_date", fake_run_for_date)
    monkeypatch.setattr(tdnet_client, "last_complete_day_jst", lambda: datetime.date(2026, 9, 28))
    monkeypatch.setattr(run_daily, "process_pdf_downloads", fake_pdf)

    def fake_upload(db_path: Path, logger: logging.Logger) -> str | None:
        calls["upload"] += 1
        return None

    monkeypatch.setattr(run_daily, "upload_report_to_s3", fake_upload)
    monkeypatch.setattr(run_daily, "send_slack_notification", lambda url, msg, lg: calls["slack"].append((url, msg)))
    return calls


def test_main_loads_seeds_and_processes_the_default_window(
    tmp_path: Path, main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "3"])
    run_daily.main()
    # 前日から遡った3日分が、古い順に処理される
    assert main_env["tdnet_dates"] == ["2026-09-26", "2026-09-27", "2026-09-28"]
    assert main_env["pdf"] == 1 and _FakeHttpClient.closed
    conn = sqlite3.connect(tmp_path / "t.db")
    assert conn.execute("SELECT count(*) FROM companies").fetchone()[0] == 2


def test_main_date_option_overrides_days(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["run_daily", "--date", "2026-08-06", "--days", "5"])
    run_daily.main()
    assert main_env["tdnet_dates"] == ["2026-08-06"]


def test_main_skip_pdf_does_not_download(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "1", "--skip-pdf"])
    run_daily.main()
    assert main_env["pdf"] == 0


def test_main_skips_pdf_when_time_budget_is_exhausted(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIME_BUDGET_SECONDS", "0")
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "1"])
    run_daily.main()
    assert main_env["pdf"] == 0 and _FakeHttpClient.closed


def test_main_force_reprocesses_done_dates(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    # 取得済みの日付は飛ばし、--force なら取り直す

    def done(conn: sqlite3.Connection, client: object, date_str: str) -> int:
        main_env["tdnet_dates"].append(date_str)
        db.store_tdnet_progress(conn, date_str, "done", 1, None)
        return 1

    monkeypatch.setattr(tdnet_client, "run_for_date", done)
    monkeypatch.setattr(sys, "argv", ["run_daily", "--date", "2026-09-28"])
    run_daily.main()
    run_daily.main()
    assert main_env["tdnet_dates"] == ["2026-09-28"]
    monkeypatch.setattr(sys, "argv", ["run_daily", "--date", "2026-09-28", "--force"])
    run_daily.main()
    assert main_env["tdnet_dates"] == ["2026-09-28", "2026-09-28"]


def test_main_sends_slack_with_report_url(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(run_daily, "upload_report_to_s3", lambda p, lg: "http://bkt.example/report.html")
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "1"])
    run_daily.main()
    (url, message), = main_env["slack"]
    assert url == "https://hooks.example/x"
    assert message.startswith("✅ ir-disclosure-dl 日次実行") and "📊 実行状況レポート: http://bkt.example/report.html" in message


def test_main_does_not_send_slack_without_webhook(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "1"])
    run_daily.main()
    assert main_env["slack"] == [] and main_env["upload"] == 1


def test_main_ignores_disk_usage_errors(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(path: object) -> object:
        raise OSError("no such device")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    monkeypatch.setattr(sys, "argv", ["run_daily", "--days", "1"])
    run_daily.main()  # 例外にならない
