# lake-catalog

目録ジョブ。各取り込みサービスの実行記録（`lake-runs`）をDuckLakeの表へ取り込み、原本を少しずつ読み直して
sha256を照合する（[移行計画](../../docs/lake_server_migration_plan.md)の6章・7章）。ikutylakeで1日1回、
取り込みサービスの後に動かす。外部サイトへは接続しない。

## 表（スキーマ`lake`）

| 表 | 1行の単位 |
|---|---|
| `runs` | 1サービスの1回の実行。`service='lake-catalog'`の行が、その日の取り込みの完了（dwhが待つ） |
| `documents` | 1書類（`source`・`doc_id`）。`writer_meta`はJSONの文字列 |
| `objects` | RustFSの1オブジェクト。同じ書類・種類に複数あるときは`is_latest`が最新 |
| `object_members` | zipの1メンバー |
| `scrub_results` | 定期照合の不一致（`actual_sha256`がNULLはオブジェクトが無い） |

DuckLakeには主キーや一意制約が無いので、重複しないことはこのジョブで保つ。書き手はこのジョブだけにする。

- 取り込みは約2万件ごとのトランザクション（記録の途中では切らない）。取り込み済みの記録（`runs.record_key`）は
  飛ばすので、何度流してもよく、途中で落ちても続きから入る。
- 読めない記録は飛ばしてSlackに出し、終了コード1（次の実行でもう一度読む）。
- 毎月1日に小さいParquetをまとめる（`ducklake_merge_adjacent_files`）。古いスナップショットやファイルは消さない。
- DuckDBは1.5系に固定する。目録を読む`finance-dwh`と版を揃える（上げるときは両方一緒に）。

## 実行

```bash
# リポジトリのルートで
docker build -t lake-catalog:latest -f services/lake-catalog/docker/Dockerfile .
docker run --rm --network host --env-file services/lake-catalog/.env lake-catalog:latest
```

ikutylakeでは、finance-infraの日次ジョブが取り込みサービスの後に動かす。イメージは「Deploy to ikutylake」
ワークフローで入れる。

## 必要な権限

- PostgreSQL: `ducklake_writer`（finance-infraの`postgresql`ロールが作る）
- RustFS: 全バケットの読み取りと一覧、`lake-catalog`バケットの読み書き・削除

## 開発

```bash
pip install -r requirements.txt -r requirements-dev.txt
mypy && pytest -q --cov   # 初回はDuckDBのducklake拡張をダウンロードする
```
