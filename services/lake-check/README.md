# lake-check

照合ジョブ。各取り込みサービスの実行記録（`lake-runs`）を読み、レイクの原本が記録どおりかを確かめる
（[移行計画](../../docs/lake_server_migration_plan.md)の6章・7章）。ikutylakeで1日1回、取り込みサービスの
後に動かす。外部サイトへは接続しない。データベースは使わず、記録を毎回全部読んで一時ファイルに並べる。

| すること | いつ | 失敗にするもの |
|---|---|---|
| 原本の1/30を読み直してsha256を照合する | 毎日（30日で一巡） | 中身が違う、無い |
| バケットの一覧と記録を突き合わせる | 毎月1日と`audit` | 記録に無い原本、原本の無い記録 |
| `lake-runs/_status/{日付}.json`を置く | 毎日の最後 | （dwhがこの印を待つ。`status`は`success`か`failed`） |

同じキーが複数の記録にあるときは、`run_id`が後のものを正とする。読めない記録があれば失敗にする。
失敗はSlackとjournalに出し、終了コード1。

## 実行

```bash
# リポジトリのルートで
docker build -t lake-check:latest -f services/lake-check/docker/Dockerfile .
docker run --rm --network host --env-file services/lake-check/.env lake-check:latest          # 毎日の分
docker run --rm --network host --env-file services/lake-check/.env lake-check:latest audit    # 突き合わせも今やる
docker run --rm --network host --env-file services/lake-check/.env lake-check:latest export   # 一覧を標準出力へ
```

## 必要な権限（RustFS）

原本の全バケットと`lake-runs`の読み取りと一覧、`lake-runs/_status/`への書き込み。

## 開発

```bash
pip install -r requirements.txt -r requirements-dev.txt
mypy && pytest -q --cov
```
