"""fetch_jquants_data.py の main・Slack通知・load_api_key・setup_logger のテスト。外部へは接続しない。"""

from __future__ import annotations

import datetime
import json
import logging
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_jquants_data as fjq  # noqa: E402
from lakestore import Lake  # noqa: E402

LOGGER = logging.getLogger("t-jq-main")


def test_load_api_key_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JQUANTS_API_KEY", "k")
    assert fjq.load_api_key() == "k"


@pytest.mark.parametrize("value", [None, ""])
def test_load_api_key_exits_when_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    else:
        monkeypatch.setenv("JQUANTS_API_KEY", value)
    with pytest.raises(SystemExit) as e:
        fjq.load_api_key()
    assert e.value.code == 1 and "JQUANTS_API_KEY" in capsys.readouterr().err


def test_today_jst_is_a_date() -> None:
    assert isinstance(fjq.today_jst(), datetime.date)


def test_setup_logger_creates_dir_and_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("jquants-dl")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    p = tmp_path / "logs" / "x.log"
    first = fjq.setup_logger(str(p))
    assert fjq.setup_logger(str(p)) is first and len(first.handlers) == 2 and p.parent.is_dir()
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
    fjq.send_slack_notification("https://hooks.example/x", "msg", LOGGER)
    assert seen["url"] == "https://hooks.example/x"
    assert seen["body"] == {"text": "msg", "unfurl_links": False, "unfurl_media": False}


def test_send_slack_notification_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(req: object, timeout: float) -> _Resp:
        raise OSError("x")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level(logging.ERROR, logger="t-jq-main"):
        fjq.send_slack_notification("https://hooks.example/x", "m", LOGGER)
    assert "Slack通知の送信に失敗" in caplog.text


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("JQUANTS_API_KEY", "key")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log" / "x.log"))
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("DAYS_WINDOW", raising=False)
    seen: dict[str, Any] = {"fetch": [], "slack": [], "ok": True}

    def fake_fetch_one(api_key: str, lake: Lake, date_str: str, name: str, base_url: str,
                       logger: logging.Logger, force: bool) -> tuple[bool, int]:
        seen["fetch"].append((date_str, name, force))
        return (seen["ok"], 5)

    monkeypatch.setattr(fjq, "setup_logger", lambda p: LOGGER)
    monkeypatch.setattr(fjq, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(fjq, "today_jst", lambda: datetime.date(2026, 8, 20))
    monkeypatch.setattr(fjq, "send_slack_notification", lambda u, m, lg: seen["slack"].append((u, m)))
    return seen


def test_main_default_window_ends_yesterday_for_both_endpoints(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data"])
    fjq.main()
    dates = sorted({d for d, _, _ in env["fetch"]})
    assert dates == ["2026-08-17", "2026-08-18", "2026-08-19"]
    assert {n for _, n, _ in env["fetch"]} == {"daily_quotes", "listed_master"} and len(env["fetch"]) == 6


def test_main_days_window_from_env(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAYS_WINDOW", "1")
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data"])
    fjq.main()
    assert {d for d, _, _ in env["fetch"]} == {"2026-08-19"}


def test_main_date_and_force_options(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data", "--date", "2026-01-05", "--force"])
    fjq.main()
    assert env["fetch"] == [("2026-01-05", "daily_quotes", True), ("2026-01-05", "listed_master", True)]


def test_main_exits_1_and_notifies_on_failure(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env["ok"] = False
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data", "--date", "2026-01-05"])
    with pytest.raises(SystemExit) as e:
        fjq.main()
    assert e.value.code == 1
    (url, msg), = env["slack"]
    assert url == "https://hooks.example/x" and msg.startswith("❌ jquants-dl 日次実行 失敗")


def test_main_success_does_not_notify_without_webhook(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data", "--date", "2026-01-05"])
    fjq.main()  # 例外にならない
    assert env["slack"] == []


def test_main_requires_api_key(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JQUANTS_API_KEY")
    monkeypatch.setattr(sys, "argv", ["fetch_jquants_data"])
    with pytest.raises(SystemExit) as e:
        fjq.main()
    assert e.value.code == 1 and env["fetch"] == []
