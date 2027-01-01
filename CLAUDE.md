# finance-lake

個人運用の財務データ分析基盤における**レイク層のモノレポ**。外部データソースから
書類・データを取得し、生データのまま保存するサービス群を`services/`配下にまとめる。
メタデータの列展開・検索用インデックス作成、および中身の解釈（パース）はレイク層の
責務外とし、後段の別リポジトリ（ウェアハウス層・マート層・アプリ）が担う。

## リポジトリ構成

```
finance-lake/
├── services/             # サービスごとに自己完結（scripts/tests/docker/systemd/docs等）
├── common/lakestore/     # 全サービスで使う保存層（S3/ファイルの切り替え、実行記録）
├── docs/
│   ├── mac_mini_setup_runbook.md   # 実行基盤（Mac Mini）自体のセットアップ
│   ├── backup_runbook.md           # レイク生データのバックアップ手順
│   └── lake_server_migration_plan.md  # データレイク専用サーバーへの移行計画（案）
├── systemd/              # サービス共通のunit（共有シャットダウン・tailscale-update）
├── .github/workflows/    # CIはci.yml 1本（全サービス）。build-push・deployはサービスごとにpathsフィルタ
└── CLAUDE.md             # このファイル（レイヤ全体の方針）
```

サービス一覧・各サービスの詳細は[README.md](./README.md)、設計判断・実装状況は
各`services/<サービス名>/README.md`・`CLAUDE.md`を参照。

## 設計方針

- **レイク層とその後段（ウェアハウス層等）は別リポジトリ**。取得は外部APIの可用性・
  レート制限に依存し安定させたい一方、解釈ロジックは変わりやすく、変更のたびに外部へ
  再アクセスせず保存済み生データのみで再処理できることが重要なため。HTTP API/MQは
  導入せず、SQLite/ローカルファイルという共有ストレージを境界にした疎結合構成とする。
- **レイク層内のサービス同士**は変更頻度・安定性が近いため同一モノレポにまとめる。
- 依存追加は慎重に判断し、標準ライブラリで完結できるならそちらを優先する
  （over engineering回避）。Python 3.12・`mypy --strict`・`pytest`を既定とする。
  カバレッジの下限を各サービスの`pyproject.toml`（`[tool.coverage.report] fail_under`）に
  置き、下回るとCIが落ちる（2026-12-13導入）。
- **CIは`.github/workflows/ci.yml`に集約**（2026-12-13）。全サービスを毎回実行し、
  ブランチ保護の必須チェックは集約ジョブ`check`の1つだけにする（pathsフィルタで走らない
  ワークフローは必須チェックを報告できず、無関係なPRのマージが止まるため）。

## 実行基盤（共有インフラ）

- Mac Mini 2012 + Ubuntu 24.04 + Docker。OS用SSD(`/`)とストレージ用HDD(`/home`)を持ち、
  リポジトリ本体・`.env`・データは`/home`側に統一配置。データレイク本体はクラウド
  ストレージを使わない（例外: `jpx-daily-pdf-dl`のバックフィル進捗レポート、
  `ir-disclosure-dl`の実行状況レポートのみS3で公開、詳細はそれぞれ
  `services/jpx-daily-pdf-dl/docs/file_download_design.md`・
  `services/ir-disclosure-dl/docs/jpx_disclosure_design.md`）。
- スマートプラグ（Tapo P110M）で毎日定時に電源投入・遮断。各サービスの日次ジョブは
  電源ON〜OFFの時間枠内で処理を終えシャットダウンする必要がある。
- 実行方式はsystemdタイマーに統一（`OnCalendar`＋`Persistent=true`、`OnBootSec`は
  不採用）。シャットダウンは各サービスのunitでは行わず、共有unit
  `systemd/finance-lake-shutdown.service`（04:02:00）が`After=`で全サービス（`finance-dwh`側の
  `finance-dwh-transform.service`・`finance-dwh-mart-transfer.service`・`dbt-docs-gen.service`
  含む）を列挙し待機してから実行する。通電直後の04:00:30に`systemd/tailscale-update`が
  Tailscaleを更新する。
- ネットワークは外部から遮断されたLANにTailscaleを導入。開発・CIデプロイともに
  Tailscale+SSH経由。

## ブランチ戦略（2026-09-16決定）

git-flowの修正版。`main`への直接コミットは廃止。

- `main`: リリース対象のみ。`dev`: 日常の開発。`feature/*`: `dev`から派生、PRのbaseは`dev`。
- リリース時: `dev`→`release`→`main`の順にmergeしてデプロイする。

| 遷移 | マージ方式 |
|---|---|
| `feature/*` → `dev` | squash merge |
| `dev` → `release` | merge commit |
| `release` → `main` | merge commit |

GitHub上のdefault branchは`main`のまま（変更していない）。PRのbaseは都度明示的に
`dev`を指定すること（省略すると`main`向けになる）。

ブランチ保護はrulesetで行う（`protect-dev`・`protect-release`・`protect-main`）。3ブランチとも
削除・force push禁止、PR必須、必須チェックはCIの`check`ジョブ1つ。

## Claude の作業ルール（Claude Code・Claude Duet 共通、2026-12-16追加）

- **ブランチ・PR**: `dev`から`feature/*`（機能）・`fix/*`（不具合）・`docs/*`（文書）を切り、
  PRのbaseは必ず`dev`。タイトルとコミットは`種別(範囲): 内容 (#Issue番号)`の形で日本語
  （例: `fix(ir-disclosure-dl): …`、範囲はサービス名）。
- **PR本文**: 「問題・目的」「変更」「確認したこと」「本番データで確かめること」を分けて書く。
  確かめていないことを確かめたと書かない。
- **ユーザーが行うこと**: PRのマージ（squash）、`dev`→`release`→`main`の昇格、Mac Miniへの
  デプロイ（サービスごとのworkflow_dispatch）。Claudeはリリース PR の本文の下書きまで
  行ってよい。
- **ユーザーのOKが要る操作**: バックフィルの実行、seed（取得対象の一覧）の変更、レイクの
  生データの削除・移動・書き換え、systemdのタイマー時刻の変更（通電枠に収まるかの判断が
  要る）、ruleset・Secrets・リポジトリ設定の変更、新しい外部データソース・有料プランの追加。
- **外部サイトへのアクセス**: 各サービスの利用規約（個人利用限定等）とレート制限を守る。
  調査のための取得も同じ。新しい取得先を足したらREADMEの出典表記も更新する。
- **本番データでの検証は読み取りのみ**。Mac Mini（tailnet内）に届くのはMac Miniや
  tailnet上で動くセッションだけで、クラウドのセッション（Claude Duet等）は届かない。
  届かないときは、PR本文の「本番データで確かめること」に手順と期待値を書いて渡す。
- **秘密情報**: `.env`・鍵・トークンをコミットしない（PRごとにgitleaksが走る）。
  PR・Issueにも書かない。
- **このファイルの「次にやること」は、変更をマージするPRの中で更新する**（古いままだと
  次のセッションが古い前提で動くため）。

## 次にやること（2026-12-22 時点）

- 予想の修正の過去分の取り直しと昇格は完了した（2026-12-22。株式は2026-08-24以降を93社分の
  新規＋既存の会社へ219件、REITは2024-03-01以降を181社分の新規＋既存の会社へ44件。
  `manifest.py verify`は昇格の前後とも差分なし）。#70（昇格で書類単位に足す）は2026-12-22に
  デプロイ済み。12-23の日次ジョブの後に、`finance-dwh`が昇格した日付だけを再取り込みし
  ERROR・SKIPが0であること、配当予想の修正を使った予想配当利回りの件数と値を確かめる。
  `finance-dwh`は株式の配当予想の修正だけを読む（REITは対象外、finance-dwh #203）。
- `ir-disclosure-dl`の日次取得（`run_daily.process_pdf_downloads`）に不具合が残っている。
  同じ会社が同日に「決算短信」を含む題名の開示を複数出すと、先に処理したイベントが別のPDFを
  取り、本来のイベントには前日に取得済みのPDFが割り当てられ、同じPDFが2つの日付に保存される
  （2026-12-17に`finance-dwh`のdocid重複テストが失敗した原因。dwh側は#200でdocidごとに
  1行へ絞って回避済み）。取得済みの`pdf_url`を実行をまたいで除外し、題名が完全一致する開示を
  先に割り当てる修正が要る。
- `lake-catalog`は`lake-check`に置き換えた（2026-12-30、移行計画9.3の(1)）。実行記録を読んで原本を照合する
  だけで、DuckLake・PostgreSQLは使わない。残り: finance-infraの鍵と日次ジョブの変更（適用後にデプロイ）。
- データレイク専用サーバー（ikutylake）への移行（2026-12-28計画、案）: 取り込みサービスと生データを
  RustFSへ移し、EDINETのzipはそのまま保存する。**2026-12-30の変更案（D10）**: レイクは原本と
  実行記録だけを持ち、目録はdwhが実行記録から作る（DuckLakeはレイクで使わない。移行計画9.3）。計画は
  `docs/lake_server_migration_plan.md`（決めることは2026-12-28に決定済み）。機材全体（電源・
  バックアップ・ネットワーク・点検・Ansible）はfinance-infraの`docs/system_design.md`。段階1は適用済み
  （2026-12-29）。ファンは年明けになるため、段階2を先に進める。段階2のコード(1)〜(6)（#77〜#81とlake-catalog）は実装済み（実機の
  `lakestore.check`は2026-12-29に合格）。PRは次の順: (1) `common/lakestore`、
  (2) `jquants-dl`・`mufg-corporate-actions`（Dockerのビルドの起点をルートに変える）、(3) `jpx-daily-pdf-dl`、
  (4) `edinet-dl`、(5) `ir-disclosure-dl`、(6) `lake-catalog`。サービスごとの書き込み鍵（自分のバケットと
  `lake-runs`）、ikutylakeのunitとタイマー（`lake_services`ロール）はfinance-infraで行う（適用済み）。
  ikutylakeへのイメージは`deploy-ikutylake.yml`（手動実行）で入れる。
  Mac Miniへの反映（`fs`のまま）とikutylakeへのイメージの配置は2026-12-29に済んだ。
  段階3（過去分の移行）に着手した。分け方と扱いは移行計画9.1。(1)lake-catalog（#88）と(2)そのまま
  写すツール（`tools/lake-migration`）、(3)EDINETのzipの作り直し、(4)全件の照合は実装済み。
  段階5（dwhの`s3`対応）は実装・デプロイ済みで、2027-01-01に`s3`で日次フローを1回通した
  （本番はまだ`fs`）。段階4（並行運転、2027-01-04の週から）は、`tools/lake-migration/parallel.py`で
  Mac Miniとikutylakeを突き合わせる。ikutylakeの無人起動（H1）、
  03:05のタイマー、毎朝の電源の入り切りは2027-01-01に済んだ。切り替えの差分は同じ場所の`sync.py`で写す
  （実データでは未実行）。移行用の鍵`lake-migrate`は切り替えが終わるまで残す。進捗SQLiteは差分を写した後に
  Mac Miniのもので置き換える案（未確定。保存されたパスが`s3`で問題ないかは未確認）。
- マージ済みの作業ブランチ（5本、2026-09〜11）と、`services/jquants-validate`の
  調査用スクリプト（`scratch_*.py`）を整理する。

以前ここにあった項目の行き先:

- `jpx-daily-pdf-dl`のバックフィル進捗レポートの送付方法 → 2026-09-06にS3公開へ変更済み
  （`services/jpx-daily-pdf-dl/docs/file_download_design.md`）。
- ウェアハウス層・マート層 → `finance-dwh`で稼働中（martはVPSへ転送しMCPで参照）。
- 前日終値の低遅延取得 → `services/jquants-dl`として実装済み（2026-10-25、経緯は
  同サービスの`CLAUDE.md`）。
