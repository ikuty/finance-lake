"""1回の実行の書き込み記録（JSONL）。lake-catalogがこれをDuckLakeの表へ取り込む。

書くたびにローカル（spool）へ追記してfsyncし、終了時に`lake-runs`バケットへ置く。途中で落ちた
実行の記録はspoolに残り、次の実行の開始時に`status=aborted`として置く。

形式は1行1JSON。`type`は`run`（最後の1行）か`object`。
キーは`{service}/{yyyy}/{mm}/{dd}/{run_id}.jsonl`（日付は開始日、JST）。
"""
from __future__ import annotations

import datetime
import fcntl
import json
import logging
import os
import secrets
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from lakestore.store import Store, StoredObject

RECORD_VERSION = 1
RUNS_BUCKET = "lake-runs"
ORIGINS = ("fetched", "migrated", "repacked", "repack_failed")
JST = datetime.timezone(datetime.timedelta(hours=9))


def _now() -> datetime.datetime:
    return datetime.datetime.now(JST).replace(microsecond=0)


def _dumps(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"


def _run_key(service: str, run_id: str) -> str:
    return f"{service}/{run_id[0:4]}/{run_id[4:6]}/{run_id[6:8]}/{run_id}.jsonl"


def _run_record(
    service: str,
    run_id: str,
    status: str,
    finished_at: datetime.datetime | None,
    target_dates: Sequence[str],
    object_count: int,
) -> dict[str, Any]:
    started = datetime.datetime.strptime(run_id[:15], "%Y%m%dT%H%M%S").replace(tzinfo=JST)
    return {
        "v": RECORD_VERSION,
        "type": "run",
        "run_id": run_id,
        "service": service,
        "started_at": started.isoformat(),
        "finished_at": finished_at.isoformat() if finished_at else None,
        "status": status,
        "target_dates": sorted(target_dates),
        "object_count": object_count,
    }


class RunLog:
    """使い方: `with RunLog(...) as run:`の中で`store.put`のたびに`run.add`を呼ぶ。

    例外で抜けたら`status=failed`、そうでなければ`success`（`fail()`を呼んだら`failed`）。
    """

    def __init__(self, service: str, spool_dir: Path, runs_store: Store, *, sync_each: bool = True) -> None:
        """sync_each=Falseは1件ごとのfsyncを省く（過去分の移行のように、やり直せる大量の書き込み用）。"""
        self.sync_each = sync_each
        self.service = service
        self.spool_dir = spool_dir / service
        self.runs_store = runs_store
        self.run_id = f"{_now():%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
        self.target_dates: set[str] = set()
        self.object_count = 0
        self._failed = False
        self._path = self.spool_dir / f"{self.run_id}.jsonl"
        self._file: IO[str] | None = None

    def __enter__(self) -> RunLog:
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.flush_leftovers()
        except Exception:
            # 前の分が送れなくても、今回の取得は止めない（spoolに残る）。
            logging.getLogger(__name__).exception("leftover run records not uploaded")
        self._file = open(self._path, "x", encoding="utf-8")
        # 実行中の印。flush_leftoversはロックを取れないファイルに触らない。
        fcntl.flock(self._file.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        status = "failed" if exc_type is not None or self._failed else "success"
        record = _run_record(self.service, self.run_id, status, _now(), list(self.target_dates), self.object_count)
        self._write(record)
        assert self._file is not None
        try:
            # 送れなければspoolに残り、次の実行で送る。
            self._upload(self._path)
        finally:
            self._file.close()
            self._file = None

    def fail(self) -> None:
        self._failed = True

    def add(
        self,
        stored: StoredObject,
        *,
        source: str,
        doc_id: str,
        file_date: str,
        kind: str,
        entity_code: str | None = None,
        writer_meta: Mapping[str, Any] | None = None,
        members: Iterable[Mapping[str, Any]] | None = None,
        origin: str = "fetched",
        legacy_path: str | None = None,
        fetched_at: datetime.datetime | None = None,
    ) -> None:
        """RustFSに置いた1オブジェクトを記録する。membersはzipの中身（member_path・size_bytes・sha256）。"""
        if origin not in ORIGINS:
            raise ValueError(f"bad origin: {origin!r}")
        self._write(
            {
                "v": RECORD_VERSION,
                "type": "object",
                "run_id": self.run_id,
                "source": source,
                "doc_id": doc_id,
                "file_date": file_date,
                "entity_code": entity_code,
                "writer_meta": None if writer_meta is None else dict(writer_meta),
                "bucket": stored.bucket,
                "key": stored.key,
                "kind": kind,
                "size_bytes": stored.size_bytes,
                "sha256": stored.sha256,
                "fetched_at": (fetched_at or _now()).isoformat(),
                "origin": origin,
                "legacy_path": legacy_path,
                "members": None if members is None else [dict(m) for m in members],
            }
        )
        self.target_dates.add(file_date)
        self.object_count += 1

    def _write(self, record: Mapping[str, Any]) -> None:
        if self._file is None:
            raise RuntimeError("RunLog is used outside its with block")
        self._file.write(_dumps(record))
        self._file.flush()
        if self.sync_each:
            os.fsync(self._file.fileno())

    def _upload(self, path: Path) -> None:
        self.runs_store.put(_run_key(self.service, path.stem), path.read_bytes(), overwrite=True)
        path.unlink()

    def flush_leftovers(self) -> None:
        """前の実行が残した記録を置く。書きかけの最後の行は捨てる。"""
        for path in sorted(self.spool_dir.glob("*.jsonl")):
            with open(path, "r+", encoding="utf-8") as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                records = []
                for line in f.read().splitlines():
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        break
                if not any(r["type"] == "run" for r in records):
                    objects = [r for r in records if r["type"] == "object"]
                    records.append(
                        _run_record(
                            self.service,
                            path.stem,
                            "aborted",
                            None,
                            list({r["file_date"] for r in objects}),
                            len(objects),
                        )
                    )
                f.seek(0)
                f.truncate()
                f.write("".join(_dumps(r) for r in records))
                f.flush()
                self._upload(path)
