# データレイク専用サーバー（ikutylake）への移行計画（2026-12-28、案）

Mac Miniで動いている取り込みサービス（`services/*`）とレイクの生データを、データレイク専用
サーバーへ移す計画。保存先はRustFS（S3互換のオブジェクトストレージ）で、レイクは原本と
書き込みの記録（実行記録）だけを持つ。原本の一覧（目録）はdwhが実行記録から作る。あわせて、EDINETのzipを展開して1ファイルずつgzipにしている保存方式を見直す。

**この文書は計画（案）で、まだ何も変えていない。** 決めることは2026-12-28にほぼ決まった（10章）。
**2026-12-30の変更（D10）:** レイクは
DuckLakeを持たない（6章）。段階3まではDuckLakeの目録を使って実施済みで、切り替える順番は9.3。
段階ごとにPRを分けて進める。実機の変更・データの移動・タイマー時刻の変更は、各段階でユーザーの
OKを得てから行う（ルート`CLAUDE.md`「ユーザーのOKが要る操作」）。

この文書はレイクの中身（取り込みの実行場所、保存形式、RustFSのバケットとキー、実行記録と目録、
過去分のコピーと照合、並行運転と切り替え、dwh側の読み方の変更）だけを扱う。機材全体のこと
（ホストの構成と役割、電源の入り切り、ネットワークとtailnetの許可、バックアップの仕組み、点検と
Slack通知、Ansibleの方針）はfinance-infraの`docs/system_design.md`（以下「全体設計」）にある。
番号（D・B・Q等）は両方の文書で同じものを指す。

## 1. 前提（現状）

### 1.1 マシン

ホストの一覧（機材・IP・役割・電源）は全体設計の2章。この計画に関わるのは次の2台。

| 役割 | ホスト | この計画に関わる点 |
|---|---|---|
| lake（移行先） | ikutylake | NVMe 128GB（OS・進捗・PostgreSQL）、データ用は当面2.5インチHDD 500GB（年明けにSSDへ交換、D2）。ファン未装着で無人で起動できない（H1） |
| dwh（当面そのまま） | Mac Mini | 04:00〜06:00だけ通電。今のレイクの生データ（`/home/ikuty/finance-lake/data`）がある |

移行元にはikutybackupの凍結コピー`lake-premigration-20261228`（照合済み）を使う（9.1）。

### 1.2 取り込みサービスと保存形式

| サービス | 実行 | 保存しているもの（`data/<サービス>/raw/`配下） | 規模の目安 |
|---|---|---|---|
| `edinet-dl` | 毎日 04:01:30 | `{yyyy}/{mm}/{dd}/{edinetCode}/pdf/{docID}.pdf`、`…/csv/{docID}/{名前}.csv.gz`（zipを展開して1ファイルずつgzip）、一覧APIの応答`response/{yyyy}/{mm}/{dd}/document_list.json` | 約40GB・約68万ファイル（2026-11） |
| `jpx-daily-pdf-dl` | 毎日 04:01:00 | `detailed-daily/…/stq.pdf`、`monthly-ohlc/…/stq_monthly.pdf`、`legacy-daily/…/stq.{pdf,tif}` | 約34GB・約1万ファイル |
| `ir-disclosure-dl` | 毎日 04:01:42 | `{yyyy}/{mm}/{dd}/{edinet_code}/{docid}.pdf`＋`{docid}.json`（書き手が作るメタデータ）＋REITのiXBRL、目録`manifest/raw-YYYY-MM.jsonl` | 約21GB・約9.4万ファイル（2026-11） |
| `jquants-dl` | 毎日 04:01:43 | `{yyyy}/{mm}/{dd}/{daily_quotes,listed_master}.json` | 小 |
| `mufg-corporate-actions` | 月曜 04:01:40 | `{yyyy}/{mm}/{dd}/{bunkatu,gensi,syougou_henkou}.html` | 小 |
| `jquants-validate` | 手動のみ | `fins_summary/{date}.json`（finance-dwhの`cleansed__jquants__fin_summary`が読む） | 小 |

全体は約102GB（2026-12-28の凍結コピー）。各サービスは進捗用のSQLite（`edinet_index.db`等）を
`data/<サービス>/`に持つ。

### 1.3 finance-dwhがレイクを読んでいる箇所

dwhはMac Mini上の`/home/ikuty/finance-lake/data`を`/lake:ro`としてマウントし、ファイルパスで
直接読む。`LAKE_ROOT`を参照するのは14ファイル。

| 読み方 | 箇所 |
|---|---|
| 日付ディレクトリを並べて「未取り込みの日」を決める（`disk_dates`等） | `flows/load_edinet.py`・`load_jpx_stq.py`・`load_jpx_monthly_ohlc.py`・`load_mufg_corporate_actions.py` |
| ファイルを開いて中身を読む | 上記に加え`fdw/edinet_csv_fdw.py`（gzを開く）、`flows/load_ir_disclosure_{kessan,reit,forecast_revision}.py`、`reextract_*`の3本 |
| レイクの目録（manifest）を読む | `flows/lake_ir_index.py` |
| DuckDBのglobで直接読む（dbt） | `raw__edinet_document_index`、`cleansed__jquants__{daily_quotes,listed_master,fin_summary}` |

## 2. 全体像（移行後）

```
                 外部サイト（EDINET・JPX・TDnet・J-Quants・kabu.com）
                                   │
ikutylake（レイク: RustFSだけ）─────┼───────────────────────────────
  systemdタイマー → docker run（各取り込みサービス）
     │ 原本を置く（PUT、検査値付き）       │ 実行ごとの書き込み記録（jsonl）
     ▼                                      ▼
  RustFS（S3 API）: ソースごとのバケット  lake-runs
     ▲                                      │
     └────── lake-check（照合ジョブ、1日1回）┘ 記録を読んで原本を照合し、完了の印を置く
───────────────────────────────────────────────────────────────────
dwh（当面Mac Mini）: lake-runsから原本の一覧（目録）を作る → 原本をS3 APIで取る → landing以降は今と同じ
ikutybackup        : 週1回、RustFSの中身・dwhのlandingを取りに行く（全体設計6章）
```

設計の考え方:

- **レイクは原本と実行記録を置くだけ**にする。データベースも表形式（DuckLake）も持たない。解釈や
  「どれが最新か」の判断は、記録を読む側（dwh）がする。
- **境界は「壊れたら何から作り直せるか」**。原本と実行記録はレイク（取り直せないものがある）。
  記録から作れる一覧・表はすべてdwh。
- **dwhはレイクを読むだけ**。受け渡しは原本のキー・実行記録・完了の印の3つに限る。
- **S3 APIだけを使う**（RustFS固有の機能に頼らない）。RustFSが合わなくなったら別のS3互換の
  実装に差し替えられる。
- **キーは今の`raw/`以下の相対パスをそのまま使う**（EDINETのCSVを除く）。移行は「パスをキーに
  写す」だけになり、dwhのglobも接頭辞を変えるだけで済む。

## 3. 取り込みジョブの実行場所と定時実行

| 項目 | 方針 |
|---|---|
| 実行方式 | 今と同じ（systemdタイマー＋`docker run --rm`、GHCRのイメージ）。Prefect等は入れない |
| 置き場所 | ikutylakeの`/home/ikuty/finance-lake`（コード・`.env`）、進捗SQLiteとログは`/var/lib/finance-lake/<サービス>/`（NVMe） |
| 常駐するもの | RustFS（`restart: unless-stopped`。PostgreSQLはレイクでは使わない。6章）。取り込みサービスは今どおり常駐しない |
| 時刻 | lakeサーバーは朝だけ通電し、03:00に起動して取り込みを始め、Mac Miniの停止の後に止まる（D3・Q1）。電源の入り切りの仕組みと時刻の一覧は全体設計4章。lakeサーバー上のタイマーは、起動後すぐに取り込みが始まる時刻に置く（具体的な時刻は段階2で決める。変えるときはユーザーのOKが要る） |
| 順番 | jpx → edinet → mufg（月曜）→ ir-disclosure → jquants → **lake-check（照合ジョブ）**。lake-checkは`After=`で全サービスを待つ |
| デプロイ | 今のdeployワークフロー（GitHubホストのrunner＋Tailscale＋SSH）の宛先をikutylakeに変える。Secretsとtailnetの許可の変更はユーザーが行う。ホストの土台（Docker・RustFS・PostgreSQL・unit）は全体設計8章のAnsibleで作る |
| シャットダウン | `systemd/finance-lake-shutdown.service`はMac Mini用のまま、`After=`からレイクのサービスを外す（dwhだけを待つ）。移した後はfinance-dwh側へ移すのが自然 |

### 3.1 マシンをまたぐ順序（dwhが「今日のレイク」を待つ方法）

今は同じマシンの`After=`でdwhの変換がレイクの完了を待っている。マシンが分かれると`After=`は効かない。

- lake-checkが最後に`lake-runs/_status/{yyyy-mm-dd}.json`（その日の完了の印）を置く。
- dwhの`daily_transform`は最初に`wait_for_lake`で、その日の印があるかを30秒おきに確かめる。
  期限（例: 05:00）を過ぎたら、揃っている分だけで進め、レポートとSlackに「レイク未完了」と出す。
- lakeサーバーをMac Miniより先に起動して取り込みを始めておけば、Mac Miniが起きた04:00時点で揃っていることが多く、待ちは短い。
- lakeサーバーの停止は、Mac Miniの停止を確かめてから行う（dwhが読み終える前に止めない。全体設計4.1）。

## 4. 保存形式の見直し

| ソース | 今 | 移行後（推奨） | 理由 |
|---|---|---|---|
| EDINET CSV（type=5） | zipを展開し1ファイルずつgzip、`XBRL_TO_CSV/`を外す | **届いたzipをそのまま**`…/csv/{docID}.zip` | 原本とバイト単位で同じ。展開・圧縮・接頭辞外しの処理が無くなる |
| EDINET XBRL（type=1、今は取得していない） | 同上 | 取るようになったら同じくzipのまま | 同上 |
| EDINET PDF | そのまま | そのまま | 既に圧縮済み |
| EDINET 一覧API応答 | 同日の再実行で上書き、件数が急減したら`.bak-…`へ退避 | 取得のたびに新しいキー`response/{yyyy}/{mm}/{dd}/{取得時刻}.json`、どれが最新かは読む側が記録の取得時刻で決める | 上書きと退避の仕組みが要らなくなる。過去の応答も残る |
| JPXのPDF・TIF | そのまま | そのまま | 既に圧縮済み |
| ir-disclosure PDF・iXBRL | そのまま | そのまま | 原本 |
| ir-disclosure メタデータJSON（`{docid}.json`） | 1書類1ファイル（約4.5万） | **実行記録の`writer_meta`に入れ、ファイルは作らない**（移行期間は両方） | 書き手自身が作る情報で原本ではない。dwhは既に目録（manifest）から読んでいる |
| J-Quants JSON、kabu.com HTML | そのまま | そのまま（zstdにしない） | 量が小さく、圧縮しても得るものが少ない。原本そのままを優先 |

12/23の案ではJSON・HTMLのzstd圧縮を挙げていたが、置き場所がSSD上のオブジェクトストレージに
変わると小さいファイルが多いことの不利（HDDのシーク）がほぼ無くなるため、見送りを推奨する。

zipのまま保存しても、CSVのzipの中身は1〜2ファイル（実測）なので、ファイル数の減り方は小さい
（1書類あたり1〜2個 → 1個）。この変更の主な利点は、原本がそのまま残ることと処理が単純になる
ことである。

### 4.1 過去分のEDINET（gz → zipに作り直す）

過去分は届いたzipを残していない（2026-08-28に展開後削除）ため、書類ごとにgzからzipを作り直す。
作り直したzipはEDINETの原本とバイト単位では同じにならない（記録に`repacked`と書く）。
2026-12-23に合意した手順で、壊れたzipを記録に載せない:

1. 書類のgzを1つずつ展開し、中身のsha256・サイズを記録する。
2. zipを書く（deflate。CSVは外した`XBRL_TO_CSV/`を戻し、今後届くzipと同じ中の構成にする）。
3. 書いたzipを開き直し、全メンバーを展開して1の値と照合する（メンバー数・名前・sha256・サイズ）。
4. 一致したものだけRustFSへ置き、zip自体のsha256も記録する。
5. 一致しないものはgzのまま置き（キー`…/csv/{docID}/{名前}.gz`）、記録に`repack_failed`と書く。
   dwhはこの書類だけgzとして読む。

## 5. RustFSのバケットとキー

バケットはソースごとに分け、サービスごとに書き込める先を自分のバケットだけにする（書き込み鍵の
権限を絞るため）。dwhと調査用の鍵は読み取り専用。

| バケット | キー（`raw/`以下の今の相対パスと同じ。違いは太字） |
|---|---|
| `edinet` | `{yyyy}/{mm}/{dd}/{edinetCode}/pdf/{docID}.pdf`、`…/csv/`**`{docID}.zip`**、`response/{yyyy}/{mm}/{dd}/`**`{取得時刻}.json`** |
| `jpx-daily-pdf` | `detailed-daily/{yyyy}/{mm}/{dd}/stq.pdf`、`monthly-ohlc/{yyyy}/{mm}/stq_monthly.pdf`、`legacy-daily/{yyyy}/{mm}/{dd}/stq.{pdf,tif}` |
| `ir-disclosure` | `{yyyy}/{mm}/{dd}/{edinet_code}/{docid}.pdf`、iXBRLは今と同じファイル名で同じ場所 |
| `jquants` | `{yyyy}/{mm}/{dd}/{daily_quotes,listed_master}.json` |
| `mufg-corporate-actions` | `{yyyy}/{mm}/{dd}/{bunkatu,gensi,syougou_henkou}.html` |
| `jquants-validate` | `fins_summary/{date}.json` |
| `lake-runs` | `{サービス}/{yyyy}/{mm}/{dd}/{run_id}.jsonl`（実行ごとの書き込み記録。目録の元）、`_status/{yyyy-mm-dd}.json`（その日の完了の印） |

- 原則として上書きしない（一覧API応答も取得ごとに別キー）。書き込みは`x-amz-checksum-sha256`
  付きのPUTで、RustFS側でも検査値を照合させる。
- RustFSは1台・1ドライブ構成になるため、ドライブ内の冗長化（イレイジャーコーディング）での
  自動修復は無い。壊れたことの検出は実行記録のsha256との定期照合（7章）、修復はバックアップから行う。
- 待ち受けはLANとtailnetだけ（全体設計5章）。管理画面は外へ出さない。
- バケット・鍵・権限は全体設計8章の`rustfs`ロールで作る。鍵そのものはリポジトリに入れない。

## 6. 実行記録と目録

### 6.1 レイクが持つのは実行記録だけ

各取り込みサービスは、実行の最後に`lake-runs`へ書き込み記録（JSONL、1行1JSON）を置く。形式は
`common/lakestore/lakestore/runlog.py`。

| 行 | 主な項目 |
|---|---|
| `run`（実行ごとに1行） | `run_id`（先頭が開始時刻）・`service`・`started_at`・`finished_at`・`status`・`target_dates`・件数 |
| `object`（置いたオブジェクトごと） | `bucket`・`key`・`source`・`doc_id`・`file_date`・`entity_code`・`writer_meta`・`kind`・`size_bytes`・`sha256`・`fetched_at`・`origin`・`legacy_path`・`members`（zipの中身） |

決まり（読む側はこれに頼ってよい）:

- 記録は書き足すだけで、置いた後は変えない。
- 同じ`(bucket, key)`が複数の記録にあるときは、`run_id`が後のものが正しい。
- 読む対象は`{サービス}/{yyyy}/{mm}/{dd}/*.jsonl`。`_status/`は記録ではない。
- 項目の追加はしてよい。意味の変更と削除は`v`を上げる。

### 6.2 目録（原本の一覧）はdwhが作る

dwhは`lake-runs`を読んで、書類の一覧・オブジェクトの一覧・zipのメンバーの一覧を作る。「同じキーは
後の実行」「一覧API応答は最後に取ったもの」という選び方は、dwhのモデルに置く。置き場がDuckDBの
ファイルかDuckLakeかは、finance-dwhの設計で決める（レイクは関知しない）。DuckLakeにする場合も、
レイクとはバケットもカタログも分ける。

PostgreSQLはレイクでは要らなくなる。dwhのDuckLakeのカタログに使うかは、finance-dwhの設計で決める。

## 7. バックアップへの備えと照合

バックアップの仕組み（ikutybackupが取りに行く、rclone＋restic、週1回の時間帯、世代、凍結コピーの扱い、
容量）は全体設計6章。レイク側が用意するものと、レイク自身が行う照合をここに書く。

| 何を | レイク側で用意すること |
|---|---|
| RustFSの中身（レイクの原本） | ikutybackup用の読み取り専用のS3鍵（全バケット）。キーは書き足すだけで上書きしない（5章）ので、写しの退避フォルダがほとんど増えない |
| 実行記録 | `lake-runs`はRustFSの中身として写しに入る。目録はここから作り直せるので、レイクのデータベースのバックアップは要らない |
| 進捗SQLite・`.env` | 置き場所（`/var/lib/finance-lake/<サービス>/`・`/home/ikuty/finance-lake`）を読み取り専用の利用者で読めるようにする |
| 定期照合 | lake-checkが毎日、全部の実行記録を読み、原本の1/30を読み直してsha256を照合する（30日で一巡、lakeの通電中に行う） |
| 記録漏れの確認 | lake-checkが月1回、原本のバケットの一覧と実行記録を突き合わせ、どちらかにしか無いキーを報告する（原本を置いた直後、記録を書く前に落ちた分が見つかる） |

- 照合の不一致・記録漏れ・読めない記録は、Slackとjournalに出す（表には残さない）。
- 実行記録は目録の唯一の元になる。読めなくなった記録は、毎日の全件読みで見つけ、写しから戻す。
- RustFSは1台・1ドライブ構成のため、壊れたことは定期照合で見つけ、修復はバックアップの写しから行う。
- バックアップが週1回なので、lakeのディスクが壊れたときは最大で約1週間分が失われる。その分の多くは
  各サービスの遡り窓や取得元から取り直せる（EDINETはいつでも、JPXの詳細日次は直近13か月、TDnetは
  直近約1か月）。取り直せない時期が出る種類のデータがあるかは、段階2で確かめる。
- 過去分の移行の後、初回の全量バックアップを取って照合が済むまでは、凍結コピーを消さない（B6）。

## 8. finance-dwh側の変更点

`LAKE_BACKEND=fs|s3`で切り替えられるようにし、切り替えと戻しを`.env`の1行で行えるようにする。

| 箇所 | 変更 |
|---|---|
| 新規`transform/lake/`（仮） | レイクの読み口を1か所に集める。`list_documents(source, …)`（`lake-runs`から作った目録を引く）と`open(bucket, key)`（S3 APIで取る）。`fs`版は今のパス操作をそのまま包む |
| `load_edinet.py`の`disk_dates`等の日付判定（4本） | 目録の`documents.file_date`から得る（ディレクトリを並べない） |
| `fdw/edinet_csv_fdw.py` | `iter_csv_files`は目録の`objects`（kind=zip、未修復のgzも）から、`provenance_from_path`は目録の列から、`iter_data_rows`はzipのメンバーを開いて読む（gzの書類は今の処理） |
| ir-disclosureの3本＋`lake_ir_index.py` | 目録（manifest）の代わりに`documents.writer_meta`を読む。PDF・iXBRLはS3 APIで取る |
| JPX・mufgのloader | PDF・HTMLをS3 APIで取る（pdfplumber・PyMuPDF・BeautifulSoupには一時ファイルかバイト列で渡す） |
| dbtの4モデル（globで読むもの） | DuckDBの`httpfs`で`s3://jquants/*/*/*/daily_quotes.json`等に変える（RustFS向けのS3シークレット：エンドポイント・パス形式）。一覧API応答は、目録で最後に取ったものを選んで読む |
| `daily_transform` | 最初に`wait_for_lake`（3.1）を足す |
| 認証 | dwh用の読み取り専用のS3鍵と`lake-runs`の読み取り権限を`.env`に置く |
| compose | `/lake:ro`のマウントは切り替え後に外す（戻し用に、しばらくは残す） |

landing以降（Parquet・dbt・mart）は変えない。

## 9. 進め方（段階）

| 段階 | やること | 終わりの確認 | ユーザーのOK |
|---|---|---|---|
| 0 | 機材の準備（全体設計10章）: データ用ディスク、ファン問題の解消（無人で起動できること） | 再起動してBIOS画面で止まらない | 購入・設定 |
| 1 | ikutylakeとikutybackupの土台をAnsibleのplaybookで作る（全体設計8章）: Docker、RustFS、PostgreSQL、バケットと鍵（5章）、nftables、バックアップ。playbookはfinance-infraへのPRで見てから、ユーザーが実行する | テスト用バケットでPUT→GET→sha256一致、ikutybackupへの同期、playbookを2回続けて流して2回目に変更が出ない | PRのマージ・実機の変更 |
| 2 | finance-lakeのコード: S3へ書く層（今のファイル書き込みも残す）、書き込み記録、lake-catalog、EDINETのzipそのまま保存。テストは模擬のS3で | CI | PRのマージ |
| 3 | 過去分の移行（9.1） | 件数・バイト数・sha256が全件一致、作り直しに失敗した一覧 | データの移動 |
| 4 | 並行運転（決めること D5）: ikutylakeでも日次取り込みを動かし、Mac Miniの結果と比べる | 同じ日の書類の集合が一致、PDFはsha256一致、CSVはzipのメンバーとgzの中身が一致 | タイマーの追加 |
| 5 | finance-dwhのコード（8章）。並行運転中に`LAKE_BACKEND=s3`で1回だけ動かし、`fs`の結果と比べる | landingの日付ごとの行数が一致、dbtのテストが通る | PRのマージ・デプロイ |
| 6 | 切り替え（9.2） | 切り替え後3日、martが毎朝更新される | 切り替え |
| 7 | 後片付け: Mac Mini上のレイクの生データを、決めた期間（D8）の後に消す。レイクのタイマーとunitを外す | 消す前にバックアップとの一致を確認 | 削除 |

段階4（並行運転）の前に、9.3の(1)(2)を済ませる。

### 9.1 過去分の移し方と照合

- 移行元は**ikutybackupの凍結コピー**（照合済み）にし、Mac MiniのHDDに負荷をかけない。凍結後に
  Mac Miniへ増えた分は、切り替えの直前に差分だけMac Miniから写す。
- 移行ツール（finance-lakeに使い捨てスクリプトとして置く）は、1ファイルごとに: sha256を計算 →
  検査値付きでPUT → `HEAD`でサイズと検査値を確認 → 目録に`origin=migrated`と`legacy_path`を記録。
  EDINETのCSVは4.1の作り直しを通す。中断しても、目録にある分は飛ばして再開できる。
- 全件の照合: 移行元のファイル一覧（パス・サイズ・sha256）と目録を突き合わせ、「移行元にあって
  目録に無い」「サイズかsha256が違う」を0件にする。作り直しのEDINETはメンバー単位で照合する。
- 所要時間は、ファイル約140万件・約102GBをLANで送るため数時間〜1日規模の見込み（実測で確かめる）。
  Mac Miniの日次ジョブ（03:45〜）とは独立に動かせる。

移行元の実際の中身（2026-12-29にikutybackupで確認、約80万ファイル）と扱い:

| もの | 扱い |
|---|---|
| EDINETのXBRL（約21万ファイル。日次の取得を止める前や手動で取った分） | CSVと同じく書類ごとのzipに作り直す（D9）。zip内の階層は今の相対パスのまま |
| ir-disclosureの`manifest`・メタデータJSON | 中身を目録の`writer_meta`に入れ、JSONファイルも移す |
| 一覧APIの退避ファイル（`.bak-…`） | 過去の応答として移す |
| 進捗SQLite（`*.db`） | バケットには入れず、ikutylakeの`/var/lib/finance-lake/<サービス>/`へコピーする |
| `staging/`・`logs/`・`.lock`・直下の`finance_dwh.duckdb` | 移さない（凍結コピーに残る） |

移行ツールはikutybackupで動かす（移行元がそのディスクにある）。移行の間だけの書き込み鍵を作り、終わったら消す。
どの分類にも当てはまらないファイルは、黙って飛ばさず一覧にして報告する。

段階3は2026-12-30に完了した（当時はDuckLakeの目録に取り込んで照合した。`ok` 800,417、欠け・不一致0）。

PRは次の順: (1) lake-catalogの大量の取り込み、(2) そのまま写すツール、(3) EDINETのzipの作り直し、
(4) 全件の照合、(5) 鍵と実行の準備（finance-infra）。

### 9.2 切り替えと戻し方

切り替え（取り込みが無い昼に行う）:

1. Mac Miniの凍結後の差分をikutylakeへ移し、照合する。
2. Mac Miniのレイクのタイマーを止める（`disable`。unitとデータは残す）。
3. ikutylakeのタイマーを本番の時刻にする。
4. dwhの`.env`を`LAKE_BACKEND=s3`にし、日次ジョブの再実行で一度通す。
5. 翌朝からmartの更新と、Slackの「レイク未完了」が出ていないことを見る。

戻し方（切り替えから数日以内）:

1. dwhの`.env`を`LAKE_BACKEND=fs`に戻す（Mac Miniのレイクは切り替え時点のまま残っている）。
2. Mac Miniのレイクのタイマーを戻し、ikutylakeのタイマーを止める。
3. 抜けた日は、各サービスの遡り窓（EDINET 3日・JPX 5日・J-Quants 3日・TDnet 2日）で自動的に
   取り直される。窓を超えた場合は、ikutylakeに入った分を`fs`のパスへ書き戻すスクリプトで埋める
   （キーが今のパスと同じなので機械的に写せる。EDINETのzipはgzへ展開し直す）。

### 9.3 DuckLakeの目録から実行記録だけにする手順（D10）

原本と実行記録はそのまま使う。並行運転（段階4）の前に(1)(2)を済ませる。

1. finance-lake: `lake-catalog`を`lake-check`に置き換える（照合、記録漏れの確認、完了の印、`export`）。
   DuckDB・DuckLake・PostgreSQLへの依存を外す。`export`の出力の形は変えない（移行の照合ツールが使う）。
2. finance-infra: `lake_services`と鍵の権限を合わせる（`lake-runs/_status/`への書き込み、`lake-catalog`
   バケットへの書き込みをやめる）。全体設計の該当箇所を直す。
3. finance-dwh: `lake-runs`から目録を作る（段階5に含める）。
4. 後片付け: 使わなくなった`lake-catalog`バケットとDuckLakeのカタログDBを消す。PostgreSQLをdwhで
   使わないなら、それも外す。**消す前にユーザーに確認する。**

## 10. 決めること

### 10.1 決まったこと（2026-12-28、ユーザーの回答）

レイクの中身に関わるもの。電源・バックアップ・ネットワーク・点検・Ansible（D3・Q1〜Q5・B1〜B6・N1〜N3・
P1〜P4・M1〜M2・O1〜O4）は全体設計11.1にある。

| # | 項目 | 決定 |
|---|---|---|
| D1 | 目録の技術 | DuckLake（「DuckFS」ではない）→ D10で変更 |
| D2 | データ用ディスク | 当面は今のHDDで始める。年明けにSSDを発注し、届いたらデータをコピーして交換する（作り直しはしない） |
| D4 | 目録の書き方 | 案A: 各サービスは実行記録をRustFSに置き、目録ジョブ（lake-catalog）が1日1回DuckLakeへまとめて登録する → 前半はそのまま、後半はD10で変更 |
| D5 | 並行運転 | 年明けの営業日から1週間 |
| D6 | ir-disclosureのメタデータJSON | 案A: 実行記録（目録の行）に入れ、ファイルは作らない（移行期間は両方） |
| D7 | JSON・HTMLの圧縮 | しない |
| D8 | 切り替え後にMac Mini上のレイクを残す期間 | 4週間 |
| D9 | 過去に取ったEDINETのXBRL | 移す。書類ごとのzipに作り直す（2026-12-29、9.1） |
| D10 | 目録の持ち主 | レイクはRustFS（原本と実行記録）だけ。目録はdwhが実行記録から作り、DuckLakeはdwhで使う（2026-12-30） |

### 10.2 まだ決まっていないこと・残っている前提

| # | 項目 | 内容 |
|---|---|---|
| H2 | 照合ジョブの名前 | `lake-check`への改名を推奨（目録を持たなくなるため）。改名しない場合は`lake-catalog`のまま中身だけ替える |
| H1 | lakeサーバーの無人起動 | ファン未装着でBIOS画面に止まる（2026-12-28時点）。朝だけ通電の前提なので、並行運転（段階4）より前に解消が要る。段階1〜3は人がいるときに起動して進められる |
| — | lakeサーバー上のタイマーの時刻 | 03:00起動の後、取り込みを始める時刻（段階2で決める） |
| — | 取り直せない時期が出るデータ | バックアップが週1回のため。段階2で確かめる（7章） |

## 11. 構成管理（Ansible）

lakeサーバーのOSより上の構成は、finance-infraのAnsibleのplaybookで作る（方針・実行する場所・秘密情報の
扱い・ロールの分け方は全体設計8章）。この計画から渡すものは次のとおり。

| ロール | この計画の参照先 |
|---|---|
| `rustfs` | バケットと鍵、権限（5章） |
| `postgresql` | レイクでは使わない（6章）。dwhで使うかが決まるまで残す（9.3） |
| `lake_services` | 取り込みサービスの置き場所・順番・lake-check（3章） |
| `backup_pull` | レイク側が用意する読み取り専用の鍵（7章） |

取り込みサービスのイメージは今どおりdeployワークフローで入れる（Ansibleはイメージを扱わない）。

## 12. 関連

- finance-infraの`docs/system_design.md`（機材全体の設計。ホスト・電源・ネットワーク・バックアップ・点検・Ansible）

- 2026-12-23の検討（チャンネルの記録）: RustFS＋DuckLake（D10で変更）、EDINETは今後zipのまま、過去分は照合つきで作り直す
- `services/edinet-dl/docs/file_download_design.md`（今の保存方式と、zip展開にした2026-08-28の判断）
- `services/ir-disclosure-dl/README.md`（目録、manifest）
- `docs/backup_runbook.md`（今のバックアップ）
- finance-dwh `docs/raw_landing_design.md`（dwhの取り込み）
