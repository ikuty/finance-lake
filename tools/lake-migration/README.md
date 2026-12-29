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
- 送ったものは実行記録（`lake-runs/migrate/`）に`origin=migrated`で残り、`lake-catalog`が目録へ入れる。

## 全件の照合（`verify.py`）

移行元の1ファイルごとに、サイズとsha256が目録と同じかを確かめる。作り直したEDINETは、gzを展開した内容と
zipのメンバーを比べる。標準ライブラリだけで動く。

```bash
# ikutylake: lake-catalogで取り込んだ後、目録を書き出す
sudo docker run --rm --network host --env-file /etc/finance-lake/lake-catalog.env lake-catalog:latest export \
  | gzip > catalog-export.jsonl.gz
# 移行元のあるホスト: 上のファイルを写してから
PYTHONPATH=common/lakestore python3 tools/lake-migration/verify.py \
  --source <凍結コピー> --export catalog-export.jsonl.gz --work ~/lake-migration-verify
```

`missing`と`mismatch`が0件になれば合格。`superseded`は、同じキーを日次の取り込みが書き換えたもので、
一覧（`superseded.txt`）の中身を見て判断する。

