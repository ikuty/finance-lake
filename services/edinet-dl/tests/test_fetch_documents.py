from __future__ import annotations

import datetime
import gzip
import http.client
import io
import json
import logging
import shutil
import socket
import sqlite3
import sys
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_documents  # noqa: E402

TEST_LOGGER = logging.getLogger("test-edinet-dl")


def make_response(status: str, results: list[dict[str, Any]]) -> bytes:
    return json.dumps({"metadata": {"status": status}, "results": results}).encode("utf-8")


def make_stats() -> fetch_documents.RunStats:
    return fetch_documents.RunStats(start=datetime.date(2026, 8, 13), end=datetime.date(2026, 8, 13))


ALL_TYPES = {1, 2, 5}


# --- force_ipv4 ---------------------------------------------------------------


def test_force_ipv4_always_requests_af_inet(monkeypatch: pytest.MonkeyPatch) -> None:
    requested_families = []

    def fake_getaddrinfo(
        host: object, port: object, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> list[object]:
        requested_families.append(family)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    fetch_documents.force_ipv4()

    socket.getaddrinfo("example.com", 443, socket.AF_INET6)  # 呼び出し側がIPv6を指定しても
    socket.getaddrinfo("example.com", 443)  # 未指定でも

    assert requested_families == [socket.AF_INET, socket.AF_INET]


# --- date_range / DB progress ------------------------------------------------


def test_date_range_inclusive() -> None:
    start = datetime.date(2026, 1, 1)
    end = datetime.date(2026, 1, 3)
    assert list(fetch_documents.date_range(start, end)) == [
        datetime.date(2026, 1, 1),
        datetime.date(2026, 1, 2),
        datetime.date(2026, 1, 3),
    ]


def test_today_jst_uses_jst_not_system_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    # edinet-dl.timerはJST 04:01:30に発火するが、これはUTCでは前日19:01:30。
    # date.today()（システムTZ依存、通常UTC）だと日付が1日古くなるバグを防ぐための確認。
    fixed_utc = datetime.datetime(2026, 8, 31, 19, 1, 52, tzinfo=datetime.timezone.utc)

    class FixedDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:  # type: ignore[override]
            return fixed_utc.astimezone(tz) if tz else fixed_utc

    # fetch_documents.pyもこのテストファイルも同じdatetimeモジュールをimportしているため、
    # モジュールオブジェクト自体を差し替えれば両方に反映される（fetch_documents.datetimeという
    # 属性アクセス経由だとmypy strictが「暗黙の再エクスポート」として拒否するため、直接importした
    # datetimeモジュールを操作する）。
    monkeypatch.setattr(datetime, "datetime", FixedDatetime)

    assert fetch_documents.today_jst() == datetime.date(2026, 9, 1)


def test_last_complete_day_jst_is_yesterday(monkeypatch: pytest.MonkeyPatch) -> None:
    # 日次ジョブは営業開始前のJST 04:01:30に実行されるため、「今日」を対象に含めても
    # 一覧APIは常に0件を返す。取得対象の終端は前日でなければならない（2026-09-03発見）。
    fixed_utc = datetime.datetime(2026, 9, 2, 19, 1, 52, tzinfo=datetime.timezone.utc)

    class FixedDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:  # type: ignore[override]
            return fixed_utc.astimezone(tz) if tz else fixed_utc

    monkeypatch.setattr(datetime, "datetime", FixedDatetime)

    assert fetch_documents.today_jst() == datetime.date(2026, 9, 3)
    assert fetch_documents.last_complete_day_jst() == datetime.date(2026, 9, 2)


def test_init_db_creates_tables(tmp_path: Path) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"fetch_progress"} <= tables


def test_store_progress_done_and_already_done(tmp_path: Path) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    fetch_documents.store_progress(conn, "2026-08-13", "done", 5, None)
    assert fetch_documents.already_done(conn, "2026-08-13")

    row = conn.execute(
        "SELECT docCount, message FROM fetch_progress WHERE fileDate = ?", ("2026-08-13",)
    ).fetchone()
    assert row == (5, None)


def test_store_progress_error_is_not_done(tmp_path: Path) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    fetch_documents.store_progress(conn, "2026-08-13", "error", 3, "2/3 files failed")
    assert not fetch_documents.already_done(conn, "2026-08-13")

    row = conn.execute(
        "SELECT status, message FROM fetch_progress WHERE fileDate = ?", ("2026-08-13",)
    ).fetchone()
    assert row == ("error", "2/3 files failed")


def test_store_progress_overwrites_on_rerun(tmp_path: Path) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    fetch_documents.store_progress(conn, "2026-08-13", "error", 3, "boom")
    fetch_documents.store_progress(conn, "2026-08-13", "done", 3, None)

    rows = conn.execute(
        "SELECT status FROM fetch_progress WHERE fileDate = ?", ("2026-08-13",)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "done"


# --- EdinetHttpClient: Keep-Alive接続+共通のHTTPフェッチ・リトライ -----------------


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class _FakeHTTPSConnection:
    """http.client.HTTPSConnectionの最小限のフェイク。responsesに(status, body)または
    例外を順に並べておくと、requestのたびに順番に返す/送出する。呼ばれたpathの記録・
    closeされたかどうかの確認にも使う。"""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self._index = 0
        self.requested_paths: list[str] = []
        self.closed = False

    def request(self, method: str, path: str, body: Any = None, headers: dict[str, str] = {}) -> None:
        self.requested_paths.append(path)

    def getresponse(self) -> _FakeHTTPResponse:
        item = self._responses[self._index]
        self._index += 1
        if isinstance(item, Exception):
            raise item
        status, body = item
        return _FakeHTTPResponse(status, body)

    def close(self) -> None:
        self.closed = True


def make_client(*responses: Any) -> fetch_documents.EdinetHttpClient:
    """responsesを返す（または例外を送出する）フェイク接続を、接続済みの状態で仕込んだ
    EdinetHttpClientを返す。呼び出し側で毎回新規接続されないことの確認にも使える。"""
    client = fetch_documents.EdinetHttpClient()
    client._conn = _FakeHTTPSConnection(list(responses))
    return client


def _connection_factory(*connections: Any) -> Any:
    """http.client.HTTPSConnectionの差し替え用。呼ばれるたびに渡された接続を順番に返す
    （再接続のシナリオをテストするため）。"""
    state = {"i": 0}

    def factory(host: str, timeout: float = 30) -> Any:
        conn = connections[state["i"]]
        state["i"] += 1
        return conn

    return factory


def test_edinet_http_client_reuses_same_connection_across_requests() -> None:
    stats = make_stats()
    client = make_client((200, b"first"), (200, b"second"))
    fake_conn = client._conn

    assert client.get("/a", stats) == b"first"
    assert client.get("/b", stats) == b"second"

    assert client._conn is fake_conn  # 接続が使い回されている
    assert isinstance(fake_conn, _FakeHTTPSConnection)
    assert fake_conn.requested_paths == ["/a", "/b"]


def test_edinet_http_client_retries_on_429_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client((429, b""), (200, b"ok"))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    body = client.get("/x", stats)
    assert body == b"ok"
    assert stats.rate_limit_retries == 1


def test_edinet_http_client_retries_on_5xx_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client((500, b""), (200, b"ok"))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    body = client.get("/x", stats)
    assert body == b"ok"


def test_edinet_http_client_fails_immediately_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client((404, b""))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="404"):
        client.get("/x", stats)
    fake_conn = client._conn
    assert isinstance(fake_conn, _FakeHTTPSConnection)
    assert len(fake_conn.requested_paths) == 1  # リトライしない


def test_edinet_http_client_raises_rate_limited_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client((429, b""), (429, b""), (429, b""))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with pytest.raises(fetch_documents.RateLimitedError):
        client.get("/x", stats, max_retries=2)


def test_edinet_http_client_reconnects_after_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    fake1 = _FakeHTTPSConnection([OSError("connection reset")])
    fake2 = _FakeHTTPSConnection([(200, b"ok")])
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    # fetch_documents.pyもこのテストファイルも同じhttp.clientモジュールをimportしているため、
    # モジュールオブジェクト自体を差し替える（fetch_documents.http.client経由のアクセスは
    # mypy strictが「暗黙の再エクスポート」として拒否するため）。
    monkeypatch.setattr(http.client, "HTTPSConnection", _connection_factory(fake1, fake2))

    client = fetch_documents.EdinetHttpClient()
    body = client.get("/x", stats)

    assert body == b"ok"
    assert fake1.closed  # 壊れた接続はcloseされ、新しい接続に張り替えられる
    assert client._conn is fake2


# --- fetch_day -----------------------------------------------------------------


def test_fetch_day_raises_on_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client((200, make_response("400", [])))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="400"):
        fetch_documents.fetch_day(client, "2026-08-13", "dummy-key", stats)


def test_fetch_day_retries_on_embedded_429_status(monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    client = make_client(
        (200, make_response("429", [])),
        (200, make_response("200", [{"docID": "S100AAAA"}])),
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    data = fetch_documents.fetch_day(client, "2026-08-13", "dummy-key", stats)
    assert data["results"][0]["docID"] == "S100AAAA"
    assert stats.rate_limit_retries == 1


def test_fetch_day_retries_on_gateway_style_429_without_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # metadataキーを持たない{"statusCode": "429", ...}形のレスポンス(API Gateway等の
    # 手前の層からのエラーと見られる、2026-09-19実機で発見)。従来はmetadataキーが
    # 無いためstatus="200"にデフォルトされ、エラーとして検知されなかった。
    gateway_429 = json.dumps({"statusCode": "429", "message": "Too Many Requests"}).encode("utf-8")
    stats = make_stats()
    client = make_client(
        (200, gateway_429),
        (200, make_response("200", [{"docID": "S100AAAA"}])),
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    data = fetch_documents.fetch_day(client, "2026-08-13", "dummy-key", stats)
    assert data["results"][0]["docID"] == "S100AAAA"
    assert stats.rate_limit_retries == 1


def test_fetch_day_raises_on_gateway_style_error_without_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway_error = json.dumps({"statusCode": "500", "message": "Internal Server Error"}).encode("utf-8")
    stats = make_stats()
    client = make_client((200, gateway_error))
    with pytest.raises(RuntimeError, match="500"):
        fetch_documents.fetch_day(client, "2026-08-13", "dummy-key", stats)


def test_fetch_day_raises_when_results_key_missing_despite_ok_status() -> None:
    # statusが200/OK相当でもresultsキーが無ければ、想定外のレスポンス形として
    # 明示的に失敗させる(中身が空のまま「成功」扱いになるのを防ぐ)。
    ok_but_no_results = json.dumps({"metadata": {"status": "200"}}).encode("utf-8")
    stats = make_stats()
    client = make_client((200, ok_but_no_results))
    with pytest.raises(RuntimeError, match="results"):
        fetch_documents.fetch_day(client, "2026-08-13", "dummy-key", stats)


# --- fetch_document_file ---------------------------------------------------------


def test_fetch_document_file_returns_valid_zip_immediately() -> None:
    zip_body = b"PK\x03\x04" + b"rest-of-zip"
    stats = make_stats()
    client = make_client((200, zip_body))
    body = fetch_documents.fetch_document_file(client, "S100AAAA", 5, "dummy-key", stats)
    assert body == zip_body
    assert stats.malformed_response_retries == 0


def test_fetch_document_file_returns_valid_pdf_immediately() -> None:
    pdf_body = b"%PDF-1.7\n..."
    stats = make_stats()
    client = make_client((200, pdf_body))
    body = fetch_documents.fetch_document_file(client, "S100AAAA", 2, "dummy-key", stats)
    assert body == pdf_body
    assert stats.malformed_response_retries == 0


def test_fetch_document_file_retries_when_response_is_not_a_zip(monkeypatch: pytest.MonkeyPatch) -> None:
    # HTTPステータスは200でもzipのマジックバイトを持たないレスポンス(API Gateway等の
    # エラー応答本体と見られる)は、想定外の形式として検知しリトライする
    # (2026-09-20実機で発生・確認済み: 2024-06-27に2,424件中479件が
    # "File is not a zip file"で失敗した根本原因)。
    gateway_error_body = json.dumps({"statusCode": "429", "message": "Too Many Requests"}).encode("utf-8")
    real_zip = b"PK\x03\x04" + b"rest-of-zip"
    stats = make_stats()
    client = make_client((200, gateway_error_body), (200, real_zip))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    body = fetch_documents.fetch_document_file(client, "S100AAAA", 5, "dummy-key", stats)

    assert body == real_zip
    assert stats.malformed_response_retries == 1


def test_fetch_document_file_raises_after_exhausting_retries_on_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_error_body = json.dumps({"statusCode": "429", "message": "Too Many Requests"}).encode("utf-8")
    stats = make_stats()
    client = make_client(*[(200, gateway_error_body)] * 6)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="想定外の形式"):
        fetch_documents.fetch_document_file(client, "S100AAAA", 5, "dummy-key", stats, max_retries=5)


def test_fetch_document_file_fails_fast_on_edinet_error_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    # HTTPステータス200でも、書類が恒久的に取得できない場合はEDINET独自の
    # {"metadata": {"status": "404", ...}}という形のエラー本体が返る（2026-10-11実機
    # 確認: REITの一部の古い書類）。これはリトライしても解決しないため、
    # マジックバイト不一致用の5回リトライを経由せず即座に失敗する。
    error_body = json.dumps(
        {"metadata": {"title": "書類取得API", "status": "404", "message": "Not Found"}}
    ).encode("utf-8")
    stats = make_stats()
    client = make_client((200, error_body))
    sleep_calls = []
    monkeypatch.setattr(time, "sleep", lambda seconds: sleep_calls.append(seconds))

    with pytest.raises(RuntimeError, match="EDINET APIエラー status=404"):
        fetch_documents.fetch_document_file(client, "S100MI4D", 1, "dummy-key", stats)

    assert sleep_calls == []
    assert stats.malformed_response_retries == 0


def test_edinet_error_status_detects_error_envelope() -> None:
    body = json.dumps({"metadata": {"status": "404", "message": "Not Found"}}).encode("utf-8")
    assert fetch_documents._edinet_error_status(body) == "404"


def test_edinet_error_status_returns_none_for_success_envelope() -> None:
    body = json.dumps({"metadata": {"status": "200", "message": "OK"}}).encode("utf-8")
    assert fetch_documents._edinet_error_status(body) is None


def test_edinet_error_status_returns_none_for_non_json_body() -> None:
    assert fetch_documents._edinet_error_status(b"PK\x03\x04binary-zip-data") is None


def test_edinet_error_status_returns_none_for_other_json_shapes() -> None:
    # API Gateway等の別形式のエラー本体(statusCodeキー、metadataキーなし)は対象外。
    # 既存のマジックバイト不一致リトライ経路に委ねる。
    body = json.dumps({"statusCode": "429", "message": "Too Many Requests"}).encode("utf-8")
    assert fetch_documents._edinet_error_status(body) is None


# --- doc_output_path / save_atomic ------------------------------------------------


def test_date_hierarchy_dir_splits_into_yyyy_mm_dd(tmp_path: Path) -> None:
    # 1年365個・10年3650個のディレクトリがdata_dir直下にフラットに並ぶのを避けるため
    assert fetch_documents.date_hierarchy_dir(tmp_path, "2026-08-13") == tmp_path / "2026" / "08" / "13"


def test_doc_output_path_naming(tmp_path: Path) -> None:
    # 日付はyyyy/mm/ddの3階層、typeはその下、docIDはさらにその下
    # （同一企業・同一日の複数docID間でのファイル衝突を防ぐため）
    base = tmp_path / "2026" / "08" / "13" / "E04693"
    path_xbrl = fetch_documents.doc_output_path(tmp_path, "2026-08-13", "E04693", "S100YVG3", 1)
    assert path_xbrl == base / "xbrl" / "S100YVG3"  # ディレクトリ

    path_csv = fetch_documents.doc_output_path(tmp_path, "2026-08-13", "E04693", "S100YVG3", 5)
    assert path_csv == base / "csv" / "S100YVG3"  # ディレクトリ

    path_pdf = fetch_documents.doc_output_path(tmp_path, "2026-08-13", "E04693", "S100YVG3", 2)
    assert path_pdf == base / "pdf" / "S100YVG3.pdf"  # 単一ファイル


def test_save_atomic_writes_file(tmp_path: Path) -> None:
    dest = tmp_path / "2026-08-13" / "E04693" / "S100YVG3_pdf.pdf"
    fetch_documents.save_atomic(dest, b"pdf-bytes")
    assert dest.read_bytes() == b"pdf-bytes"
    assert not (dest.parent / (dest.name + ".tmp")).exists()


def test_save_atomic_leaves_no_partial_file_on_write_failure(tmp_path: Path) -> None:
    dest = tmp_path / "2026-08-13" / "E04693" / "S100YVG3_pdf.pdf"
    dest.parent.mkdir(parents=True)

    with patch("pathlib.Path.write_bytes", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            fetch_documents.save_atomic(dest, b"pdf-bytes")

    assert not dest.exists()
    assert not (dest.parent / (dest.name + ".tmp")).exists()


# --- list_response_path / save_list_response ---------------------------------------


def test_list_response_path_naming(tmp_path: Path) -> None:
    # 書類本体（{yyyy}/{mm}/{dd}/{edinetCode}/...）とは別の response/ 配下にまとめ、
    # 日付をyyyy/mm/ddの3階層に分ける（ファイル名にはfileDateを含めない）
    path = fetch_documents.list_response_path(tmp_path, "2026-08-13")
    assert path == tmp_path / "response" / "2026" / "08" / "13" / "document_list.json"


def test_save_list_response_writes_raw_json(tmp_path: Path) -> None:
    data = {
        "metadata": {"status": "200"},
        "results": [{"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340"}],
    }
    fetch_documents.save_list_response(tmp_path, "2026-08-13", data)

    path = tmp_path / "response" / "2026" / "08" / "13" / "document_list.json"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_save_list_response_overwrites_on_rerun(tmp_path: Path) -> None:
    fetch_documents.save_list_response(tmp_path, "2026-08-13", {"results": [{"docID": "OLD"}]})
    fetch_documents.save_list_response(tmp_path, "2026-08-13", {"results": [{"docID": "NEW"}]})

    path = tmp_path / "response" / "2026" / "08" / "13" / "document_list.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"results": [{"docID": "NEW"}]}


def test_save_list_response_backs_up_on_suspicious_drop(tmp_path: Path) -> None:
    # 一覧APIが一時的に200 OKのまま件数の少ないレスポンスを返すことがある
    # （2026-09-04、2026-04-16のバックフィル再実行時に実際に発生）。旧記録の半分未満に
    # 減った場合は、上書き前に旧ファイルを退避して調査できるようにする。
    old_data = {"results": [{"docID": f"S{i}"} for i in range(51)]}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", old_data)

    new_data: dict[str, Any] = {"results": []}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", new_data)

    day_dir = tmp_path / "response" / "2026" / "04" / "16"
    path = day_dir / "document_list.json"
    assert json.loads(path.read_text(encoding="utf-8")) == new_data  # 新しい内容で上書きされる

    backups = list(day_dir.glob("document_list.json.bak-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8")) == old_data  # 旧内容が退避されている


def test_save_list_response_does_not_back_up_on_small_decrease(tmp_path: Path) -> None:
    # 取下げ等による軽微な件数減少（半分未満ではない）では退避しない
    old_data = {"results": [{"docID": f"S{i}"} for i in range(51)]}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", old_data)

    new_data = {"results": [{"docID": f"S{i}"} for i in range(49)]}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", new_data)

    day_dir = tmp_path / "response" / "2026" / "04" / "16"
    assert list(day_dir.glob("document_list.json.bak-*")) == []


def test_save_list_response_does_not_back_up_on_increase(tmp_path: Path) -> None:
    old_data = {"results": [{"docID": "S1"}]}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", old_data)

    new_data = {"results": [{"docID": "S1"}, {"docID": "S2"}]}
    fetch_documents.save_list_response(tmp_path, "2026-04-16", new_data)

    day_dir = tmp_path / "response" / "2026" / "04" / "16"
    assert list(day_dir.glob("document_list.json.bak-*")) == []


# --- extract_and_gzip --------------------------------------------------------------


def make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extract_and_gzip_writes_each_file_individually_compressed(tmp_path: Path) -> None:
    zip_bytes = make_zip_bytes({
        "XBRL_TO_CSV/honbun.csv": b"a,b,c\n1,2,3\n",
        "XBRL_TO_CSV/audit.csv": b"x,y\n9,9\n",
    })
    dest_dir = tmp_path / "S100AAAA_csv"

    file_count, total_bytes = fetch_documents.extract_and_gzip(zip_bytes, dest_dir)

    assert file_count == 2
    honbun_gz = dest_dir / "XBRL_TO_CSV" / "honbun.csv.gz"
    audit_gz = dest_dir / "XBRL_TO_CSV" / "audit.csv.gz"
    assert honbun_gz.exists() and audit_gz.exists()
    assert gzip.decompress(honbun_gz.read_bytes()) == b"a,b,c\n1,2,3\n"
    assert gzip.decompress(audit_gz.read_bytes()) == b"x,y\n9,9\n"
    assert total_bytes == honbun_gz.stat().st_size + audit_gz.stat().st_size
    assert not (dest_dir.parent / (dest_dir.name + ".tmp")).exists()


def test_extract_and_gzip_strips_prefix_when_specified(tmp_path: Path) -> None:
    zip_bytes = make_zip_bytes({"XBRL_TO_CSV/honbun.csv": b"a,b,c\n1,2,3\n"})
    dest_dir = tmp_path / "S100AAAA_csv"

    file_count, _ = fetch_documents.extract_and_gzip(zip_bytes, dest_dir, strip_prefix="XBRL_TO_CSV/")

    assert file_count == 1
    flat_gz = dest_dir / "honbun.csv.gz"  # XBRL_TO_CSV/ が除去されフラットになっている
    assert flat_gz.exists()
    assert not (dest_dir / "XBRL_TO_CSV").exists()
    assert gzip.decompress(flat_gz.read_bytes()) == b"a,b,c\n1,2,3\n"


def test_extract_and_gzip_leaves_no_partial_dir_on_failure(tmp_path: Path) -> None:
    zip_bytes = make_zip_bytes({"a.csv": b"1,2,3\n"})
    dest_dir = tmp_path / "S100AAAA_csv"

    with patch("gzip.open", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            fetch_documents.extract_and_gzip(zip_bytes, dest_dir)

    assert not dest_dir.exists()
    assert not (dest_dir.parent / (dest_dir.name + ".tmp")).exists()


# --- compute_enabled_types --------------------------------------------------------


def test_compute_enabled_types_defaults_to_all_when_none_specified() -> None:
    assert fetch_documents.compute_enabled_types(False, False, False) == {1, 2, 5}


def test_compute_enabled_types_restricts_to_specified_flags() -> None:
    assert fetch_documents.compute_enabled_types(xbrl=False, pdf=True, csv=True) == {2, 5}
    assert fetch_documents.compute_enabled_types(xbrl=True, pdf=False, csv=False) == {1}


# --- download_doc_files ----------------------------------------------------------


def test_download_doc_files_skips_existing_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    doc = {"docID": "S100AAAA", "edinetCode": "E00001", "xbrlFlag": "1", "pdfFlag": "0", "csvFlag": "0"}
    dest = fetch_documents.doc_output_path(tmp_path, "2026-08-13", "E00001", "S100AAAA", 1)
    dest.mkdir(parents=True)
    (dest / "already-here.gz").write_bytes(b"x")

    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with patch("fetch_documents.fetch_document_file") as mock_fetch:
        ok = fetch_documents.download_doc_files(
            fetch_documents.EdinetHttpClient(), doc, "2026-08-13", tmp_path, "key", 0, stats, TEST_LOGGER, ALL_TYPES
        )

    assert ok is True
    mock_fetch.assert_not_called()


def test_download_doc_files_skips_types_not_in_enabled_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = make_stats()
    # 3つとも取得可能だが、csv・pdfのみ有効化（xbrlは除外）
    doc = {"docID": "S100AAAA", "edinetCode": "E00001", "xbrlFlag": "1", "pdfFlag": "1", "csvFlag": "1"}
    csv_zip = make_zip_bytes({"XBRL_TO_CSV/honbun.csv": b"a,b,c\n"})

    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with patch("fetch_documents.fetch_document_file", side_effect=[b"pdf-data", csv_zip]) as mock_fetch:
        ok = fetch_documents.download_doc_files(
            fetch_documents.EdinetHttpClient(), doc, "2026-08-13", tmp_path, "key", 0, stats, TEST_LOGGER, {2, 5}
        )

    assert ok is True
    assert mock_fetch.call_count == 2  # xbrlは呼ばれない（pdf・csvのみ）
    called_types = [call.args[2] for call in mock_fetch.call_args_list]  # (client, doc_id, type_code, ...)
    assert 1 not in called_types
    assert not (tmp_path / "2026" / "08" / "13" / "E00001" / "xbrl").exists()


def test_download_doc_files_downloads_missing_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = make_stats()
    doc = {"docID": "S100AAAA", "edinetCode": "E00001", "xbrlFlag": "1", "pdfFlag": "1", "csvFlag": "0"}
    xbrl_zip = make_zip_bytes({"XBRL/PublicDoc/a.xbrl": b"xbrl-data"})

    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with patch("fetch_documents.fetch_document_file", side_effect=[xbrl_zip, b"pdf-data"]) as mock_fetch:
        ok = fetch_documents.download_doc_files(
            fetch_documents.EdinetHttpClient(), doc, "2026-08-13", tmp_path, "key", 0, stats, TEST_LOGGER, ALL_TYPES
        )

    assert ok is True
    assert mock_fetch.call_count == 2  # xbrl + pdf
    assert stats.downloaded_count == 2  # 展開後1ファイル(xbrl) + pdf1ファイル
    xbrl_gz = tmp_path / "2026" / "08" / "13" / "E00001" / "xbrl" / "S100AAAA" / "XBRL" / "PublicDoc" / "a.xbrl.gz"
    assert gzip.decompress(xbrl_gz.read_bytes()) == b"xbrl-data"
    assert (tmp_path / "2026" / "08" / "13" / "E00001" / "pdf" / "S100AAAA.pdf").read_bytes() == b"pdf-data"


def test_download_doc_files_flattens_csv_xbrl_to_csv_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = make_stats()
    doc = {"docID": "S100AAAA", "edinetCode": "E00001", "xbrlFlag": "0", "pdfFlag": "0", "csvFlag": "1"}
    csv_zip = make_zip_bytes({"XBRL_TO_CSV/honbun.csv": b"a,b,c\n"})

    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with patch("fetch_documents.fetch_document_file", return_value=csv_zip):
        ok = fetch_documents.download_doc_files(
            fetch_documents.EdinetHttpClient(), doc, "2026-08-13", tmp_path, "key", 0, stats, TEST_LOGGER, ALL_TYPES
        )

    assert ok is True
    csv_gz = tmp_path / "2026" / "08" / "13" / "E00001" / "csv" / "S100AAAA" / "honbun.csv.gz"  # XBRL_TO_CSV/無し
    assert csv_gz.exists()
    assert not (tmp_path / "2026" / "08" / "13" / "E00001" / "csv" / "S100AAAA" / "XBRL_TO_CSV").exists()


def test_download_doc_files_returns_false_on_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = make_stats()
    doc = {"docID": "S100AAAA", "edinetCode": "E00001", "xbrlFlag": "1", "pdfFlag": "1", "csvFlag": "0"}
    xbrl_zip = make_zip_bytes({"XBRL/PublicDoc/a.xbrl": b"xbrl-data"})

    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with patch(
        "fetch_documents.fetch_document_file", side_effect=[xbrl_zip, RuntimeError("boom")]
    ):
        ok = fetch_documents.download_doc_files(
            fetch_documents.EdinetHttpClient(), doc, "2026-08-13", tmp_path, "key", 0, stats, TEST_LOGGER, ALL_TYPES
        )

    assert ok is False
    assert stats.downloaded_count == 1  # xbrl展開分だけ成功


# --- 時間予算 -----------------------------------------------------------------------


def test_run_stops_processing_when_time_budget_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    # run()自身が呼ぶtime.monotonic()だけを制御する(process_day内部のmonotonic呼び出しの
    # 影響を受けないよう、process_day自体をモックする)。run_started取得 → 1日目の
    # チェック(経過0秒、予算内) → 2日目のチェック(経過100秒、予算50秒を超過)、の順。
    monotonic_values = iter([1000.0, 1000.0, 1100.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(monotonic_values))

    def fake_process_day(
        conn: sqlite3.Connection,
        client: fetch_documents.EdinetHttpClient,
        date_str: str,
        api_key: str,
        data_dir: Path,
        delay: float,
        stats: fetch_documents.RunStats,
        logger: logging.Logger,
        log_path: str,
        enabled_types: set[int],
        etf_fund_keys: set[tuple[str, str]],
        lake: object = None,
    ) -> int:
        stats.days_processed.append(date_str)
        return 0

    client = fetch_documents.EdinetHttpClient()
    with patch("fetch_documents.process_day", side_effect=fake_process_day):
        stats = fetch_documents.run(
            conn, client, "dummy-key", datetime.date(2026, 8, 13), datetime.date(2026, 8, 15),
            delay=0, force=True, data_dir=tmp_path, logger=TEST_LOGGER, log_path="test.log",
            enabled_types=ALL_TYPES, time_budget_seconds=50,
        )

    assert stats.stopped_by_time_budget is True
    assert stats.days_remaining == 2  # 8/14・8/15が未処理で残る
    assert stats.days_processed == ["2026-08-13"]
    # 未処理日はfetch_progressが更新されない(次回実行で自動的に再試行対象になる)
    assert not fetch_documents.already_done(conn, "2026-08-14")
    assert not fetch_documents.already_done(conn, "2026-08-15")


def test_run_does_not_stop_when_within_time_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)  # 常に経過0秒

    client = fetch_documents.EdinetHttpClient()
    with patch("fetch_documents.fetch_day", return_value={"results": []}):
        stats = fetch_documents.run(
            conn, client, "dummy-key", datetime.date(2026, 8, 13), datetime.date(2026, 8, 13),
            delay=0, force=True, data_dir=tmp_path, logger=TEST_LOGGER, log_path="test.log",
            enabled_types=ALL_TYPES, time_budget_seconds=fetch_documents.DEFAULT_TIME_BUDGET_SECONDS,
        )

    assert stats.stopped_by_time_budget is False
    assert stats.days_processed == ["2026-08-13"]


def test_build_slack_message_includes_time_budget_note() -> None:
    stats = make_stats()
    stats.days_processed = ["2026-08-13"]
    stats.stopped_by_time_budget = True
    stats.days_remaining = 42

    message = fetch_documents.build_slack_message(stats, free_bytes=10 * 1024**3)

    assert "時間予算" in message
    assert "残り42日" in message


# --- run / process_day -----------------------------------------------------------


def test_run_skips_already_done_dates_unless_forced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    fetch_documents.store_progress(conn, "2026-08-13", "done", 0, None)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    client = fetch_documents.EdinetHttpClient()
    with patch("fetch_documents.fetch_day") as mock_fetch_day:
        mock_fetch_day.return_value = {"results": []}
        fetch_documents.run(
            conn, client, "dummy-key", datetime.date(2026, 8, 13), datetime.date(2026, 8, 13),
            delay=0, force=False, data_dir=tmp_path, logger=TEST_LOGGER, log_path="test.log",
            enabled_types=ALL_TYPES,
        )
        mock_fetch_day.assert_not_called()

        fetch_documents.run(
            conn, client, "dummy-key", datetime.date(2026, 8, 13), datetime.date(2026, 8, 13),
            delay=0, force=True, data_dir=tmp_path, logger=TEST_LOGGER, log_path="test.log",
            enabled_types=ALL_TYPES,
        )
        mock_fetch_day.assert_called_once()


def test_process_day_marks_done_when_all_downloads_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    data = {"results": [{"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340"}]}
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=True):
        count = fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES
        )

    assert count == 1
    assert fetch_documents.already_done(conn, "2026-08-13")
    assert stats.days_processed == ["2026-08-13"]
    assert stats.days_failed == {}

    # 一覧APIの生レスポンスも保存される（後段がEDINET APIへ再アクセスせずに済むように）
    saved = json.loads(
        (tmp_path / "response" / "2026" / "08" / "13" / "document_list.json").read_text(encoding="utf-8")
    )
    assert saved == data


def test_process_day_logs_progress_every_n_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    n_docs = fetch_documents.PROGRESS_LOG_INTERVAL_DOCS + 5  # 間隔を1回だけ跨ぐ件数
    data = {
        "results": [
            {"docID": f"S1{i:06d}", "edinetCode": "E00001", "secCode": "12340"}
            for i in range(n_docs)
        ]
    }
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=True), \
         patch.object(TEST_LOGGER, "info") as mock_info:
        fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES
        )

    progress_calls = [
        call for call in mock_info.call_args_list if "進捗" in call.args[0]
    ]
    assert len(progress_calls) == 1
    assert f"{fetch_documents.PROGRESS_LOG_INTERVAL_DOCS}/{n_docs}件" in progress_calls[0].args[0]


def test_process_day_marks_error_when_a_download_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    data = {"results": [{"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340"}]}
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=False):
        fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES
        )

    assert not fetch_documents.already_done(conn, "2026-08-13")
    assert "2026-08-13" in stats.days_failed


def test_process_day_filters_out_docs_without_seccode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    data = {
        "results": [
            {"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340"},
            {"docID": "S100BBBB", "edinetCode": "E00002", "secCode": None},
        ]
    }
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=True) as mock_dl:
        count = fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES
        )

    assert count == 1
    assert mock_dl.call_count == 1


@pytest.mark.parametrize("form_code", ["07B000", "07B001", "10B000", "10B001"])
def test_is_reit_form_code_matches_reit_forms(form_code: str) -> None:
    assert fetch_documents.is_reit_form_code(form_code) is True


@pytest.mark.parametrize("form_code", ["07A000", "082000", "09A000", "06A000", None, ""])
def test_is_reit_form_code_rejects_non_reit_forms(form_code: str | None) -> None:
    assert fetch_documents.is_reit_form_code(form_code) is False


def test_process_day_includes_reit_docs_without_seccode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REIT(投資法人)はsecCodeが常にnullだが、formCodeが'07B'/'10B'なら対象に含める。
    一方、secCodeもなく'07A'(投資信託・REITではない)のformCodeを持つ書類は除外されたままにする。"""
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    data = {
        "results": [
            {"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340", "formCode": None},
            {
                "docID": "S100CCCC",
                "edinetCode": "E24347",
                "secCode": None,
                "formCode": "07B000",
                "fundCode": "G07884",
            },
            {
                "docID": "S100DDDD",
                "edinetCode": "E12444",
                "secCode": None,
                "formCode": "07A000",
                "fundCode": "G07361",
            },
        ]
    }
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=True) as mock_dl:
        count = fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES
        )

    assert count == 2
    assert mock_dl.call_count == 2


@pytest.mark.parametrize(
    ("edinet_code", "fund_code"),
    [("E09096", "G11332"), ("E35933", "G15198")],
)
def test_is_etf_fund_matches_seed_keys(edinet_code: str, fund_code: str) -> None:
    keys = {("E09096", "G11332"), ("E35933", "G15198")}
    assert fetch_documents.is_etf_fund(edinet_code, fund_code, keys) is True


@pytest.mark.parametrize(
    ("edinet_code", "fund_code"),
    [("E09096", "G99999"), (None, "G11332"), ("E09096", None), (None, None)],
)
def test_is_etf_fund_rejects_unknown_or_missing_keys(edinet_code: str | None, fund_code: str | None) -> None:
    keys = {("E09096", "G11332")}
    assert fetch_documents.is_etf_fund(edinet_code, fund_code, keys) is False


def test_load_etf_fund_keys_reads_seed_csv(tmp_path: Path) -> None:
    seed_path = tmp_path / "edinet_etf_fund_issuers.csv"
    seed_path.write_text(
        "edinet_code,fund_code,sec_code,fund_name,note\n"
        "E09096,G11332,14760,ｉシェアーズ・コア　Ｊリート　ＥＴＦ,確認済み\n",
        encoding="utf-8",
    )
    keys = fetch_documents.load_etf_fund_keys(seed_path)
    assert keys == {("E09096", "G11332")}


def test_load_etf_fund_keys_returns_empty_set_when_missing(tmp_path: Path) -> None:
    assert fetch_documents.load_etf_fund_keys(tmp_path / "does_not_exist.csv") == set()


def test_process_day_includes_etf_docs_without_seccode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """確認済みETFはsecCodeもREITのformCodeも持たないが、(edinetCode, fundCode)が
    etf_fund_keysに含まれていれば対象に含める。一方、同じ運用会社配下でもseedに
    無いfundCode(非上場ファンド)は除外されたままにする。"""
    conn = fetch_documents.init_db(tmp_path / "index.db")
    stats = make_stats()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    data = {
        "results": [
            {"docID": "S100AAAA", "edinetCode": "E00001", "secCode": "12340", "formCode": None},
            {
                "docID": "S100EEEE",
                "edinetCode": "E09096",
                "secCode": None,
                "formCode": "07A000",
                "fundCode": "G11332",
            },
            {
                "docID": "S100FFFF",
                "edinetCode": "E09096",
                "secCode": None,
                "formCode": "07A000",
                "fundCode": "G99999",
            },
        ]
    }
    etf_fund_keys = {("E09096", "G11332")}
    with patch("fetch_documents.fetch_day", return_value=data), \
         patch("fetch_documents.download_doc_files", return_value=True) as mock_dl:
        count = fetch_documents.process_day(
            conn, fetch_documents.EdinetHttpClient(), "2026-08-13", "key", tmp_path, 0, stats,
            TEST_LOGGER, "test.log", ALL_TYPES, etf_fund_keys
        )

    assert count == 2
    assert mock_dl.call_count == 2


# --- Slack通知 ---------------------------------------------------------------


def test_format_bytes() -> None:
    assert fetch_documents.format_bytes(500 * 1024) == "0.5MB"
    assert fetch_documents.format_bytes(2 * 1024 * 1024 * 1024) == "2.0GB"


def test_build_slack_message_success() -> None:
    stats = fetch_documents.RunStats(
        start=datetime.date(2026, 8, 24), end=datetime.date(2026, 8, 26),
        days_processed=["2026-08-24", "2026-08-25", "2026-08-26"],
        downloaded_count=711, downloaded_bytes=128_400_000, rate_limit_retries=2,
    )
    message = fetch_documents.build_slack_message(stats, free_bytes=421_300_000_000)
    assert message.startswith("✅")
    assert "3日処理" in message
    assert "711件" in message
    assert "429発生: 2回" in message


def test_build_slack_message_failure_includes_error_detail() -> None:
    stats = fetch_documents.RunStats(
        start=datetime.date(2026, 8, 24), end=datetime.date(2026, 8, 26),
        days_processed=["2026-08-24", "2026-08-25", "2026-08-26"],
        days_failed={"2026-08-25": "EDINET APIエラー status=500 message=boom"},
    )
    message = fetch_documents.build_slack_message(stats, free_bytes=0)
    assert message.startswith("❌")
    assert "1/3日" in message
    assert "2026-08-25" in message
    assert "status=500" in message


def test_send_slack_notification_failure_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("fetch_documents.urllib.request.urlopen", side_effect=OSError("network down")):
        fetch_documents.send_slack_notification("https://hooks.slack.com/x", "hello", TEST_LOGGER)
    # 例外が上がらなければOK


def test_send_slack_notification_posts_json(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    captured: dict[str, Any] = {}

    def fake_urlopen(req: Any, timeout: float = 10) -> MagicMock:
        captured["url"] = req.full_url
        captured["data"] = json.loads(req.data.decode("utf-8"))
        return mock_resp

    with patch("fetch_documents.urllib.request.urlopen", side_effect=fake_urlopen):
        fetch_documents.send_slack_notification("https://hooks.slack.com/x", "hello", TEST_LOGGER)

    assert captured["url"] == "https://hooks.slack.com/x"
    assert captured["data"] == {"text": "hello", "unfurl_links": False, "unfurl_media": False}


# --- upload_report_to_s3 --------------------------------------------------------------


def test_upload_report_to_s3_returns_none_when_bucket_not_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("S3_BUCKET_NAME", raising=False)
    assert fetch_documents.upload_report_to_s3(tmp_path / "edinet_index.db", TEST_LOGGER) is None


def test_upload_report_to_s3_uploads_and_returns_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("S3_BUCKET_NAME", "ikuty-finance")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    mock_client = MagicMock()
    with patch("fetch_documents.boto3.client", return_value=mock_client) as mock_boto3_client:
        url = fetch_documents.upload_report_to_s3(tmp_path / "edinet_index.db", TEST_LOGGER)

    mock_boto3_client.assert_called_once_with("s3")
    mock_client.put_object.assert_called_once()
    call_kwargs = mock_client.put_object.call_args.kwargs
    assert call_kwargs["Bucket"] == "ikuty-finance"
    assert call_kwargs["Key"] == fetch_documents.S3_REPORT_KEY
    assert b"<html" in call_kwargs["Body"]
    assert call_kwargs["ContentType"] == "text/html; charset=utf-8"
    assert url == f"http://ikuty-finance.s3-website-ap-northeast-1.amazonaws.com/{fetch_documents.S3_REPORT_KEY}"


def test_upload_report_to_s3_returns_none_and_logs_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("S3_BUCKET_NAME", "ikuty-finance")
    with patch("fetch_documents.boto3.client", side_effect=RuntimeError("boto3 error")):
        url = fetch_documents.upload_report_to_s3(tmp_path / "edinet_index.db", TEST_LOGGER)
    assert url is None


# --- load_api_key / setup_logger -----------------------------------------------


def test_load_api_key_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDINET_API_KEY", "abc")
    assert fetch_documents.load_api_key() == "abc"


def test_load_api_key_raises_when_missing_or_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDINET_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="EDINET_API_KEY"):
        fetch_documents.load_api_key()
    monkeypatch.setenv("EDINET_API_KEY", "")
    with pytest.raises(RuntimeError):
        fetch_documents.load_api_key()


def test_setup_logger_creates_log_dir_and_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("edinet-dl")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    log_path = tmp_path / "logs" / "x.log"
    first = fetch_documents.setup_logger(str(log_path))
    n = len(first.handlers)
    assert fetch_documents.setup_logger(str(log_path)) is first
    assert log_path.parent.is_dir() and n == len(first.handlers) == 2
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


# --- run: 429 で中断 / 失敗の記録 -------------------------------------------------


def _run_with_process_day(tmp_path: Path, side_effect: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[
    sqlite3.Connection, fetch_documents.RunStats
]:
    conn = fetch_documents.init_db(tmp_path / "index.db")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    client = fetch_documents.EdinetHttpClient()
    with patch("fetch_documents.process_day", side_effect=side_effect):
        stats = fetch_documents.run(
            conn, client, "k", datetime.date(2026, 8, 13), datetime.date(2026, 8, 15),
            delay=0, force=True, data_dir=tmp_path, logger=TEST_LOGGER, log_path="t.log", enabled_types=ALL_TYPES,
        )
    return conn, stats


def test_run_aborts_remaining_days_when_rate_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake(conn: object, client: object, date_str: str, *a: object, **k: object) -> int:
        calls.append(date_str)
        raise fetch_documents.RateLimitedError("429続く")

    conn, stats = _run_with_process_day(tmp_path, fake, monkeypatch)
    assert calls == ["2026-08-13"]  # 以降の日は叩かない
    assert not fetch_documents.already_done(conn, "2026-08-14")
    assert stats.days_failed == {}


def test_run_records_failed_day_and_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(conn: object, client: object, date_str: str, *a: object, **k: object) -> int:
        if date_str == "2026-08-14":
            raise RuntimeError("boom")
        return 0

    conn, stats = _run_with_process_day(tmp_path, fake, monkeypatch)
    assert stats.days_failed == {"2026-08-14": "boom"}
    row = conn.execute("SELECT status FROM fetch_progress WHERE fileDate='2026-08-14'").fetchone()
    assert row is not None and row[0] == "error"


# --- main -----------------------------------------------------------------------


class _FakeClient:
    closed = False

    def close(self) -> None:
        _FakeClient.closed = True


@pytest.fixture
def main_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("EDINET_API_KEY", "key")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "i.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "l" / "x.log"))
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TIME_BUDGET_SECONDS", raising=False)
    monkeypatch.delenv("DAYS_WINDOW", raising=False)
    _FakeClient.closed = False
    seen: dict[str, Any] = {"slack": []}

    def fake_run(conn: object, client: object, api_key: str, start: datetime.date, end: datetime.date,
                 delay: float, force: bool, data_dir: Path, logger: logging.Logger, log_path: str,
                 enabled_types: set[int], time_budget_seconds: float, lake: object) -> fetch_documents.RunStats:
        seen.update(api_key=api_key, start=start, end=end, force=force, types=enabled_types,
                    budget=time_budget_seconds, data_dir=data_dir)
        return fetch_documents.RunStats(start=start, end=end)

    monkeypatch.setattr(fetch_documents, "force_ipv4", lambda: None)
    monkeypatch.setattr(fetch_documents, "setup_logger", lambda p: TEST_LOGGER)
    monkeypatch.setattr(fetch_documents, "EdinetHttpClient", _FakeClient)
    monkeypatch.setattr(fetch_documents, "run", fake_run)
    monkeypatch.setattr(fetch_documents, "last_complete_day_jst", lambda: datetime.date(2026, 8, 20))
    monkeypatch.setattr(fetch_documents, "upload_report_to_s3", lambda p, lg: None)
    monkeypatch.setattr(fetch_documents, "send_slack_notification",
                        lambda url, msg, lg: seen["slack"].append((url, msg)))
    return seen


def test_main_default_window_is_three_days_ending_yesterday(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    fetch_documents.main()
    assert (main_env["start"], main_env["end"]) == (datetime.date(2026, 8, 18), datetime.date(2026, 8, 20))
    assert main_env["types"] == {1, 2, 5} and main_env["api_key"] == "key" and _FakeClient.closed


def test_main_days_option_and_env_default(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_documents", "--days", "1"])
    fetch_documents.main()
    assert main_env["start"] == main_env["end"] == datetime.date(2026, 8, 20)
    monkeypatch.setenv("DAYS_WINDOW", "5")
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    fetch_documents.main()
    assert main_env["start"] == datetime.date(2026, 8, 16)


def test_main_start_and_end_date_override_days(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_documents", "--start-date", "2026-08-01", "--end-date", "2026-08-03", "--days", "9"])
    fetch_documents.main()
    assert (main_env["start"], main_env["end"]) == (datetime.date(2026, 8, 1), datetime.date(2026, 8, 3))
    monkeypatch.setattr(sys, "argv", ["fetch_documents", "--start-date", "2026-08-01"])
    fetch_documents.main()
    assert main_env["end"] == datetime.date(2026, 8, 20)  # 終了日省略は前日


def test_main_passes_force_and_type_flags(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_documents", "--force", "--csv", "--pdf"])
    fetch_documents.main()
    assert main_env["force"] is True and main_env["types"] == {2, 5}


def test_main_zero_days_without_start_date_is_an_argument_error(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch_documents", "--days", "0"])
    with pytest.raises(SystemExit) as e:
        fetch_documents.main()
    assert e.value.code == 2


def test_main_requires_api_key(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDINET_API_KEY")
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    with pytest.raises(RuntimeError, match="EDINET_API_KEY"):
        fetch_documents.main()


def test_main_closes_client_even_when_run_raises(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> fetch_documents.RunStats:
        raise RuntimeError("x")

    monkeypatch.setattr(fetch_documents, "run", boom)
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    with pytest.raises(RuntimeError):
        fetch_documents.main()
    assert _FakeClient.closed and main_env["slack"] == []


def test_main_time_budget_from_env(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIME_BUDGET_SECONDS", "123")
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    fetch_documents.main()
    assert main_env["budget"] == 123.0


def test_main_slack_message_includes_report_url(main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setattr(fetch_documents, "upload_report_to_s3", lambda p, lg: "http://b.example/r.html")
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    fetch_documents.main()
    (url, msg), = main_env["slack"]
    assert url == "https://hooks.example/x" and "edinet-dl 日次実行" in msg
    assert msg.endswith("📊 バックフィル進捗レポート: http://b.example/r.html")


def test_main_without_webhook_does_not_notify_and_tolerates_disk_error(
    main_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(path: object) -> object:
        raise OSError("x")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    monkeypatch.setattr(sys, "argv", ["fetch_documents"])
    fetch_documents.main()
    assert main_env["slack"] == []
