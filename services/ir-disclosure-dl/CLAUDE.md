# ir-disclosure-dl

TDnet監視＋東証上場会社情報サービスからのPDF取得を担う`finance-lake`レイク層
モノレポ内の1サービス。レイヤ全体の方針はリポジトリルートの`CLAUDE.md`を参照。
このファイルはir-disclosure-dl固有の判断・実装状況を記す。

## 経緯・背景

- 会社予想EPSの取得を目的に、当初は企業自身のIRサイトを直接クロールする設計
  （`ir-url-retriever`によるローカルLLMでのURL推測＋`ir-disclosure-dl`による
  クロール）を実装したが、実機検証で複数の壁（LLMのハルシネーション、大手企業
  サイトのボット対策、DDG検索のCAPTCHA等）にぶつかり、2026-09-27に両サービスを
  一度白紙に戻した。
- 同日、東証上場会社情報サービス（www2.jpx.co.jp）がサービス固有の免責事項で
  「利用を制限しておりません」と明記していること、かつ決算短信・業績予想の修正の
  実体（PDF）を安定したURLで直接ホストしていることを発見。フォーム送信フローを
  実機解析し、スクリプトからの機械的アクセスでもボット判定を受けないことを確認
  した上で、この設計に作り直した（詳細は`docs/jpx_disclosure_design.md`参照）。

## 設計判断

- **TDnetはメタデータ検知専用**: TDnet自体は開示PDFの二次利用・再配布を禁止して
  いるため、開示PDFへのリンクは一切保存・取得しない。「いつ・どの銘柄が・何を
  開示したか」の検知のみに用いる。
- **PDF本体は東証上場会社情報サービスから取得**: 詳細は`docs/
  jpx_disclosure_design.md`のフォーム送信フロー解析を参照。
- **対象は普通株式発行体のみ**: `seed/edinet_common_stock_issuers.csv`
  （`sec_code`末尾が'0'の銘柄のみ、約4,695社）に限定する。
- **日付フォーマットのバグ修正済み（2026-09-27）**: TDnetのURLはハイフン無しの
  YYYYMMDD形式を要求するが、内部ではISO形式(YYYY-MM-DD)で日付を扱っている。
  `tdnet_client.fetch_list_page()`内で変換する（変換を忘れると1ページ目から
  404になり、検知件数が常に0件になる）。実機検証で発見・修正済み。
- **DNS解決失敗の即時失敗**: 存在しないドメインへのリトライは無駄なため、
  `socket.gaierror`は他のネットワークエラーと異なりリトライしない
  （`ir-url-retriever`開発時に実機で発見した教訓を移植）。
- **HTMLパースは正規表現のみ**: `beautifulsoup4`等は使わない。TDnet・東証上場
  会社情報サービスとも、対象箇所のHTML構造が固定的（クラス名・id命名規則が
  安定）なため、正規表現で十分と判断（依存を増やさない）。
- **実行状況レポートのS3公開（任意、2026-09-27有効化決定）**: `jpx-daily-pdf-dl`
  のバックフィル進捗レポートと同じ設計（`status_report.generate_report_html`で
  生成したHTMLをS3へアップロードし、公開URLをSlack通知に含める）。`S3_BUCKET_NAME`
  未設定なら丸ごとスキップされ、レイク本体はクラウドストレージを使わないという
  レイヤ全体の方針（ルート`CLAUDE.md`）は維持される。バケット・キーは
  `S3_BUCKET_NAME`環境変数（`ikuty-finance`を想定、他サービスと共有）・
  `run_daily.S3_REPORT_KEY`（`"ir-disclosure-dl/run_report.html"`固定）。
- **JPX側掲載の遅延に対する再試行設計（2026-09-29修正）**: JPX上場会社情報サービス
  への掲載はTDnetの当日開示から1日以上遅れることがある。マッチ不成立・JPXページ
  取得失敗等を即座に`pdf_downloads`へ確定記録すると、`db.pending_tdnet_events`の
  対象から外れ二度と再試行されなくなる恒久的な取得漏れバグがあった。
  `run_daily.MAX_PENDING_RETRY_DAYS`（既定7日）を超えるまでは意図的にDBへ記録
  せず、翌日以降の実行で自動再試行させるよう修正した。詳細は`docs/
  jpx_disclosure_design.md`「JPX側掲載の遅延と再試行設計」参照。
- **実行状況グリッド・遡及バックフィル90日分（2026-09-30実施）**: `status_report.py`
  にedinet-dlの`backfill_report.py`と同じ年月×日グリッドを追加。グリッドの起点は
  当初サービス稼働開始日（2026-09-27）としていたが、EDINETの実測フィリングラグ
  （`mart__jpx_edinet__disclosed_fundamentals`実データ: 有報は期末後中央値85日・
  p90=89日、半期報告書は中央値44日。2024年4月の制度改正で四半期報告書のEDINET
  提出自体が廃止されており、Q1/Q3はEDINETに一切データが無くir-disclosure-dlが
  唯一の情報源）を踏まえ、有報の空白期間を確実にカバーするため直近90日分
  （2026-07-02〜）を遡及バックフィルした。これにより`status_report.EARLIEST_DATE`
  は「実際にバックフィル済みの最古日」という、edinet-dlの`EARLIEST_DATE`と同じ
  意味に変わっている（旧名`SERVICE_START_DATE`から改名）。

- **書き込み記録（目録、manifest）（2026-12-21）**: `raw/`へ書類を書いた書き手
  （`run_daily.py`・`backfill_reit.py`・`promote_staging.py`）が、書類ごとに1行（日付・edinet_code・
  docid・書いたファイル名・メタデータJSONの中身そのまま）を`manifest/raw-YYYY-MM.jsonl`へ追記する
  （`scripts/manifest.py`）。finance-dwhの取り込み済み判定（#114）がメタデータJSON約4.5万件を
  毎回開き、HDDで1回約21分かかっていたため。レイク層の方針（解釈は後段）は変えず、目録は
  「何をどこに書いたか」の記録に留める（決算短信かREITか等の判定はfinance-dwh側）。
  `_built.json`（`manifest.py rebuild`の完了印）があるときだけfinance-dwhは目録を使い、無ければ
  従来どおり全件走査する。手作業でのファイル操作や目録対応前のコードで書いた分によるずれは
  `manifest.py verify`で検出し`rebuild`で直す（手順はREADME）。`backfill_tanshin.py`は
  ステージングへ書くだけなので追記しない（`promote_staging.py`が昇格時に追記する）。

## Mac Mini上のパス（実行基盤）

- コード・`.env`: `/home/ikuty/finance-lake/services/ir-disclosure-dl/`
- データ（進捗DB・PDF本体）: `/home/ikuty/finance-lake/data/ir-disclosure-dl/`
  （書き込み記録は同じ場所の`manifest/`）
  （コンテナには`/data`としてbind mount）
- systemd unit: `/etc/systemd/system/ir-disclosure-dl.service`・`.timer`
  （`OnCalendar=*-*-* 04:01:42 Asia/Tokyo`。mufg-corporate-actions(04:01:40)より後、
  finance-dwh-transform(04:01:45、finance-dwh側)より前に配置。当初04:01:50として
  いたが、dwh-transformより後に発火してしまう不具合に気づき2026-09-27修正した。
  2026-09-30、finance-dwh側に`cleansed__ir_disclosure__kessan_tanshin`モデルが
  追加され、`finance-dwh-transform.service`の`After=`にも`ir-disclosure-dl.service`
  が追加済み。タイマー順序は元から正しかったため、このリポジトリ側の変更は不要
  だった）
- Dockerイメージ: `ghcr.io/ikuty/ir-disclosure-dl:latest`

## 実装言語の選定理由

Python 3.12（stdlib中心、`boto3`のみ例外）。他のレイク層サービスと同じ判断
（`edinet-dl`のCLAUDE.md参照）。

## 現状（2026-09-29時点）

- Mac Miniへの実デプロイ・systemdタイマー組み込み済み。日次ジョブが稼働中。

- **ファイルの永続化**（2026-12-09）: `save_atomic`は一時ファイルへ書いた後に`fsync`してから
  名前を置き換え、親ディレクトリも`fsync`する。バックフィル（`backfill_reit.py`・
  `backfill_tanshin.py`）は、0バイトのファイルを「取得済み」とみなさず取り直す
  （`has_content`）。2026-10-11にセントラル・リート(3488)のREIT決算短信16書類のPDF・
  iXBRL・JSONが0バイトで残り、再実行（「ファイルがあればスキップ」）でも取り直されなかった
  ことへの対応（2026-12-09に手動で削除・再取得して復旧済み）。他サービス
  （edinet-dl等）の`save_atomic`は同じ書き方のまま（未対応）。

## 次にやること（未着手）

- 実運用での再試行待ち（`status_report.py`の「pending（再試行待ち）」）・
  最終`skipped`／`error`確定の発生率の観察
- **REIT（投資法人）対応**（2026-10-11 Phase 0完了・Phase 1着手、設計は
  `docs/reit_support_design.md`参照）: 対象企業seed（`edinet_common_stock_issuers.csv`）に
  不動産REIT64社を追加、`jpx_disclosure_client`の行パーサーに`id="4101_N"`
  （REITの決算短信行、通常企業は`id="1101_N"`）対応を追加、PDFに加えてiXBRL/XBRL本体
  （`tse-re-t:`タクソノミ、1口当たり指標が構造化タグとして存在する）のダウンロードを
  追加、REIT専用のワンショットバックフィル（会社詳細ページ1回取得で決算短信履歴を丸ごと
  取得、TDnet日次イベントの反復は不要）を追加する。インフラファンド7社はXBRL提出義務の
  対象外と確認済みのため対象外（別タスク）。

## 下流（finance-dwh）での利用

- 2026-09-30、finance-dwh側に`cleansed__ir_disclosure__kessan_tanshin`モデル
  （決算短信PDFのサマリー情報構造化、会社予想EPS含む）を追加した
  （finance-dwh PR #33）。このリポジトリが着地させるPDF＋メタデータJSON
  （`{docid}.json`の`disclosure_kind`・タイトル等）をそのまま参照しており、
  このリポジトリ側の変更は不要だった。詳細はfinance-dwh側の
  `transform/fdw/ir_disclosure_kessan_facts.py`のモジュールdocstring参照。
