"""全テスト共通: 目録(manifest.py)の書き込み先を、テストごとの一時ディレクトリへ向ける。
既定(raw_dir の親/manifest)のままだと、data_dir に tmp_path を渡すテストが tmp_path の外へ書くため。"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_manifest_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path_factory.mktemp("manifest")
    monkeypatch.setenv("MANIFEST_DIR", str(path))
    return path
