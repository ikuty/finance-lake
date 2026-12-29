"""原本の置き場所。`LAKE_BACKEND=fs`（今のファイル、既定）か`s3`（RustFS）。

キーは今の`raw/`以下の相対パスと同じ（移行計画5章）。原則として上書きしない。
"""
from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

DEFAULT_REGION = "us-east-1"


class ObjectExistsError(Exception):
    """同じキーに違う中身があり、overwriteが指定されていない。"""


@dataclass(frozen=True)
class StoredObject:
    bucket: str
    key: str
    size_bytes: int
    sha256: str  # hex


class Store(Protocol):
    def exists(self, key: str) -> bool: ...

    def get(self, key: str) -> bytes: ...

    def put(self, key: str, data: bytes, *, overwrite: bool = False) -> StoredObject: ...


class S3Client(Protocol):
    """boto3のS3クライアントのうち、ここで使う操作。"""

    def put_object(self, **kwargs: Any) -> Mapping[str, Any]: ...

    def head_object(self, **kwargs: Any) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: Any) -> Mapping[str, Any]: ...


def _check_key(key: str) -> None:
    if not key or key.startswith("/") or ".." in key.split("/"):
        raise ValueError(f"bad key: {key!r}")


class FsStore:
    """今の保存先。一時ファイル→renameで書く（各サービスのsave_atomicと同じ）。"""

    def __init__(self, root: Path, bucket: str) -> None:
        self.root = root
        self.bucket = bucket

    def _path(self, key: str) -> Path:
        _check_key(key)
        return self.root / key

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def put(self, key: str, data: bytes, *, overwrite: bool = False) -> StoredObject:
        path = self._path(key)
        if not overwrite and path.is_file() and path.read_bytes() != data:
            raise ObjectExistsError(f"{self.bucket}/{key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return StoredObject(self.bucket, key, len(data), hashlib.sha256(data).hexdigest())


class S3Store:
    """S3 APIだけを使う（RustFS固有の機能に頼らない）。"""

    def __init__(self, client: S3Client, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def _head(self, key: str) -> Mapping[str, Any] | None:
        from botocore.exceptions import ClientError

        _check_key(key)
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        except ClientError as e:
            # 403（権限なし）は「無い」とみなさず、そのまま上げる。
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return None
            raise

    def exists(self, key: str) -> bool:
        return self._head(key) is not None

    def get(self, key: str) -> bytes:
        _check_key(key)
        body: bytes = self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        return body

    def put(self, key: str, data: bytes, *, overwrite: bool = False) -> StoredObject:
        digest = hashlib.sha256(data).digest()
        checksum = base64.b64encode(digest).decode("ascii")
        stored = StoredObject(self.bucket, key, len(data), digest.hex())
        head = self._head(key)
        if head is not None and not overwrite:
            # 検査値を返さない実装では、中身を読んで比べる。
            found = head.get("ChecksumSHA256")
            if found == checksum if found else self.get(key) == data:
                return stored
            raise ObjectExistsError(f"{self.bucket}/{key}")
        # 検査値を付けて送る。合わなければサーバーが拒否する。
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ChecksumSHA256=checksum)
        written = self._head(key)
        if written is None or written.get("ContentLength") != len(data):
            raise OSError(f"put not confirmed: {self.bucket}/{key}")
        return stored


def s3_client(env: Mapping[str, str]) -> S3Client:
    """LAKE_S3_*の環境変数から作る。

    鍵をAWS_ACCESS_KEY_ID等にしないのは、本物のAWS（進捗レポートの公開）の鍵を使う
    サービスがあるため。
    """
    import boto3
    from botocore.config import Config

    # boto3の型定義（boto3-stubs）があるサービスとないサービスの両方で型が通るようにcastする。
    client: object = boto3.client(
        "s3",
        endpoint_url=env["LAKE_S3_ENDPOINT"],
        region_name=env.get("LAKE_S3_REGION", DEFAULT_REGION),
        aws_access_key_id=env["LAKE_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=env["LAKE_S3_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": "path"}, retries={"mode": "standard", "max_attempts": 5}),
    )
    return cast(S3Client, client)


def open_store(bucket: str, fs_root: Path, env: Mapping[str, str] | None = None) -> Store:
    """環境変数`LAKE_BACKEND`に応じた保存先を返す。fs_rootは今の`raw/`のディレクトリ。"""
    env = os.environ if env is None else env
    backend = env.get("LAKE_BACKEND", "fs")
    if backend == "fs":
        return FsStore(fs_root, bucket)
    if backend == "s3":
        return S3Store(s3_client(env), bucket)
    raise ValueError(f"LAKE_BACKEND must be fs or s3: {backend!r}")
