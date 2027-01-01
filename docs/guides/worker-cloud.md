# クラウドワーカー運用ガイド（`garden worker` を手元の機械なしで動かす）

このガイドでは、コントロールプレーンの CI（GitHub Actions）で `garden worker` を定期的に動かし、`garden:ready` の Issue から修正 PR、`garden:pr-ready` までを手元の機械なしで進める手順をまとめます。後半では、常駐ホストで動かす手順と、実運用で確かめる項目のチェックリストを示します。

設計の背景と安全規則は [ワーカーのクラウド実行設計書](../design/cloud-worker.md) にあります。手元の Mac で動かす手順は [ローカル常駐ワーカー運用ガイド](worker-launchd.md) を参照してください。用語は [用語集](../../GLOSSARY.md) に従います。

これから始める場合は、[最短手順の「Claude Code に任せる」](quickstart.md#claude-code-に任せる)の一文で、§2 の準備から最初の PR までを Claude Code に案内させることができます。

最終マージは常に人が行います。クラウドでも `garden worker` / `garden work` / `garden pr-watch` は自動マージをしません。

---

## 1. 全体像

| 部品 | 置き場所 | 役割 |
| --- | --- | --- |
| `worker.yml` | コントロールプレーンの `.github/workflows/` | 30 分ごとの定期起動、手動起動、起床通知で `garden worker --once` を一回動かす |
| 機械用の身元 | 運用担当者とは別の GitHub アカウント（またはアプリ） | 対象リポジトリの Issue・ラベル・着手マーカー・ブランチ・PR を書く |
| 状態ストア | 非公開リポジトリの専用ブランチ（`git_branch`） | 実行計画、PR の世話と最後の実行の記録、途中で止まった変更、外部エージェント連携の提案ストア |
| エージェントの認証 | Actions の秘密（`CLAUDE_CODE_OAUTH_TOKEN` など） | エージェント CLI がモデルを呼ぶ |

一回の実行は「PR の世話（作成済み PR への `pr-watch --once`）→ 候補の選定 → 着手 → PR 作成（`--no-watch`）」です。CI やレビューを待つ間はランナーを使いません。次の実行が PR の世話で続きを拾います。レビュー指摘を直して push したときは、そのラウンドで対応した会話に返信して resolve します。違っていれば、レビュアーが会話を再開できます。

取り消された（`CANCELLED`）チェックは、失敗とも合格とも扱いません。

- 取り消されたチェックだけが残る PR は `waiting`（理由は `cancelled_checks:<名前>`）になります。エージェントは動かず、修正の回数も使わず、`garden:pr-ready` も付きません。名前はワーカーの JSON 出力の `pr_care.processed[].reasons` に残ります。そのチェックを再実行すると先へ進みます。
- 同じワークフローの同じ名前のチェックは、最新の実行だけを見ます。
- 起床通知のチェック（ワークフロー `Garden Wake` の `wake`）は合否の判定に使いません。
- 判定から外したチェック（起床通知と古い実行）のせいで GitHub の `mergeStateStatus` が `UNSTABLE` のときは、ほかの条件がそろえば `garden:pr-ready` を付けます。`BLOCKED` は今までどおり人の確認に回します。
- 取り消されたチェックの名前は、`needs_fix` や `needs_human` など、ほかの理由で止まったときも `reasons` に残ります。

レビューが付く前に `garden:pr-ready` を付けたくないときは、対象のガーデン定義（`gardens/<対象>/garden.toml`）に次を足します。既定は無効です。v0.7.0 より古い版は、この設定を読まずに無視します。

```toml
[pr_watch]
require_review = true
```

- レビューがまだの PR は `waiting`（理由は `awaiting_review`）になります。待っている間、エージェントは動かず、修正の回数も使いません。CI の失敗やコンフリクトがあれば、レビューの前でも先に直します。理由は `pr_care.processed[].reasons` で確かめられます。
- 信頼するレビュアー（リポジトリの所有者、書き込み権限のある人、信頼するボット）のレビューが付くと先へ進みます。CodeRabbit は、指摘が 0 件で要約コメントだけが更新された場合もレビュー済みと見なします。見送りや枠切れのコメントだけなら待ち続けます。
- ずっと `awaiting_review` のままなら、レビュアーが動いていません。CodeRabbit なら、PR の「Trigger review」にチェックを入れるか、`@coderabbitai review` とコメントします。
- 一度レビューが済めば、修正を push した後の再レビューは待ちません。

## 2. 準備

### 2.1 機械用の身元を用意する

1. 運用担当者とは別の GitHub アカウントを作ります。**運用担当者本人のトークンは使いません。** クラウドのワーカーは自分の身元が付けた `garden:ready` を拒否するため、同じアカウントだと人が付けた `garden:ready` も拒否されます。
2. そのアカウントを、ワーカーに任せる対象リポジトリの協力者（Write）にします。状態ストアの非公開リポジトリにも協力者（Write）として加えます。コントロールプレーンには加えません。PR の世話で承認ブランチを取り直すときは、GitHub Actions では `worker.yml` がジョブ自身の `github.token`（コントロールプレーンの読み取りだけ）を `GARDEN_CONTROL_PLANE_TOKEN` として渡し、その取得にだけ使います。エージェントとチェックのプロセスには渡りません（常駐ホストでの渡し方は §4）。
3. そのアカウントでトークンを作ります。個人のリポジトリに協力者として入る場合、細かい権限のトークンは使えないため、従来型のトークン（`repo` スコープ）を使い、有効期限を設けます。
4. 承認ブランチ（既定 `main`）のブランチ保護で、機械用の身元からの直接 push を拒否しておきます。

### 2.2 状態ストアの非公開リポジトリを作る

空の非公開リポジトリ（例: `owner/garden-state`）を作ります（`gh repo create owner/garden-state --private`）。ブランチは最初の書き込みでワーカーが作ります。コントロールプレーン自身の承認ブランチは使えません（`garden doctor --cloud-worker` が拒否します）。

### 2.3 コントロールプレーンの `garden.toml` に `[worker]` を足す

```toml
[hub]
id = "personal-hub"
nursery_ref = "v0.15.2"

[worker]
runner_id = "cloud-ci"
default_agent = "claude"        # 既定エージェント
# fallback_agents = ["codex"]   # 任意。レート制限・利用上限・認証エラー・CLI 不在時のフォールバック順
trusted_reviewers = []          # クラウドでは引数ではなくここから読む
# care_pr_authors = ["alice"]   # 任意。手元のワーカーなど、別のアカウントで作ったガーデンの PR も世話する（v0.9.3 以降）

[worker.state]
backend = "git_branch"
repository = "owner/garden-state"
branch = "garden-state"
```

以前の版の `max_runtime_sec`・`claim_ttl_sec`・`max_issues_per_run`・`max_prs_per_run`・`daily_cost_usd`・`daily_max_runs` は、残っていてもエラーになりませんが、効きません。ガーデン定義のエージェントの `timeout_sec`・`max_cost_usd`・`allow_unknown_cost` も同じです。

承認ブランチへマージしてから使います。ワーカーは承認ブランチ上の設定だけを信頼します。

これから作るコントロールプレーンなら、`[worker]`、`[worker.state]`、運用ループ（§3.4 の `pr-care` と `implement`）、`worker.yml` を一度に作れます。

```sh
garden hub init --target . --hub-id personal-hub --with-worker-workflow --state-repository owner/garden-state
```

`--state-repository` を省くと `[loops]` は書きません。運用ループは、動いた記録を状態ストアに残すためです。

### 2.4 外部エージェント連携を使う場合（任意）

提案ストアは手元のディレクトリにあるため、使い捨てのランナーでは消えます。クラウドのワーカーで提案由来の Issue を扱うには、提案ストアを状態ストアへ移します。

```toml
[intake]
store_backend = "state_store"   # 提案ストアを [worker.state] に写す
```

承認ブランチへマージした後、手元にある提案ストアを一度だけ送ります。

```sh
garden proposal migrate-store --dry-run   # 件数だけ確認する
garden proposal migrate-store
```

`migrate-store` は手元の提案ストアを読むだけで、消したり書き換えたりしません。送った内容を確かめてから、手元のものを片付けてください。

以後、`garden proposal scan|list|show|adopt|reject|resolve|sync` は、状態ストアの提案ストアを操作ごとの一時ディレクトリへ取り出して使い、書き込んだ操作は状態ストアへ戻します。手元の `[intake].store` は読みも書きもしません。動きは次のとおりです。

- **書き込む前に非公開を確かめる**: 状態ストアが GitHub のリポジトリなら非公開であることを確かめ、公開または確かめられないときは書き込みません。GitHub 以外のリモートも拒否します（`directory`・`command`・手元のパスはそのまま使います）。
- **書き込む操作は一度に一つ**: 書き込む操作は、始める前に状態ストアへ占有の印（15 分で期限切れ）を書きます。ほかの操作が占有中なら、受付箱やリポジトリに触れる前に失敗するので、少し待ってやり直します。期限が切れて別の操作に占有を取られた場合は、上書きせずに失敗します。
- **保存に失敗したら一時ディレクトリを残す**: 結果を状態ストアへ戻せなかったときは、エラーに一時ディレクトリの場所を表示して残します。`adopt` で Issue を作った後に保存できなかった場合は、作った Issue と一時ディレクトリの中身を確かめて記録を直します。
- **状態ストアが読めないときは止まる**: 操作は失敗し、ワーカーは提案由来の Issue に着手しません。
- **`garden proposal check` は状態ストアを読まない**: 提案ファイルの形だけを確かめ、ストアとの照合が要る `duplicate_of` の確認は `scan` に回します（出力の `deferred_checks` に表示）。

受付箱は引き続き手元に置き、`garden proposal scan` と採否は手元で行います。`show` も表示の記録を残すため書き込む操作として扱います。

### 2.5 `worker.yml` を置く

新しいコントロールプレーンなら `garden hub init --with-worker-workflow`、既存のコントロールプレーンなら次のコマンドで `worker.yml` だけを作ります（`garden.toml` は変えません）。

```sh
garden hub worker-workflow --hub .                       # [hub].nursery_ref の版で固定する
garden hub worker-workflow --hub . --nursery-ref v0.15.2 # 版を明示する
```

`worker.yml` が使うオプション（`--repo` など）は v0.6.0 で、非公開のコントロールプレーンから承認ブランチを取り直すための `GARDEN_CONTROL_PLANE_TOKEN` は v0.6.1 で、作者情報のない CI ランナーで PR の世話が commit するための代わりの作者は v0.6.2 で、対応したレビュー会話の resolve は v0.6.3 で、PR の世話のサンドボックスで一時フォルダやステップのフォルダから親の git リポジトリを見つけない設定は v0.6.4 で、レビューを待つ `[pr_watch] require_review` は v0.7.0 で、順番を決める `[worker.schedule]` は v0.8.0 で、`garden:pr-ready` の後に付いた指摘を拾う PR の世話は v0.8.1 で、レーンに分ける `--plan`・`--lane`・`--finish` は v0.9.0 で、複数アダプターの `GARDEN_PSTACK_ADAPTER`・レート制限時の自動フォールバックと既定エージェント設定は v0.9.2 で、別のアカウントの PR を世話する `[worker].care_pr_authors` は v0.9.3 で、運用ループを選ぶ `--loop` は v0.10.0 で、出来事を外へ知らせる `[hooks]` は v0.11.0 で入りました。`worker.yml` はナーサリーの今の版に合わせて作るため、`v0.15.2` より古い版のタグは拒否します。ブランチ名やコミットは確かめずに使います。

### 2.6 秘密と変数を登録する

コントロールプレーンの Settings → Secrets and variables → Actions に登録します。

| 種類 | 名前 | 内容 |
| --- | --- | --- |
| 秘密 | `GARDEN_TARGET_TOKEN` | 機械用の身元のトークン（§2.1） |
| 秘密 | `GARDEN_STATE_TOKEN` | 状態ストアへ push できるトークン。`github.token` には切り替わりません |
| 秘密 | `CLAUDE_CODE_OAUTH_TOKEN` | Claude Code の認証（§2.7） |
| 秘密 | `GARDEN_HOOK_` で始まる名前 | Hook の宛先と鍵。`[hooks]` を使う場合だけ登録する（§3.5） |
| 変数 | `GOOGLE_CLOUD_PROJECT` | エージェントが Google Cloud のプロジェクト指定を必要とする場合だけ設定する |
| 変数 | `GARDEN_AGENT_NPM_PACKAGES` | ランナーに入れるエージェント CLI（例: `@anthropic-ai/claude-code`）。空白区切り |
| 変数 | `GARDEN_PSTACK_ADAPTER` | 共通の開発ハーネスのスキルを入れる先のエージェント（例: `claude`）。空白区切りで複数指定でき、空なら同期しない |
| 変数 | `GARDEN_WORKER_AGENT` | 既定エージェントの上書き（例: `claude`）。空なら `[worker].default_agent` や対象定義の既定を使う |
| 変数 | `GARDEN_WORKER_FALLBACK_AGENTS` | フォールバック先のエージェント順（例: `codex`、空白区切り）。空なら `[worker].fallback_agents` や対象定義の `[workflow].fallback_agents` を使う |
| 変数 | `GARDEN_WORKER_REPOS` | 定期起動で扱う対象リポジトリ ID（空白区切り）。空なら登録済みの全対象。ランナーに用意できないエージェントを使う対象を外すときに使う |
| 変数 | `GARDEN_TRUST_PR_CODE` | `true` にすると、OS のサンドボックスが使えないときに使い捨て VM を境界として PR のコードを動かす。GitHub ホストのランナー（実行ごとに作り直す VM）でだけ使う |

#### 2.6.1 対象の依存パッケージを用意する

生成される `worker.yml` は、対象リポジトリの依存パッケージを入れません。依存のある対象では、`lane` ジョブに準備の手順を足します。PR の世話のチェックはネットワークのないサンドボックスで動き、書き込めるのは作業フォルダと一時フォルダだけなので、先に取得した依存からオフラインで復元できるようにします。スクリプトとワークフローの例は、スキル [garden-hub-setup](../../skills/garden-hub-setup/SKILL.md) の 5.2 にあります。`garden hub worker-workflow --force` で作り直すと足した手順は消えるので、もう一度足します。

### 2.7 Claude Code の認証

ワーカーは契約の利用枠だけで動きます。Pro / Max の契約でログインした手元で `claude setup-token` を実行し、表示された長期トークンを秘密 `CLAUDE_CODE_OAUTH_TOKEN` に登録します。手元の Claude Code と枠を分け合います。

従量課金の API キー（`ANTHROPIC_API_KEY`・`OPENAI_API_KEY`・`GEMINI_API_KEY` など）には対応しません。環境に残っていても、`env_allow` に書いてあっても、エージェントには渡しません。エージェント CLI 自身に保存した鍵（`codex login --with-api-key` や、Claude Code の設定の `apiKeyHelper` など）までは外せないので、使わないでください。

- **上限**: 費用や回数の上限はありません。枠を使い切ると実行が止まり、`garden:needs-human` を付けずに、枠が戻った後の実行でやり直します。止まらない実行は、ガーデン定義の `[delegation].max_duration_sec`（Issue 一件あたりのエージェントの作業時間。雛形は 60 分）で止めます。
- **超過分の請求**: 契約側で追加の利用（usage credits）を有効にしていると、枠を超えた分が請求され、枠を使い切っても実行が止まりません。無効にしておきます。
- **使い方の範囲**: 契約の利用枠は、本人の通常の個人利用を前提にしています。自分の対象リポジトリで、改変していない Claude Code を自分の契約で動かす範囲にとどめ、ほかの人の依頼を自分の契約で処理する使い方はしません。最新の条件は提供元の利用規約と案内で確かめてください。

### 2.8 Gemini CLI

クラウドワーカーから Gemini CLI は動かせません。個人の契約の `Login with Google` は 2026 年 6 月 18 日に終了し（[Google の提供終了告知](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals)）、従量課金の API キーには対応しないためです。

### 2.9 既定エージェントと自動フォールバック

対象のガーデン定義（`.garden/garden.toml` または `gardens/<repo>/garden.toml`）に複数のエージェントを定義しておくと、ワーカーは既定のエージェントで実行し、レート制限（429）・利用枠上限・過負荷（503/529）・認証エラー（トークン失効を含む）・CLI 不在で動作できなかった場合に、ワークツリーに変更が残っていないことを確認したうえでフォールバック先へ自動で切り替えます（Issue 実行と PR の世話の双方で有効）。仕様判断（`needs_spec_decision`）・`blocked`・事後ガード違反ではフォールバックしません。

```toml
[agents.claude]
adapter = "claude"
command = [
  "claude", "-p", "--output-format", "json",
  "--permission-mode", "acceptEdits",
  "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash(python3 -m unittest:*),Bash(git diff:*),Bash(git status:*)",  # テストのコマンドは対象に合わせる
]

[agents.codex]
adapter = "codex"
command = ["codex", "exec", "--sandbox", "workspace-write", "--ephemeral", "--color", "never", "-"]

[workflow]
default_agent = "claude"
fallback_agents = ["codex"]     # 任意。使える認証があるエージェントだけを書く
```

`claude -p` では許可を求められないため、`--permission-mode` と `--allowedTools` がないと編集もテストの実行も拒否されます。どちらもない場合、`garden doctor` は `agent_permissions` で警告します。

既定エージェントの優先順位は、① 手動起動の `agent` 入力 / `--agent` / `GARDEN_WORKER_AGENT`、② コントロールプレーンの `[worker].default_agent`（`garden hub init` のひな形は `claude`）、③ 対象定義のステップ / `[workflow].default_agent` です。`garden doctor --cloud-worker` は候補チェーンのうち 1 つ以上が利用可能であれば `warn` にとどめて実行を継続し、すべて利用不可のときだけ `error` で止めます。

## 3. 起動と停止

- **定期起動**: 30 分ごと。`worker.yml` の `cron` で変えられます。`[loops]` を使うときは、間隔を `garden.toml` に書きます（§3.4）。
- **手動起動**: Actions → Garden Cloud Worker → Run workflow。`repo` に対象リポジトリ ID、`agent` に一時的な優先エージェント（例: `claude`）、`dry_run` で書き込みなしの確認ができます。
- **起床通知**: `garden hub wake`（コントロールプレーンの `origin` へ `repository_dispatch` の `garden-wake` を送る）で一回早く起こします。中身は運ばないので、偽の起床通知が届いても余分に一回動くだけです。届かなかった分は定期起動が拾います。送る側には、コントロールプレーンへのワークフロー起動権限（Contents の書き込み）が要ります。
- **Issue と PR の変化で起こす（任意）**: 対象リポジトリに送信用のワークフローを置くと、Issue に `garden:ready` が付いたときと、ワーカーの PR が変化したとき（開かれた、CI が終わった、レビューが付いた、マージされた、閉じられた）に起床通知を送ります。次の定期起動を待たずに、着手と「PR の世話」が動きます。詳しくは §3.1。
- **止める**: Actions の画面で `worker.yml` を Disable にします。実行中の一回は最後まで進みます。着手マーカーは 3 時間 20 分の期限で切れます。

同じコントロールプレーンの実行は `garden-worker-<hub_id>` の同時実行グループで一本になります（`[loops]` を使うときは運用ループごとに一本）。手元のワーカーと同じ対象・同じ受付ラベルを定常的に両方で動かす構成は採りません。手元から移すときは、クラウドを `dry_run` で動かして候補が手元と一致することを確かめ、手元の定期起動を止めてから、クラウドの書き込みを有効にします。

#### 止まった Issue を続きから再開する

実装が終わる前に止まった Issue は、そこまでの変更を状態ストアのリポジトリに保存し、次の実行が続きから始めます。設定は要りません。状態ストアが `git_branch` のときだけ働きます。

- **保存先**: Issue ごとのブランチ `partial-work/<hub_id>/<対象リポジトリ ID>/issue-<番号>`。PR ができると消します。最初からやり直させたいときは、このブランチを消してから再開します。
- **保存しないもの**: 委譲範囲の外を変えた差分、秘密の値らしい文字列を含む差分。前に保存した差分があれば、それを残します。
- **再開**: 差分を最新の対象に当ててから始めます。当たらなければ最初から始めます。ガードと必須チェックは、引き継いだ分を含む差分全体にかかります。
- **やり直し**: 再開しても必須チェックに通らなければ、差分を捨てて次は最初から始めます。時間切れや利用上限で止まったときは、そこまでの変更を保存し直します。
- **残せない場合**: 実行中のランナーごと止まったときは保存できません。
- コマンド終了時にプロセスグループと OS から確認できる子孫を停止します。すでに別セッションに移って親子関係を失ったプロセスも含めて隔離するには、ランナー側の実行環境が必要です。保存する差分とその検証は同じ Git ツリーを参照します。

保存と再開の結果は、Issue への報告の「途中の作業」に出ます。

### 3.1 Issue と PR の変化で起こす送信ワークフロー

対象リポジトリで次を実行し、できた `.github/workflows/garden-wake.yml` を対象リポジトリの既定ブランチへマージします。

```sh
garden hub wake-workflow --target . --repository owner/control-plane --ci-workflow "CI"
garden hub wake-workflow --target . --repository-from-variable --ci-workflow "CI"   # コントロールプレーン名をファイルに書かない
```

これからガーデンを導入するリポジトリなら、`garden init` で一緒に作れます。コントロールプレーンの clone を `--hub` で渡します。その `[loops]` に合った通知になります。

```sh
garden init --target . --with-wake-workflow --hub ../control-plane   # 公開リポジトリでは --repository-from-variable も付ける
```

通知を受けてワーカーが動くのは、対象リポジトリをコントロールプレーンに登録し、下の秘密を登録した後です。導入の後で CI のワークフローを足したら、`garden hub wake-workflow --force` で作り直します。

- **起こす条件はイベントの値だけで決まる**: AI や、Issue と PR の本文は判断に使いません。
- **Issue で起こす条件**: 開いている Issue に `garden:ready` が付いたとき。ほかのラベルでは送りません。付けた人の権限は、起きたワーカーが着手の前に確かめます。
- **PR で起こす条件**: 次のどれかで、PR の head ブランチが `garden/` で始まり、同じリポジトリのもの（フォークではない）のとき。
  - `--ci-workflow` に挙げたワークフローの実行が終わった（成否を問わない）。省略すると、対象リポジトリの `.github/workflows/` にある全ワークフローの `name:` を使います
  - PR にレビューが付いた
  - PR が開かれた、開き直された、マージされた、または閉じられた
- **すぐには起きない操作**: 対象リポジトリの GitHub Actions が、標準の `GITHUB_TOKEN` でラベルを付けたり PR をマージしたりしたときは、このワークフロー自体が起動しません（[GitHub の仕様](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow#triggering-a-workflow-from-a-workflow)）。`GARDEN_WAKE_TOKEN` を登録しても変わらず、次の定期起動が拾います。すぐに起こしたい場合は、その操作に GitHub App のトークンか個人のアクセストークンを使うか、操作の後に `garden hub wake` を実行します。
- **送るもの**: 固定の `garden-wake`（`[loops]` があれば `garden-wake-<運用ループ>`）だけで、中身は付けません。ワーカーは通知の内容ではなく GitHub の今の状態から、PR の世話と着手を決めます。同じ入力からは常に同じファイルが生成されます。
- **秘密と変数**（対象リポジトリに登録）:
  - `GARDEN_WAKE_TOKEN`: コントロールプレーンだけを対象にした細かい権限のトークン（Contents: Read and write）。未登録なら警告だけ出して終わり、定期起動が拾います
  - `GARDEN_CONTROL_PLANE`（`--repository-from-variable` のときだけ）: コントロールプレーンの `owner/repo`
- **設置済みのファイルを更新する**: 新しい版のナーサリーで、設置したときと同じ引数に `--force` を付けて作り直し、既定ブランチへマージします。Issue のイベントは、既定ブランチにあるファイルで動きます。
- 公開の対象リポジトリでは、非公開のコントロールプレーン名を出さないよう `--repository-from-variable` を使います。

### 3.2 順番をワーカーに任せる

`[worker.schedule]`（v0.8.0 以降）を使うと、ワーカーが `garden:ready` の Issue をまとめて見て、依存先が終わっていない Issue や、開いている自分の PR と重なる Issue を待たせます。人は、着手させたい Issue に `garden:ready` を付けるだけで済みます。順番があるときは、Issue の「Blocked by」に依存先を設定します。

次の順に進めます。どの段階でも、`mode` を `off` に戻せば元の動きになります。

1. `garden.toml` に次を足して、承認ブランチへマージします。着手する Issue は変わりません。

   ```toml
   [worker.schedule]
   mode = "shadow"
   ```

2. 次の実行の要約（Actions の実行ページ）で「実行計画」を見ます。着手できる Issue、待ち理由、マージすると動く Issue が、自分の考えと合っているか確かめます。
3. 合っていれば `mode = "on"` に変えてマージします。

`on` の動きは次のとおりです。

- 計画が選んだ Issue だけに着手します。着手の直前に、計画が最新か、依存先、ワーカーの PR を確かめ直します。どれかを満たさなければ見送り、次の実行で計画を作り直します。
- 計画を作れないか、状態ストアに保存できなければ、着手しません。
- 既定では Issue が変えるファイルが着手前に分からないため、**一つのガーデンで開くワーカーの PR は一つだけ**です。次の Issue は、その PR がマージされるか閉じるまで待ちます。別のガーデンの Issue は待ちません。ファイルを見積もらせる設定は §3.3 にあります。

### 3.3 Issue を並列に動かす

`mode = "on"` にした後、v0.9.1 以降の `worker.yml` で使えます。古い版から上げるときは、先に `[hub].nursery_ref` を v0.9.1 以降にしてから `worker.yml` を作り直します。`worker.yml` は三つのジョブに分かれています。

| ジョブ | すること |
| --- | --- |
| `plan` | 着手する Issue を決め、ガーデンごとのレーンに分ける |
| `lane` | 一つのレーンを、専用のランナーで処理する。複数が同時に動く |
| `finish` | 結果を記録し、続けて着手できる Issue があればもう一度起動する |

次の順に進めます。

1. **`worker.yml` を新しい形にします。** 変えていなければ `garden hub worker-workflow --hub . --force` で作り直します。準備の手順を足している場合は、新しいファイルを別の場所に作り、足した手順を写します。`lane` にはすべて、`plan` にはエージェント CLI を動かすのに要るものだけを入れます。`finish` には何も足しません。
2. **別のガーデンどうしを並列にします。** 次の設定を承認ブランチへマージします。

   ```toml
   [worker.schedule]
   mode = "on"
   analysis = "agent"            # 変えるファイルをエージェントに見積もらせる
   max_parallel = 2              # 同時に動かすレーンの数。一回の実行で選ぶ Issue の数にもなる
   ```

3. **見積もりの一致率を見ます。** ワーカーの PR ができるたびに、見込みと実際の変更ファイルを比べます。結果は実行の要約と `garden schedule` の `accuracy` に出ます。
4. **同じガーデンの中も並列にします。** 一致率に納得できたら `max_parallel_per_garden = 2` を足します。見込みが重ならない Issue だけを、二つまで同時に進めます。PR の競合が増えなければ、5 まで上げられます。そのときは `max_parallel` も、動かしたいレーンの数以上にします。

知っておくこと:

- **利用枠は早く減ります。** 契約の利用枠は、全ガーデンの実装、PR の世話、見積もりで分け合います。見積もりは、新しい Issue か本文の変わった Issue があるときに、ガーデンごとに 1 回動きます。枠切れが続くときは `max_parallel` を下げます。
- **CI の実行時間は増えます。** レーンごとに準備の手順が動きます。GitHub Actions では、非公開リポジトリの無料枠と、アカウント全体で同時に動かせるジョブの数（プランで決まる。[制限の一覧](https://docs.github.com/en/actions/reference/limits)）にも注意してください。ジョブの数を超えたレーンは、空きを待って動きます。着手も PR の世話もない起動では、`plan` だけが動きます。
- **見積もれなかった Issue は、今までどおり 1 件ずつ進みます。** 見積もりの失敗で実行が止まることはありません。
- **元に戻すとき**は `mode` を `off` にします。`worker.yml` はそのままで、一本のレーンが今までと同じように動きます。
- `garden doctor --cloud-worker` は、設定と `worker.yml` が食い違って並列にならないときに `worker_schedule` の警告を出します。

### 3.4 PR の世話を分け、定期起動を登録する

`[loops]`（v0.10.0 以降）を使うと、PR の世話と Issue の実装が別々に動きます。実装のレーンが動いている間も、PR の世話は待ちません。設計は [運用ループ設計書](../design/operation-loops.md) にあります。

**トークンの使い方**: PR の世話を起こす主役は、対象リポジトリからの起床通知（PR が開いた、レビューが付いた、CI が終わった、マージされた）です。定期起動は、届かなかった通知を拾う保険です。見回りは GitHub の状態をプログラムで読むだけで、CI の失敗、レビュー指摘、コンフリクトのどれかがあるときだけエージェントを起動します。Issue の分析もしません。非公開のコントロールプレーンでは、見回りの回数だけ GitHub Actions の実行時間を使います。

`garden hub init --with-worker-workflow --state-repository` で作ったコントロールプレーンは、手順 1 と 2 が済んでいます。Mac からも起こすときだけ、`pr-care` の `schedulers` に `"launchd"` を足します。

次の順に進めます。先に受け側を直すのは、新しい種類の通知を受け取れるようにするためです。

1. `garden.toml` に次を足します。`[worker.state]` が必要です。

   ```toml
   [loops.pr-care]
   run = "pr_care"
   every = "15m"
   schedulers = ["github_actions", "launchd"]   # launchd は Mac があるときだけ
   runs_on = "github_actions"

   [loops.implement]
   run = "implement"
   every = "30m"
   schedulers = ["github_actions"]
   runs_on = "github_actions"
   ```

2. `worker.yml` に反映し、両方のファイルを承認ブランチへマージします。書き換えるのは `garden-loops` の目印で囲んだ部分だけです。古い `worker.yml` には目印がないので、`garden hub worker-workflow --force` で作り直すか、表示された行を手で入れます。

   ```sh
   garden loop register pr-care --scheduler github_actions            # 変わる行を見る
   garden loop register pr-care --scheduler github_actions --apply
   garden loop register implement --scheduler github_actions --apply
   ```

3. 対象リポジトリの `garden-wake.yml` を作り直します（§3.1 のコマンドに `--hub <コントロールプレーン>` と `--force` を付ける）。出来事に合った運用ループを起こすようになります。作り直すまでの古い通知は `implement` だけを起こすので、PR の世話は定期起動を待ちます。
4. GitHub の定期起動の遅れを補うなら、Mac で登録します。Mac が送るのは起床通知だけです。コントロールプレーンの clone で `git fetch` してから実行します。

   ```sh
   garden loop register pr-care --scheduler launchd --apply
   ```

5. 登録と実行を確かめます。

   ```sh
   garden loop check
   ```

`check` は、登録がない、定義と違う、動いた記録がないのどれかがあれば 1 で終わります。その機械から何も確かめられなければ 3 です。`git` が状態ストアを読めない機械では、`GARDEN_STATE_TOKEN="$(gh auth token)" garden loop check` のように、その一回だけトークンを渡します。運用ループは互いの最後の実行も見ており、`stale_after`（既定は間隔の 3 倍。`implement` は 4 時間以上）を過ぎた相手に起床通知を送ります。

元に戻すには、`[loops]` を消して `garden hub worker-workflow --force` で `worker.yml` を作り直します。Mac の登録は、`[loops]` を消す前に `garden loop unregister pr-care --scheduler launchd --apply` で外します。

### 3.5 出来事をパーソナルエージェントに知らせる（任意）

`[hooks]`（v0.11.0 以降）を使うと、ガーデンの出来事を Webhook かメールで外のエージェントに知らせられます。知らせを受けて何をするかは、エージェントの側で決めます。設計と製品ごとの受け方は [エージェント Hook 設計書](../design/agent-hooks.md) にあります。

1. コントロールプレーンの `garden.toml` に宛先を書く。書くのは秘密の **名前** だけで、名前は `GARDEN_HOOK_` で始める。

   ```toml
   # Webhook で受けるエージェント
   [hooks.grok]
   events = ["pr_ready", "needs_human", "loop_stale"]
   url_env = "GARDEN_HOOK_GROK_URL"
   auth = "bearer"                          # bearer / hmac / none
   secret_env = "GARDEN_HOOK_GROK_SECRET"   # auth = "none" では書かない

   # メールで受けるエージェント
   [hooks.muse]
   via = "mail"
   events = ["pr_ready", "needs_human", "loop_stale"]
   to_env = "GARDEN_HOOK_MUSE_TO"
   from_env = "GARDEN_HOOK_MAIL_FROM"
   smtp_env = "GARDEN_HOOK_MAIL_SMTP"

   [hooks.dots]
   via = "mail"
   events = ["pr_ready", "needs_human", "loop_stale"]
   to_env = "GARDEN_HOOK_DOTS_TO"
   from_env = "GARDEN_HOOK_MAIL_FROM"
   smtp_env = "GARDEN_HOOK_MAIL_SMTP"
   # repos = ["example-app"]                # 任意。対象のガーデンを絞る
   ```

2. 同じ名前の秘密を、コントロールプレーンの Settings → Secrets and variables → Actions に登録する。

   | 名前（例） | 内容 |
   | --- | --- |
   | `GARDEN_HOOK_MUSE_TO`、`GARDEN_HOOK_DOTS_TO` | エージェントのメールアドレス |
   | `GARDEN_HOOK_MAIL_FROM` | 送信元のアドレス。**この通知だけに使うメールアカウント** を用意する |
   | `GARDEN_HOOK_MAIL_SMTP` | `smtps://<利用者名>:<パスワード>@<ホスト>:465`。利用者名の `@` は `%40` と書き、ほかの記号も同じように変換する |

3. `garden hub worker-workflow --hub . --force` で `worker.yml` を作り直す。秘密は、エージェントを動かさない `finish` と `hook_test` のジョブだけに渡る。`worker.yml` に手で加えた変更は消えるので、差分を確かめる。
4. 変更をコミットし、Actions の「Garden Cloud Worker」を手で起動して、`hook_test` に宛先の名前（例: `muse`）を入れる。ワーカーは動かず、`ping` だけが送られる。手元に秘密があれば `garden hook test muse --hub .` でも送れる。

`accepted` は、相手のサーバーが受け付けたことだけを示します。エージェントが起きたかは、エージェントの側で確かめてください。送れなかった Hook は実行要約に注意として出ますが、ワーカーの結果は失敗になりません。

---

### 3.6 `garden:needs-human` で止まった理由を調べる

Issue の実装と PR の世話が `garden:needs-human` を付けるときは、Issue か PR のコメントに「停止の診断」を載せます。停止した工程、構造化された理由、実行 ID、診断記録の場所を示し、観測した事実、推定、不明な情報を分けます。

診断記録は `runs/<run_id>/diagnostics.json` です。

| 項目 | 内容 |
| --- | --- |
| 入るもの | 工程、理由、実行 ID、エージェントの種別、上限と経過時間、終了状態、出力のバイト数、変更ファイル数、再試行、未実行のチェック |
| 入らないもの | トークン、環境変数の値、プロンプト、会話ログ、エージェントとチェックの出力 |
| 上限 | 16 KiB。超えるときは、工程と理由だけを残します |
| 保持期間 | Actions Artifact として 30 日 |
| 参照できる人 | コントロールプレーンのリポジトリを読める人。公開リポジトリなら、GitHub にログインした誰でも取得できます |

コメントは、Issue か PR を読める人が読めます。診断記録を保存できないときも、コメントは残し、保存できなかったことを書きます。

途中出力の中身は、どちらにも載せません。クラウドではジョブとともに失われるので、タイムアウトでは「何の処理で止まったか不明」と表示することがあります。

以前に作った `worker.yml` と `hub-watch.yml` は、`diagnostics.json` をアップロードしません。Issue の実装の診断は `run.json` の `diagnosis` にも入りますが、PR の世話の記録を残すには、ワークフローを作り直すか、`path` に `gardens/*/runs/*/diagnostics.json` を足してください。

### 3.7 一覧のラベルで進行状態を見る

`garden:ready`（着手の許可）、`garden:priority`、`garden:paused` は運用担当者が付けるラベルです。次の進行ラベルはワーカーが付け外しします。進行ラベルは表示だけで、付け外ししても着手の許可にはなりません。クローズとマージは GitHub の標準の状態で見ます。

**Issue。** 上の行ほど優先します。

| ラベル | 状態 | 着手を止めるか |
| --- | --- | --- |
| `garden:needs-human` | 人の確認待ち | 止める |
| `garden:running` | 実行中 | 止める |
| `garden:pr-open` | PR 作成済み | 止めない（開いた PR があれば着手しない） |
| `garden:waiting` | 依存先・先行 PR 待ち | 止めない（依存と順番の判定で待つ） |
| `garden:ready` だけ | 計画待ち（次の実行か、実行数の上限の空きを待つ） | 止めない |

**PR。** 上の行ほど優先し、進行ラベルは一つだけ残します。

| ラベル | 状態 |
| --- | --- |
| `garden:needs-human` | 人の確認待ち |
| `garden:fixing` | 自動修正中 |
| `garden:pr-ready` | マージ判断待ち |
| `garden:ci-pending` | CI 待ち（取り消されたチェックの再実行待ちを含む） |
| `garden:review-pending` | レビュー待ち |
| `garden:waiting` | 先行 PR のマージ待ち |
| `garden:criteria-pending` | PR 本文の受け入れ条件を人が確かめる待ち（[使い方](usage.md)） |

`garden:pr-ready` は、実行中のチェックや mergeability の確認のように自然に終わる待ちでは残り、その間は待ちのラベルを付けません。レビュー、先行 PR、取り消されたチェック、受け入れ条件を待つときは外して、待ちのラベルに置き換えます。

**参照先。** 待ち先は Issue の「依存先・先行 PR を待っています」のコメント、停止の理由と実行 ID は「停止の診断」のコメント、関連する PR は「PR を作成しました」のコメント、実行記録は Actions の実行と Artifact で確かめます。

**更新される時点。** 着手、終了、PR の引き渡し、PR の監視では、その処理がラベルを付け替えます。起床と計画を含む `garden worker` の実行の後には、開いている Issue を GitHub の現在の状態に合わせ直します。`--dry-run` は何も書きません。常駐（`--once` なし）のワーカーは、起動時、Issue の実装中でないときの 10 分ごと、停止時に合わせ直します。更新に失敗しても実行は失敗にせず、次の実行でやり直します。一覧や依存先を読めないときは、表示を変えません。どの着手マーカーでも有効な Issue は、その実行者に任せます。

**途中で終了したワーカー。** `garden:running` が残った場合は、着手マーカーが期限切れか解放済みで、ラベルがこのコントロールプレーンの着手中に付いたと確かめられるときだけ外します。期限は最長 200 分です。確かめられないもの（手元の `garden work`、人が付けたもの、ほかのコントロールプレーンのもの）は残します。

**再開の手順。**

1. コメントで理由を確かめて直します。
2. `garden:needs-human` を外します。自動では外れません。
3. `garden:running` が残っていて、動いている実行がないと確かめられたら外します。
4. Issue に `garden:ready` がなければ、権限のある人が付けます。PR は、次の「PR の世話」か `garden pr-watch <PR番号>` で進みます。

ほかの進行ラベルは手で直す必要がありません。

---

## 4. 常駐ホストで動かす（任意）

CI の実行時間や起動間隔が合わない場合は、同じ契約の上で常駐ホスト（VPS など）でも動かせます。違うのは起動・秘密の注入・同時実行の制御のつなぎ方だけです。

1. ホストに Python 3.11 以上、`git`、`gh` 2.48.0 以上、エージェント CLI を入れ、ナーサリーを `nursery_ref` の版でチェックアウトします。
2. `[worker]` の `runner_id` をホスト用の名前（例: `vps`）にします。状態ストアは `git_branch` のままでも、ホストの永続ディスク上の `directory` でもかまいません。
3. 一回ごとに使い捨てのコンテナで動かします。例（systemd のタイマーから毎回呼ぶ）:

   ```sh
   docker run --rm --env-file /etc/garden/worker.env \
     -v /srv/garden/control-plane:/cp -w /cp garden-worker:latest \
     python3 /opt/nursery/garden.py --catalog garden.toml worker --once --runner-id vps --json
   ```

   `worker.env` には `GH_TOKEN`（機械用の身元）、`GARDEN_STATE_TOKEN`、エージェントの認証（`CLAUDE_CODE_OAUTH_TOKEN` など）と、コントロールプレーンが非公開なら `GARDEN_CONTROL_PLANE_TOKEN` だけを書き、権限を `0600` にします。

   常駐ホストには GitHub Actions のジョブトークンがないため、`GARDEN_CONTROL_PLANE_TOKEN` には運用担当者が作る細かい権限のトークン（対象はコントロールプレーンだけ、Contents: Read-only、有効期限あり）を使います。機械用の身元はコントロールプレーンに加えないままにします。このトークンは承認ブランチの取得にだけ使われ、エージェントとチェックのプロセスには渡りません（`env_allow` にも書けません）。トークンは HTTPS の origin にだけ付くため、ホスト上のコントロールプレーンのクローンは HTTPS の origin にしておきます（SSH の origin のままなら、ホストの SSH 鍵にコントロールプレーンの読み取り権限が必要です）。
4. タイマーは前回の実行が終わってから次を起こす設定（systemd の `OnUnitInactiveSec` など）にして、同じコントロールプレーンの実行を一本に保ちます。
5. 実行前に `garden --catalog garden.toml doctor --cloud-worker` を流し、`error` があれば着手させません。

## 5. 実運用の確認チェックリスト

上から順に確かめます。各項目の結果（Actions の実行 URL、Issue・PR の番号）を残しておくと、後でロードマップの完了条件に使えます。

### 5.1 準備

- [ ] 機械用の身元が、対象リポジトリと状態ストアの協力者（Write）になっている
- [ ] 承認ブランチで、機械用の身元の直接 push が拒否される
- [ ] `garden.toml` の `[hub].nursery_ref` と `worker.yml` の版が、クラウドワーカーを含む版（`v0.15.2` 以降）になっている
- [ ] 秘密 `GARDEN_TARGET_TOKEN`・`GARDEN_STATE_TOKEN`・Claude Code の認証（`CLAUDE_CODE_OAUTH_TOKEN`）と、変数 `GARDEN_AGENT_NPM_PACKAGES`・`GARDEN_PSTACK_ADAPTER`・`GARDEN_WORKER_REPOS`・`GARDEN_TRUST_PR_CODE` を登録した

### 5.2 書き込みなしの確認

- [ ] Run workflow（`dry_run` = true、`repo` = 対象 1 件）で、Preflight の `garden doctor --cloud-worker` に `error` がない（`state_store` が private と表示される）
- [ ] 同じ実行のログで、候補の Issue が手元の `garden worker --dry-run` と一致する

### 5.3 1 件を通す（MVP-11 の完了条件）

- [ ] 人（書き込み権限者）が対象の Issue に `garden:ready` を付ける
- [ ] Run workflow（`dry_run` = false）で、Issue に `runner=cloud-ci` 付きの着手マーカーが付き、機械用の身元が作った修正 PR ができる
- [ ] 次の実行（定期起動または Run workflow）の「PR の世話」で、PR に `garden:pr-ready` が付く（CI 失敗やレビュー指摘があれば一回分直して push する）
- [ ] `garden:pr-ready` の付いた PR に後からレビュー指摘が付くと、次の「PR の世話」で `garden:pr-ready` が外れ、指摘に対応する（JSON 出力の `pr_care.processed[].pr_ready_removed` に理由が残る）
- [ ] 状態ストアのブランチに `state.json` ができ、`last_run` が今回の実行になっている
- [ ] PR は自動でマージされず、人がマージする

### 5.4 安全側に止まることの確認

- [ ] 機械用の身元で `garden:ready` を付けた Issue には着手しない
- [ ] 手元のワーカー（`runner` が違う）が同じ Issue に有効な着手マーカーを付けている間、クラウドは手を引く
- [ ] 失敗した Issue は、解放マーカーの `retry_after` まで次の実行で選ばれない。`garden:ready` を付け直すと保留が解ける
- [ ] `garden hub wake` で Garden Cloud Worker が一回起動し、定期起動と同じ規則で候補を選ぶ
- [ ] §3.1 の送信ワークフローを置いた対象で、`garden:ready` を付けてから 10 分以内に着手する（ほかの実行がなく、利用枠が残っているとき）

### 5.5 全体を点検する

コントロールプレーンのルートで実行します。`gh` には、コントロールプレーンの管理権限があるアカウントでログインしておきます。

```sh
garden doctor --target . --all
```

各ガーデンの診断に加えて、次を調べ、直すものを急ぐ順に並べます。読むだけで、何も書き換えません。

| 項目 | 調べること |
| --- | --- |
| `secrets` / `variables` | 必要な秘密と変数の名前が登録されているか。値が正しいかは分からない |
| `worker_runs` | ワーカーが止められていないか、直近の実行が続けて失敗していないか（3 回で `error`）、48 時間以上動いていないか |
| `needs_human` | `garden:needs-human` が付いたまま開いている Issue と PR |
| `versions` | CLI、`worker.yml`、`hub-watch.yml`、`[hub].nursery_ref` の版が最新のリリースより古くないか |

エージェントのログインやサンドボックスなど、ランナーの中でしか分からないことは調べません。それらは、実行のたびに Preflight の `garden doctor --cloud-worker` が確かめます。`--skip-network` を付けると、GitHub に問い合わせる項目を省きます。

### 5.5 外部エージェント連携を使う場合

- [ ] `garden proposal migrate-store` の後、状態ストアの `state.json` に `proposal_store` が入っている
- [ ] 手元で採用した提案の Issue に、クラウドのワーカーが着手する（採用の照合が状態ストアの提案ストアで通る）
- [ ] 状態ストアの読み取りを壊した状態（例: `GARDEN_STATE_TOKEN` を一時的に外す）では、提案由来の Issue に着手しない

---

[ドキュメント案内](../README.md) · [ワーカーのクラウド実行設計書](../design/cloud-worker.md) · [ローカル常駐ワーカー運用ガイド](worker-launchd.md) · [使い方](usage.md) · [用語集](../../GLOSSARY.md)
