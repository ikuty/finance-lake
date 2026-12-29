"""サービスから使う入口。保存先と、`s3`のときの実行記録をまとめる。"""
from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from lakestore.runlog import RUNS_BUCKET, RunLog
from lakestore.store import FsStore, Store, open_store


class Lake:
    def __init__(self, store: Store, run: RunLog | None = None) -> None:
        self.store = store
        self.run = run
        # 実行記録を送れなかったときの理由（記録はspoolに残り、次の実行で送る）。
        self.record_error: str | None = None

    @property
    def as_is(self) -> bool:
        """今のファイル以外（S3）に置くか。原本の形を変えて保存するサービスが分岐に使う。"""
        return not isinstance(self.store, FsStore)

    def exists(self, key: str) -> bool:
        return self.store.exists(key)

    def put(
        self,
        key: str,
        data: bytes,
        *,
        source: str,
        doc_id: str,
        file_date: str,
        kind: str,
        overwrite: bool = False,
        entity_code: str | None = None,
        writer_meta: Mapping[str, Any] | None = None,
        members: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        stored = self.store.put(key, data, overwrite=overwrite)
        if self.run is not None:
            self.run.add(
                stored,
                source=source,
                doc_id=doc_id,
                file_date=file_date,
                kind=kind,
                entity_code=entity_code,
                writer_meta=writer_meta,
                members=members,
            )

    def fail(self) -> None:
        if self.run is not None:
            self.run.fail()


@contextlib.contextmanager
def open_lake(service: str, bucket: str, fs_root: Path, env: Mapping[str, str] | None = None) -> Iterator[Lake]:
    """fs_rootは今の`raw/`。`s3`のとき、記録の書きかけは`LAKE_SPOOL_DIR`（既定はfs_rootの隣の`spool/`）。"""
    env = os.environ if env is None else env
    store = open_store(bucket, fs_root, env)
    if env.get("LAKE_BACKEND", "fs") == "fs":
        yield Lake(store)
        return
    spool = Path(env.get("LAKE_SPOOL_DIR") or fs_root.parent / "spool")
    run = RunLog(service, spool, open_store(RUNS_BUCKET, fs_root, env))
    lake = Lake(store, run)
    run.__enter__()
    try:
        yield lake
    except BaseException as e:
        run.__exit__(type(e), e, e.__traceback__)
        raise
    try:
        run.__exit__(None, None, None)
    except Exception as e:
        lake.record_error = f"{type(e).__name__}: {e}"
