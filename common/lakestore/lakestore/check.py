"""置き場所のS3実装が、sha256の検査値を照合するかを確かめる（移行計画9章の段階1の完了条件）。

バケット`lake-check`を作り、PUT→GET→sha256の一致と、誤った検査値のPUTが拒否されることを
確かめて、作ったオブジェクトとバケットを消す。バケットを作れる鍵（root）で実行する。
既に`lake-check`があるときは何もせずに失敗する。

    LAKE_S3_ENDPOINT=http://127.0.0.1:9000 LAKE_S3_ACCESS_KEY_ID=... LAKE_S3_SECRET_ACCESS_KEY=... \
        python -m lakestore.check
"""
from __future__ import annotations

import base64
import hashlib
import os
import sys
from typing import Any

from lakestore.store import ObjectExistsError, S3Store, s3_client

BUCKET = "lake-check"


def run(client: Any) -> list[str]:
    """失敗した項目の一覧を返す（空なら合格）。"""
    from botocore.exceptions import ClientError

    failures: list[str] = []
    # 作成は既存のバケットでも成功することがあるので、先に一覧で確かめる（最後に中身ごと消すため）。
    if BUCKET in [b["Name"] for b in client.list_buckets()["Buckets"]]:
        raise RuntimeError(f"bucket {BUCKET} already exists")
    client.create_bucket(Bucket=BUCKET)
    try:
        store = S3Store(client, BUCKET)
        data = os.urandom(1024 * 1024)
        stored = store.put("ok.bin", data)
        if hashlib.sha256(store.get("ok.bin")).hexdigest() != stored.sha256:
            failures.append("GETの中身がPUTと一致しない")
        head = client.head_object(Bucket=BUCKET, Key="ok.bin", ChecksumMode="ENABLED")
        if head.get("ChecksumSHA256") != base64.b64encode(bytes.fromhex(stored.sha256)).decode("ascii"):
            failures.append("HEADがsha256の検査値を返さない")
        try:
            store.put("ok.bin", b"different")
            failures.append("違う中身で上書きできた")
        except ObjectExistsError:
            pass
        wrong = base64.b64encode(hashlib.sha256(b"something else").digest()).decode("ascii")
        try:
            client.put_object(Bucket=BUCKET, Key="bad.bin", Body=b"data", ChecksumSHA256=wrong)
            failures.append("誤った検査値のPUTが拒否されない")
        except ClientError:
            pass
    finally:
        for item in client.list_objects_v2(Bucket=BUCKET).get("Contents", []):
            client.delete_object(Bucket=BUCKET, Key=item["Key"])
        client.delete_bucket(Bucket=BUCKET)
    return failures


def main() -> None:
    failures = run(s3_client(os.environ))
    for failure in failures:
        print(f"NG: {failure}")
    if failures:
        sys.exit(1)
    print("OK: PUT/GETのsha256一致、検査値の照合、上書きの拒否")


if __name__ == "__main__":
    main()
