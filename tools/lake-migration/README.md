# lake-migration

過去分のレイクをRustFSへ移すツール（[移行計画](../../docs/lake_server_migration_plan.md)の9.1）。
移行が終わったら消す。移行元は読むだけで、書き換えない。

| もの | このツール |
|---|---|
| PDF・JSON・HTML・TIF・iXBRL | そのまま写す（キーは`raw/`以下の相対パス） |
| 一覧APIの応答と退避ファイル | `response/{yyyy}/{mm}/{dd}/{元の更新時刻}.json`にする |
| EDINETのCSV・XBRL（gz） | 書類ごとのzip（`…/{csv,xbrl}/{docID}.zip`）に作り直す。開き直して照合できたものだけ置き、できないものはgzのまま置く |
| `logs`・`*.db`・`staging`・`manifest`など | 移さない（`excluded`）。manifestの中身は目録に入る |
| どれでもないもの | 移さず、`unknown.txt`に一覧を出す |

## 使い方

必要なのはPython 3.12以上と`boto3`。`PYTHONPATH`に`common/lakestore`を足して動かす。

```bash
export PYTHONPATH=common/lakestore
# 分類して数えるだけ（接続しない）
python3 tools/lake-migration/migrate.py --source <凍結コピー> --work ~/lake-migration --dry-run
# 試しに少しだけ
python3 tools/lake-migration/migrate.py --source <凍結コピー> --work ~/lake-migration --only jpx-daily-pdf-dl --limit 100
# 本番（中断しても同じコマンドで続きから）
python3 tools/lake-migration/migrate.py --source <凍結コピー> --work ~/lake-migration
```

`LAKE_S3_ENDPOINT`・`LAKE_S3_ACCESS_KEY_ID`・`LAKE_S3_SECRET_ACCESS_KEY`が要る（6つの原本バケットと
`lake-runs`に書ける鍵。finance-infraで移行の間だけ作る）。**利用者を作る前に、その鍵で接続しない**
（RustFSが「存在しない鍵」を覚えてしまう）。

- `--work`には状態ファイル`migrate.db`、未送信の記録、`unknown.txt`・`failed.txt`を置く。
- zipは同じ入力から同じバイト列になるので、やり直しても衝突しない。`repack_failed.txt`はgzのまま置いた書類と理由。
- `failed.txt`の`conflict`は、同じキーに違う中身がもうある（並行して取り込んだ分など）。上書きしない。
- 送ったものは実行記録（`lake-runs/migrate/`）に`origin=migrated`で残り、`lake-check`の照合とdwhの目録の元になる。

## 全件の照合（`verify.py`）

移行元の1ファイルごとに、サイズとsha256が目録と同じかを確かめる。作り直したEDINETは、gzを展開した内容と
zipのメンバーを比べる。標準ライブラリだけで動く。

```bash
# ikutylake: 実行記録から一覧を書き出す
sudo docker run --rm --network host --env-file /etc/finance-lake/lake-check.env lake-check:latest export \
  | gzip > catalog-export.jsonl.gz
# 移行元のあるホスト: 上のファイルを写してから
PYTHONPATH=common/lakestore python3 tools/lake-migration/verify.py \
  --source <凍結コピー> --export catalog-export.jsonl.gz --work ~/lake-migration-verify
```

`missing`と`mismatch`が0件になれば合格。`superseded`は、同じキーを日次の取り込みが書き換えたもので、
一覧（`superseded.txt`）の中身を見て判断する。

## 並行運転の突き合わせ（段階4、`parallel.py`）

指定した期間（原本の日付）について、Mac Miniの`data/`とikutylakeの実行記録を比べる。読み取りだけ。
比べ方と結果の意味は`parallel.py`の冒頭を参照。`same`以外があれば終了コード1。

Mac Miniで、`parallel.py`と`services/lake-check/scripts/lake_check.py`を同じディレクトリに置き、
`boto3`と`lakestore`が入っている取り込みのイメージで動かす。鍵はdwh用の読み取り専用の鍵
（`finance-dwh`の`compose/.env`の`LAKE_S3_*`）を使う。

```bash
grep '^LAKE_S3_' /home/ikuty/finance-dwh/compose/.env | (umask 077; cat > /tmp/parallel-tool/env)
docker run --rm --env-file /tmp/parallel-tool/env -e PYTHONPATH=/app:/tool -e PYTHONDONTWRITEBYTECODE=1 \
  -v /tmp/parallel-tool:/tool:ro -v /home/ikuty/finance-lake/data:/data:ro \
  --entrypoint python ghcr.io/ikuty/jquants-dl:latest \
  /tool/parallel.py --data /data --from 2027-01-04 --to 2027-01-08
rm /tmp/parallel-tool/env
```

`only_mac`・`only_lake`は、2台の取り込みを動かした時刻の違いでも出る（後から動かした側にだけある日付）。

## 切り替えのときの差分（`sync.py`）

指定した期間のうち、Mac Miniにだけある原本をikutylakeへ写す（移行計画9.2の手順1）。ikutylakeに
既にあるものは、中身が違っても上書きしない。`parallel.py`と同じく、`sync.py`・`parallel.py`・
`migrate.py`・`lake_check.py`を同じディレクトリに置いて、取り込みのイメージで動かす。

1. `--dry-run`で送るものを確かめる。鍵はdwh用の読み取り専用の鍵でよい。
2. 送るときは移行用の鍵（`lake-migrate`。finance-infraの`lake_migration_s3_secret`を設定している間だけ
   ある。**切り替えが終わるまで空にしない**）を`env`に書く。

```bash
docker run --rm --env-file /tmp/parallel-tool/env -e PYTHONPATH=/app:/tool -e PYTHONDONTWRITEBYTECODE=1 \
  -v /tmp/parallel-tool:/tool:ro -v /home/ikuty/finance-lake/data:/data:ro -v /home/ikuty/lake-sync:/work \
  --entrypoint python ghcr.io/ikuty/jquants-dl:latest \
  /tool/sync.py --data /data --from 2026-12-20 --to <切り替えの日> --work /work --dry-run
```

期間は、凍結コピー（2026-12-28）より前まで少し広げる（各サービスの遡り窓で、後から増える分があるため）。
Mac Miniの取り込みのタイマーを止めてから送る。
