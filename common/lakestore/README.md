# lakestore

レイクの原本の読み書きと、実行記録（目録の元）。全取り込みサービスで使う
（[移行計画](../../docs/lake_server_migration_plan.md)の5章・6章）。まだどのサービスも使っていない。

## 使い方

```python
store = open_store("jquants", data_dir)          # data_dirは今のraw/
with RunLog("jquants-dl", spool_dir, open_store("lake-runs", runs_dir)) as run:
    stored = store.put("2026/12/28/daily_quotes.json", body)
    run.add(stored, source="jquants", doc_id="2026-12-28/daily_quotes",
            file_date="2026-12-28", kind="json")
```

実行記録は`LAKE_BACKEND=s3`のときだけ使う（`fs`では今どおりファイルを書くだけ）。

## 環境変数

| 名前 | 内容 |
|---|---|
| `LAKE_BACKEND` | `fs`（既定。今のファイル）か`s3` |
| `LAKE_S3_ENDPOINT` | 例: `http://127.0.0.1:9000` |
| `LAKE_S3_REGION` | 既定`us-east-1` |
| `AWS_ACCESS_KEY_ID`・`AWS_SECRET_ACCESS_KEY` | サービスの書き込み鍵。自分のバケットと`lake-runs`に、読み書きと一覧（無いキーのHEADが404になるように） |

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
