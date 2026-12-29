"""fetch_corporate_actions.py の main・Slack通知・setup_logger のテスト。ブラウザ・外部へは接続しない。"""

from __future__ import annotations

import datetime
import json
import logging
import sqlite3
import sys
import urllib.request
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_corporate_actions as fca  # noqa: E402
from lakestore import Lake  # noqa: E402

LOGGER = logging.getLogger("t-mufg-main")


def test_today_jst_is_a_date() -> None:
    assert isinstance(fca.today_jst(), datetime.date)


def test_setup_logger_creates_dir_and_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("mufg-corporate-actions")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    p = tmp_path / "logs" / "x.log"
    first = fca.setup_logger(str(p))
    assert fca.setup_logger(str(p)) is first and len(first.handlers) == 2 and p.parent.is_dir()
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


class _Resp:
    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def read(self) -> bytes:
        return b"ok"


def test_send_slack_notification_posts_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(req: urllib.request.Request, timeout: float) -> _Resp:
        seen.update(url=req.full_url, body=json.loads(bytes(req.data) if isinstance(req.data, bytes) else b"{}"))
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    fca.send_slack_notification("https://hooks.example/x", "msg", LOGGER)
    assert seen["url"] == "https://hooks.example/x"
    assert seen["body"] == {"text": "msg", "unfurl_links": False, "unfurl_media": False}


def test_send_slack_notification_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(req: object, timeout: float) -> _Resp:
        raise OSError("x")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level(logging.ERROR, logger="t-mufg-main"):
        fca.send_slack_notification("https://hooks.example/x", "m", LOGGER)
    assert "Slack通知の送信に失敗" in caplog.text


class _FakeBrowser:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    def new_page(self, user_agent: str) -> object:
        self.state["user_agent"] = user_agent
        return object()

    def close(self) -> None:
        self.state["closed"] = True


class _FakePlaywright:
    def __init__(self, state: dict[str, Any]) -> None:
        self.chromium = self
        self.state = state

    def launch(self) -> _FakeBrowser:
        return _FakeBrowser(self.state)

    def __enter__(self) -> _FakePlaywright:
        return self

    def __exit__(self, t: type[BaseException] | None, v: BaseException | None, tb: TracebackType | None) -> None:
        return None


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "i.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log" / "x.log"))
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    state: dict[str, Any] = {"fetch": [], "slack": [], "failing": set(), "closed": False}

    def fake_fetch_one(conn: sqlite3.Connection, lake: Lake, date_str: str, fmt: str,
                       logger: logging.Logger, force: bool, page: object) -> tuple[bool, int]:
        state["fetch"].append((date_str, fmt, force))
        return (fmt not in state["failing"], 1024 * 1024)

    monkeypatch.setattr(fca, "setup_logger", lambda p: LOGGER)
    monkeypatch.setattr(fca, "sync_playwright", lambda: _FakePlaywright(state))
    monkeypatch.setattr(fca, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(fca, "today_jst", lambda: datetime.date(2026, 8, 17))
    monkeypatch.setattr(fca, "send_slack_notification", lambda u, m, lg: state["slack"].append((u, m)))
    return state


def test_main_fetches_every_page_for_today_and_closes_browser(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_corporate_actions"])
    fca.main()
    assert env["fetch"] == [("2026-08-17", f, False) for f in fca.PAGES]
    assert env["closed"] is True and env["user_agent"] == fca.USER_AGENT and env["slack"] == []


def test_main_passes_force(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_corporate_actions", "--force"])
    fca.main()
    assert all(force for _, _, force in env["fetch"])


def test_main_exits_1_and_notifies_when_a_page_fails(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env["failing"].add("gensi")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(sys, "argv", ["fetch_corporate_actions"])
    with pytest.raises(SystemExit) as e:
        fca.main()
    assert e.value.code == 1
    assert len(env["fetch"]) == len(fca.PAGES)  # 失敗しても残りのページは取る
    (url, msg), = env["slack"]
    assert url == "https://hooks.example/x" and msg.startswith("❌ mufg-corporate-actions 週次実行 失敗 (1/")


def test_main_sends_success_message_with_webhook(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(sys, "argv", ["fetch_corporate_actions"])
    fca.main()
    (_, msg), = env["slack"]
    assert msg.startswith("✅ mufg-corporate-actions 週次実行 成功") and "対象日: 2026-08-17" in msg
