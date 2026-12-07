# 外部エージェント連携 詳細設計書

この文書は、[外部エージェント連携設計書](external-agent.md) の方針を、実装できる粒度の技術仕様（モジュール構成、設定とファイルの形式、受付の検査の手順、提案ストア、採否、引き渡し、ワーカーの着手許可、CLI、失敗時の扱い、テスト観点）として定義します。用語は [用語集](../../GLOSSARY.md) に従います。

> **文書の状態（設計中・未実装）**
> MVP-10 の実装仕様です。ナーサリーは Python 標準ライブラリだけで書かれており（`src/garden/`）、本仕様もその前提に従います。受け口（受付箱・検査・提案ストア・採否）はファイルと Git だけで動き、GitHub への書き込みは引き渡しアダプター `github_issue` の中だけで行います。

---

## 1. 実装の段階

各段階は単独で検証でき、前の段階の上に積みます。

| 段階 | 入るもの | 完了の確かめ方 |
| --- | --- | --- |
| **Step 1: 受け口** | `proposal.py`（形式の検査・正規化・`summary_sha`）、`intake.py`（`scan`・文脈ファイル・状態ファイル）、`proposal_store.py`、`[intake]` 設定、`garden proposal scan|list|show|adopt|reject|status`（引き渡しなし） | 提案ファイルのフィクスチャで、受付・拒否・重複追記・まとめ提案・Git 管理の受付箱での私的内容の拒否・途中停止からの再開が決まった結果になる |
| **Step 2: 引き渡し** | `handoff/github_issue.py`、`worker.py` の採用元マーカー検証、完了の検出 | `gh` を差し替えたテストで、偽装・改変したマーカーでワーカーが着手しないこと、正しい採用で `garden work` が走ることを確かめる。実リポジトリでも 1 件通す |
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
├── worker.py            # 変更: 採用元マーカーによる着手許可、flow 指定、--intake で scan / sync を各サイクルに組み込む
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

[intake.handoff]
adapter = "github_issue"
bot_logins = ["example-garden-bot"]   # 引き渡しで garden:ready を付ける login（ワーカーの検証に使う）
```

| キー | 型・制約 | 既定 | 違反時 |
| --- | --- | --- | --- |
| `box` | コントロールプレーン内の相対パス。`..` を含まない | `.garden/intake` | 設定エラー（終了コード 2） |
| `box_tracked` | 真偽値 | `false` | — |
| `store` | 同上。Git 管理外であること（`git check-ignore` で確かめる） | `.garden/proposals` | Git 管理下なら設定エラー |
| `senders[].id` | `^[a-z0-9][a-z0-9_-]{0,31}$`、重複不可 | なし | 設定エラー |
| `senders[].repos` | カタログの repo ID の配列、1 件以上 | なし | 未登録 ID は設定エラー |
| `senders[].max_proposals_per_day` | 1〜500 の整数 | 20 | 範囲外は設定エラー |
| `handoff.adapter` | `github_issue` / `none` | `none` | `none` では `adopt` を記録するだけで起票しない |
| `handoff.bot_logins` | 文字列の配列 | なし | `github_issue` では 1 件以上必須 |

`box_tracked = false` のとき、`garden proposal scan` は受付箱のパスが `git check-ignore` で無視されることを確かめ、無視されていなければ処理を止めます（私的な内容を誤ってコミットさせないため）。

---

## 4. ファイルの形式

### 4.1 提案ファイル（`inbox/<送り手>/<名前>.md`）

- ファイル名: `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md$`。それ以外の名前・ディレクトリ・シンボリックリンクは読まない。
- 大きさ: 64 KiB 以下。UTF-8。
- 書きかけのファイルを読まないよう、外部エージェントは別名（例: `.<名前>.md.tmp`）で書いてから改名する約束とする。受付の検査は、更新時刻が 5 秒以内のファイルを次のサイクルに回す。

フロントマター（`---` で囲む `key: value`。仕様書と同じ `spec._parse_simple_yaml_frontmatter` で読む）:

| キー | 必須 | 制約 |
| --- | --- | --- |
| `schema` | ○ | `garden-proposal/1` |
| `repo` | ○ | 送り手の `repos` に含まれる |
| `kind` | ○ | `defect` / `expectation` / `investigate` / `ops` |
| `title` | ○ | 1〜120 文字 |
| `spec` | `defect` のみ必須 | `^[a-z0-9][a-z0-9-]{0,63}$` |
| `criteria` | `defect` のみ必須 | `,` 区切りの `^(AC|INV)-\d{3,}$`、1〜20 件 |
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

`summary_sha = sha256(転記本文)` の先頭 12 桁（16 進）です。転記本文は、公開してよい要約の節の本文（行末空白を除き、改行を `\n` に統一し、前後の空行を除いたもの）と、仕様参照の行（`spec` と `criteria` から作る `- 仕様: <spec> <criteria…>`）を `\n\n` でつないだものです。引き渡し先の本文はこの転記本文そのものなので、ワーカーは引き渡し先の本文から同じ値を再計算できます。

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
  for sender in cfg.senders:
    for f in sorted(files in box/inbox/<sender.id>/ matching name rule, mtime older than 5s):
      key = (sender.id, client_ref of f) または (sender.id, f.name)（フロントマターが読めない場合）
      if store.has_receipt(key):                  # 途中停止からの再開
          write_status(f, store.receipt(key)); remove(f); continue
      result = check(f, sender, cfg)              # §5.2。純粋関数
      match result:
        Invalid(code)       → store.record_rejected_input(key, code); write_status(rejected_input); move f → store/rejected_inputs/
        Duplicate(pid)      → store.append_signal(pid, f); reopen if closed; write_status(merged)
        OverLimit(date)     → pid = store.digest(sender, date); store.append_signal(pid, f); write_status(digested)
        Accept              → pid = store.create(f); write_status(open)
      remove(f)                                   # 記録と状態ファイルを書いた後で消す
  write_context_files()
```

各提案ファイルの処理は「提案ストアへの記録 → 状態ファイルの書き込み → 受付箱からの削除」の順に行います。途中で止まっても、次の実行で `has_receipt` により同じ結果を書き直すだけで、提案が二重にできません。Git 管理の受付箱（`box_tracked = true`）では、`git ls-tree <approval_branch> -- <box>/inbox/` に載ったファイルだけを読み、削除の代わりに処理済みの `(パス, blob SHA)` を提案ストアに記録して二度読みを防ぎます。

### 5.2 検査（`proposal.check`）と理由コード

| 順 | 検査 | 理由コード |
| --- | --- | --- |
| 1 | 大きさ・文字コード・フロントマターの構文 | `too_large` / `invalid_encoding` / `invalid_frontmatter` |
| 2 | `schema` | `unsupported_schema` |
| 3 | 必須キー・未知キー・各値の制約 | `missing_field:<key>` / `unknown_field:<key>` / `invalid_field:<key>` |
| 4 | 公開してよい要約の節 | `missing_public_summary` / `invalid_public_summary` |
| 5 | `repo` が送り手の `repos` にある | `repo_not_allowed` |
| 6 | `spec` / `criteria` が承認ブランチの仕様に実在 | `unknown_spec` / `unknown_criteria` |
| 7 | Git 管理の受付箱で私的な内容がない（`contains_personal_data: false`、かつ公開してよい要約以外の節がない） | `private_content_in_tracked_box` |
| 8 | `duplicate_of` が実在する提案 | `unknown_duplicate_of` |

検査に通ったものについて、`source_keys` の一致（`Duplicate`）、当日（UTC）の件数（`OverLimit`）の順に判定します。

---

## 6. 提案ストア

```text
<store>/
├── P-20261207-0003/
│   ├── proposal.md        # 受け付けた提案ファイル（そのまま）
│   ├── signals/           # 追記された提案ファイル（同じ出来事の別の報告）
│   └── events.jsonl       # 追記だけの記録
├── rejected_inputs/       # 受け付けなかったファイル（30 日で削除）
├── receipts.jsonl         # (送り手, client_ref) → 結果。再開と冪等性に使う
└── state.lock
```

`events.jsonl` の各行は `{"at", "type", ...}` で、`type` は `received` / `signal` / `reopened` / `previewed` / `adopted` / `rejected` / `handed_off` / `resolved` です。提案の現在の状態は、この記録を先頭から畳み込んで求めます（状態を別に保存しない）。

| `type` | 主な項目 |
| --- | --- |
| `adopted` | `decision_id`（`D-<提案 ID>-<連番>`）、`verb`（`fix` / `spec` / `investigate`）、`summary_sha`、`decided_by`（実行した OS ユーザーと Git の `user.email`） |
| `handed_off` | `decision_id`、`adapter`、`work_ref`（例: `example-org/example-app#123`） |
| `resolved` | `outcome`（`completed` / `dropped`）、`links` |

---

## 7. 採否と引き渡し

### 7.1 採否のコマンド

```text
garden proposal show <提案 ID>
  → 転記本文と summary_sha を表示し、events.jsonl に previewed を追記

garden proposal adopt <提案 ID> <fix|spec|investigate> --summary-sha <sha>
  1. 提案の状態が open または reopened であること          → それ以外は終了コード 1
  2. 現在の転記本文から summary_sha を再計算し、引数と一致すること → 不一致は終了コード 1（show からやり直す）
  3. fix / investigate は spec と criteria があること
  4. investigate は対象のガーデン定義（承認ブランチ）に investigate フローがあり、委譲モードが observe_only であること
  5. adopted を追記 → 引き渡しアダプターの起票 → handed_off を追記 → 状態ファイルを adopted に

garden proposal reject <提案 ID> <noise|duplicate|out_of_scope|wont_fix>
  → rejected を追記し、状態ファイルを rejected に
```

`adopt` は、対話端末から実行されたこと（`sys.stdin.isatty()`）を必須とし、`--yes` のような非対話の指定は設けません。エージェントが代わりに実行して採否を記録することを、運用の約束だけでなく仕組みでも難しくするためです。

### 7.2 引き渡しアダプター（`handoff/`）

```python
class HandoffAdapter(Protocol):
    def create_work(self, repo_id: str, title: str, body: str, origin: Origin, flow: str | None) -> str: ...   # work_ref を返す
    def find_work(self, repo_id: str, decision_id: str) -> str | None: ...                                   # 再開用
    def work_state(self, work_ref: str) -> WorkState: ...                                                    # open / completed / dropped と links
```

`github_issue` の実装:

- `create_work`: 対象リポジトリに Issue を作成する。タイトルは提案の `title`、本文は次のとおり。ラベルは `garden:ready`。

  ```markdown
  <!-- garden:proposal-origin v1 hub=example-garden-hub proposal=P-20261207-0003 decision=D-P-20261207-0003-1 summary_sha=1f0c2a9b3d4e flow=fix -->
  通知の再送設定を変更した直後に送信した通知が、受信側に届かない事象の報告が 2 件あった。

  - 仕様: notifications AC-004
  ```

- `find_work`: 起票の前に、`garden:ready`・`garden:running` の Issue 一覧（`per_page=100` で全ページ）から同じ `decision` のマーカーを探す。見つかれば起票せずにその Issue を返す（起票後・`handed_off` 記録前に止まった場合の再開）。
- `work_state`: Issue の `state` と `state_reason`、閉じたイベントの PR を読む。

### 7.3 完了の検出（`intake.sync`）

`sync` は `adopted` の提案ごとに `work_state` を読み、完了なら `resolved` を追記して状態ファイルを書きます。`public_result` は次の定型文から作ります。

| 結果 | `public_result` |
| --- | --- |
| `fix` の完了 | `「<title>」を修正しました。` |
| `investigate` の完了 | `「<title>」の調査を終えました。` |
| `spec` の完了 | `「<title>」を仕様に反映しました。`（運用担当者が `garden proposal resolve <提案 ID>` で記録する） |
| 取りやめ | `「<title>」は対応を見送りました。` |

---

## 8. ワーカーの着手許可の拡張

`worker._verify_ready_label_authorized` に、ボットが `garden:ready` を付けた Issue の分岐を足します。人が付けた場合の分岐は変えません。

```text
latest labeler が bot のとき:
  1. labeler.login が [intake.handoff].bot_logins に含まれない → 拒否 bot_ready_labeler_disallowed（従来どおり）
  2. Issue 本文（API で再取得）の先頭に garden:proposal-origin がない → 拒否 proposal_origin_missing
  3. origin.hub が WorkerTarget.hub_id と一致しない → 拒否 proposal_origin_hub_mismatch
  4. 同じコントロールプレーンの提案ストアを読む（intake.verify_adoption）
       提案がない → 拒否 proposal_unknown
       origin.decision の adopted 記録がない → 拒否 adoption_unknown
       adopted の verb と origin.flow が一致しない → 拒否 adoption_verb_mismatch
       adopted の summary_sha と origin.summary_sha が一致しない → 拒否 adoption_sha_mismatch
       handed_off の work_ref がこの Issue でない → 拒否 work_ref_mismatch
  5. Issue 本文のマーカー以降から summary_sha を再計算し、origin.summary_sha と一致しない → 拒否 work_body_changed
  6. すべて通れば authorized:proposal(<decided_by>)
```

提案ストアは Git の管理外でコントロールプレーンの機械にしかないため、Issue を書ける第三者がマーカーを偽装しても、対応する採否の記録は作れません。`flow=investigate` の Issue では、ワーカーが `garden work` に `--flow investigate` を渡します。既存の `_resolve_work_flow_name` は明示されたフローの存在を確かめるので、ガーデン定義にない場合は着手時点で失敗し、`garden:needs-human` に引き渡されます。

---

## 9. CLI

| コマンド | 説明 | 終了コード |
| --- | --- | --- |
| `garden proposal scan [--catalog PATH] [--dry-run] [--json]` | 受付箱を検査して提案ストアに記録し、状態ファイルと文脈ファイルを書く。`--dry-run` は何も書かず判定だけを出力 | `0` 成功 / `1` 一部のファイルで書き込み失敗 / `2` 設定不正 |
| `garden proposal list [--state S] [--sender ID] [--json]` | 提案の一覧 | `0` / `2` |
| `garden proposal show <提案 ID> [--private]` | 転記本文と `summary_sha`。`--private` で私的な節も表示 | `0` / `1` 見つからない |
| `garden proposal adopt <提案 ID> <verb> --summary-sha <sha>` | 採用して引き渡す（対話端末のみ） | `0` / `1` 条件不一致 / `2` / `3` 引き渡し失敗（再実行で再開） |
| `garden proposal reject <提案 ID> <理由>` | 却下 | `0` / `1` |
| `garden proposal resolve <提案 ID> [--dropped]` | `spec` の完了・取りやめを記録 | `0` / `1` |
| `garden proposal sync [--dry-run] [--json]` | 引き渡した仕事の完了を検出 | `0` / `1` 一部で取得失敗 / `2` |
| `garden worker … --intake` | 各サイクルの前に `scan` と `sync` を行う | 既存と同じ |

---

## 10. 集計（`garden metrics --proposals`）

提案ストアの `events.jsonl` だけから計算します。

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

---

## 11. 失敗時の扱い

| 失敗 | 扱い |
| --- | --- |
| `scan` の途中で停止 | 次の実行で `receipts.jsonl` から同じ結果を書き直し、受付箱から消す（§5.1） |
| 引き渡しの起票後、`handed_off` の記録前に停止 | `adopt` の再実行（または `sync`）で `find_work` が既存の Issue を見つけ、記録だけを補う |
| GitHub への書き込み失敗 | `adopt` は終了コード 3。`adopted` は記録済みなので、再実行で引き渡しだけを行う |
| 承認ブランチの受付設定が壊れている | `scan` を止める（終了コード 2）。誤った設定で受け付けるより安全 |
| Git 管理外のはずの受付箱・提案ストアが Git 管理下にある | `scan` と `adopt` を止める（終了コード 2） |

---

## 12. テスト観点

既存のテスト（`tests/`）と同じく、`gh` の呼び出しを差し替えて GitHub の応答を固定します。受付箱と提案ストアは一時ディレクトリに作ります。

| 観点 | 確かめること | 対応する不変条件 |
| --- | --- | --- |
| 形式 | §5.2 の各理由コード、境界値、書きかけ（5 秒以内）のファイル、シンボリックリンク、許可されない名前 | — |
| 送り手と対象 | `senders` にないディレクトリ、`repos` にない対象が拒否される。フロントマターに別の送り手を書いても、ディレクトリの送り手が使われる | `INV-INTAKE-SENDER-SCOPE` |
| 公開範囲 | 引き渡し先の本文・文脈ファイル・状態ファイルに、私的な節・`source_keys`（他の送り手のもの）が含まれない。Git 管理の受付箱で私的な内容が拒否される。Git 管理外のはずの場所が管理下なら止まる | `INV-INTAKE-PRIVATE-STAYS-IN-HUB` |
| 冪等性 | 同じ `client_ref` の再提出、`scan` の各段階での停止、起票後の停止で、提案・Issue・状態ファイルが重複しない | — |
| 重複と再発 | `source_keys` の一致で追記になり、閉じた提案は再び開く | — |
| 採否 | `summary_sha` の不一致、非対話の実行、状態が `open` でない提案への採用が拒否される | `INV-INTAKE-NO-DIRECT-WORK` |
| 着手許可 | §8 の各拒否理由について、偽のマーカー、存在しない採否、別の Issue を指す記録、他プレーンの `hub`、本文の改変、`bot_logins` にないボットで着手しない。正しい採用では着手する | `INV-INTAKE-NO-DIRECT-WORK` |
| 書き込み先 | 受け口の処理が承認ブランチ・仕様・ガーデン定義・受付設定へ書き込まない（`git` と `gh` の呼び出しの記録で確かめる） | `INV-INTAKE-NO-CRITERIA-WRITE` |

形式検証では、[formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md) の有界探索に提案の状態機械（受付・追記・プレビュー・採否・起票・着手・完了）を足し、偽装マーカー・本文の改変・ボットのラベル付け・途中停止を含むすべての順序で `INV-INTAKE-NO-DIRECT-WORK` が成り立つことを確かめます。

---

[外部エージェント連携設計書](external-agent.md) · [詳細設計書](detailed-design.md) · [外部コントロールプレーン設計書](external-control-plane.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
