# 最短手順（導入から最初の PR まで）

自分のリポジトリにガーデンを導入し、Issue を 1 件、手元の Claude Code に実装させて PR にするまでの手順です。ボット用のアカウントやコントロールプレーンは要りません。自分の GitHub と Claude の契約で動きます。最後のマージは人が行います。

## Claude Code に任せる

対象リポジトリで Claude Code を開き、次の一文を貼ります。GitHub CLI（`gh auth login` 済み）だけ先に入れておきます。

```text
gh api で s-hiraoku/hiraoku-software-garden の最新リリースの skills/garden-hub-setup/SKILL.md を取得して読み、その手順でガーデンを導入してください。途中まで終わっていれば、続きから進めてください。
```

最初に、手元だけで使うか、クラウドのワーカーに任せるかを聞かれます。クラウドを選ぶと、コントロールプレーンと状態ストアの作成から、最初の PR が出るところまで進みます。人が行うのは、判断、ワーカー用の GitHub アカウントの作成、トークンと秘密の登録、マージです。中断しても、同じ一文で続きから進みます。

自分で進める場合は、次の手順 1 から始めます。手元で動かす場合の手順です。

各手順の詳しい説明と、ほかの使い方は [ナーサリーとガーデンの使い方](usage.md) にあります。

## 1. 用意するもの

- macOS か Linux。Linux では、PR のコードを隔離するために `bubblewrap`（`bwrap` コマンド）も入れます。
- Python 3.11 以上、Git、[uv](https://docs.astral.sh/uv/)
- [GitHub CLI](https://cli.github.com/) 2.48.0 以上。`gh auth login` を済ませ、対象リポジトリへ push できること
- [Claude Code](https://code.claude.com/docs/en/setup)。一度起動してログインしておくこと

会社のリポジトリで使う場合は、先に[会社のアカウントで使う前に](#会社のアカウントで使う前に)を確かめてください。

## 2. CLI を入れる

最新のリリース版を入れます。

```sh
GARDEN_VERSION=$(gh api repos/s-hiraoku/hiraoku-software-garden/releases/latest --jq .tag_name)
uv tool install --force "git+https://github.com/s-hiraoku/hiraoku-software-garden@$GARDEN_VERSION"
```

新しい版に上げるときも、同じ 2 行を実行します。

### Claude Code に手伝ってもらう

手順 3〜5 は、Claude Code と相談しながら進めることもできます。次のコマンドで、導入用と点検用のスキルを入れます。

```sh
for name in garden-setup garden-doctor; do
  mkdir -p ~/.claude/skills/$name
  gh api -H "Accept: application/vnd.github.raw" \
    "repos/s-hiraoku/hiraoku-software-garden/contents/skills/$name/SKILL.md?ref=$GARDEN_VERSION" \
    > ~/.claude/skills/$name/SKILL.md
done
```

対象リポジトリで Claude Code を開き、`/garden-setup` と入力します。リポジトリを読んだうえで、守りたい条件と任せる範囲を順に聞いてくれます。自分で設定する場合は、このまま手順 3 へ進みます。

## 3. ガーデンを導入する

対象リポジトリのルートで実行します。

```sh
garden init --target . --nursery-ref "$GARDEN_VERSION"
```

型を判定できないときは、`--type cli`（ほかに `web-frontend`・`http-api`・`library`）を付けます。

次に、`docs/specs/<リポジトリ名>.md` を開き、守りたい条件を書きます。書き終えたら `status: draft` を `status: approved` に変えます。

## 4. 任せる範囲とエージェントを決める

`garden init` の直後は検証だけを行う設定です。実装も任せるには、`.garden/garden.toml` の `[delegation]` と `[checks.*]` を次のように書き換え、`[agents.claude]` と `[workflow]` を足します。ほかの部分はそのまま残します。

次は Python の例です。`★` の行を自分のリポジトリに合わせます。

```toml
[delegation]
mode = "propose_pr"                                   # PR の作成まで任せる
allowed_paths = ["src/**", "tests/**"]                # ★ 変えてよい場所
forbidden_paths = [".garden/**", "docs/specs/**", ".github/workflows/**"]
max_retries = 1
max_duration_sec = 1200
max_cost_usd = 3.0
require_checks = ["tests"]

[checks.tests]
kind = "check"
command = ["python3", "-m", "unittest", "discover", "-s", "tests"]   # ★ いつものテスト
timeout_sec = 300
covers = ["AC-001", "INV-001"]                        # ★ このテストで確かめる仕様の条件
status = "active"

[agents.claude]
adapter = "claude"
command = [
  "claude", "-p", "--output-format", "json",
  "--permission-mode", "acceptEdits",
  "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash(python3 -m unittest:*),Bash(git diff:*),Bash(git status:*)",   # ★ テストのコマンド
  "--max-turns", "40",
]
timeout_sec = 900
max_cost_usd = 1.5

[workflow]
default_agent = "claude"
```

- **`--permission-mode` と `--allowedTools` は消さないでください。** `claude -p` では許可を求められないため、これがないと編集もテストの実行も拒否されます。
- 仕様のすべての条件を、どれかのチェックの `covers` に入れます。抜けた条件があると、判定は `INCONCLUSIVE` になります。
- `covers` には、本当にそのチェックで確かめている条件だけを書きます。

## 5. 準備を確かめる

共通の開発ハーネス（pstack）のスキルを Claude Code に入れ、設定を `main` に反映してから診断します。`main` へ直接 push できない場合は、PR を作ってマージします。

```sh
garden harness sync --target . --adapter claude --apply
git add .garden docs/specs .github/workflows/garden.yml
git commit -m "chore: ガーデンを導入する"
git push origin main
garden doctor --target .
```

最初のコマンドは、pstack のスキルを `~/.claude/skills` に置きます。

`ERROR` がなければ先へ進めます。次の `WARN` は残っていてもかまいません。

- `common_harness`: Claude Code 以外の置き場所だけを探しているために出ます。`required_skills` が `OK` なら問題ありません。
- `branch_protection`: `main` を保護すると消えます。

## 6. 最初の PR を作る

小さな Issue を 1 件書きます。書き方は[ワーカーに渡す Issue の書き方](usage.md#56-ワーカーに渡す-issue-の書き方)にあります。番号を指定して実行します。

```sh
garden work --target . --issue 1
```

実装、チェック、PR の作成に続けて、CI の失敗やレビューの指摘にも対応します。マージできる状態になると、PR に `garden:pr-ready` が付きます。内容を確かめて、自分でマージしてください。

## 全体を点検する

動かなくなったときや版を上げたあとは、次のコマンドで全体を点検します。直すものが、急ぐ順に直し方と一緒に出ます。何も書き換えません。

```sh
garden doctor --target . --all
```

Claude Code で `/garden-doctor` と入力すると、結果の説明と、確認しながらの修正まで任せられます。

## うまくいかないとき

| 表示 | 原因と直し方 |
| --- | --- |
| `garden_definition_not_approved` | 設定がまだ `main` にない。手順 5 の push か、PR のマージを済ませる |
| `spec_not_approved` | 仕様が `status: draft` のまま。`approved` に変えて `main` に反映する |
| `INCONCLUSIVE` | チェックのない条件があるか、雛形の仮のチェックが残っているか、チェックを動かせない。`covers` とコマンドを見直す |
| `missing required skill(s)` | pstack のスキルがない。手順 5 の `garden harness sync` を実行する |
| `agent_permissions` の `WARN` | Claude に編集の許可がない。手順 4 の引数を足す |
| `agent_blocked` | 許可していないコマンドが必要だった。`--allowedTools` に足すか、Issue を小さくする |

止まった理由は、`garden report .garden/runs/<実行 ID>` でも読めます。

## 会社のアカウントで使う前に

次の点を、会社の管理者や規程で確かめます。

- **Claude の契約**: 個人の契約は使わず、会社の契約か API キーを使います。
- **GitHub Actions**: `garden init` が作る CI は、`s-hiraoku/hiraoku-software-garden` の再利用ワークフローを呼びます。使える Actions を絞っている組織では、[許可の追加](https://docs.github.com/en/organizations/managing-organization-settings/disabling-or-limiting-github-actions-for-your-organization)が必要です。
- **コードの扱い**: 会社のコードを AI に渡してよいか、社外のツールを動かしてよいか。

---

[ドキュメント案内](../README.md) · [使い方](usage.md) · [ハーネス導入ガイド](harness-setup.md) · [用語集](../../GLOSSARY.md)
