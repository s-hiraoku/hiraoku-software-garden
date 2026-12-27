# ナーサリーとガーデンの使い方

初めて導入するときは、[最短手順](quickstart.md)から始めてください。

この文書では、対象リポジトリにガーデンを導入して運用する手順、ナーサリーのカタログで複数リポジトリを管理する方法、およびナーサリー自身を開発して検証する手順をまとめます。

設計の全体像は [ソフトウェアガーデン概要設計書](../design/overview.md)、技術仕様と全 CLI オプションは [ソフトウェアガーデン詳細設計書](../design/detailed-design.md)、現在の実装範囲と制約は [現在の MVP 設計](../evolution/current-mvp.md) を参照してください。

---

## 1. 必要なもの

- [uv](https://docs.astral.sh/uv/)（推奨）または [pipx](https://pipx.pypa.io/)。ナーサリーの CLI をインストールせずにその場で実行するために使います。
- Python 3.11 以上（CLI は標準ライブラリだけで動きます）。
- Git。
- GitHub CLI `gh`（任意。`garden doctor` のブランチ保護の確認、`garden report` の Issue / PR 投稿、`garden reflect` の PR 作成と自動マージに使います）。
- 共通の開発ハーネス pstack（任意。`garden doctor` が導入状況を確認します）。

---

## 2. CLI を実行する

ナーサリーをクローンしたりインストールしたりする必要はありません。対象リポジトリのルートで、次の 1 行を実行します。

```sh
uvx --from git+https://github.com/s-hiraoku/hiraoku-software-garden garden init --target .
```

uv がない環境では pipx を使います。

```sh
pipx run --spec git+https://github.com/s-hiraoku/hiraoku-software-garden garden init --target .
```

どちらも GitHub からナーサリーを取得し、一時的な環境で `garden` コマンドを実行します。テンプレートもパッケージに含まれているため、`init` から `doctor`、`run` まで同じ方法で使えます。以降の例では、次のエイリアスを設定したものとして `garden` と省略して書きます。

```sh
alias garden='uvx --from git+https://github.com/s-hiraoku/hiraoku-software-garden garden'
```

---

## 3. 対象リポジトリにガーデンを導入する

### 手順 1: ガーデンの雛形を生成する

対象リポジトリに対して `garden init` を実行します。ファイル構成から型を自動で判定し、テンプレートからガーデン定義と仕様の雛形を生成します。現在使えるテンプレートは `cli`、`web-frontend`、`http-api`、`library` の 4 種類です。判定できない場合や明示したい場合は `--type <型名>` を指定します。

```sh
garden init --target path/to/your-repo
# 別の版に固定する場合（既定は、実行した CLI と同じリリース版）:
garden init --target path/to/your-repo --nursery-ref <commit-sha-or-tag>
```

クラウドのワーカーに任せるリポジトリなら、`--with-wake-workflow --hub <コントロールプレーンの clone>` を付けると、Issue と PR の変化をワーカーに知らせるワークフローも置きます（[クラウドワーカー運用ガイド §3.1](worker-cloud.md#31-issue-と-pr-の変化で起こす送信ワークフロー)）。

`--nursery-ref` には、ナーサリーリポジトリに実在するブランチ名、タグ、またはコミット SHA を指定してください。未発行のタグを指定すると、生成された GitHub Actions ワークフローが参照解決に失敗します。

生成されるファイルは次のとおりです。既存のファイルは `--force` を付けない限り上書きしません。

| ファイル | 役割 |
| --- | --- |
| `.garden/garden.toml` | ガーデン定義。承認済み仕様、チェック、委譲範囲（必要に応じ `[agents.*]`・`[workflow]`・明示 `[flows.*]`）を書く。`v2` テンプレート既定では `[flows.*]` / `[[triggers]]` を省略し、`verify` / `implement` を自動合成する |
| `.garden/.gitignore` | 実行記録（`runs/`）と作業用ワークツリー（`worktrees/`）をコミット対象から外す |
| `docs/specs/<リポジトリ名>.md` | 仕様の雛形（`status: draft`） |
| `.github/workflows/garden.yml` | PR ごとにガーデンを動かす GitHub Actions ワークフロー |
| `.garden/harness/ui-smoke.mjs`（`web-frontend` のみ） | Playwright の画面テストを動かし、結果を判定に変えるハーネス |
| `playwright.config.mjs`、`e2e/smoke.e2e.mjs`（`web-frontend` のみ） | Playwright の設定と最初の画面テスト。対象に `playwright.config.*` があれば置かない |

### 手順 2: 仕様とチェックを整える

1. `docs/specs/<リポジトリ名>.md` に目的、受け入れ条件（`AC-xxx`）、不変条件（`INV-xxx`）を書きます。
2. `.garden/garden.toml` の初期チェック（例: `[checks.smoke]`）にある仮のコマンドを、対象リポジトリの実際のテストやチェックに置き換えます。仮のコマンドは何も確かめていないため、置き換えるまで判定は `INCONCLUSIVE` です。`command` は引数の配列で書き、`covers` にはそのチェックが確かめる条件 ID を並べます。
3. 仕様のすべての条件を、いずれかのチェックの `covers` で覆います。チェックのない条件は「確認できなかった」と扱われ、判定が `INCONCLUSIVE` になります（雛形の初期状態では `INV-001` に対応するチェックが未設定のため、必要に応じて追加するか `covers` を合わせます）。
4. 仕様のフロントマターを `status: approved` にして、承認ブランチ（既定は `main`）にマージします。

ガーデンは、CLI またはワークフローで指定された信頼できる承認ブランチ（既定 `main`、変更時は `--approval-branch`）にマージされた仕様とガーデン定義だけを評価の基準（Trust Anchor）にします。作業中のブランチで仕様や定義を書き換えても判定の基準は変わらず、書き換えたことが実行記録に残ります。今後対応予定の項目を含むスキーマの定義は [詳細設計書 §2](../design/detailed-design.md#2-ガーデン定義スキーマgardengardentoml) を参照してください。

#### 画面のある対象を Playwright で確かめる

`web-frontend` の雛形は、実際のブラウザで画面を操作するチェック `ui_smoke` を持ちます。

1. 対象に Playwright を追加します。

   ```sh
   npm install --save-dev @playwright/test
   ```

2. `playwright.config.mjs` の起動コマンドを対象に合わせます。Vite と Next.js はそのまま動きます。
3. `e2e/smoke.e2e.mjs` の AC-001 のテストに主要な操作を書き、`test.fixme` を `test` に変えます。

| 結果 | 判定 |
| --- | --- |
| すべてのテストが合格 | 合格（`0`） |
| テストの失敗、アプリを起動できない | 不合格（`1`） |
| 書いていないテスト（`test.fixme`、`test.skip`）が残る、テストがない、依存を復元できない、ブラウザがない、ポートが使用中 | 確かめられない（`75`） |

`node_modules` がなければ、`package-lock.json` か `pnpm-lock.yaml` から依存を復元します。ブラウザは実行環境の Chrome を使います。GitHub Actions の `ubuntu-latest` には最初から入っています。失敗したときの画面の写しは、実行記録の `evidence/test-results/` に残ります。

すでに `garden init` を済ませた対象や External モードの対象には、このファイルは自動では入りません。[雛形のファイル](../../templates/web-frontend/v2/)を写し、`[checks.ui_smoke]` を足します。

### 手順 3: 診断する

```sh
garden doctor --target path/to/your-repo
```

Git の状態、ガーデン定義の妥当性、承認済み仕様の有無、チェックコマンドを起動できるか、pstack の導入状況、`.garden/.gitignore`、承認ブランチの保護を確認します。`error` が一つでもあると終了コード `1`、Git 異常や定義読込不可では終了コード `2` を返します。リモートのブランチ保護確認を省くときは `--skip-network`（`--probe-mcp` の MCP 実接続確認は無効化しません）、機械で読むときは `--json` を付けます。

`--all` を付けると、上の確認に加えて、人を待って止まっている Issue と PR、ナーサリーの版の遅れもまとめて調べ、直すものを急ぐ順に並べます。コントロールプレーンで実行すると、登録したすべてのガーデンと、クラウドのワーカー（秘密と変数の登録、最近の実行）も調べます。詳しくは[クラウドワーカー運用ガイド §5.5](worker-cloud.md#55-全体を点検する)を参照してください。

### 手順 4: 手元でフローを実行する

```sh
garden run verify --target path/to/your-repo
garden report path/to/your-repo/.garden/runs/<run_id>
```

`garden run` はガーデン定義のフローを実行し、判定と実行記録の場所を JSON で出力します（旧 `v1` テンプレートで作成した明示フロー定義では `verify_only` を指定します）。フロー名に `auto` を渡すと、`--trigger-event` と `--trigger-action` に一致する `[[triggers]]`（または極薄 TOML の既定トリガー）からフローを自動解決します。

- 実行記録は `.garden/runs/<run_id>/` に残り、`garden report` で人が読める要約（Markdown または `--format json`）にできます。
- 同じコミット、同じ承認済み仕様、同じ定義ですでに `SATISFIED` になっている場合は再実行を省きます（CI では `--check-github-markers` により Issue / PR の HTML マーカーも照合します）。やり直すときは `--force` を付けます。
- `fix_and_retry` や実装ステップを含むフローでは `[agents.<名前>]` に `codex` / `claude` / `gemini` / `antigravity` / `custom` / `mock` の各アダプターを指定でき、エージェントの応答を `response.json` へ正規化したうえで事後ガードで変更範囲を検証します。
- Issue 起票からマージ可能 PR までを 1 コマンドで実行する場合は `garden work --target path/to/your-repo --issue <番号>` を使います（実装・検証・PR 作成後に `garden pr-watch` で CI 失敗・コンフリクト・レビュー指摘を上限回数内で自動修正し、マージ可能になったら `garden:pr-ready` を付けて停止します。`auto_merge` 設定があっても `work` からは `propose_pr` を上限とし、最終マージは人が行います）。既存 PR の監視・自動修正だけを行う場合は `garden pr-watch <PR番号> --target path/to/your-repo` を使います（PR 側コードの実行は環境変数を浄化したうえで OS サンドボックスまたは `--sandbox-cmd` で隔離し、隔離手段のない環境では `--trust-pr-code` なしでは安全側停止します）。
- GitHub Issue に `garden:ready` ラベルを付けて自動消化させたい場合は `garden worker` を使います（`--once` と macOS `launchd` による定期実行手順は [ローカル常駐ワーカー運用ガイド](worker-launchd.md) を参照してください）。

| 判定 | 終了コード | 意味 |
| --- | --- | --- |
| `SATISFIED` | `0` | すべての条件をチェックで確かめられた |
| `UNSATISFIED` | `1` | 満たしていない条件がある |
| `INCONCLUSIVE` | `3` | 確かめられなかった条件がある（チェックがない、環境不備、結果を判断できないなど） |
| `NEEDS_HUMAN` | `4` | 人の判断が必要になった（仕様未承認、仕様判断の問い、委譲範囲外の変更、時間の上限超過など） |
| `ABORTED` | `5` | `on_fail = "abort"` などの指定により、フローを途中で打ち切った |

CLI の引数やガーデン定義に誤りがある場合は、終了コード `2` を返します。

### 手順 5: GitHub Actions で動かす

生成された `.github/workflows/garden.yml` をコミットすると、ナーサリーの再利用ワークフロー（[garden-reusable.yml](../../.github/workflows/garden-reusable.yml)）が呼ばれます。このワークフローは対象チェックアウト外の `$RUNNER_TEMP` にナーサリーの CLI を取得して `garden run` を実行し、実行記録をアーティファクトとして保存して、結果を PR にコメントします。

| 起動のきっかけ | 実行するフローと条件 |
| --- | --- |
| PR の作成・更新 | `auto`（`.garden/garden.toml` の `[[triggers]]` または極薄 TOML の既定トリガーから解決。`v2` 雛形は `verify`、旧 `v1` 雛形は `verify_only`） |
| PR に `/garden resume` とコメント | `verify`（旧 `v1` 雛形は `verify_only`。PR の `refs/pull/<番号>/head` をチェックアウトして実行。コメント投稿者が `OWNER`、`MEMBER`、`COLLABORATOR` のいずれかである必要がある。PR 以外の Issue では `garden` ジョブがスキップされる） |
| Issue または PR に `/garden feedback <分類> <内容> --run-id <実行ID>` とコメント | [garden-feedback-reusable.yml](../../.github/workflows/garden-feedback-reusable.yml) で介入レコードを記録（`OWNER`、`MEMBER`、`COLLABORATOR` のみ実行可。`open_pr: true` で PR 永続化も可能） |
| 手動実行（`workflow_dispatch`） | 入力で指定したフロー |

判定が `SATISFIED` 以外のときはジョブが失敗します。承認ブランチを保護し、このジョブを必須のチェックにすると、確かめられていない変更をマージできなくなります。

---

## 4. 共通の開発ハーネスと対象固有のハーネスを整える

共通の開発ハーネスと対象固有のハーネスの責務分担は [用語集（ユビキタス言語）](../../GLOSSARY.md) と [概要設計書 §4](../design/overview.md#4-ナーサリー対象リポジトリ実行環境の責務)、各環境（Antigravity / Cursor / Claude Code / Codex / CI）向けの詳しい導入手順は [ハーネス導入ガイド](harness-setup.md) を参照してください。導入時は次の手順で環境を整えます。

1. **不足要件と登録済みハーネスを確認する。** `garden harness list` でナーサリーに登録された共通の開発ハーネス（`harnesses/*.toml`）を確認し、`garden harness guide --target .` で不足している必須スキル・必須 MCP とテンプレート標準パターンの差分を確認します。
2. **共通の開発ハーネスを配置する。** `.garden/garden.toml` の `[common_harness]`（複数併用時は `[[common_harnesses]]`）で使う共通の開発ハーネスと固定 SHA を宣言し、`garden harness sync --target . --adapter <antigravity|cursor|claude|codex|gemini|repo> --apply` で宣言済みの全ハーネス（例: [harnesses/pstack.toml](../../harnesses/pstack.toml)・[harnesses/mattpocock-skills.toml](../../harnesses/mattpocock-skills.toml)）を固定 SHA 検証付きで同期します（既定はドライラン。`--name <名前>` や `--all` で対象指定もでき、`sync-pstack` は `pstack` 専用の後方互換エイリアスとして使えます）。
3. **対象固有のハーネスを対象リポジトリへ実装する。** 製品の起動、操作、期待結果の確認、および環境不備（終了コード `75`）と挙動不一致（終了コード `1`）の切り分けを行うチェックコマンドを対象リポジトリに置きます。
4. **`.garden/garden.toml` からチェックと必須要件を結びつける。** `[checks.<名前>]` と必要に応じて `required_skills` / `required_mcp` を設定し、`garden doctor --strict-harness --probe-mcp` で起動・設定・MCP 疎通を確かめます。
5. **再発した失敗をチェックへ取り込む。** 手直しが必要になった場合は `garden feedback` で介入を記録し、対象固有のハーネスへ再発防止チェックを追加してから再実行で効果を確認します。

---

## 5. ナーサリーのカタログで複数リポジトリを管理する

ナーサリーの [garden.toml](../../garden.toml)（カタログ）に対象リポジトリを登録すると、ナーサリーから複数の対象リポジトリのチェックや健全性をまとめて確認できます。カタログはナーサリーのチェックアウトにあるため、この操作はナーサリーをクローンして行います。

### リポジトリを登録する

`garden register` を使うか、[garden.toml](../../garden.toml) に直接追記します。`--check` を省略できるのは対象リポジトリに `.garden/garden.toml` が既にある場合だけで、その場合は `garden doctor --target . --skip-network` が自動登録されます。任意のテストコマンドを登録する場合は `--check` で明示します。

```sh
python3 garden.py register path/to/my-cli \
  --description "メッセージ送受信を確認する CLI" \
  --check python3 -m unittest
```

上記コマンドで `garden.toml` に追加されるエントリ形式は次のとおりです。

```toml
[repositories.my-cli]
path = "my-cli"                                   # --workspace（既定はナーサリーの親ディレクトリ）からの相対パス、または絶対パス
remote = "https://github.com/you/my-cli.git"      # 対象のチェックアウトで git remote get-url が返す取得 URL
description = "メッセージ送受信を確認する CLI"
check = ["python3", "-m", "unittest"]
```

### 一覧・チェック・横断監視

```sh
python3 garden.py list
python3 garden.py check my-cli
python3 garden.py status --skip-network
```

別のワークスペースやカタログファイルを使うときは、サブコマンドの前に `--workspace` と `--catalog` を付けます。

```sh
python3 garden.py --workspace "$PWD/../projects" --catalog my-garden.toml check my-repo
```

`check` の標準出力は JSON で、対象、実行コマンド、開始前のコミットと変更の有無、結果を記録します。

| 結果 | 意味 |
| --- | --- |
| `passed` | チェックコマンドの終了コードが `0` |
| `failed` | チェックコマンドが非ゼロで終了。原因は標準エラーのログを確認する |
| `unavailable` | チェックアウトが見つからない、取得 URL が一致しない、Git 情報を読めない、コマンドを起動できないなどの理由で実行できなかった |

全件成功で終了コード `0`、失敗または実行不可があれば `1`、未登録の対象や引数・カタログ不正は `2` を返します。

---

## 5.5 外部コントロールプレーンで複数リポジトリを無汚染監視する（External モード）

対象リポジトリに `.garden/` やワークフローを置かずに複数リポジトリを横断監視したい場合は、ユーザー自身の管理リポジトリ（コントロールプレーン）を作成して External モードで運用します（詳細は [外部コントロールプレーン設計書](../design/external-control-plane.md)）。コントロールプレーンのカタログ名はルート直下の `garden.toml` 固定です。`garden hub init|add|watch` と `garden proposal` は同じ解決を使い、別名の `--catalog` を終了コード `2` で拒否します。`--hub` / `--target` / `--catalog` を省略したときはカレントディレクトリの `garden.toml` を使います。

```sh
# 1. 空のコントロールプレーンリポジトリを初期化（[hub].id・gardens/・hub-watch.yml を生成）
garden hub init --target . --hub-id personal-hub --nursery-ref v0.15.1

# 2. 対象リポジトリを External（無汚染）モードで登録
garden hub add https://github.com/you/my-cli.git --type cli

# 3. 仕様原本（gardens/my-cli/specs/*.md）を status: approved にして main へコミット後、一括監視
garden --catalog garden.toml status --no-self --skip-network
garden --catalog garden.toml hub watch --flow verify --json

# 4. 対象リポジトリへ Commit Status（garden/<hub_id>/<flow>）を書き戻す場合
garden --catalog garden.toml hub watch --flow verify --post-commit-status --json
```

クラウドのワーカーを使う場合は、`garden hub init` に `--with-worker-workflow --state-repository <非公開の owner/repo>` を付けると、PR の世話と実装を分けた運用ループまで設定されます。`worker.yml` が求める版以上の `--nursery-ref` を指定する必要があります（詳しくは[クラウドワーカー運用ガイド](worker-cloud.md)）。

`garden hub init` が生成する `.github/workflows/hub-watch.yml` は、実行の結果（`run.json`、`summary.md`、停止の診断の `diagnostics.json`）を Actions Artifact として 30 日間保存します。エージェントとチェックの生の出力（`steps/`）は保存しません。Git にも入りません。ただし、止まった理由や人への問いの短い文は、この保存物に残ります。エージェントが書いた文は、トークンの形の文字列と、名前が秘密を示す環境変数の値を伏せますが、すべての秘密を見分けられるわけではありません（[停止の診断](worker-cloud.md#36-gardenneeds-human-で止まった理由を調べる)）。公開リポジトリの Actions Artifact は GitHub にログインした誰でも取得できるため、見せたくない内容が混ざりうる場合は、コントロールプレーンを非公開にしてください。定期実行（`schedule`）での Commit Status 書き戻しは既定で無効ですが、コントロールプレーン側リポジトリ変数 `GARDEN_POST_COMMIT_STATUS=true` と書き込み用トークン `secrets.GARDEN_TARGET_TOKEN` を設定すると定期実行でも書き戻されます。

個別コマンドも `--garden-dir gardens/<repo-id>` を付けることで、対象リポジトリを汚さずに実行できます（`doctor` / `run` / `spec-diff` / `plan` / `feedback` / `metrics` / `work` / `pr-watch`）。

---

## 5.6 ワーカーに渡す Issue の書き方

ワーカーは、Issue の本文だけを頼りに実装します。判断の残る Issue や、委譲範囲の外を変える Issue に `garden:ready` を付けると、途中で止まって `garden:needs-human` になります。

**本文の項目。** 次の 4 つの見出しで書きます。ナーサリーでは、同じ見出しの [Issue テンプレート](../../.github/ISSUE_TEMPLATE/worker-task.md)を使えます。

| 見出し | 書くこと |
| --- | --- |
| 背景 | 何が困っているか。根拠になる PR、実行記録、ファイルの場所 |
| やること | 変える内容。設計の判断が要る点は、決めた結論 |
| 完了条件 | 終わったと言える条件の箇条書き |
| 範囲外 | ついでに変えてほしくないこと |

**完了条件の分け方。** ワーカーが確かめられる条件には、確認コマンドを書きます。実機での操作や外部サービスの画面など、人にしか確かめられない条件は「（人が確認）」で始めます。人が確認する条件が残っていても、ワーカーは PR を作り、`garden:pr-ready` も付けます。マージする前に人が確かめます。条件ごとの確認状況は [PR 本文に載ります](operational-metrics.md#pr-に-issue-の受け入れ条件の確認状況を載せる)。

### 受け入れ条件を読み取れず着手しないときの復帰

実装する `garden work`・`garden worker` は、`garden:running` を付ける前に最新の本文を検査します。次の場合は着手せず、Issue に `garden:needs-human` を付けて、理由と書き方の例をコメントします。`garden run` に Issue の本文を渡した場合も、同じ検査で終了コード 4 になります（ラベルとコメントは付けません）。調査や計画だけのフローは検査しません。

- 「受け入れ条件」か「完了条件」の見出しがない（「作業と受け入れ条件」のような別の見出しは認識しません）。
- 見出しの下が空欄か、空のチェックボックスだけである。
- 条件が 50 件を超える。

復帰するには、次の順に直します。

1. 本文に `## 受け入れ条件` か `## 完了条件` を置き、その下に条件を箇条書きにします。
2. `garden:needs-human` を外します。`garden:ready` がなければ付けます。

同じ本文のままやり直しても、コメントは増えません。

### 未確認の条件を解消して Ready にする

PR を作った後、エージェントが確認したと報告しなかった必須条件があると、PR 本文にチェックボックスが並びます。`garden pr-watch` は `garden:pr-ready` を付けず、理由（`unconfirmed_issue_criteria:<件数>`）を PR にコメントします。`（人が確認）` で始まる条件は必須条件に含めないので、マージする前に確かめてください。

1. 条件を確かめます。足りなければ修正を push します。
2. 解消した項目にチェックを入れます。エージェントは自動では確かめ直しません。
3. 次の PR の監視（`garden pr-watch` かワーカーの PR の世話）で、通常の Ready 判定に戻ります。

`garden:pr-ready` が付いた後でチェックを外した場合、ワーカーの PR の世話はラベルを外しません。`garden pr-watch <PR番号>` を実行すると外れます。

チェックボックスがない PR（追記に失敗した場合や `garden reflect` で作った場合）は、本文の受け入れ条件の欄にある「未確認」の行を数えます。確かめた行は「確認した」に書き換えてください。

**`garden:ready` を付けてよい条件。** すべて満たすときだけ付けます。

- 仕様の判断が残っていない。
- 変更が、ガーデン定義（`garden.toml`）の `allowed_paths` に収まり、`forbidden_paths` に触れない。変更に合わせて `forbidden_paths` の中も更新しないとチェックが通らないファイル（ナーサリーなら形式検証が監視する `src/garden/core/engine.py` など）も渡さない。
- 一つの PR で終わる大きさである。
- 完了条件の確認コマンドを、エージェントが許可なしで実行できる。ガーデン定義の `[agents.*].command` に書いた起動引数と、エージェント側の権限設定で確かめる（Claude Code なら `--allowedTools` など）。

**渡さないもの。** 検討や調査だけの Issue と、秘密情報や外部サービスの設定が要る作業は、人が行うか、手元のエージェントと進めます。

**良い例。** 判断が済んでいて、確かめ方も決まっています。

```markdown
## 背景
`export` は 0 件のとき空のファイルを作る。受け取った側は、失敗と区別できない。

## やること
0 件のときはファイルを作らず、標準エラーに「対象が 0 件です」と出して終了コード 0 で終える。

## 完了条件
- 0 件と 1 件以上の両方をテストで確かめている
- `python3 -m unittest discover -s tests -t .` が通る
- （人が確認）配布先の画面で、0 件の日にエラー表示が出ない

## 範囲外
- 出力形式の変更
```

**分割か書き直しが要る例。**

```markdown
## やること
エクスポートを使いやすくする。形式は CSV か JSON の良いほうにする。CI でも毎晩動かす。
```

- 「使いやすくする」では、終わったかどうかを確かめられません。変える動作を書きます。
- 形式の判断が残っています。人が決めてから書きます。
- 毎晩の実行は `.github/workflows/` の変更です。`forbidden_paths` に含まれることが多いので、別の Issue に分けて人が行います。

**開いている Issue の棚卸し。** 対象リポジトリの Issue を上から見て、次の順に確認します。

1. すでに直っていないか、同じ内容の Issue や PR がないか。
2. 検討や調査だけの Issue ではないか。結論が出ていれば、実装の Issue に書き直す。
3. 変更するファイルが `allowed_paths` に収まるか。外に出る部分は別の Issue に分ける。
4. 一つの PR で終わるか。大きければ分け、先に終えるべき Issue の番号を本文に書く。
5. 完了条件があり、ワーカーが確かめる条件と人が確かめる条件に分かれているか。
6. 上のすべてに当てはまれば `garden:ready` を付ける。急ぐものには `garden:priority:high` も付ける。

---

## 6. 保守・反映・測定コマンド

| コマンド | 用途 |
| --- | --- |
| `garden harness list [--json]` | ナーサリーの `harnesses/*.toml` に登録された共通の開発ハーネス一覧を表示する |
| `garden harness guide [--target <path>] [--adapter all\|antigravity\|cursor\|claude\|codex\|gemini] [--strict-harness] [--probe-mcp] [--json]` | 不足している必須スキル・必須 MCP とテンプレート推奨パターン、環境別の導入手順を表示する |
| `garden harness sync [--name <名前> \| --all] [--target <path>] [--adapter auto\|antigravity\|cursor\|claude\|codex\|gemini\|repo] [--dest <path>] [--apply] [--json]` | `harnesses/<名前>.toml` の固定 SHA 版共通の開発ハーネスを検証付きで同期する（既定はドライラン。`sync-pstack` は `pstack` 専用の後方互換エイリアス） |
| `garden upgrade --target <path> [--to <版>] [--apply]` | テンプレートの新しい版との差分を示し、`--apply` で独自の設定を保ったまま更新する |
| `garden spec-diff --target <path> [--garden-dir <path>] [--base main] [--head REF] [--format json\|md]` | 承認済み仕様との条件単位差分と影響チェック・フローを解析する |
| `garden schedule [--repo <ID>] [--max-issues N] [--json]` | 着手せずに、`garden:ready` の Issue の実行計画（次に着手する Issue、待っている Issue とその理由、注意）を表示する（後述） |
| `garden plan validate\|apply\|replan --target <path> [--garden-dir <path>] ...` | 承認済み仕様の仕事分割計画（`plan.json`）を決定論的に検証（`validate`）、`garden:work` Issue 生成・要約投稿（`apply`、既定ドライラン）、仕様改定時の部分再計画スコープ算出（`replan`）を行う |
| `garden hub init\|add\|watch ...` | 外部コントロールプレーンリポジトリの初期化（`init`）、対象リポジトリの External（無汚染）モード登録（`add`）、および登録済み対象の一括クリーン隔離同期・検証・Commit Status 書き戻し（`watch`）を行う |
| `garden hub worker-workflow\|wake\|wake-workflow ...` | 既存のコントロールプレーンへクラウドワーカーの `worker.yml` を足す（`worker-workflow`）、クラウドワーカーへ起床通知を送る（`wake`）、対象リポジトリへ `garden:ready` の付与と PR の変化で起床通知を送るワークフローを足す（`wake-workflow`）。手順は [クラウドワーカー運用ガイド](worker-cloud.md) |
| `garden loop list\|check\|register\|unregister [<名前>] [--scheduler github_actions\|launchd] [--apply] [--json]` | 運用ループ（`[loops]`）の一覧、定義・登録・実行の照合、スケジューラーへの登録と取り外し（既定は変更内容の表示だけ）を行う。手順は [クラウドワーカー運用ガイド §3.4](worker-cloud.md#34-pr-の世話を分け定期起動を登録する) |
| `garden hook test <名前> [--hub <dir>] [--json]` | 出来事を外のエージェントに知らせる Hook（`[hooks]`）の宛先に、試しの `ping` を送る。受け付けられなければ 1 で終わる。手順は [クラウドワーカー運用ガイド §3.5](worker-cloud.md#35-出来事をパーソナルエージェントに知らせる任意) |
| `garden template-gate (--type TYPE \| --all) [--version N] [--output PATH]` | テンプレート公開ゲートを実行し `release-evidence.json` を生成する（`--type` または `--all` のどちらか必須） |
| `garden report <run-dir> [--post-github-issue N \| --post-commit-status \| --notify-tracking-issues] [--repo OWNER/REPO]` | 要約生成、Issue/PR 報告、Commit Status 書き戻し（`garden/<hub_id>/<flow>`）、仕様ごとの `tracking_issue` 結実通知・取り下げを行う |
| `garden reflect <run-dir> [--base main] [--execute]` | 工程⑥の反映ゲートを評価する（既定はドライラン） |
| `garden feedback add\|from-comment\|update\|summary --target <path> [--garden-dir <path>]` | 人の介入レコードの記録、状態更新、集計を行う |
| `garden metrics --target <path> [--garden-dir <path>] [--limit N \| --work-items <JSON>]` | [実行・仕事単位の集計](operational-metrics.md)で再検証の判定変化、介入、費用を確認する |
| `garden metrics --proposals [--catalog <garden.toml>] [--sender ID]` | 提案ストアから送り手ごとの受付数・入力の不備率・採用率・却下理由・重複率・再発数・判断までの時間・完了率を集計する（外部エージェント連携） |

### 実行計画を見る（`garden schedule`）

`garden schedule` は、登録済みのガーデンから `garden:ready` の Issue を集め、どれに着手できて、どれが何を待っているかを表示します。GitHub にも状態ストアにも書き込みません。コントロールプレーンの `garden.toml` を `--catalog` で指定します。

```sh
garden --catalog path/to/control-plane/garden.toml schedule
```

```text
start=1 waiting=2
  - start [my-app] #12
  - wait [my-app] #13 waiting_dependency:#12, overlaps_selected:#12
  - wait [my-cli] #20 waiting_merge:#18
  - merge [my-cli] PR #18 to start [my-cli] #20
```

- 依存先は、GitHub の Issue の「Blocked by」と、`garden plan` が作った Issue の `depends_on` から読みます。依存先が完了として閉じるまで待ちます。`analysis = "agent"` では、見積もりのエージェントが「待たなくてよい」と答えた「Blocked by」を待たず、注意に `dependency_not_needed` と出します。待つ理由を Issue の本文に書くと、待つほうに判断しやすくなります。必ず待たせたい Issue には、前提が終わるまで `garden:ready` を付けません。依存先を読めないときも待ちます（`dependencies_unreadable`）。
- 同じガーデンにワーカーの PR が開いている間は、次の Issue を待たせます（`waiting_merge`）。`analysis = "agent"` で変えるファイルを見積もれていて、PR と重ならない Issue は待ちません。`garden schedule` は保存済みの見積もりを使うだけで、エージェントを動かしません。人やほかのボットの PR は待ちません。
- 計画を作れないか、読めないリポジトリがあれば、終了コード `1` を返します。

ワーカーに計画を作らせるには、コントロールプレーンの `garden.toml` に次を足します。`[worker.state]` が必要です。

```toml
[worker.schedule]
mode = "shadow"               # off（既定）| shadow | on
analysis = "none"             # none（既定）| agent（変えるファイルをエージェントに見積もらせる）
analysis_max_issues = 10      # 1 回の見積もりで見る Issue の上限
max_parallel = 2              # 同時に動かす Issue の上限（25 まで）
max_parallel_per_garden = 1   # 一つのガーデンで同時に動かす Issue の上限（5 まで）
overlap_ignore = []           # 重なりの判定で無視するファイルかディレクトリ
```

`shadow` では、実行のたびに計画を作って状態ストアの `schedule` に保存し、結果の JSON にも出します。着手する Issue と順番は `off` のときと同じです。`on` では、計画が選んだ Issue だけに、計画の順で着手します。`shadow` から `on` へ進める手順は [クラウドワーカー運用ガイド §3.2](worker-cloud.md#32-順番をワーカーに任せる) に、並列に動かす手順は [§3.3](worker-cloud.md#33-issue-を並列に動かす) にあります。待ち理由の一覧は [ワーカーの実行計画設計書 §5.3](../design/worker-schedule.md#53-今回着手する-issue-の選び方) にあります。

全サブコマンドの仕様と終了コードは [詳細設計書 §8 CLI リファレンス](../design/detailed-design.md#8-cli-リファレンスgarden-サブコマンド一覧) を参照してください。

---

## 7. ナーサリー自体を開発・検証する

ナーサリーを変更するときや、カタログを使うときはクローンします。`python3 garden.py`（または `python3 -m garden`）で直接実行するか、仮想環境内で編集可能モードでインストールして `garden` コマンドとして使います。

```sh
git clone https://github.com/s-hiraoku/hiraoku-software-garden.git
cd hiraoku-software-garden
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e .
```

テストと形式検証のコマンドは次のとおりです。

```sh
python3 -m unittest test_garden.py -v
python3 -m unittest discover -s tests -v
python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py
```

CI ワークフローの発火条件は次のとおりです。

- [Nursery CI](../../.github/workflows/ci.yml) は、すべての PR と `main` への push で実行されます。
- [CodeRabbit Trigger](../../.github/workflows/coderabbit-trigger.yml) は、PR を開いたとき（下書きは解除したとき）に CodeRabbit の「Trigger review」チェックボックスを自動で入れます。無料枠の上限に当たった場合は、枠が戻る時刻まで待って `@coderabbitai review` をコメントします。CodeRabbit は GitHub Actions のボット名義の操作に反応しないため、シークレット `CODERABBIT_TRIGGER_TOKEN`（このリポジトリだけを対象に Pull requests の Read and write を許可した、ユーザーの fine-grained PAT）が必要です。未設定なら警告を出して何もしません。フォークからの PR は対象外です。
- [Garden Self-Dogfood](../../.github/workflows/garden-dogfood.yml) は、`main` への push、手動実行（`workflow_dispatch`）、および `.garden/**`、`docs/specs/**`、対象ワークフロー、形式検証スキルを変更する PR で実行されます。
- [Release tag version](../../.github/workflows/version-tag.yml) は、`v*` タグの push 後に、タグ名から先頭の `v` を除いた文字列と `src/garden/__init__.py` の `__version__` を比べます。タグを打つ前に、その値へ合わせたコミットを `main` へマージします。いまの `__version__` は `0.15.1` なので、合わせる前に別バージョンのタグを push すると失敗します。失敗したタグは動かさず、同じ名前では打ち直さず、`--nursery-ref` にも使いません。`__version__` を次の版に合わせたコミットをマージしてから、その版の新しいタグを push します。`v0.12.0` と `v0.12.1` は、`__version__` がまだ一つ前の版（`0.11.0` と `0.12.0`）のコミットに付いて失敗したタグなので使いません。`v0.12.2` 以降を使います。

---

[リポジトリ概要](../../README.md) · [概要設計書](../design/overview.md) · [詳細設計書](../design/detailed-design.md) · [現在の MVP 設計](../evolution/current-mvp.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
