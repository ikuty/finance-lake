# Mac Mini初期セットアップ手順（ランブック）

Mac Mini 2012 + Ubuntu 24.04 LTSに、このリポジトリを初めてデプロイする際の手順。1回きり
（あるいは稀な再構築時）の作業であり、対象マシンは1台のみのため、Ansible等の構成管理
ツールは使わずランブックとして手順を記載する（詳細は
[deployment_design.md](../services/edinet-dl/docs/deployment_design.md)参照）。

対話的な作業（Tailscaleログイン等）を含むため、フルスクリプト化はしていない。コマンドは
コピー＆ペーストして実行することを想定している。`<user>`は実際のユーザー名に読み替える。

## 前提条件（この手順の対象外）

- Ubuntu 24.04 LTSのインストール済み。OS用SSD(`/`, 250GB)・ストレージ用HDD(`/home`, 500GB)
  の構成になっていること
- `setpci`による「AC電源復帰時にOS自動起動」の設定・systemd化は完了済み（別途設定済み）
- スマートプラグ（Tapo P110M）による日次電源スケジュールの設定は完了済み（Tapoアプリ側）。
  **電源投入 04:00:00 JST / 電源遮断 06:00:00 JST**（2026-08-27決定）。`edinet-dl.timer`の
  `OnCalendar`（04:01:30 JST、電源投入から90秒マージン）とセットで管理する。遮断までの
  約118分は、実測データ（閑散日5〜15分、決算集中日でも35〜50分程度）に対して十分な余裕を
  持たせたもの。`shutdown -h now`によりジョブ完了後は実質消費電力ゼロになるため、遮断時刻を
  詰める必要は無いという判断。稀に極端な繁忙日でこの時間内に収まらなくても、`DAYS_WINDOW`
  による遡り窓で翌日以降に自動的に再開される（Tapo側のAPI連携等は行わない。理由は
  [deployment_design.md](../services/edinet-dl/docs/deployment_design.md)参照）。
  シャットダウンは`edinet-dl.timer`単体ではなく、全サービス共通の
  `finance-lake-shutdown.timer`（後述）が担う（2026-09-06決定）

## 1. Tailscaleの導入

```
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

`tailscale up`実行時に表示されるURLをブラウザで開き、認証する（対話的作業）。以降は
Tailscale経由でSSH接続できることを確認する。

## 2. Dockerの導入

Docker公式のaptリポジトリを使う（`curl | sh`のような検証しづらいスクリプトは避ける）。

```
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# 確認
sudo docker run --rm hello-world
```

## 3. `/home`配下にディレクトリを作成し、リポジトリを配置

アプリ本体・データとも`/home`配下（HDD側）に統一する方針（CLAUDE.md参照）。`finance-lake`
はレイク層モノレポで、`services/<サービス名>/`配下に各サービスが自己完結で置かれる
（構成の詳細はルートの`CLAUDE.md`参照）。データはコードとは別に、`data/<サービス名>/`
配下にサービスごとに置く。

```
mkdir -p /home/<user>/finance-lake
cd /home/<user>/finance-lake
git clone <リポジトリのURL> .
mkdir -p data/edinet-dl
```

## 4. `.env`の作成（サービスごと）

```
cd services/edinet-dl
cp .env.example .env
# EDINET_API_KEY に取得済みのAPIキーを設定する
# DAYS_WINDOW・REQUEST_DELAY・DATA_DIR・LOG_PATHは既定値のままでよい
```

## 5. Dockerイメージの用意

初回はGitHub Actions（CI/CD）がまだ稼働していないため、ローカルでビルドする。CI/CD構築後の
2回目以降の更新は各サービスの`deployment_design.md`の手順（`docker pull ghcr.io/...`）に
切り替わる。ビルドコンテキストはリポジトリのルート（`common/lakestore`を取り込むため）。

```
cd /home/<user>/finance-lake
docker build -t edinet-dl:latest -f services/edinet-dl/docker/Dockerfile .
```

## 6. systemd unitの登録

各サービスのunitに加え、リポジトリ直下の共有unit（`finance-lake-shutdown.service`・
`.timer`、`tailscale-update.service`・`.timer`）も登録する。マシンのシャットダウンは
どのサービスのunitも行わず、この共有unitが全サービス共通で一手に引き受ける
（2026-09-06決定。詳細は`systemd/finance-lake-shutdown.service`のコメント参照）。
`tailscale-update`は電源投入直後にtailscaledを最新版へ更新する共有unit
（2026-10-26追加、詳細は`systemd/scripts/tailscale-update.sh`のコメント参照）。

```
cd /home/<user>/finance-lake/services/edinet-dl
sudo cp systemd/edinet-dl.service systemd/edinet-dl.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now edinet-dl.timer

cd /home/<user>/finance-lake
sudo cp systemd/finance-lake-shutdown.service systemd/finance-lake-shutdown.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now finance-lake-shutdown.timer

cp systemd/tailscale-update.env.example systemd/tailscale-update.env
# tailscale-update.env に、通知専用に作成したSlack Incoming Webhook URLを設定する
sudo cp systemd/tailscale-update.service systemd/tailscale-update.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tailscale-update.timer
```

`edinet-dl.service`・`edinet-dl.timer`内のパス（`/home/<user>/finance-lake/services/edinet-dl/...`
・`/home/<user>/finance-lake/data/edinet-dl`）を、実際のユーザー名に合わせて事前に
書き換えておくこと。`tailscale-update.service`内の`/home/<user>/finance-lake/...`も同様。

`finance-lake-shutdown.timer`（`OnCalendar=04:02:00 Asia/Tokyo`）は、各サービスのタイマー
より後の時刻に設定すること。これより早いと、まだ発火していないサービスのタイマーを
「実行中でない」と誤認し、待たずに即シャットダウンしてしまう。新しいサービスを追加した
場合は、`finance-lake-shutdown.service`の`After=`行にそのサービス名を追加すること。

## 7. 動作確認

```
systemctl list-timers edinet-dl.timer   # 次回実行予定時刻を確認
sudo systemctl start edinet-dl.service  # 手動で1回実行してみる
journalctl -u edinet-dl.service -f      # ログを確認（アプリ自体のログは/data/logs/edinet-dl.log）
```

## 8. 初回バックフィル（手動・1回限り）

systemdタイマーには含めない。過去10年分を対象に手動実行する（`services/edinet-dl/README.md`参照）。

```
cd /home/<user>/finance-lake/services/edinet-dl
docker run --rm --env-file .env -v "$(pwd)/../../data/edinet-dl:/data" edinet-dl:latest \
  --start-date 2016-08-13 --end-date 2026-08-25
```

3,650日 × リクエスト間隔1.2秒 ≒ 70〜80分。中断してもfetch_progressテーブルにより
未取得日だけ再開されるので、同じコマンドを再実行すれば安全に続きから再開できる。

## 9. SSH鍵認証の可用性強化（`/home`ディスク障害対策、2026-10-05実施）

`~<user>/.ssh/authorized_keys`は`/home`側HDD（`sdb`）上にある。`sshd_config`の
`AuthorizedKeysFile`が既定（ホームディレクトリ相対）のままだと、`/home`がマウント
できなくなった場合（ディスク故障・破損等）、鍵認証でのSSHログインができなくなる
（パスワード認証を無効化している場合は完全にログイン手段を失う）。これに対し、
OS用ディスク（`sda`、`/`側）にもauthorized_keysのコピーを置き、`sshd`がそちらを
優先的に参照するよう変更した。

```
# 1. rootディスク側にコピーを作成
sudo mkdir -p /etc/ssh/authorized_keys
sudo cp ~/.ssh/authorized_keys /etc/ssh/authorized_keys/<user>
sudo chown root:root /etc/ssh/authorized_keys /etc/ssh/authorized_keys/<user>
sudo chmod 755 /etc/ssh/authorized_keys
sudo chmod 644 /etc/ssh/authorized_keys/<user>

# 2. 新規の設定ファイルを追加（既存の50-cloud-init.confは直接編集しない）
echo 'AuthorizedKeysFile /etc/ssh/authorized_keys/%u .ssh/authorized_keys .ssh/authorized_keys2' | sudo tee /etc/ssh/sshd_config.d/99-authorized-keys-fallback.conf

# 3. 構文チェック → 反映
sudo sshd -t && sudo systemctl reload ssh
```

反映後は、**今のSSHセッションを切る前に別ターミナルから新規接続**して鍵認証が通ることを
必ず確認すること（設定ミスによる締め出しを防ぐため）。

`~<user>/.ssh/authorized_keys`（`/home`側）はそのまま残してよい。`sshd`は
`AuthorizedKeysFile`に列挙した全パスを候補として参照するため、2つのファイルが共存しても
問題はなく、`/etc/ssh/authorized_keys/<user>`側の設定ミス等に対する独立した予備としても
機能する。

**運用上の注意（重要）**: 今後SSH鍵を追加・ローテーションする際は、
`~<user>/.ssh/authorized_keys`と`/etc/ssh/authorized_keys/<user>`の**両方**を更新する
こと。片方のみの更新では新しい鍵と古い環境で整合しない状態が生じうる。

## 10. sshdのパスワード認証・root直接ログイン無効化（Tailscaleセキュリティ強化、2026-10-28実施）

`/etc/ssh/sshd_config.d/50-cloud-init.conf`（cloud-init由来、`600 root:root`で非`root`
ユーザからは読めない）が`PasswordAuthentication yes`を設定していたため、鍵認証に加えて
パスワード認証でもSSHログインできる状態になっていた。OpenSSHの`Include`ディレクティブは
同じキーワードについて最初に読んだ値を優先するため、上書きする新規ファイルは
`50-cloud-init.conf`より**辞書順で前**（例: `10-...`）に置く必要がある
（`9.`の`99-authorized-keys-fallback.conf`のように後ろに置いても無効化される
キーワードには効かない）。

```
echo 'PasswordAuthentication no' | sudo tee /etc/ssh/sshd_config.d/10-disable-password-auth.conf
echo 'PermitRootLogin no' | sudo tee -a /etc/ssh/sshd_config.d/10-disable-password-auth.conf
sudo sshd -t && sudo systemctl reload ssh
sudo sshd -T | grep -iE 'permitrootlogin|passwordauthentication'
```

反映後は、**今のSSHセッションを切る前に別ターミナルから新規接続**して鍵認証ログインが
通ることを必ず確認すること（`9.`と同様、設定ミスによる締め出しを防ぐため）。
