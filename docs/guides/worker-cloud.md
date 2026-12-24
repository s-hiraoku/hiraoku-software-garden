# クラウドワーカー運用ガイド（`garden worker` を手元の機械なしで動かす）

このガイドでは、コントロールプレーンの CI（GitHub Actions）で `garden worker` を定期的に動かし、`garden:ready` の Issue から修正 PR、`garden:pr-ready` までを手元の機械なしで進める手順をまとめます。後半では、常駐ホストで動かす手順と、実運用で確かめる項目のチェックリストを示します。

設計の背景と安全規則は [ワーカーのクラウド実行設計書](../design/cloud-worker.md) にあります。手元の Mac で動かす手順は [ローカル常駐ワーカー運用ガイド](worker-launchd.md) を参照してください。用語は [用語集](../../GLOSSARY.md) に従います。

最終マージは常に人が行います。クラウドでも `garden worker` / `garden work` / `garden pr-watch` は自動マージをしません。

---

## 1. 全体像

| 部品 | 置き場所 | 役割 |
| --- | --- | --- |
| `worker.yml` | コントロールプレーンの `.github/workflows/` | 30 分ごとの定期起動、手動起動、起床通知で `garden worker --once` を一回動かす |
| 機械用の身元 | 運用担当者とは別の GitHub アカウント（またはアプリ） | 対象リポジトリの Issue・ラベル・着手マーカー・ブランチ・PR を書く |
| 状態ストア | 非公開リポジトリの専用ブランチ（`git_branch`） | 一日の費用・回数の台帳、PR の世話の記録、外部エージェント連携の提案ストア |
| エージェントの認証 | Actions の秘密（`CLAUDE_CODE_OAUTH_TOKEN` か `ANTHROPIC_API_KEY` など） | エージェント CLI がモデルを呼ぶ |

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

空の非公開リポジトリ（例: `owner/garden-state`）を作ります。ブランチは最初の書き込みでワーカーが作ります。コントロールプレーン自身の承認ブランチは使えません（`garden doctor --cloud-worker` が拒否します）。

### 2.3 コントロールプレーンの `garden.toml` に `[worker]` を足す

```toml
[hub]
id = "personal-hub"
nursery_ref = "v0.9.2"

[worker]
runner_id = "cloud-ci"
default_agent = "gemini"        # 既定エージェント（"gemini" や "claude" に変更可）
fallback_agents = ["claude"]    # レート制限・利用上限・認証エラー・CLI 不在時のフォールバック順
max_runtime_sec = 3600          # worker.yml の timeout-minutes と合わせる
max_issues_per_run = 1
max_prs_per_run = 5
daily_cost_usd = 10.0           # 一日の費用上限（費用不明の実行は max_cost_usd で数える）
daily_max_runs = 20             # 一日にエージェントを動かす回数の上限
trusted_reviewers = []          # クラウドでは引数ではなくここから読む

[worker.state]
backend = "git_branch"
repository = "owner/garden-state"
branch = "garden-state"
```

承認ブランチへマージしてから使います。ワーカーは承認ブランチ上の設定だけを信頼します。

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
garden hub worker-workflow --hub . --nursery-ref v0.9.2  # 版を明示する
```

`worker.yml` が使うオプション（`--repo` など）は v0.6.0 で、非公開のコントロールプレーンから承認ブランチを取り直すための `GARDEN_CONTROL_PLANE_TOKEN` は v0.6.1 で、作者情報のない CI ランナーで PR の世話が commit するための代わりの作者は v0.6.2 で、対応したレビュー会話の resolve は v0.6.3 で、PR の世話のサンドボックスで一時フォルダやステップのフォルダから親の git リポジトリを見つけない設定は v0.6.4 で、レビューを待つ `[pr_watch] require_review` は v0.7.0 で、順番を決める `[worker.schedule]` は v0.8.0 で、`garden:pr-ready` の後に付いた指摘を拾う PR の世話は v0.8.1 で、レーンに分ける `--plan`・`--lane`・`--finish` は v0.9.0 で、Gemini サブスク枠（OAuth 復元）・複数アダプターの `GARDEN_PSTACK_ADAPTER`・レート制限時の自動フォールバックと既定エージェント設定は v0.9.2 で入ったため、`v0.9.2` より古い版のタグは拒否します。ブランチ名やコミットは確かめずに使います。

### 2.6 秘密と変数を登録する

コントロールプレーンの Settings → Secrets and variables → Actions に登録します。

| 種類 | 名前 | 内容 |
| --- | --- | --- |
| 秘密 | `GARDEN_TARGET_TOKEN` | 機械用の身元のトークン（§2.1） |
| 秘密 | `GARDEN_STATE_TOKEN` | 状態ストアへ push できるトークン。`github.token` には切り替わりません |
| 秘密 | `CLAUDE_CODE_OAUTH_TOKEN` または `ANTHROPIC_API_KEY` | Claude Code の認証。どちらか一方を登録する（§2.7） |
| 秘密 | `GEMINI_OAUTH_CREDS_JSON`（任意で `GEMINI_GOOGLE_ACCOUNTS_JSON`） | Gemini CLI をサブスク枠（OAuth）で動かす認証情報。手元でログインした `~/.gemini/oauth_creds.json` の JSON 全文を登録する（§2.8）。API キー従量課金を使う場合は代わりに `GEMINI_API_KEY` を登録し、両方は登録しない |
| 秘密 | `GEMINI_API_KEY`（または `GOOGLE_API_KEY`） | Gemini CLI を API キー従量課金で動かす場合だけ登録する（サブスク枠で使う場合は未登録にする） |
| 変数 | `GOOGLE_CLOUD_PROJECT` | Google Workspace / Code Assist 契約など OAuth で GCP プロジェクト指定が必要な場合だけ設定する |
| 変数 | `GARDEN_AGENT_NPM_PACKAGES` | ランナーに入れるエージェント CLI（例: `@google/gemini-cli @anthropic-ai/claude-code`）。空白区切り |
| 変数 | `GARDEN_PSTACK_ADAPTER` | 共通の開発ハーネスのスキルを入れる先のエージェント（例: `gemini claude`）。空白区切りで複数指定でき、空なら同期しない |
| 変数 | `GARDEN_WORKER_AGENT` | 既定エージェントの上書き（例: `gemini` や `claude`）。空なら `[worker].default_agent` や対象定義の既定を使う |
| 変数 | `GARDEN_WORKER_FALLBACK_AGENTS` | フォールバック先のエージェント順（例: `claude` や `claude gemini`、空白区切り）。空なら `[worker].fallback_agents` や対象定義の `[workflow].fallback_agents` を使う |
| 変数 | `GARDEN_WORKER_REPOS` | 定期起動で扱う対象リポジトリ ID（空白区切り）。空なら登録済みの全対象。ランナーに用意できないエージェントを使う対象を外すときに使う |
| 変数 | `GARDEN_TRUST_PR_CODE` | `true` にすると、OS のサンドボックスが使えないときに使い捨て VM を境界として PR のコードを動かす。GitHub ホストのランナー（実行ごとに作り直す VM）でだけ使う |

### 2.7 Claude Code の認証を選ぶ

| 方式 | 作り方 | 費用 |
| --- | --- | --- |
| 契約の枠（`CLAUDE_CODE_OAUTH_TOKEN`） | Pro / Max の契約でログインした手元で `claude setup-token` を実行し、表示された長期トークンを秘密に登録する | 契約の利用枠から使う。追加の利用を有効にしていなければ追加の請求はなく、枠を使い切るとその間は実行が失敗する。手元の Claude Code と枠を分け合う |
| API キー（`ANTHROPIC_API_KEY`） | Claude Console で発行する | 使った分だけ従量課金。`daily_cost_usd` で上限を設ける |

両方を登録すると、Claude Code は `ANTHROPIC_API_KEY` を優先し、従量課金になります。使わない方は登録しないでください。

契約の枠を使うときの注意は次のとおりです。

- **超過分の請求**: 契約側で追加の利用（usage credits）を有効にしていると、枠を超えた分が請求され、枠を使い切っても実行が止まりません。止めたい場合は追加の利用を無効にするか、契約側で上限額を設けます。
- **回数を抑える**: エージェントは費用を返さないことがあり、`daily_cost_usd` が効かない場合があります。`daily_max_runs` で一日の回数を抑えます。
- **使い方の範囲**: 契約の利用枠は、本人の通常の個人利用を前提にしています。自分の対象リポジトリで、改変していない Claude Code を自分の契約で動かす範囲にとどめ、ほかの人の依頼を自分の契約で処理する使い方はしません。利用が多い場合や業務で使う場合は API キーを使います。最新の条件は提供元の利用規約と案内で確かめてください。

### 2.8 Gemini CLI の認証を選ぶ（サブスク枠 / API キー）

| 方式 | 作り方 | 費用 |
| --- | --- | --- |
| サブスク枠 / OAuth（`GEMINI_OAUTH_CREDS_JSON`） | 手元で `gemini` を起動して Google アカウントでログインし、生成された `~/.gemini/oauth_creds.json` の内容をそのまま秘密 `GEMINI_OAUTH_CREDS_JSON` に登録する（必要なら `~/.gemini/google_accounts.json` を `GEMINI_GOOGLE_ACCOUNTS_JSON`、Workspace 契約等で要る場合は変数 `GOOGLE_CLOUD_PROJECT` も設定） | 契約のサブスク利用枠から使う（API キー従量課金は発生しない）。枠を使い切る・トークンが失効すると失敗し、設定済みのフォールバック先（`claude`）へ自動で切り替わる |
| API キー（`GEMINI_API_KEY`） | Google AI Studio で発行する | 従量課金 |

`GEMINI_OAUTH_CREDS_JSON` と `GEMINI_API_KEY`（または `GOOGLE_API_KEY`）を同時に登録すると、Gemini CLI は API キーを優先します。サブスク枠だけで使う場合は API キー側の秘密は登録しないでください（対象定義の `[agents.gemini]` に `env_allow = []` または `env_allow = ["GOOGLE_CLOUD_PROJECT"]` を明示すると、プロセス側にも API キーが渡らなくなります）。

サブスク枠（OAuth）を使うときの注意は次のとおりです。

- **`worker.yml` での復元と保護**: `worker.yml` は `GEMINI_OAUTH_CREDS_JSON` を専用ステップで `0600` の `~/.gemini/oauth_creds.json` に復元し、`~/.gemini/settings.json` の `security.auth.selectedType` を `oauth-personal` に設定します。`GEMINI_OAUTH_CREDS_JSON` 自体は `doctor` / `worker` / チェックの環境変数には渡らず、`pr-watch` のサンドボックスでもチェックや他アダプターから `oauth_creds.json` の読み取りを遮断します。
- **対象定義の `allow_unknown_cost = true`**: Gemini CLI の `-o json` は費用（`total_cost_usd`）を返さないため、`[agents.gemini]` に `allow_unknown_cost = true` を設定し、一日の上限は `[worker].daily_max_runs` で抑えます。
- **トークン失効と利用条件**: OAuth のリフレッシュトークンが失効・取り消しされた場合はフォールバック先へ切り替わります。復旧時は手元でログインし直して秘密を更新してください。また、個人向け Google AI Pro / Ultra・Google Workspace 契約での CLI 利用範囲や最新の提供条件は Google の案内・利用規約で確かめてください。

### 2.9 Claude と Gemini の併用・既定設定・自動フォールバック

対象のガーデン定義（`.garden/garden.toml` または `gardens/<repo>/garden.toml`）に Claude と Gemini の両方を定義しておくと、ワーカーは既定のエージェントで実行し、レート制限（429）・利用枠上限・過負荷（503/529）・認証エラー（OAuth トークン失効を含む）・CLI 不在で動作できなかった場合に、ワークツリーに変更が残っていないことを確認したうえでフォールバック先へ自動で切り替えます（Issue 実行と PR の世話の双方で有効）。仕様判断（`needs_spec_decision`）・`blocked`・事後ガード違反・日次上限到達ではフォールバックしません。

```toml
[agents.gemini]
adapter = "gemini"
command = ["gemini", "-p", "Follow the task instructions from stdin.", "-o", "json", "--approval-mode", "auto_edit"]
env_allow = []
timeout_sec = 900
allow_unknown_cost = true

[agents.claude]
adapter = "claude"
command = ["claude", "-p", "{prompt}", "--output-format", "json"]
timeout_sec = 900
max_cost_usd = 1.5

[workflow]
default_agent = "gemini"
fallback_agents = ["claude"]
```

既定エージェントの優先順位は、① 手動起動の `agent` 入力 / `--agent` / `GARDEN_WORKER_AGENT`、② コントロールプレーンの `[worker].default_agent`（既定は `gemini`、`claude` へ切り替え可）、③ 対象定義のステップ / `[workflow].default_agent` です。`garden doctor --cloud-worker` は候補チェーンのうち 1 つ以上が利用可能であれば `warn` にとどめて実行を継続し、すべて利用不可のときだけ `error` で止めます。

## 3. 起動と停止

- **定期起動**: 30 分ごと。`worker.yml` の `cron` で変えられます。
- **手動起動**: Actions → Garden Cloud Worker → Run workflow。`repo` に対象リポジトリ ID、`agent` に一時的な優先エージェント（例: `claude`）、`dry_run` で書き込みなしの確認ができます。
- **起床通知**: `garden hub wake`（コントロールプレーンの `origin` へ `repository_dispatch` の `garden-wake` を送る）で一回早く起こします。中身は運ばないので、偽の起床通知が届いても余分に一回動くだけです。届かなかった分は定期起動が拾います。送る側には、コントロールプレーンへのワークフロー起動権限（Contents の書き込み）が要ります。
- **Issue と PR の変化で起こす（任意）**: 対象リポジトリに送信用のワークフローを置くと、Issue に `garden:ready` が付いたときと、ワーカーの PR が変化したとき（開かれた、CI が終わった、レビューが付いた、マージされた、閉じられた）に起床通知を送ります。次の定期起動を待たずに、着手と「PR の世話」が動きます。詳しくは §3.1。
- **止める**: Actions の画面で `worker.yml` を Disable にします。実行中の一回は最後まで進みます。着手マーカーは期限（`max_runtime_sec` ＋余裕）で切れます。

同じコントロールプレーンの実行は `garden-worker-<hub_id>` の同時実行グループで一本になります。手元のワーカーと同じ対象・同じ受付ラベルを定常的に両方で動かす構成は採りません。手元から移すときは、クラウドを `dry_run` で動かして候補が手元と一致することを確かめ、手元の定期起動を止めてから、クラウドの書き込みを有効にします。

### 3.1 Issue と PR の変化で起こす送信ワークフロー

対象リポジトリで次を実行し、できた `.github/workflows/garden-wake.yml` を対象リポジトリの既定ブランチへマージします。

```sh
garden hub wake-workflow --target . --repository owner/control-plane --ci-workflow "CI"
garden hub wake-workflow --target . --repository-from-variable --ci-workflow "CI"   # コントロールプレーン名をファイルに書かない
```

- **起こす条件はイベントの値だけで決まる**: AI や、Issue と PR の本文は判断に使いません。
- **Issue で起こす条件**: 開いている Issue に `garden:ready` が付いたとき。ほかのラベルでは送りません。付けた人の権限は、起きたワーカーが着手の前に確かめます。
- **PR で起こす条件**: 次のどれかで、PR の head ブランチが `garden/` で始まり、同じリポジトリのもの（フォークではない）のとき。
  - `--ci-workflow` に挙げたワークフローの実行が終わった（成否を問わない）。省略すると、対象リポジトリの `.github/workflows/` にある全ワークフローの `name:` を使います
  - PR にレビューが付いた
  - PR が開かれた、開き直された、マージされた、または閉じられた
- **すぐには起きない操作**: 対象リポジトリの GitHub Actions が、標準の `GITHUB_TOKEN` でラベルを付けたり PR をマージしたりしたときは、このワークフロー自体が起動しません（[GitHub の仕様](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow#triggering-a-workflow-from-a-workflow)）。`GARDEN_WAKE_TOKEN` を登録しても変わらず、次の定期起動が拾います。すぐに起こしたい場合は、その操作に GitHub App のトークンか個人のアクセストークンを使うか、操作の後に `garden hub wake` を実行します。
- **送るもの**: 固定の `garden-wake` だけで、中身は付けません。ワーカーは通知の内容ではなく GitHub の今の状態から、PR の世話と着手を決めます。同じ入力からは常に同じファイルが生成されます。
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

- 計画が選んだ Issue だけに着手します。着手の直前に、計画が最新か、依存先、ワーカーの PR、残り時間を確かめ直します。どれかを満たさなければ見送り、次の実行で計画を作り直します。
- 計画を作れないか、状態ストアに保存できなければ、着手しません。
- 既定では Issue が変えるファイルが着手前に分からないため、**一つのガーデンで開くワーカーの PR は一つだけ**です。次の Issue は、その PR がマージされるか閉じるまで待ちます。別のガーデンの Issue は待ちません。ファイルを見積もらせる設定は §3.3 にあります。
- `max_runtime_sec` の残りが、ガーデン定義の `max_duration_sec` 以下なら、次の Issue を始めません。`max_issues_per_run` を 2 以上にするときは、`worker.yml` の準備の時間を見込んで、`max_runtime_sec` を `timeout-minutes` より短くします。

### 3.3 Issue を並列に動かす

`mode = "on"` にした後、v0.9.1 以降の `worker.yml` で使えます。古い版から上げるときは、先に `[hub].nursery_ref` を v0.9.1 以降にしてから `worker.yml` を作り直します。`worker.yml` は三つのジョブに分かれています。

| ジョブ | すること |
| --- | --- |
| `plan` | 着手する Issue を決め、ガーデンごとのレーンに分ける |
| `lane` | 一つのレーンを、専用のランナーで処理する。複数が同時に動く |
| `finish` | 結果と費用を記録し、続けて着手できる Issue があればもう一度起動する |

次の順に進めます。

1. **`worker.yml` を新しい形にします。** 変えていなければ `garden hub worker-workflow --hub . --force` で作り直します。準備の手順を足している場合は、新しいファイルを別の場所に作り、足した手順を写します。`lane` にはすべて、`plan` にはエージェント CLI を動かすのに要るものだけを入れます。`finish` には何も足しません。
2. **別のガーデンどうしを並列にします。** 次の設定を承認ブランチへマージします。

   ```toml
   [worker]
   max_issues_per_run = 4        # 全レーンの合計。1 のままだと並列にならない

   [worker.schedule]
   mode = "on"
   analysis = "agent"            # 変えるファイルをエージェントに見積もらせる
   max_parallel = 2              # 同時に動かすレーンの数
   ```

3. **見積もりの一致率を見ます。** ワーカーの PR ができるたびに、見込みと実際の変更ファイルを比べます。結果は実行の要約と `garden schedule` の `accuracy` に出ます。
4. **同じガーデンの中も並列にします。** 一致率に納得できたら `max_parallel_per_garden = 2` を足します。見込みが重ならない Issue だけを、二つまで同時に進めます。PR の競合が増えなければ、5 まで上げられます。そのときは `max_issues_per_run` と `max_parallel` も、動かしたいレーンの数以上にします。

知っておくこと:

- **一日の上限は増えません。** `daily_max_runs` と `daily_cost_usd` は、全ガーデンの実装、PR の世話、見積もりの合計です。見積もりは、新しい Issue か本文の変わった Issue があるときに、ガーデンごとに 1 回分を使います。並列にすると上限に早く届くので、`daily_max_runs` を見直してください。
- **CI の実行時間は増えます。** レーンごとに準備の手順が動きます。GitHub Actions では、非公開リポジトリの無料枠と、アカウント全体で同時に動かせるジョブの数（プランで決まる。[制限の一覧](https://docs.github.com/en/actions/reference/limits)）にも注意してください。ジョブの数を超えたレーンは、空きを待って動きます。着手も PR の世話もない起動では、`plan` だけが動きます。
- **見積もれなかった Issue は、今までどおり 1 件ずつ進みます。** 見積もりの失敗で実行が止まることはありません。
- **元に戻すとき**は `mode` を `off` にします。`worker.yml` はそのままで、一本のレーンが今までと同じように動きます。
- `garden doctor --cloud-worker` は、設定と `worker.yml` が食い違って並列にならないときに `worker_schedule` の警告を出します。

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
- [ ] `garden.toml` の `[hub].nursery_ref` と `worker.yml` の版が、クラウドワーカーを含む版（`v0.9.2` 以降）になっている
- [ ] 秘密 `GARDEN_TARGET_TOKEN`・`GARDEN_STATE_TOKEN`・Claude Code の認証（`CLAUDE_CODE_OAUTH_TOKEN` か `ANTHROPIC_API_KEY` の一方）と、変数 `GARDEN_AGENT_NPM_PACKAGES`・`GARDEN_PSTACK_ADAPTER`・`GARDEN_WORKER_REPOS`・`GARDEN_TRUST_PR_CODE` を登録した

### 5.2 書き込みなしの確認

- [ ] Run workflow（`dry_run` = true、`repo` = 対象 1 件）で、Preflight の `garden doctor --cloud-worker` に `error` がない（`state_store` が private と表示される）
- [ ] 同じ実行のログで、候補の Issue が手元の `garden worker --dry-run` と一致する

### 5.3 1 件を通す（MVP-11 の完了条件）

- [ ] 人（書き込み権限者）が対象の Issue に `garden:ready` を付ける
- [ ] Run workflow（`dry_run` = false）で、Issue に `runner=cloud-ci` 付きの着手マーカーが付き、機械用の身元が作った修正 PR ができる
- [ ] 次の実行（定期起動または Run workflow）の「PR の世話」で、PR に `garden:pr-ready` が付く（CI 失敗やレビュー指摘があれば一回分直して push する）
- [ ] `garden:pr-ready` の付いた PR に後からレビュー指摘が付くと、次の「PR の世話」で `garden:pr-ready` が外れ、指摘に対応する（JSON 出力の `pr_care.processed[].pr_ready_removed` に理由が残る）
- [ ] 状態ストアのブランチに `state.json` ができ、その日の `runs` と費用が増えている
- [ ] PR は自動でマージされず、人がマージする

### 5.4 安全側に止まることの確認

- [ ] 機械用の身元で `garden:ready` を付けた Issue には着手しない
- [ ] 手元のワーカー（`runner` が違う）が同じ Issue に有効な着手マーカーを付けている間、クラウドは手を引く
- [ ] 失敗した Issue は、解放マーカーの `retry_after` まで次の実行で選ばれない。`garden:ready` を付け直すと保留が解ける
- [ ] `daily_max_runs` を 1 にすると、その日の 2 回目の着手をしない
- [ ] `garden hub wake` で Garden Cloud Worker が一回起動し、定期起動と同じ規則で候補を選ぶ
- [ ] §3.1 の送信ワークフローを置いた対象で、`garden:ready` を付けてから 10 分以内に着手する（ほかの実行がなく、一日の上限に達していないとき）

### 5.5 外部エージェント連携を使う場合

- [ ] `garden proposal migrate-store` の後、状態ストアの `state.json` に `proposal_store` が入っている
- [ ] 手元で採用した提案の Issue に、クラウドのワーカーが着手する（採用の照合が状態ストアの提案ストアで通る）
- [ ] 状態ストアの読み取りを壊した状態（例: `GARDEN_STATE_TOKEN` を一時的に外す）では、提案由来の Issue に着手しない

---

[ドキュメント案内](../README.md) · [ワーカーのクラウド実行設計書](../design/cloud-worker.md) · [ローカル常駐ワーカー運用ガイド](worker-launchd.md) · [使い方](usage.md) · [用語集](../../GLOSSARY.md)
