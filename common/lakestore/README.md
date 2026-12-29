# lakestore

レイクの原本の読み書きと、実行記録（目録の元）。全取り込みサービスで使う
（[移行計画](../../docs/lake_server_migration_plan.md)の5章・6章）。`jquants-dl`と`mufg-corporate-actions`が使っている。

## 使い方

```python
with open_lake("jquants-dl", "jquants", data_dir) as lake:   # data_dirは今のraw/
    if not lake.exists(key):
        lake.put(key, body, source="jquants", doc_id=doc_id, file_date=date, kind="json")
if lake.record_error:   # 記録を送れなかった（spoolに残り、次の実行で送る）
    ...
```

実行記録は`LAKE_BACKEND=s3`のときだけ作る（`fs`では今どおりファイルを書くだけ）。

サービスのDockerイメージは、リポジトリのルートを起点にビルドして`lakestore/`を取り込む。

## 環境変数

| 名前 | 内容 |
|---|---|
| `LAKE_BACKEND` | `fs`（既定。今のファイル）か`s3` |
| `LAKE_S3_ENDPOINT` | 例: `http://127.0.0.1:9000` |
| `LAKE_S3_REGION` | 既定`us-east-1` |
| `LAKE_SPOOL_DIR` | 実行記録の書きかけの置き場所。既定は今の`raw/`の隣の`spool/`（コンテナでは`/data/spool`） |
| `LAKE_S3_ACCESS_KEY_ID`・`LAKE_S3_SECRET_ACCESS_KEY` | サービスの書き込み鍵。自分のバケットと`lake-runs`に、読み書きと一覧（無いキーのHEADが404になるように）。`AWS_*`は本物のAWS用なので使わない |

## 決まり

- 上書きは`overwrite=True`を指定したときだけ。同じ中身の再PUTは何もせずに成功する。
- 実行記録は1件ごとにローカル（`spool_dir`、NVMe）へ書き足す。送る前に落ちた分は、次の実行の
  開始時に`status=aborted`で送る。PUTの直後、記録を書く前に落ちた場合だけは記録に残らない
  （目録ジョブの照合で拾う）。

## 置き場所の確認

`python -m lakestore.check`は、バケット`lake-check`を作ってsha256の照合を確かめ、消す
（バケットを作れる鍵で実行する）。

## 開発

```bash
pip install -r requirements.txt -r requirements-dev.txt
mypy && pytest -q --cov
```
