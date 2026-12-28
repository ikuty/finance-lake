# データレイク専用サーバー（ikutylake）への移行計画（2026-12-28、案）

Mac Miniで動いている取り込みサービス（`services/*`）とレイクの生データを、データレイク専用
サーバーへ移す計画。保存先はRustFS（S3互換のオブジェクトストレージ）、書き込みの記録（目録）は
DuckLakeで持つ。あわせて、EDINETのzipを展開して1ファイルずつgzipにしている保存方式を見直す。

**この文書は計画（案）で、まだ何も変えていない。** 「決めること」の答えで内容を確定させてから、
段階ごとにPRを分けて進める。実機の変更・データの移動・タイマー時刻の変更は、各段階でユーザーの
OKを得てから行う（ルート`CLAUDE.md`「ユーザーのOKが要る操作」）。

## 1. 前提（現状）

### 1.1 マシン

| 役割 | ホスト | 構成 | 備考 |
|---|---|---|---|
| lake（移行先） | ikutylake（192.168.10.13） | Dell Precision 3430 SFF、Xeon E-2174G、ECC DDR4 16GB、NVMe 128GB（OS、`/` 115G）、2.5インチHDD 500GB（WD5000LPCX） | Ubuntu Server 26、Tailscale参加済み。システムファン未装着で起動時にBIOS画面で止まる（別途対応中） |
| dwh（当面そのまま） | Mac Mini（192.168.10.11） | Mac Mini 2012、Ubuntu 24.04 | 04:00〜06:00だけ通電。dwhは当面Mac Miniに残す（2026-12-25決定） |
| バックアップ | ikutybackup（192.168.10.12） | Optiplex 3060、RAID1 `/srv/backup` 442G | 移行前のレイクの凍結コピー`lake-premigration-20261228`（照合済み） |
| 電源管理 | ikutypi（192.168.10.10） | Raspberry Pi 4、powerctl | Tapoプラグで各サーバーの電源を入り切りする |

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
ikutylake ──────────────────────────┼───────────────────────────────
  systemdタイマー → docker run（各取り込みサービス）
     │ 原本を置く（PUT、検査値付き）       │ 実行ごとの書き込み記録（runs/…jsonl）
     ▼                                      ▼
  RustFS（S3 API、データはSSD）   ←──  lake-catalog（目録ジョブ、1日1回）
                                            │ DuckLakeへ取り込む
                                            ▼
                         DuckLake: カタログ=PostgreSQL（NVMe）、データ=RustFSのParquet
───────────────────────────────────────────────────────────────────
Mac Mini（dwh）: 目録をDuckLakeで読み取り専用に引く → 原本をS3 APIで取る → landing以降は今と同じ
ikutybackup   : RustFSの中身をファイルとして毎日同期＋PostgreSQLのダンプ
```

設計の考え方:

- **レイクの責務は今と同じ**（取得して生データのまま置く。解釈は後段）。DuckLakeの目録は、今の
  `ir-disclosure-dl`の目録（manifest）と同じ「何を・どこに・どの検査値で書いたか」の記録に留め、
  書類の中身から取り出した項目は持たない。
- **S3 APIだけを使う**（RustFS固有の機能に頼らない）。RustFSが合わなくなったら別のS3互換の
  実装に差し替えられる。
- **キーは今の`raw/`以下の相対パスをそのまま使う**（EDINETのCSVを除く）。移行は「パスをキーに
  写す」だけになり、dwhのglobも接頭辞を変えるだけで済む。

## 3. 取り込みジョブの実行場所と定時実行

| 項目 | 方針 |
|---|---|
| 実行方式 | 今と同じ（systemdタイマー＋`docker run --rm`、GHCRのイメージ）。Prefect等は入れない |
| 置き場所 | ikutylakeの`/home/ikuty/finance-lake`（コード・`.env`）、進捗SQLiteとログは`/var/lib/finance-lake/<サービス>/`（NVMe） |
| 常駐するもの | RustFSとPostgreSQL（docker compose、`restart: unless-stopped`）。取り込みサービスは今どおり常駐しない |
| 時刻 | 決めること D3 次第（常時稼働なら02:30開始を推奨、通電枠なら今と同じ04:01台） |
| 順番 | jpx → edinet → mufg（月曜）→ ir-disclosure → jquants → **lake-catalog（目録ジョブ）**。lake-catalogは`After=`で全サービスを待つ |
| デプロイ | 今のdeployワークフロー（GitHubホストのrunner＋Tailscale＋SSH）の宛先をikutylakeに変える。Secretsとtailnetの許可の変更はユーザーが行う |
| シャットダウン | `systemd/finance-lake-shutdown.service`はMac Mini用のまま、`After=`からレイクのサービスを外す（dwhだけを待つ）。移した後はfinance-dwh側へ移すのが自然 |

### 3.1 マシンをまたぐ順序（dwhが「今日のレイク」を待つ方法）

今は同じマシンの`After=`でdwhの変換がレイクの完了を待っている。マシンが分かれると`After=`は効かない。

- lake-catalogが最後に`lake.runs`へ「その日の実行が終わった」行を書く。
- dwhの`daily_transform`は最初に`wait_for_lake`で、その日の行があるかを30秒おきに確かめる。
  期限（例: 05:00）を過ぎたら、揃っている分だけで進め、レポートとSlackに「レイク未完了」と出す。
- lakeサーバーが常時稼働で02:30に取り込むなら、Mac Miniが起きた04:00時点で通常は揃っており、待ちは0秒。

## 4. 保存形式の見直し

| ソース | 今 | 移行後（推奨） | 理由 |
|---|---|---|---|
| EDINET CSV（type=5） | zipを展開し1ファイルずつgzip、`XBRL_TO_CSV/`を外す | **届いたzipをそのまま**`…/csv/{docID}.zip` | 原本とバイト単位で同じ。展開・圧縮・接頭辞外しの処理が無くなる |
| EDINET XBRL（type=1、今は取得していない） | 同上 | 取るようになったら同じくzipのまま | 同上 |
| EDINET PDF | そのまま | そのまま | 既に圧縮済み |
| EDINET 一覧API応答 | 同日の再実行で上書き、件数が急減したら`.bak-…`へ退避 | 取得のたびに新しいキー`response/{yyyy}/{mm}/{dd}/{取得時刻}.json`、目録で最新を指す | 上書きと退避の仕組みが要らなくなる。過去の応答も残る |
| JPXのPDF・TIF | そのまま | そのまま | 既に圧縮済み |
| ir-disclosure PDF・iXBRL | そのまま | そのまま | 原本 |
| ir-disclosure メタデータJSON（`{docid}.json`） | 1書類1ファイル（約4.5万） | **目録の行に入れ、ファイルは作らない**（移行期間は両方） | 書き手自身が作る情報で原本ではない。dwhは既に目録（manifest）から読んでいる |
| J-Quants JSON、kabu.com HTML | そのまま | そのまま（zstdにしない） | 量が小さく、圧縮しても得るものが少ない。原本そのままを優先 |

12/23の案ではJSON・HTMLのzstd圧縮を挙げていたが、置き場所がSSD上のオブジェクトストレージに
変わると小さいファイルが多いことの不利（HDDのシーク）がほぼ無くなるため、見送りを推奨する。

zipのまま保存しても、CSVのzipの中身は1〜2ファイル（実測）なので、ファイル数の減り方は小さい
（1書類あたり1〜2個 → 1個）。この変更の主な利点は、原本がそのまま残ることと処理が単純になる
ことである。

### 4.1 過去分のEDINET（gz → zipに作り直す）

過去分は届いたzipを残していない（2026-08-28に展開後削除）ため、書類ごとにgzからzipを作り直す。
作り直したzipはEDINETの原本とバイト単位では同じにならない（目録に`repacked`と記録する）。
2026-12-23に合意した手順で、壊れたzipを目録に載せない:

1. 書類のgzを1つずつ展開し、中身のsha256・サイズを記録する。
2. zipを書く（deflate。CSVは外した`XBRL_TO_CSV/`を戻し、今後届くzipと同じ中の構成にする）。
3. 書いたzipを開き直し、全メンバーを展開して1の値と照合する（メンバー数・名前・sha256・サイズ）。
4. 一致したものだけRustFSへ置き、zip自体のsha256も目録に記録する。
5. 一致しないものはgzのまま置き（キー`…/csv/{docID}/{名前}.gz`）、目録に`repack_failed`と理由を残す。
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
| `lake-runs` | `{サービス}/{yyyy}/{mm}/{dd}/{run_id}.jsonl`（実行ごとの書き込み記録。目録の元） |
| `lake-catalog` | DuckLakeのParquet（DuckLakeが管理する。手で触らない） |

- 原則として上書きしない（一覧API応答も取得ごとに別キー）。書き込みは`x-amz-checksum-sha256`
  付きのPUTで、RustFS側でも検査値を照合させる。
- RustFSは1台・1ドライブ構成になるため、ドライブ内の冗長化（イレイジャーコーディング）での
  自動修復は無い。壊れたことの検出は目録のsha256との定期照合（7章）、修復はバックアップから行う。
- 待ち受けはLANとtailnetだけ（nftablesで制限）。管理画面は外へ出さない。

## 6. DuckLakeの目録の表

カタログDBはikutylake上のPostgreSQL（NVMe）、データの置き場は`s3://lake-catalog/`。
スキーマ`lake`に次の表を置く。

| 表 | 1行の単位 | 主な列 |
|---|---|---|
| `runs` | 1サービスの1回の実行 | `run_id`・`service`・`started_at`・`finished_at`・`status`・`target_dates`・件数。lake-catalogの「その日の完了」行もここ（dwhが待つ対象） |
| `documents` | 1書類（EDINETのdocID、ir-disclosureのdocid、JPXの1日1枚、J-Quantsの1日×1エンドポイント等） | `source`・`doc_id`・`file_date`・`entity_code`（edinet_code等）・`writer_meta`（JSON。書き手が知っている情報。ir-disclosureの今のメタデータJSONの中身はここ）・`first_seen_run_id` |
| `objects` | RustFSの1オブジェクト | `bucket`・`key`・`doc_id`・`kind`（pdf/zip/json/html/tif/ixbrl/gz）・`size_bytes`・`sha256`・`fetched_at`・`run_id`・`origin`（`fetched`/`migrated`/`repacked`/`repack_failed`）・`legacy_path`（移行元のパス）・`is_latest`（一覧API応答のように同じ日に複数あるもの用） |
| `object_members` | zipの1メンバー | `bucket`・`key`・`member_path`・`size_bytes`・`sha256`。作り直したzipの照合結果の記録を兼ね、dwhがzipの中を開かずに中身の構成を知れる |
| `scrub_results` | 定期照合の1回×1オブジェクトの不一致 | `checked_at`・`bucket`・`key`・`expected_sha256`・`actual_sha256` |

書き方（推奨、決めること D4）:

- 各取り込みサービスはDuckLakeに直接書かず、実行の最後に`lake-runs`へ書き込み記録（JSONL）を置く
  だけにする（今の`manifest.py`の考え方を全サービスへ広げたもの）。依存は`boto3`だけで済む。
- 1日1回、lake-catalog（新しいサービス）が未取り込みの記録をDuckLakeへまとめて入れる。書き手が
  1つなので書き込みの競合が無く、1日1回のコミットで小さいParquetが増えすぎない。月1回程度
  `ducklake_merge_adjacent_files`等で整理する。
- 目録は`lake-runs`から作り直せる（壊れても原本と記録から復元できる）。

## 7. バックアップと照合

| 何を | どうする | 頻度 |
|---|---|---|
| RustFSの中身 | ikutybackupから`rclone sync --checksum`でS3 APIを読み、`/srv/backup/lake/<バケット>/<キー>`へ普通のファイルとして写す | 毎日（取り込みの後） |
| 目録 | PostgreSQLの`pg_dump`をikutybackupへ。`lake-runs`はRustFSの中身として一緒に写る | 毎日 |
| 定期照合 | lake-catalogが毎日一部（例: 全体の1/30）を読み、sha256を目録と照合して`scrub_results`へ。30日で一巡 | 毎日 |
| 進捗SQLite・`.env` | ikutybackupへ（`.env`は鍵を含むので権限を絞る） | 毎日 |

バックアップ側が普通のファイルなので、RustFSが使えなくなっても中身はそのまま読める（戻し方にも使う）。
USB外付けHDDへのrestic（`docs/backup_runbook.md`）は、この仕組みが動き出したら役目を終える。

## 8. finance-dwh側の変更点

`LAKE_BACKEND=fs|s3`で切り替えられるようにし、切り替えと戻しを`.env`の1行で行えるようにする。

| 箇所 | 変更 |
|---|---|
| 新規`transform/lake/`（仮） | レイクの読み口を1か所に集める。`list_documents(source, …)`（目録を引く）と`open(bucket, key)`（S3 APIで取る）。`fs`版は今のパス操作をそのまま包む |
| `load_edinet.py`の`disk_dates`等の日付判定（4本） | 目録の`documents.file_date`から得る（ディレクトリを並べない） |
| `fdw/edinet_csv_fdw.py` | `iter_csv_files`は目録の`objects`（kind=zip、未修復のgzも）から、`provenance_from_path`は目録の列から、`iter_data_rows`はzipのメンバーを開いて読む（gzの書類は今の処理） |
| ir-disclosureの3本＋`lake_ir_index.py` | 目録（manifest）の代わりに`documents.writer_meta`を読む。PDF・iXBRLはS3 APIで取る |
| JPX・mufgのloader | PDF・HTMLをS3 APIで取る（pdfplumber・PyMuPDF・BeautifulSoupには一時ファイルかバイト列で渡す） |
| dbtの4モデル（globで読むもの） | DuckDBの`httpfs`で`s3://jquants/*/*/*/daily_quotes.json`等に変える（RustFS向けのS3シークレット：エンドポイント・パス形式）。一覧API応答は目録の`is_latest`を通して読む |
| `daily_transform` | 最初に`wait_for_lake`（3.1）を足す |
| 認証 | dwh用の読み取り専用のS3鍵とPostgreSQLの読み取り専用ロールを`.env`に置く |
| compose | `/lake:ro`のマウントは切り替え後に外す（戻し用に、しばらくは残す） |

landing以降（Parquet・dbt・mart）は変えない。

## 9. 進め方（段階）

| 段階 | やること | 終わりの確認 | ユーザーのOK |
|---|---|---|---|
| 0 | 決めること（10章）を確定。データ用ディスクの用意、ファン問題の解消（無人で起動できること） | 再起動してBIOS画面で止まらない | 購入・設定 |
| 1 | ikutylakeの土台をAnsibleのplaybookで作る（11章）: Docker、RustFS、PostgreSQL、DuckLakeの初期化、バケットと鍵、nftables、バックアップ。playbookはfinance-infraへのPRで見てから、ユーザーが実行する | テスト用バケットでPUT→GET→sha256一致、ikutybackupへの同期、playbookを2回続けて流して2回目に変更が出ない | PRのマージ・実機の変更 |
| 2 | finance-lakeのコード: S3へ書く層（今のファイル書き込みも残す）、書き込み記録、lake-catalog、EDINETのzipそのまま保存。テストは模擬のS3で | CI | PRのマージ |
| 3 | 過去分の移行（9.1） | 件数・バイト数・sha256が全件一致、作り直しに失敗した一覧 | データの移動 |
| 4 | 並行運転（決めること D5）: ikutylakeでも日次取り込みを動かし、Mac Miniの結果と比べる | 同じ日の書類の集合が一致、PDFはsha256一致、CSVはzipのメンバーとgzの中身が一致 | タイマーの追加 |
| 5 | finance-dwhのコード（8章）。並行運転中に`LAKE_BACKEND=s3`で1回だけ動かし、`fs`の結果と比べる | landingの日付ごとの行数が一致、dbtのテストが通る | PRのマージ・デプロイ |
| 6 | 切り替え（9.2） | 切り替え後3日、martが毎朝更新される | 切り替え |
| 7 | 後片付け: Mac Mini上のレイクの生データを、決めた期間（D8）の後に消す。レイクのタイマーとunitを外す | 消す前にバックアップとの一致を確認 | 削除 |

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

## 10. 決めること（推奨つき）

| # | 決めること | 選択肢 | 推奨と理由 |
|---|---|---|---|
| D1 | 「DuckFS」はDuckLakeのことか | DuckLake / 別のもの | DuckLakeと解釈して書いた。違えば教えてほしい |
| D2 | データ用ディスク | A: SATA SSDを買う（500GB以上） / B: 今の500GB HDDを使う | **A**。今のHDDは通電30,410時間、ヘッドの退避回数が661,750回で定格（600,000回）を超えている。レイクは約102GB、EDINETは年約18GB増える見込み（`edinet-dl/docs/storage_capacity_estimate.md`）で、500GBあれば数年もつ。HDDは並行運転までの試し用にだけ使う。HDDで始めて、SSDが届いたら中身をコピーして切り替える進め方でよい（作り直しは要らない。コピーはRustFSとPostgreSQLを止めてから行い、マウントはplaybookの変数のUUIDを替える） |
| D3 | lakeサーバーの稼働時間 | A: 常時稼働 / B: Mac Miniと同じく朝だけ通電（powerctlで管理） | **A**。取り込みを02:30に前倒しでき、dwhが待つ仕組み（3.1）がほぼ働かずに済む。バックアップ・定期照合・Claudeからの読み取り（Mac Miniを解錠せずに済む）をいつでもできる。今はファンの件で無人起動ができず、Bは起動のたびに止まる。電気代は待機15W程度なら年4,000〜5,000円ほど（推定、未測定） |
| D4 | 目録の書き方 | A: 各サービスが実行記録を置き、目録ジョブがまとめてDuckLakeへ / B: 各サービスがDuckLakeへ直接書く | **A**。サービスの依存が`boto3`だけで済み、書き込みの競合と小さいParquetの増えすぎを避けられる。目録を記録から作り直せる |
| D5 | 並行運転 | A: 1週間、両方で取り込む / B: 並行運転せず、過去分の照合だけで切り替える | **A**。新しい書き込み経路を本物のデータで確かめられる。外部サイトへの日次のアクセスがその間2倍になるが、件数は1日分で小さく、リクエスト間隔は今のまま守る |
| D6 | ir-disclosureのメタデータJSON | A: 目録の行へ移し、ファイルは作らない / B: 今どおりファイルも置く | **A**（移行期間は両方）。約4.5万の小さいファイルが無くなり、dwhは既に目録から読んでいる |
| D7 | JSON・HTMLの圧縮（zstd） | A: しない / B: する | **A**。量が小さく、SSD上ではファイル数の不利もほぼ無い。原本そのままを優先 |
| D8 | 切り替え後、Mac Mini上のレイクを残す期間 | 2週間 / 4週間 / 消さない | **4週間**。戻し方（9.2）の前提になる。消す前にバックアップとの一致を確かめる |

D2とD3が決まれば、段階0・1に入れる。

## 11. 構成管理（Ansible）

lakeサーバーのOSより上の構成は、機材の構成用のリポジトリfinance-infra（2026-12-28作成、private）に置くAnsibleのplaybookで作る
（2026-12-28、ユーザーの意向でIaCを入れる）。lakeサーバーはこれから空の状態から作るので、手で作るのに比べて
増える手間は小さく、次のような形で役に立つ。

- 入れる内容をPRで見てから実機へ流せる（実行はユーザー）。
- NVMeやOSが壊れたとき、同じ構成へ戻せる。
- systemdのunitをテンプレートから作るので、`<user>`の置き換え忘れ（2026-09-06の事故）が起きない。
- 後でバックアップサーバー・ラズパイ・Mac Miniも同じ仕組みに足せる。

| 項目 | 方針 |
|---|---|
| 置き場所 | finance-infra（機材全体の構成。lake・バックアップ・ラズパイ、いずれMac Miniも）。CIで`ansible-lint`と`--syntax-check`を流す。秘密情報を入れない決まりはfinance-infraのCLAUDE.mdに置く |
| finance-toolsとの分担 | powerctl等のツールのコードはfinance-toolsに残す。それをラズパイ等へ入れる手順（利用者・設定ファイル・systemd）はfinance-infraのplaybookが持つ |
| 実行する場所 | ユーザーのMacかラズパイから、tailnet経由のSSHで`ansible-playbook`を流す。最初は`--check --diff`で差分を見てから本番 |
| 対象のホスト | `ikutylake`（今回）。バックアップの取り込み側の設定（rclone・pg_dumpの受け取り）だけ`ikutybackup`にも流す |
| 手作業のまま | BIOS、OSのインストール、固定IP、Tailscaleへの参加、tailnetの許可（ACL）、データ用ディスクの初回の書式化、HDD→SSDのコピー |
| 秘密情報 | リポジトリに入れない（暗号化したものも入れない）。RustFSの鍵・PostgreSQLのパスワード・各サービスの`.env`の秘密は、実行する側のリポジトリ外のファイル（例: `~/.config/finance-infra/lake.yml`、権限600）から読む。playbookにはその項目名と例だけを置く |
| 取り込みサービスのイメージ | 今どおりGitHub Actionsのdeployワークフローで入れる（Ansibleはイメージを扱わない） |

ロール（役割ごとのまとまり）の分け方:

| ロール | 中身 |
|---|---|
| `base` | 時刻帯、利用者とグループ、入れるパッケージ、nftables（LANとtailnetだけ受ける）、`smartd`（ディスクの健康の見張り） |
| `data_disk` | データ用ディスクのマウント（UUIDで指定、`nofail`）。中身には触らない |
| `docker` | Docker本体と、ログの上限 |
| `rustfs` | docker composeの定義、データ置き場、バケットと鍵、権限（サービスごとに自分のバケットだけ書ける、dwhと調査用は読み取りだけ） |
| `postgresql` | カタログ用のDB、書き手と読み手のロール、`pg_dump`の定時実行 |
| `ducklake_catalog` | DuckLakeの初期化と表の作成（何度流しても同じ結果になるSQL） |
| `lake_services` | 各サービスの`.env`（秘密は上記のファイルから）、systemdのunitとタイマー（時刻は変数。変えるときはユーザーのOKが要る）、進捗SQLiteとログの置き場、lake-catalog |
| `backup_pull` | ikutybackup側のrcloneの設定と定時実行 |

playbookの作成は段階1の最初のPR（finance-infra）として出す。

## 12. 関連

- 2026-12-23の検討（チャンネルの記録）: RustFS＋DuckLake、EDINETは今後zipのまま、過去分は照合つきで作り直す
- `services/edinet-dl/docs/file_download_design.md`（今の保存方式と、zip展開にした2026-08-28の判断）
- `services/ir-disclosure-dl/README.md`（目録、manifest）
- `docs/backup_runbook.md`（今のバックアップ）
- finance-dwh `docs/raw_landing_design.md`（dwhの取り込み）
