# ローカル常駐ワーカー運用ガイド（`garden worker` + macOS `launchd`）

このガイドでは、ローカル Mac にインストールされた CLI エージェント（Claude Code / Antigravity CLI / Codex / Gemini CLI）を使って、GitHub Issue への `garden:ready` ラベル付与を検知し、実装・検証・PR 作成・PR 監視（CI 失敗・コンフリクト・レビュー指摘の自動修正）までを半自動・全自動で回す手順をまとめます。

最終マージは常に人が行います（`garden worker` / `garden work` / `garden pr-watch` は自動マージを実行しません）。

手元の機械に依存せずクラウドで動かす手順は [クラウドワーカー運用ガイド](worker-cloud.md)、設計は [ワーカーのクラウド実行設計書](../design/cloud-worker.md) にあります。クラウドで動かし、Mac からは起床通知だけを送るなら、このガイドの plist は使わず `garden loop register` で登録します（[同ガイド §3.4](worker-cloud.md#34-pr-の世話を分け定期起動を登録する)）。

---

## 1. ラベル運用ルール

| ラベル | 役割 |
| --- | --- |
| `garden:ready` | ワーカーの着手対象。最後にこのラベルを付けた人が、対象リポジトリの Write / Maintain / Admin 権限者か、`--trusted-reviewer` で明示指定された人である Issue のみ対象になります。ボットアカウントが付けた場合はどちらの経路でも対象外です。リポジトリ権限は候補収集時と各 Issue の起動直前（キャッシュなしで再取得）の 2 回確認します。この再取得は権限による経路だけに当てはまり、`--trusted-reviewer` で明示指定された人は権限を照会せずに認めるため、Write 権限を外しても明示指定は取り消されません（取り消すには `--trusted-reviewer` から外します） |
| `garden:priority:high` / `garden:priority:middle` / `garden:priority:low` | 着手優先度の 3 段階。`high`（旧 `garden:priority` も同等） → `middle` → ラベルなし → `low` の順に着手します（同一優先度内は作成日時・番号昇順。複数の優先度ラベルが同時に付いた場合は高い側を採用します） |
| `garden:paused` | 一時停止。候補収集時および各 Issue の起動直前に再確認し、付いている Issue の新規着手をスキップします（すでに実行中の処理は中断しません） |
| `garden:running` | 実行中ロック。`garden work` 開始時に付与され、終了時に解除されます |
| `garden:needs-human` | 仕様判断・ガード違反・上限到達などで人対応待ち。付いている間は再着手しません |
| `garden:harvest-ready` | 結実通知済み。これだけでは着手を止めません。成功時は `garden:ready` が外れるため、両方が付いている Issue は反映がブロックされた（再試行のため `garden:ready` を残した）か、人が再着手を依頼したものとして扱います |
| `garden:pr-ready` | `garden pr-watch` が CI 緑・コンフリクトなし・未解決指摘ゼロ・GitHub マージ可能を確認した PR に付与します（指摘を直して push したときは、対応した会話に返信して resolve します） |

既存 PR の判定: 同じリポジトリの open PR が GitHub 上でその Issue にリンクしている（`closingIssuesReferences`）か、PR 本文にクローズキーワード（`Fixes #N`・`Closes owner/repo#N`・同リポジトリの Issue URL）で書かれている場合は「PR あり」として着手しません。本文の判定は既定ブランチ以外を向く PR（GitHub はリンクを作らない）にも適用します。重複作業を避けるための意図的な規則です。

失敗時の保留: `garden work` が例外で失敗した Issue や、反映ゲートで PR 作成がブロックされた Issue は、`garden:ready` を残したまま一定時間（初回 15 分、連続失敗ごとに倍、最大 6 時間）次の着手候補から外します。ほかの Issue の優先順位はそのまま保たれます。保留期限はロックファイルの隣（既定 `~/.cache/hiraoku-software-garden/worker.lock.failures.json`）に保存されるため、`launchd` の `--once` 定期起動でも起動をまたいで引き継がれ、失敗した先頭の Issue が後続の Issue を塞ぎ続けることはありません。保留を解除して直ちに再試行したい場合は、ワーカーを止めて（常駐ループならプロセスを停止、launchd なら `launchctl bootout`）からこのファイルを削除し、再起動します。動作中のワーカーはメモリ上の保留状態を次のサイクルで書き戻すため、止めずに削除しても解除されません。

---

## 2. 手動での動作確認（ドライラン → 1 回実行）

まずは `--dry-run` で対象リポジトリと候補 Issue の優先順を確認します。

```sh
# ナーサリーの garden.toml に登録済みの全対象リポジトリを検査（副作用なし）
python3 garden.py worker --dry-run --json

# 特定の対象リポジトリだけを指定して 1 回だけ処理する
python3 garden.py worker --target ~/ghq/github.com/s-hiraoku/<repo> --once --max-issues 1 --json

# 既定エージェントとフォールバック先を指定して実行する（例: claude -> codex）
python3 garden.py worker --once --agent claude --fallback-agent codex --json
```

> **エージェントの既定設定とフォールバック**: 対象定義の `[workflow]`（`default_agent` / `fallback_agents`）またはコントロールプレーンの `[worker]`（`default_agent` / `fallback_agents`）で既定エージェントとフォールバック順を設定できます。レート制限（429）・利用上限・過負荷（503/529）・認証エラー・CLI 不在で primary エージェントが動作できなかった場合、ワークツリーに変更がないことを確認したうえでフォールバック先へ自動で切り替えます（`needs_spec_decision`・`blocked`・事後ガード違反・日次上限到達ではフォールバックしません）。

### 安全上の前提チェック

1. 対象リポジトリの承認ブランチ（既定 `main`）上の `.garden/garden.toml` に、具体的な `allowed_paths` を持つ `propose_pr` フローと `[agents.<name>]` が定義されていること（`observe_only` のままでは安全側停止します）。
2. `garden doctor --target <repo> --strict-harness --skip-network` が通ること。
3. `gh auth status` で対象リポジトリへのアクセス権があること。あわせて GitHub CLI 2.48.0 以降であること（`gh api --slurp` を使います）。LaunchAgent は `PATH` が対話シェルと異なるため、plist の `PATH` で解決される `gh` について `env PATH="<plist の PATH>" gh --version` で確認してください。
4. macOS では `pr-watch` が PR 側コードを実行するとき自動的に `sandbox-exec` と環境変数浄化（`GH_TOKEN`・`AWS_*` 等の除去）で隔離します。

---

## 3. macOS `launchd` での定期自動実行

常駐ループではなく、`launchd` の `StartInterval`（例: 5 分ごと）で `garden worker --once` を起動する構成を推奨します。`garden worker` は排他ファイルロック（既定 `~/.cache/hiraoku-software-garden/worker.lock`）を取得するため、前回の実行が続いている間に次のタイマーが発火しても多重起動せずに静かに終了します。

### LaunchAgent の配置（`~/Library/LaunchAgents/com.hiraoku.garden-worker.plist`）

`<NURSERY_PATH>` と `<USER>` を自身の環境に合わせて書き換えてください。

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.hiraoku.garden-worker</string>

  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>python3</string>
    <string><NURSERY_PATH>/garden.py</string>
    <string>worker</string>
    <string>--once</string>
    <string>--max-issues</string>
    <string>1</string>
    <string>--watch-max-rounds</string>
    <string>3</string>
  </array>

  <key>WorkingDirectory</key>
  <string><NURSERY_PATH></string>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/Users/<USER>/.local/bin:/Users/<USER>/.volta/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>

  <key>StartInterval</key>
  <integer>300</integer>

  <key>RunAtLoad</key>
  <false/>

  <key>StandardOutPath</key>
  <string>/Users/<USER>/Library/Logs/garden-worker.out.log</string>

  <key>StandardErrorPath</key>
  <string>/Users/<USER>/Library/Logs/garden-worker.err.log</string>
</dict>
</plist>
```

### 登録・状態確認・停止コマンド

```sh
# 登録して有効化する
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hiraoku.garden-worker.plist

# 今すぐ 1 回テスト実行する
launchctl kickstart gui/$(id -u)/com.hiraoku.garden-worker

# ログを確認する
tail -f ~/Library/Logs/garden-worker.out.log ~/Library/Logs/garden-worker.err.log

# 停止・解除する
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.hiraoku.garden-worker.plist
```

git を更新すると、macOS が別のプログラムとみなし、キーチェーンの確認を画面に出すことがあります。誰も答えないと push は 5 分で打ち切られ、その Issue は失敗として記録されて、あとでやり直されます。確認には「常に許可」で答えてください。

### 複数の Issue を同時に実装する

手元のワーカーに渡すカタログに `[worker.state]` を用意し（[使い方 §実行計画を見る](usage.md#実行計画を見るgarden-schedule)）、`[worker.schedule]` を `mode = "on"`、`analysis = "agent"`、`max_parallel` と `max_parallel_per_garden` を 2 以上にします。`[worker].runner_id` と環境変数 `GARDEN_RUNNER_ID` は設定しません。設定するとクラウドと同じ動きになり、並列になりません。そのうえで、plist から `--max-issues 1` を外します（件数を指定するなら 2 以上）。変えるファイルが重ならない Issue を同時に実装し、一件終わるたびに次へ進みます。Mac の CPU とメモリに合わせて `max_parallel_per_garden` を決めてください。詳しくは [実行計画設計書 §7.6](../design/worker-schedule.md#76-手元と常駐ホスト) にあります。

### PR の後半をクラウドワーカーに任せる

同じコントロールプレーンでクラウドワーカーも動かしているなら、手元のワーカーは PR を作るところまでにして、CI の失敗やレビュー指摘への対応を任せられます。macOS の隔離の中では動かないチェック（通信するもの、`sandbox-exec` を使うものなど）がある対象で役立ちます。

1. 手元のワーカーを `--no-watch` 付きで動かします。
2. 手元のワーカーには、`[worker].runner_id` のないカタログを渡します。`runner_id` があるとクラウドと同じ動きになり、`--no-watch` を付けても PR の世話をするためです。クラウドと同じ `garden.toml` を使っているなら、`[worker]` の表を除いた写しを同じフォルダに作り、plist の `ProgramArguments` の `worker` の前に `--catalog` と写しのパスを足します。`[hub].id` は両方で同じ値にします。環境変数 `GARDEN_RUNNER_ID` も設定しないでください。
3. 手元のワーカーが使う GitHub アカウントを、承認ブランチの `garden.toml` の `[worker].care_pr_authors` に書きます（v0.9.3 以降）。GitHub のアプリの身元を使っているなら、同じ身元を `[worker].trusted_bots` にも書きます。アプリの書いた印は、そのままでは信頼されないためです。

クラウドワーカーは、ワーカーが作った印のある PR だけを引き継ぎ、`garden:pr-ready` が付くまで世話をします。同じアカウントで手で作った PR には触りません。手元とクラウドで拾うラベル（`--ready-label`）は分けてください。

### 緊急停止

- 特定の Issue だけを止めたい場合: GitHub 上でその Issue に `garden:paused` ラベルを付けます。`garden worker` は候補収集時だけでなく各 Issue の起動直前にも最新の状態・ラベルを再取得するため、`--max-issues 2` 以上で先行 Issue の実行中に後続 Issue へ `garden:paused` を付けた場合や、クローズ・`garden:ready` 解除を行った場合も新規着手をスキップします。なお、`garden:paused` はすでに実行中のエージェント処理までは中断しません。
- ワーカーへの停止シグナル: `SIGINT` / `SIGTERM` を 1 回受けると、実行中の Issue は最後まで処理し、次の Issue には着手せずに終了します（`--once` でも同じです）。2 回目のシグナルで後片付けを行ったうえで直ちに中断します。
- ワーカー全体や実行中の処理を直ちに止めたい場合: `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.hiraoku.garden-worker.plist` を実行します（必要に応じて実行中の `garden.py worker` プロセスも停止します）。

---

[ナーサリーとガーデンの使い方](usage.md) · [ハーネス導入ガイド](harness-setup.md) · [詳細設計書 §8](../design/detailed-design.md#8-cli-リファレンスgarden-サブコマンド一覧) · [現在の MVP 設計](../evolution/current-mvp.md)
