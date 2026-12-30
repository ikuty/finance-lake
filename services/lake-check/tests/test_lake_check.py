"""実行記録はRunLogで作る。レイクはディレクトリか、botocoreの代わりの小さな模擬で確かめる。"""

from __future__ import annotations

import datetime
import io
import json
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import lake_check
from lakestore import FsStore, RunLog
from lakestore.runlog import JST, RUNS_BUCKET

NOW = datetime.datetime(2026, 12, 28, 5, 0, tzinfo=JST)


class DirLake:
    """バケットをディレクトリにしたレイク。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def store(self, bucket: str) -> FsStore:
        return FsStore(self.root / bucket, bucket)

    def object_keys(self, bucket: str) -> Iterator[str]:
        base = self.root / bucket
        return iter(sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()))

    def run_record_keys(self) -> list[str]:
        return [k for k in self.object_keys(RUNS_BUCKET) if k.endswith(".jsonl") and not k.startswith("_")]

    def chunks(self, bucket: str, key: str) -> Iterator[bytes] | None:
        path = self.root / bucket / key
        return iter([path.read_bytes()]) if path.is_file() else None

    def put_status(self, key: str, data: bytes) -> None:
        self.store(RUNS_BUCKET).put(key, data, overwrite=True)

    def status(self) -> dict[str, Any]:
        value: dict[str, Any] = json.loads((self.root / RUNS_BUCKET / "_status/2026-12-28.json").read_text())
        return value


@pytest.fixture
def lake(tmp_path: Path) -> DirLake:
    return DirLake(tmp_path / "lake")


def write_run(lake: DirLake, tmp_path: Path, items: list[tuple[str, bytes, dict[str, Any]]]) -> None:
    with RunLog("edinet-dl", tmp_path / "spool", lake.store(RUNS_BUCKET)) as run:
        for key, data, extra in items:
            stored = lake.store("edinet").put(key, data, overwrite=True)
            fields: dict[str, Any] = {"source": "edinet", "doc_id": "D1", "file_date": "2026-12-27", "kind": "zip"}
            run.add(stored, **(fields | extra))


def load(lake: DirLake, tmp_path: Path) -> tuple[lake_check.Index, lake_check.Result]:
    result = lake_check.Result()
    return lake_check.load(lake, tmp_path / "index.db", result), result


def test_later_runs_replace_the_same_key(lake: DirLake, tmp_path: Path) -> None:
    members = [{"member_path": "a.csv", "size_bytes": 1, "sha256": "x"}]
    write_run(lake, tmp_path, [("d1.zip", b"old", {"members": members})])
    # run_idは秒までが時刻なので、順番が決まるようにキーを付け替える。
    record = next(iter((lake.root / RUNS_BUCKET).rglob("*.jsonl")))
    record.rename(record.with_name("20200101T000000-00000000.jsonl"))
    write_run(lake, tmp_path, [("d1.zip", b"new!", {"members": members})])
    index, result = load(lake, tmp_path)
    assert (result.records, result.objects) == (2, 1)
    assert index.db.execute("SELECT key, size_bytes FROM objects").fetchall() == [("d1.zip", 4)]
    assert index.db.execute("SELECT count(*) FROM members").fetchone() == (1,)


def test_export_lists_objects_and_members(lake: DirLake, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [("d1.zip", b"x", {"members": [{"member_path": "a", "size_bytes": 1, "sha256": "s"}]})])
    index, _ = load(lake, tmp_path)
    out = io.StringIO()
    lake_check.export(index, out)
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["type"] for r in rows] == ["object", "member", "end"]
    assert (rows[0]["key"], rows[0]["origin"], rows[1]["member_path"]) == ("d1.zip", "fetched", "a")


def test_scrub_visits_every_object_exactly_once_per_cycle(lake: DirLake, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [(f"d{i}.zip", b"x", {"doc_id": f"D{i}"}) for i in range(60)])
    counts = [lake_check.run(lake, 6, NOW + datetime.timedelta(days=day)).scrubbed for day in range(6)]
    assert sum(counts) == 60 and all(counts)


def test_run_reports_damage_and_writes_the_status(lake: DirLake, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [("ok.zip", b"1", {}), ("bad.zip", b"2", {}), ("gone.zip", b"3", {})])
    result = lake_check.run(lake, 1, NOW)
    assert (result.ok, result.scrubbed, result.audited) == (True, 3, False)
    assert lake.status()["status"] == "success"

    (lake.root / "edinet" / "bad.zip").write_bytes(b"broken")
    (lake.root / "edinet" / "gone.zip").unlink()
    result = lake_check.run(lake, 1, NOW)
    assert result.mismatches == ["edinet/bad.zip", "edinet/gone.zip"]
    assert (lake.status()["status"], lake.status()["mismatches"]) == ("failed", 2)


def test_audit_finds_unrecorded_and_missing_objects(lake: DirLake, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [("kept.zip", b"1", {}), ("gone.zip", b"2", {})])
    (lake.root / "edinet" / "gone.zip").unlink()
    lake.store("jquants").put("2026/x.json", b"{}")  # 記録を書く前に落ちた分
    result = lake_check.run(lake, 0, NOW, force_audit=True)
    assert (result.unrecorded, result.missing) == (["jquants/2026/x.json"], ["edinet/gone.zip"])
    message = lake_check.build_slack_message(result)
    assert "記録に無い1件" in message and "原本が無い: edinet/gone.zip" in message
    # 毎月1日は指定しなくても突き合わせる。
    assert lake_check.run(lake, 0, datetime.datetime(2027, 1, 1, 5, 0, tzinfo=JST)).audited


def test_unreadable_record_is_reported_and_others_are_read(lake: DirLake, tmp_path: Path) -> None:
    write_run(lake, tmp_path, [("d1.zip", b"x", {})])
    lake.store(RUNS_BUCKET).put("edinet-dl/2026/01/01/20260101T000000-ffffffff.jsonl", b"not json")
    result = lake_check.run(lake, 0, NOW)
    assert (result.records, result.objects, len(result.bad_records), result.ok) == (1, 1, 1, False)


class FakeS3:
    """list・get・putだけの模擬。一覧は1件ずつのページにする。"""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def get_paginator(self, _: str) -> Any:
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket: str) -> Iterator[dict[str, Any]]:  # noqa: N803
                keys = sorted(k for b, k in objects if b == Bucket)
                yield from ({"Contents": [{"Key": k}]} for k in keys)
                yield {}

        return Paginator()

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        from botocore.exceptions import ClientError

        if (Bucket, Key) not in self.objects:
            status = 403 if Key == "forbidden" else 404
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")
        data = self.objects[(Bucket, Key)]

        class Body:
            def iter_chunks(self, _: int) -> Iterator[bytes]:
                return iter([data])

        return {"Body": Body()}

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self.objects[(Bucket, Key)] = Body


def test_s3_lake() -> None:
    client = FakeS3()
    lake = lake_check.S3Lake(client)
    lake.put_status("_status/x.json", b"{}")
    client.objects[(RUNS_BUCKET, "s/2026/01/01/a.jsonl")] = b"line"
    assert lake.run_record_keys() == ["s/2026/01/01/a.jsonl"]
    chunks = lake.chunks(RUNS_BUCKET, "s/2026/01/01/a.jsonl")
    assert chunks is not None and b"".join(chunks) == b"line"
    assert lake.chunks("edinet", "none") is None
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError):  # 権限なしを「無い」にしない。
        lake.chunks("edinet", "forbidden")


def test_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    client = FakeS3()
    monkeypatch.setattr(lake_check, "s3_client", lambda env: client)
    sent: list[str] = []
    monkeypatch.setattr(lake_check, "send_slack_notification", lambda url, message: sent.append(message))
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.invalid/x")
    lake_check.main([])
    lake_check.main(["audit"])
    assert [m.splitlines()[0] for m in sent] == ["✅ lake-check 成功"] * 2
    lake_check.main(["export"])
    assert capsys.readouterr().out == '{"type": "end"}\n'
    with pytest.raises(SystemExit):
        lake_check.main(["nope"])

    client.objects[(RUNS_BUCKET, "s/2026/01/01/a.jsonl")] = b"broken"
    with pytest.raises(SystemExit):
        lake_check.main([])
    with pytest.raises(SystemExit, match="unreadable"):  # 欠けた一覧は出さない。
        lake_check.main(["export"])

    def fail(env: object) -> object:
        raise RuntimeError("secret")

    monkeypatch.setattr(lake_check, "s3_client", fail)
    with pytest.raises(RuntimeError):
        lake_check.main([])
    assert sent[-1] == "❌ lake-check 失敗 (RuntimeError)"


def test_slack_failure_is_only_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object, **__: object) -> None:
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    lake_check.send_slack_notification("https://example.invalid/x", "m")
    assert "lake_check" in sys.modules
