# 外部エージェント連携 詳細設計書

この文書は、[外部エージェント連携設計書](external-agent.md) の方針を、実装できる粒度の技術仕様（モジュール構成、設定とファイルの形式、受付の検査の手順、提案ストア、採否、引き渡し、ワーカーの着手許可、CLI、失敗時の扱い、テスト観点）として定義します。用語は [用語集](../../GLOSSARY.md) に従います。

> **文書の状態（Step 1〜4 実装済み）**
> MVP-10 の実装仕様です。§1 の Step 1〜4 を実装済みです。Step 2 の実リポジトリでの 1 件と、Step 3 の実際の外部エージェントとの往復は運用実証として残っています。ナーサリーは Python 標準ライブラリだけで書かれており（`src/garden/`）、本仕様もその前提に従います。受け口（受付箱・検査・提案ストア・採否）はファイルと Git だけで動き、GitHub への書き込みは引き渡しアダプター `github_issue` の中だけで行います。

---

## 1. 実装の段階

各段階は単独で検証でき、前の段階の上に積みます。

| 段階 | 入るもの | 完了の確かめ方 |
| --- | --- | --- |
| **Step 1: 受け口** | `proposal.py`（形式の検査・正規化・`summary_sha`）、`intake.py`（`scan`・文脈ファイル・状態ファイル）、`proposal_store.py`、`[intake]` 設定、`garden proposal scan\|list\|show\|adopt\|reject\|resolve\|check`（引き渡しなし） | 提案ファイルのフィクスチャで、受付・拒否・未登録の送り手・重複追記・まとめ提案・Git 管理の受付箱での私的内容の拒否・途中停止からの再開が決まった結果になる |
| **Step 2: 引き渡し** | `handoff/github_issue.py`、`worker.py` の採用元マーカー検証・Issue ごとのフロー選択・検証済み本文の受け渡し、完了の検出 | `gh` を差し替えたテストで、偽装・改変したマーカーでワーカーが着手しないこと、正しい採用で `garden work` が走ることを確かめる。実リポジトリでも 1 件通す |
| **Step 3: 連携スキル** | `skills/garden-proposal/SKILL.md` | 外部エージェントにスキルを読ませ、文脈ファイルを読んで提案ファイルを置き、状態ファイルを読むところまでを 1 往復させる |
| **Step 4: 集計** | `garden metrics --proposals` | 提案ストアから送り手ごとの採用率などが出る |

---

## 2. モジュール構成

```text
src/garden/
├── proposal.py          # 新規: 提案ファイルの解析・検査・正規化、summary_sha、状態ファイル・文脈ファイルの描画。I/O なし
├── proposal_store.py    # 新規: 提案ストアの読み書き（ID 採番、events.jsonl の追記、ロック）
├── intake.py            # 新規: 受付の検査（scan）、採否（adopt / reject）、完了の検出（sync）
├── handoff/
│   ├── __init__.py      # 新規: 引き渡しアダプターのインターフェース
│   └── github_issue.py  # 新規: GitHub Issue への起票と状態の読み取り（gh 経由）
├── hub.py               # 変更: [intake] の読み込み（read_intake_config）
├── worker.py            # 変更: 採用元マーカーによる着手許可、Issue ごとのフロー選択、検証済み本文の受け渡し、--intake で scan / sync を各サイクルに組み込む
├── metrics.py           # 変更: --proposals 集計
└── cli.py               # 変更: garden proposal サブコマンド、garden worker --intake
skills/garden-proposal/SKILL.md   # 新規: 外部エージェント向け連携スキル
```

依存の向きは `cli → intake → (proposal, proposal_store, handoff, hub, spec)`、`worker → intake.verify_adoption`。`proposal.py` は純粋関数だけにし、入力の検査をここに集めます。`intake.py` と `proposal_store.py` は GitHub を知りません。

---

## 3. 受付設定（`[intake]`）

コントロールプレーンの `garden.toml`（カタログ）に置き、承認ブランチ上の版だけを読みます。読み込みは `hub.read_intake_config(catalog_path, approval_branch)` で、作業ツリーの未コミット変更は使いません（`git show <approval_branch>:garden.toml`）。

```toml
[hub]
id = "example-garden-hub"

[intake]
box = ".garden/intake"            # 受付箱（コントロールプレーンのルートからの相対パス）
box_tracked = false               # true: Git 管理の受付箱（承認ブランチに取り込まれたファイルだけを読む）
store = ".garden/proposals"       # 提案ストア

[[intake.senders]]
id = "signals"                    # 受付箱の inbox/<id>/ に対応する
repos = ["example-app"]
max_proposals_per_day = 20
public_sources_only = false       # true のときだけ Git 管理の受付箱から受け付ける（§5.3）

[intake.handoff]
adapter = "github_issue"
bot_logins = ["example-garden-app[bot]"]   # 引き渡しで garden:ready を付ける login。GitHub App は [bot] まで含めて正確に書く
```

| キー | 型・制約 | 既定 | 違反時 |
| --- | --- | --- | --- |
| `box` | コントロールプレーン内の相対パス。`..` を含まない | `.garden/intake` | 設定エラー（終了コード 2） |
| `box_tracked` | 真偽値 | `false` | — |
| `store` | 同上。Git 管理外であること（`git check-ignore` で確かめる） | `.garden/proposals` | Git 管理下なら設定エラー |
| `senders[].id` | `^[a-z0-9][a-z0-9_-]{0,31}$`、重複不可 | なし | 設定エラー |
| `senders[].repos` | カタログの repo ID の配列、1 件以上 | なし | 未登録 ID は設定エラー |
| `senders[].max_proposals_per_day` | 1〜500 の整数 | 20 | 範囲外は設定エラー |
| `senders[].public_sources_only` | 真偽値。運用担当者が「この送り手は公開された情報源だけを扱う」と認めたもの | `false` | `box_tracked = true` で `false` の送り手のファイルは `tracked_box_not_allowed` で拒否 |
| `handoff.adapter` | `github_issue` / `none` | `none` | `none` では `adopt` を記録するだけで起票しない |
| `handoff.bot_logins` | 文字列の配列。アカウントの種類（GitHub App・ボット型・機械ユーザー）は問わない | なし | `github_issue` では 1 件以上必須 |

`box_tracked = false` のとき、`garden proposal scan` は受付箱のパスが `git check-ignore` で無視されることを確かめ、無視されていなければ処理を止めます（私的な内容を誤ってコミットさせないため）。

---

## 4. ファイルの形式

### 4.1 提案ファイル（`inbox/<送り手>/<名前>.md`）

- ファイル名: `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md$`。それ以外の名前・ディレクトリ・シンボリックリンクは読まない。
- 大きさ: 64 KiB 以下。UTF-8。
- 書きかけのファイルを読まないよう、外部エージェントは別名（例: `.<名前>.md.tmp`）で書いてから改名する約束とする。受付の検査は、更新時刻が 5 秒以内のファイルを次のサイクルに回す。

フロントマター（`---` で囲む `key: value`。仕様書と同じ書き方）: `proposal.py` は `spec._parse_simple_yaml_frontmatter` を使わず、同じ文法を行ごとに読む専用の解析で読みます。既存の解析は同じキーが繰り返されると後の値で黙って上書きするため、`kind: defect` の後に `kind: ops` を書いた提案が `ops` として通ってしまうからです。同じキーが 2 回以上現れたら `duplicate_field:<key>` で拒否します。

| キー | 必須 | 制約 |
| --- | --- | --- |
| `schema` | ○ | `garden-proposal/1` |
| `repo` | ○ | 送り手の `repos` に含まれる |
| `kind` | ○ | `defect` / `expectation` / `investigate` / `ops` |
| `title` | ○ | 1〜120 文字の 1 行。`<!--` を含まない。転記本文に入り、引き渡し先の題名になる（§4.2） |
| `spec` | `defect` のみ必須 | `^[a-z0-9][a-z0-9-]{0,63}$` |
| `criteria` | `defect` のみ必須。`spec` と組で書く | `,` 区切りの `^(AC\|INV)-\d{3,}$`、1〜20 件 |
| `source_keys` | ○ | `,` 区切り 1〜10 件、各 `^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:/@+=-]{1,200}$` |
| `client_ref` | ○ | `^[A-Za-z0-9._:-]{1,128}$` |
| `confidence` | — | `low` / `medium` / `high`（既定 `medium`） |
| `contains_personal_data` | ○ | `true` / `false` |
| `duplicate_of` | — | 既存の提案 ID |

未知のキーは拒否します。本文は `## ` 見出しで節に分け、次の節名を特別に扱います。

| 節 | 必須 | 扱い |
| --- | --- | --- |
| `## 公開してよい要約` | ○ | 1〜2,000 文字。`<!--` を含まない。引き渡し先へ転記する唯一の本文 |
| `## 詳細` | — | 私的。提案ストアの中だけ |
| `## 再現手順` | — | 私的として扱う（公開してよい内容なら外部エージェントが要約に含める） |
| `## 原文の抜粋` | — | 私的・未信頼 |
| その他の節 | — | 私的として扱う |

### 4.2 `summary_sha`

`summary_sha = sha256(転記本文)` の先頭 12 桁（16 進）です。転記本文は次の 3 つを `\n\n` でつないだものです。

1. 題名の行 `# <title>`
2. 公開してよい要約の節の本文（行末空白を除き、改行を `\n` に統一し、前後の空行を除いたもの）
3. 仕様参照の行。`spec` と `criteria` があれば `- 仕様: <spec> <criteria…>`、`spec` だけなら `- 仕様: <spec>`、どちらもなければ `- 仕様: 未特定`

題名も転記本文に含めるのは、引き渡し先の題名と状態ファイルの `public_result` に題名が出るためです。運用担当者は `show` で題名を含めて確かめ、`summary_sha` が題名の変更も検出します。引き渡し先の本文はこの転記本文そのもの（題名の行は引き渡し先の題名にも使う）なので、ワーカーは引き渡し先の本文から同じ値を再計算できます。

### 4.3 状態ファイル（`status/<送り手>/<名前>.json`）

```json
{
  "schema": "garden-proposal-status/1",
  "file": "notify-resend-20261207.md",
  "client_ref": "round-20261207T0600Z-3",
  "proposal_id": "P-20261207-0003",
  "state": "resolved",
  "reason": null,
  "public_result": "再送設定の変更直後に通知が失われる不具合を修正しました。",
  "links": ["https://example.com/example-org/example-app/pull/340"],
  "updated_at": "2026-12-09T02:10:00Z"
}
```

`state` は [設計書 §3.3](external-agent.md#33-状態ファイル) の 8 種類です。`reason` は `rejected_input` のとき検査の理由コード（§5.2）、`rejected` のとき却下の分類です。`public_result` は定型文（§7.3）で、エージェントの生成文は入れません。書き込みは一時ファイルからの改名で行い、読み手が書きかけを読まないようにします。

### 4.4 文脈ファイル（`context/<送り手>.json`）

```json
{
  "schema": "garden-proposal-context/1",
  "hub_id": "example-garden-hub",
  "generated_at": "2026-12-07T06:00:00Z",
  "approval_commit": "0123456789ab",
  "repos": [
    {
      "repo": "example-app",
      "specs": [
        { "spec": "notifications", "version": 3, "title": "通知", "criteria": [ { "id": "AC-004", "text": "設定変更の前後で通知が失われない" } ] }
      ]
    }
  ],
  "proposals": [
    { "proposal_id": "P-20261207-0003", "repo": "example-app", "kind": "defect", "state": "open", "source_keys": ["mail:3f2a9c1e"] }
  ]
}
```

`proposals` には、その送り手の `open` / `adopted` と、直近 30 日に閉じた提案だけを入れます。`source_keys` は送り手自身が書いた値なので返してかまいませんが、他の送り手の提案は入れません。文脈ファイルは `scan` のたびに、承認ブランチのコミットか提案の状態が変わったときだけ書き直します。

---

## 5. 受付の検査（`intake.scan`）

### 5.1 手順

```text
scan():
  cfg = read_intake_config(approval_branch)
  store.lock()                                    # プレーン別の排他ロック（既存のワーカーロックと同じ仕組み）
  for dir in sorted(subdirectories of box/inbox/):          # 登録の有無にかかわらずすべて見る
    sender = cfg.sender(dir.name)                            # 未登録なら None
    for f in sorted(files in dir matching name rule, mtime older than 5s):
      key = (dir.name, client_ref of f) または (dir.name, f.name)（フロントマターが読めない場合）
      if (r := store.find_receipt(key)):          # 途中停止からの再開。提案ストアの記録そのものを引く
          write_status(f, r); remove(f); continue
      result = Invalid("sender_not_allowed") if sender is None else check(f, sender, cfg)   # §5.2。純粋関数
      match result:
        Invalid(code)       → store.record_rejected_input(key, f, code); write_status(rejected_input)
        Duplicate(pid)      → store.append_signal(pid, key, f); write_status(merged)     # 閉じていれば同じ記録で再び開く
        OverLimit(date)     → pid = store.digest(sender, date); store.append_signal(pid, key, f); write_status(digested)
        Accept              → pid = store.create(key, f); write_status(open)
      remove(f)                                   # 記録と状態ファイルを書いた後で消す
  write_context_files()                           # 登録済みの送り手だけ
```

各提案ファイルの処理は「提案ストアへの記録 → 状態ファイルの書き込み → 受付箱からの削除」の順に行います。

**記録の確定点**: 提案ストアへの記録は、1 ファイルにつき 1 回の不可分な書き込みで確定させ、その記録が受け取りの証（レシート）を兼ねます。別のレシートを後から書く手順は設けません。

| 結果 | 確定点 |
| --- | --- |
| `Accept` | 一時ディレクトリに `proposal.md` と、`key` を含む `received` 記録だけの `events.jsonl` を作り、`P-…` へ改名する |
| `Duplicate` / `OverLimit` | 対象の提案の `events.jsonl` に、`key` を含む `signal` 記録（閉じた提案なら `reopen: true` 付き）を 1 行で追記する（`O_APPEND`、1 行 4 KiB 以下） |
| `Invalid` | `rejected_inputs/<日付>/` に、`key` と理由コードを含む記録ファイルを一時名から改名して置く |

`find_receipt(key)` は、提案ストアの `received` / `signal` 記録と `rejected_inputs/` から `key` を探します（`receipts.jsonl` はこの索引のキャッシュで、壊れていれば作り直す）。確定点より前で止まれば何も記録されておらず、次の実行は最初から同じ判定をします。確定点より後で止まれば、次の実行は記録された結果をそのまま状態ファイルに書き直します。したがって、自分が作った提案の `source_keys` に一致して自分自身に追記される（`open` のはずが `merged` になる）ことは起きません。同じ理由で、`Duplicate` の判定では、`key` が同じ記録を一致の対象から外します。

**拒否した入力は再開に使わない**: `find_receipt` が見つけた記録が `rejected_input` のときは、再開とみなさず検査からやり直します。検査は決定論的なので、同じファイルなら同じ理由で拒否されるだけです。一方、外部エージェントが拒否の理由を直して同じ `client_ref` で置き直した場合に、古い拒否の結果を返してファイルを消してしまうことを防げます。索引を作り直すときは、同じ `key` について受け付けた記録（`received` / `signal`）を拒否の記録より優先し、拒否の記録どうしでは新しいものを残します。

**未登録の送り手**: `inbox/` の下にあって受付設定の `senders` にないディレクトリのファイルは、`sender_not_allowed` で拒否し、`status/<ディレクトリ名>/` に状態ファイルを書きます。受付箱の書き込み権限は運用担当者が送り手ごとに与えるので、未登録のディレクトリに置けた時点で権限の設定に誤りがあります。文脈ファイルは書きません。拒否が続くディレクトリは `garden proposal list --rejected-inputs` で見えるようにします。

### 5.2 検査（`proposal.check`）と理由コード

| 順 | 検査 | 理由コード |
| --- | --- | --- |
| 1 | 大きさ・文字コード・フロントマターの構文 | `too_large` / `invalid_encoding` / `invalid_frontmatter` |
| 2 | `schema` | `unsupported_schema` |
| 3 | 必須キー・未知キー・重複キー・各値の制約 | `missing_field:<key>` / `unknown_field:<key>` / `duplicate_field:<key>` / `invalid_field:<key>` |
| 4 | 公開してよい要約の節 | `missing_public_summary` / `invalid_public_summary` |
| 5 | `repo` が送り手の `repos` にある | `repo_not_allowed` |
| 6 | `spec` / `criteria` が承認ブランチの仕様に実在（`defect` 以外でも、書かれていれば確かめる） | `unknown_spec` / `unknown_criteria` |
| 7 | Git 管理の受付箱で、送り手が `public_sources_only = true`、かつ私的な内容がない（`contains_personal_data: false`、かつ公開してよい要約以外の節がない） | `tracked_box_not_allowed` / `private_content_in_tracked_box` |
| 8 | `duplicate_of` が実在する提案 | `unknown_duplicate_of` |

（未登録の送り手は検査の前に `sender_not_allowed` で拒否します。§5.1）

検査に通ったものについて、`source_keys` の一致（`Duplicate`）、当日（UTC）の件数（`OverLimit`）の順に判定します。

**`source_keys` の一致の範囲**: 一致を探すのは、**同じ送り手**かつ**同じ `repo`** の提案（開・閉どちらも）だけです。別の送り手の提案と `source_keys` が同じでも追記せず、新しい提案として受け付けます。ある送り手のファイルが、別の送り手の提案に追記したり、閉じた提案を再び開いたり、その提案 ID を状態ファイルで知ったりできないようにするためです（`INV-INTAKE-SENDER-SCOPE`）。送り手をまたいだ一致は、運用担当者向けの `show` に「関連する提案」として表示するだけにします。

### 5.3 Git 管理の受付箱

`box_tracked = true` では、作業ツリーではなく承認ブランチ上のファイルだけを読みます。

```text
git ls-tree -r --full-tree <approval_branch> -- <box>/inbox/
  → モードが 100644 の blob だけを対象にする（シンボリックリンク 120000・サブモジュール・実行可能ファイルは読まない）
  → パスが inbox/<送り手>/<名前>.md の形（深さ 2）に合うものだけ
git cat-file blob <blob SHA>   # 内容の読み取り（64 KiB を超えるものは読まずに too_large）
```

- 書きかけの問題は、承認ブランチへの取り込みが確定点になるので起きません。5 秒の更新時刻の規則は適用しません。
- 受付箱から消せないので、処理済みの `(パス, blob SHA)` を提案ストアに記録して二度読みを防ぎます。同じパスで内容が変われば別のファイルとして扱います。
- 状態ファイルと文脈ファイルは Git 管理外の場所（`<box>/status/`・`<box>/context/` を `.gitignore` に入れる）に書きます。

**私的な内容の公開は、受付の検査では防げません**。送り手がコミットした時点で、内容は送り手のブランチやプルリクエスト、ホスティングサービスの履歴に残り、承認ブランチに取り込まれる前の検査ではもう遅いからです。そのため Git 管理の受付箱は、運用担当者が `public_sources_only = true` とした送り手（公開の課題管理や公開フォーラムなど、もともと公開された情報源だけを扱う外部エージェント）にだけ開きます。そうでない送り手のファイルは `tracked_box_not_allowed` で拒否します。さらに、外部エージェントが置く前に手元で確かめられるよう `garden proposal check <ファイル>`（§9）を用意し、連携スキルでコミット前の実行を約束させます。受付箱へのプルリクエストに `garden proposal check` を必須のチェックとして掛けることも勧めますが、これも公開を防ぐのではなく、取り込みを防ぐだけです。

---

## 6. 提案ストア

```text
<store>/
├── P-20261207-0003/
│   ├── proposal.md        # 受け付けた提案ファイル（そのまま）
│   ├── signals/           # 追記された提案ファイル（同じ出来事の別の報告）
│   └── events.jsonl       # 追記だけの記録
├── rejected_inputs/       # 受け付けなかったファイル（30 日で削除）
├── receipts.jsonl         # (送り手, client_ref) → 結果の索引。各提案の記録から作り直せるキャッシュ（§5.1）
└── state.lock
```

`events.jsonl` の各行は `{"at", "type", ...}` で、`type` は `received` / `signal` / `reopened` / `previewed` / `adopted` / `rejected` / `handed_off` / `resolved` です。提案の現在の状態は、この記録を先頭から畳み込んで求めます（状態を別に保存しない）。

| `type` | 主な項目 |
| --- | --- |
| `received` / `signal` | `key`（`(送り手, client_ref)`。§5.1 の確定点）、`file`、`signal` では `reopen` |
| `adopted` | `decision_id`（`D-<提案 ID>-<連番>`）、`verb`（`fix` / `spec` / `investigate`）、`summary_sha`、`decided_by`（実行した OS ユーザーと Git の `user.email`）、`handoff`（`required` / `none`。`spec` と `adapter = none` では `none`） |
| `handed_off` | `decision_id`、`adapter`、`work_ref`（例: `example-org/example-app#123`） |
| `resolved` | `outcome`（`completed` / `dropped`）、`links` |

---

## 7. 採否と引き渡し

### 7.1 採否のコマンド

```text
garden proposal show <提案 ID>
  → 転記本文と summary_sha を表示し、events.jsonl に previewed を追記

garden proposal adopt <提案 ID> <fix|spec|investigate> --summary-sha <sha>
  0. 提案が adopted で、handoff = required なのに handed_off がない場合は「引き渡しの再開」として 5b だけを行う
     （verb と summary_sha が adopted の記録と一致すること。新しい decision は作らない）
  1. 提案の状態が open または reopened であること          → それ以外は終了コード 1
  2. 現在の転記本文から summary_sha を再計算し、引数と一致すること → 不一致は終了コード 1（show からやり直す）
  3. fix は spec と criteria があること（investigate と spec では任意）
  4. investigate は対象のガーデン定義（承認ブランチ）に investigate フローがあり、委譲モードが observe_only であること
  5a. adopted を追記（spec では handoff = none）
  5b. handoff = required なら: find_work で既存の起票を探し、なければ create_work → handed_off を追記
  6. 状態ファイルを adopted に

garden proposal reject <提案 ID> <noise|duplicate|out_of_scope|wont_fix>
  → rejected を追記し、状態ファイルを rejected に
```

`adopt` は、対話端末から実行されたこと（`sys.stdin.isatty()`）を必須とし、`--yes` のような非対話の指定は設けません。エージェントが代わりに実行して採否を記録することを、運用の約束だけでなく仕組みでも難しくするためです。

動詞ごとの行き先は次のとおりです。

| 動詞 | 引き渡し | 完了の記録 |
| --- | --- | --- |
| `fix` | `garden:ready` の Issue（`flow=fix`） | `sync` が Issue の完了から記録 |
| `investigate` | `garden:ready` の Issue（`flow=investigate`）。§8 のとおり `observe_only` のフローだけで動く | `sync` が Issue の完了から記録 |
| `spec` | **起票しない**。運用担当者への依頼として `adopted` を記録するだけ（[設計書 §6.2](external-agent.md#62-採否)） | 運用担当者が仕様の原本を変えた後、`garden proposal resolve` で記録 |

**仕様が未特定の `investigate`**: `spec` を持たない `investigate` も採用できます。転記本文の仕様参照の行は `- 仕様: 未特定` になります。このとき `investigate` フローが行うのは、公開してよい要約に書かれた出来事の再現と、どの仕様・受け入れ条件に当たるかの見立てだけで、コードは変えません（`observe_only`）。完了は受け入れ条件の充足ではなく、フローが調査の報告（再現できたか、該当しそうな仕様と条件、`defect` / `expectation` / `noise` のどれと見るか）を Issue に残して閉じたことで判断します。その報告を受けて、運用担当者が改めて `fix` や仕様の変更を決めます。

### 7.2 引き渡しアダプター（`handoff/`）

```python
class HandoffAdapter(Protocol):
    def create_work(self, repo_id: str, title: str, body: str, origin: Origin, flow: Literal["fix", "investigate"]) -> str: ...   # work_ref を返す
    def find_work(self, repo_id: str, decision_id: str) -> str | None: ...                                   # 再開用
    def work_state(self, work_ref: str) -> WorkState: ...                                                    # open / completed / dropped と links
```

`github_issue` の実装:

- `create_work`: 対象リポジトリに Issue を作成する。題名は転記本文の題名の行（`summary_sha` に含まれ、運用担当者が `show` で確かめたもの）、本文は採用元マーカーの後に題名の行を除いた転記本文を置く。ラベルは `garden:ready`。

  ```markdown
  <!-- garden:proposal-origin v1 hub=example-garden-hub proposal=P-20261207-0003 decision=D-P-20261207-0003-1 summary_sha=1f0c2a9b3d4e flow=fix -->
  通知の再送設定を変更した直後に送信した通知が、受信側に届かない事象の報告が 2 件あった。

  - 仕様: notifications AC-004
  ```

- `find_work`: 起票の前に、`GET /repos/{owner}/{repo}/issues?state=all&creator=<bot_logins の各 login>&per_page=100`（全ページ、プルリクエストは除く）から、本文の先頭に同じ `decision` のマーカーを持つ Issue を探す。ラベルや開閉の状態では絞らない。起票後・`handed_off` 記録前に止まった間にワーカーが仕事を終えてラベルを外したり Issue を閉じたりしていても見つけるためである。見つかれば起票せずにその Issue を返す。検索 API（`search/issues`）は索引の遅れがあるので使わない。
- `work_state`: Issue の `state` と `state_reason`、閉じたイベントの PR を読む。

### 7.3 完了の検出（`intake.sync`）

`sync` は `adopted` の提案ごとに `work_state` を読み、完了なら `resolved` を追記して状態ファイルを書きます。`handoff = required` なのに `handed_off` がない提案は、`find_work` だけを行い（起票はしない）、見つかれば `handed_off` を補います。見つからなければ `garden proposal list` で「引き渡し待ち」と示し、運用担当者が `adopt` を再実行して引き渡しを再開します。`public_result` は次の定型文から作ります。`<title>` は `summary_sha` に含まれ、運用担当者が確かめた題名です。

| 結果 | `public_result` |
| --- | --- |
| `fix` の完了 | `「<title>」を修正しました。` |
| `investigate` の完了 | `「<title>」の調査を終えました。` |
| `spec` の完了 | `「<title>」を仕様に反映しました。`（運用担当者が `garden proposal resolve <提案 ID>` で記録する） |
| 取りやめ | `「<title>」は対応を見送りました。` |

---

## 8. ワーカーの着手許可の拡張

`worker._verify_ready_label_authorized` に、引き渡し用のアカウントが `garden:ready` を付けた Issue の分岐を足します。現在の関数は、ラベルを付けた者が `_is_bot_author` に当たると最初に `bot_ready_labeler_disallowed` で拒否するので、その判定の **前に** 次の分岐を置きます。`bot_logins` に含まれない者の扱い（ボットは拒否、人は書き込み権限の確認）は変えません。

```text
latest labeler の login が [intake.handoff].bot_logins に含まれるとき（アカウントの種類を問わない）:
  1. （ここに来た時点で bot_logins の一員。人として書き込み権限で許可する分岐には進ませない）
  2. Issue 本文（API で再取得）の先頭に garden:proposal-origin がない → 拒否 proposal_origin_missing
  3. origin.hub が WorkerTarget.hub_id と一致しない → 拒否 proposal_origin_hub_mismatch
  4. 同じコントロールプレーンの提案ストアを読む（intake.verify_adoption）
       提案がない → 拒否 proposal_unknown
       origin.decision の adopted 記録がない → 拒否 adoption_unknown
       adopted の verb と origin.flow が一致しない → 拒否 adoption_verb_mismatch
       adopted の summary_sha と origin.summary_sha が一致しない → 拒否 adoption_sha_mismatch
       handed_off の work_ref がこの Issue でない → 拒否 work_ref_mismatch
  5. Issue の題名とマーカー以降の本文から転記本文を組み立てて summary_sha を再計算し、origin.summary_sha と一致しない → 拒否 work_body_changed
  6. origin.flow = investigate なら、ガーデン定義の investigate フローの委譲モードが observe_only であること → でなければ拒否 investigate_flow_not_observe_only
  7. すべて通れば authorized:proposal(<decided_by>) とし、検証に使った Issue の内容（題名・本文・番号）と、使うフロー名を着手に引き継ぐ
latest labeler の login が bot_logins に含まれないとき:
  従来どおり（ボットなら bot_ready_labeler_disallowed、人なら書き込み権限の確認）
```

`bot_logins` は login を正確に一致させます。GitHub App は `example-garden-app[bot]` のように `[bot]` まで含めて書きます。機械ユーザー（人と同じ種類のアカウント）を使う場合も、`bot_logins` に入っていれば人の分岐には進まないので、書き込み権限だけでマーカーの検証を素通りすることはありません。

**検証した本文で着手する**: 着手の判定（`_admit_issue_for_launch`）と `garden work` の中の Issue の再取得（`work.work_issue` の `fetch_github_issue`）の間に本文が書き換えられると、検証していない本文がプロンプトに入ります。これを防ぐため、提案由来の Issue では、手順 7 で引き継いだ Issue の内容を Issue 文脈ファイルに書き出し、既存の `work_issue(issue_file=…)` で渡します。`garden work` は Issue を再取得しません。

**Issue ごとのフロー選択**: 現在の `poll_worker_once` は、ワーカーに与えた一つの `flow_name` をすべての Issue にそのまま渡し、未指定なら `_resolve_work_flow_name` が `implement_issue` などの既定フローを選びます。採用元マーカーの `flow=` を読む処理はありません。提案由来の Issue では、次のように Issue ごとにフローを決めるよう `poll_worker_once` を変えます。

| `origin.flow` | 使うフロー |
| --- | --- |
| `fix` | 人が付けた Issue と同じ（ワーカーの `flow_name`、なければ既定の解決） |
| `investigate` | ガーデン定義の `investigate` フローだけ。委譲モードが `observe_only` であることを手順 6 で確かめ、明示して渡す。ワーカーの `flow_name` や既定の解決には落とさない |

提案ストアは Git の管理外でコントロールプレーンの機械にしかないため、Issue を書ける第三者がマーカーを偽装しても、対応する採否の記録は作れません。`investigate` フローがガーデン定義にない場合は、既存の `ensure_flow_available` により着手時点で失敗し、`garden:needs-human` に引き渡されます。

---

## 9. CLI

| コマンド | 説明 | 終了コード |
| --- | --- | --- |
| `garden proposal scan [--catalog PATH] [--dry-run] [--json]` | 受付箱を検査して提案ストアに記録し、状態ファイルと文脈ファイルを書く。`--dry-run` は何も書かず判定だけを出力 | `0` 成功 / `1` 一部のファイルで書き込み失敗 / `2` 設定不正 |
| `garden proposal list [--state S] [--sender ID] [--json]` | 提案の一覧 | `0` / `2` |
| `garden proposal show <提案 ID> [--private]` | 転記本文と `summary_sha`。`--private` で私的な節も表示 | `0` / `1` 見つからない |
| `garden proposal check <ファイル> [--sender ID] [--json]` | 1 つの提案ファイルを受付の検査（§5.2 の 1〜8）にかけ、理由コードを出す。何も書かない。外部エージェントが置く前に使う | `0` 通過 / `1` 拒否 / `2` |
| `garden proposal adopt <提案 ID> <verb> --summary-sha <sha>` | 採用して引き渡す（対話端末のみ）。引き渡し前に止まった提案では引き渡しを再開する（§7.1 の 0） | `0` / `1` 条件不一致 / `2` / `3` 引き渡し失敗（再実行で再開） |
| `garden proposal reject <提案 ID> <理由>` | 却下 | `0` / `1` |
| `garden proposal resolve <提案 ID> [--dropped] [--link URL]…` | `spec` の完了・取りやめを記録。`--link` は状態ファイルの `links` に入れる | `0` / `1` |
| `garden proposal sync [--dry-run] [--json]` | 引き渡した仕事の完了を検出 | `0` / `1` 一部で取得失敗 / `2` |
| `garden worker … --intake` | 各サイクルの前に `scan` と `sync` を行う | 既存と同じ |

---

## 10. 集計（`garden metrics --proposals`）

提案ストアから計算します。入力の不備率だけは `rejected_inputs/` も読み、それ以外は `events.jsonl` だけから計算します。

| 指標 | 定義 |
| --- | --- |
| 受付数 | 送り手ごとの提案数（追記・まとめ提案への追記を含む） |
| 入力の不備率 | `rejected_input` / 置かれたファイル数（理由コード別の内訳つき） |
| 採用率 | adopted / （adopted + rejected） |
| 却下理由の内訳 | `noise` / `duplicate` / `out_of_scope` / `wont_fix` |
| 重複率 | 追記数 / 受付数 |
| 再発数 | `reopened` の数 |
| 判断までの時間 | `received` から `adopted` / `rejected` までの中央値 |
| 完了率 | `resolved(completed)` / adopted |

数え方の細部:

- 受付数は、受け付けたファイル（`received` のうちファイルを伴うものと `signal`）の数です。まとめ提案の箱そのものは数えません。`signal` のうち `digested` は件数上限によるまとめで、重複ではないので追記数に入れません。
- 拒否した入力は `events.jsonl` ではなく `rejected_inputs/` にあり、30 日で消えます。入力の不備率だけは、直近 30 日に置かれたファイル（受け付けたものと拒否したもの）を分母にします。
- 同じ `key` が何度拒否されても、置かれたファイルごとに別の記録を残し、それぞれを 1 件と数えます。状態ファイルの書き込みに失敗して同じファイルを次の実行でやり直したときは、新しい記録を足さず、そのファイルの記録を書き直します。
- すでに受け付けたファイルを同じ `key` でもう一度置いた場合は、記録済みの結果を状態ファイルに書き直すだけで、新しい受付にはなりません。そのため、受付数にも入力の不備率の分母にも入れません。
- 判断までの時間は、受付（再び開いた提案では開いた時点）から最初の採否までです。
- 出力は JSON で、全体（`total`）と送り手ごと（`senders`）に同じ項目を並べます。分母が 0 の比率は `null` です。

---

## 11. 失敗時の扱い

| 失敗 | 扱い |
| --- | --- |
| `scan` の途中で停止 | 次の実行で `receipts.jsonl` から同じ結果を書き直し、受付箱から消す（§5.1） |
| 引き渡しの起票後、`handed_off` の記録前に停止 | `adopt` の再実行（または `sync`）で `find_work` が既存の Issue を、ラベルや開閉の状態にかかわらず見つけ、記録だけを補う |
| GitHub への書き込み失敗 | `adopt` は終了コード 3。`adopted` は記録済みで `handed_off` がないので、同じ `adopt` の再実行が §7.1 の 0 により引き渡しだけを再開する |
| 承認ブランチの受付設定が壊れている | `scan` を止める（終了コード 2）。誤った設定で受け付けるより安全 |
| Git 管理外のはずの受付箱・提案ストアが Git 管理下にある | `scan` と `adopt` を止める（終了コード 2） |

---

## 12. テスト観点

既存のテスト（`tests/`）と同じく、`gh` の呼び出しを差し替えて GitHub の応答を固定します。受付箱と提案ストアは一時ディレクトリに作ります。

| 観点 | 確かめること | 対応する不変条件 |
| --- | --- | --- |
| 形式 | §5.2 の各理由コード、重複キー、境界値、書きかけ（5 秒以内）のファイル、シンボリックリンク、許可されない名前、Git 管理の受付箱での入れ子・シンボリックリンクの blob | — |
| 送り手と対象 | `senders` にないディレクトリのファイルが `sender_not_allowed` の状態ファイルつきで拒否される。`repos` にない対象が拒否される。フロントマターに別の送り手を書いても、ディレクトリの送り手が使われる。別の送り手と同じ `source_keys` を持つファイルが、その送り手の提案に追記されず、閉じた提案を開かない | `INV-INTAKE-SENDER-SCOPE` |
| 公開範囲 | 引き渡し先の本文・文脈ファイル・状態ファイルに、私的な節・`source_keys`（他の送り手のもの）が含まれない。Git 管理の受付箱で私的な内容が拒否される。Git 管理外のはずの場所が管理下なら止まる | `INV-INTAKE-PRIVATE-STAYS-IN-HUB` |
| 冪等性 | 同じ `client_ref` の再提出（拒否された後に直して置き直した場合は新たに検査される）、`scan` の各段階（確定点の前後）での停止、起票後の停止（Issue が既に閉じている場合を含む）、`adopted` 記録後の引き渡し失敗で、提案・Issue・状態ファイルが重複せず、受付直後に止まった提案が自分自身に追記されない | — |
| 重複と再発 | `source_keys` の一致で追記になり、閉じた提案は再び開く | — |
| 採否 | `summary_sha` の不一致、非対話の実行、状態が `open` でない提案への採用が拒否される | `INV-INTAKE-NO-DIRECT-WORK` |
| 着手許可 | §8 の各拒否理由について、偽のマーカー、存在しない採否、別の Issue を指す記録、他プレーンの `hub`、題名・本文の改変、`bot_logins` にないボットで着手しない。`bot_logins` の GitHub App（`[bot]` 付き）と機械ユーザーの両方で正しい採用なら着手する。判定の後に本文を書き換えても、プロンプトには検証した本文が入る。`investigate` は `observe_only` のフローでしか動かない。`spec` の採用では Issue が作られない | `INV-INTAKE-NO-DIRECT-WORK` |
| 書き込み先 | 受け口の処理が承認ブランチ・仕様・ガーデン定義・受付設定へ書き込まない（`git` と `gh` の呼び出しの記録で確かめる） | `INV-INTAKE-NO-CRITERIA-WRITE` |

形式検証では、[formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md) の有界探索に提案の状態機械（受付・追記・プレビュー・採否・起票・着手・完了）を足し、偽装マーカー・本文の改変・ボットのラベル付け・途中停止を含むすべての順序で `INV-INTAKE-NO-DIRECT-WORK` が成り立つことを確かめます。

---

[外部エージェント連携設計書](external-agent.md) · [詳細設計書](detailed-design.md) · [外部コントロールプレーン設計書](external-control-plane.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
