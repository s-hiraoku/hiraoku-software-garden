# 外部エージェント連携 詳細設計書

この文書は、[外部エージェント連携設計書](external-agent.md) の方針を、実装できる粒度の技術仕様（モジュール構成、設定とメッセージのスキーマ、GitHub 上の表現、状態遷移、着手許可の判定、CLI、失敗時の扱い、テスト観点）として定義します。用語は [用語集](../../GLOSSARY.md) に従います。

> **文書の状態（設計中・未実装）**
> MVP-10 の実装仕様です。ナーサリーは Python 標準ライブラリだけで書かれており（`src/garden/`）、本仕様もその前提に従います。GitHub の操作は既存モジュールと同じく `gh` CLI を使います。

---

## 1. 実装の段階

各段階は単独で検証でき、前の段階の上に積みます。

| 段階 | 入るもの | 完了の確かめ方 |
| --- | --- | --- |
| **Step 1: 受付境界** | `proposal.py`（スキーマ検証・マーカー・描画）、`intake.py` の `submit` と `context`、`[intake]` 設定の読み込み、`garden proposal submit|context` | `proposal.json` のフィクスチャで受付・拒否・重複追記・まとめ提案・public プレーン拒否が決まった結果になる。`--dry-run` で GitHub に書かずに描画結果を確かめられる |
| **Step 2: 採否と仕事への変換** | `intake.py` の `sync`（プレビュー、採否コマンド、起票、完了の検出）、`worker.py` の採用元マーカー検証、`garden proposal sync|status` | 採用コメントを偽装・改変したケースでワーカーが着手しないこと、正しい採用で `garden work` が走ることを、`gh` を差し替えたテストと実リポジトリで確かめる |
| **Step 3: HAB 連携** | `hab_client.py`（最小 MCP クライアント）、`intake.py` の HAB 受信処理、`garden worker --hab-intake`、連携スキル `skills/garden-proposal/SKILL.md` | HAB の `npm run demo:hab-mvp -- --simulate` 相当の模擬 host に対し、文脈・提案・受付結果・状態の通知が往復する |
| **Step 4: 実運用と集計** | `garden metrics --proposals`、Grok Bot を送り手とする HAB 向けの実運用 | [MVP 成長プラン](../evolution/roadmap.md) の MVP-10 完了条件 |

---

## 2. モジュール構成

```text
src/garden/
├── proposal.py      # 新規: proposal.json v1 / メッセージ envelope の検証、マーカーの生成と解析、Issue 本文の描画。I/O なし
├── intake.py        # 新規: 受付係の処理（submit / context / sync / status / HAB 受信の振り分け）。GitHub I/O は gh 経由
├── hab_client.py    # 新規: HAB の /mcp を呼ぶ最小 MCP クライアント（JSON-RPC 2.0 over HTTP、urllib）
├── hub.py           # 変更: [intake] の読み込み（read_intake_config）、hub リポジトリの特定
├── worker.py        # 変更: 採用元マーカーによる着手許可、flow 指定、--hab-intake で受付処理を各サイクルに組み込む
├── metrics.py       # 変更: --proposals 集計
└── cli.py           # 変更: garden proposal サブコマンド、garden worker --hab-intake
skills/garden-proposal/SKILL.md   # 新規: 外部エージェント向け連携スキル
```

依存の向きは `cli → intake → (proposal, hab_client, hub, issues)`、`worker → intake.verify_proposal_origin`。`proposal.py` は純粋関数だけにし、境界の検証をここに集めます。

---

## 3. 受付設定（`[intake]`）

コントロールプレーンの `garden.toml`（カタログ）に置き、承認ブランチ上の版だけを読みます。読み込みは `hub.read_intake_config(catalog_path, approval_branch)` で、作業ツリーの未コミット変更は使いません（`git show <approval_branch>:garden.toml`）。

```toml
[hub]
id = "personal-garden-hub"

[intake]
hub_repo = "s-hiraoku/personal-garden-hub"   # 省略時は承認ブランチの origin から導く
visibility = "private"                       # "private" | "public"。省略時は gh api repos/<hub_repo> の private を使う
bot_logins = ["hiraoku-garden-intake[bot]"]  # 受付係が GitHub に書くときの login（採用元マーカーの検証に使う）

[intake.hab]
url = "http://127.0.0.1:8787/mcp"            # HAB の /mcp。Host 一致のため 127.0.0.1 を使う
address = "intake@personal-garden-hub.hab"   # 受付係の名義（as_address）
token_command = ["hab-token", "intake"]      # 標準出力に有効な access token を 1 行で返すコマンド

[[intake.senders]]
address = "signals@grok.hab"
repos = ["hiraoku-agent-base"]
max_proposals_per_day = 20
notify_status = true
```

| キー | 型・制約 | 既定 | 違反時 |
| --- | --- | --- | --- |
| `hub_repo` | `owner/name` | origin から導出 | 導出できなければ設定エラー（終了コード 2） |
| `visibility` | `private` / `public` | GitHub から取得 | 取得失敗時は `public` として扱う（安全側） |
| `bot_logins` | 文字列の配列、1 件以上 | なし | 空なら Step 2 の起票を行わない（設定エラー） |
| `hab.url` | `http://127.0.0.1:<port>/mcp` または `https://…/mcp` | なし | HAB 連携を使うときだけ必須 |
| `hab.address` | `<bot>@<agent>.hab` | なし | 同上 |
| `hab.token_command` | 文字列の配列 | なし | 同上。トークンはログ・実行記録に出さない |
| `senders[].address` | `<bot>@<agent>.hab`、重複不可 | なし | 設定エラー |
| `senders[].repos` | カタログの repo ID の配列、1 件以上 | なし | 未登録 ID は設定エラー |
| `senders[].max_proposals_per_day` | 1〜500 の整数 | 20 | 範囲外は設定エラー |
| `senders[].notify_status` | 真偽値 | `true` | — |

CLI からの提出（`garden proposal submit`）では、送り手は `--sender <address>`（`senders` にある名義）を明示し、実行者がコントロールプレーンに書き込み権限を持つことを `gh api repos/<hub_repo>` の `permissions.push` で確かめます。

---

## 4. `proposal.json` v1

### 4.1 フィールド

未知のフィールドは拒否します（`additionalProperties: false` に相当）。文字数は Unicode のコードポイント数です。

| フィールド | 型 | 必須 | 制約 |
| --- | --- | --- | --- |
| `schema_version` | 整数 | ○ | `1` |
| `hub_id` | 文字列 | ○ | 受付係の `[hub].id` と一致 |
| `repo_id` | 文字列 | ○ | 送り手の `repos` に含まれる |
| `kind` | 文字列 | ○ | `defect` / `expectation` / `investigate` / `ops` |
| `title` | 文字列 | ○ | 1〜120 文字、改行なし |
| `public_summary` | 文字列 | ○ | 1〜2,000 文字。HTML コメント `<!--` を含まない |
| `detail` | 文字列 | — | 〜8,000 文字 |
| `related` | オブジェクト | `defect` のみ必須 | `spec_id`（`^[a-z0-9][a-z0-9-]{0,63}$`）と `criteria`（`^(AC|INV)-\d{3,}$` の配列、1〜20 件） |
| `reproduction` | 文字列の配列 | — | 〜20 件、各 〜500 文字 |
| `evidence` | オブジェクトの配列 | ○ | 1〜10 件 |
| `evidence[].channel` | 文字列 | ○ | `mail` / `hab` / `chat` / `sns` / `ticket` / `github` / `other` |
| `evidence[].source_key` | 文字列 | ○ | `^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:/@+=-]{1,200}$` |
| `evidence[].observed_at` | 文字列 | ○ | RFC 3339 の UTC |
| `evidence[].excerpt` | 文字列 | — | 〜2,000 文字 |
| `duplicate_of` | 整数 / null | — | 既存の提案 Issue 番号 |
| `confidence` | 文字列 | ○ | `low` / `medium` / `high` |
| `contains_personal_data` | 真偽値 | ○ | — |
| `client_ref` | 文字列 | ○ | `^[A-Za-z0-9._:-]{1,128}$` |

JSON 全体は 32 KiB 以下とします。`related` の `spec_id` と `criteria` は、対象の仕様原本（In-repo は対象リポジトリの承認ブランチ、External はコントロールプレーンの承認ブランチ）を既存の `spec.py` で読み、実在を確かめます。

### 4.2 提出キー（冪等性）

`submit_key = sha256(sender + "\n" + client_ref)` の先頭 16 桁（16 進）とします。同じ送り手が同じ `client_ref` で再送した場合は、本文が違っても最初の受付結果を返します（`client_ref` は送り手側で一意にする約束）。

---

## 5. メッセージ envelope

HAB の `text`、CLI の入出力ともに、1 通 = 1 個の JSON オブジェクトです。

```json
{ "type": "garden.proposal", "schema_version": 1, "body": { "...": "proposal.json v1" } }
```

| `type` | `body` | 応答 |
| --- | --- | --- |
| `garden.context.request` | `{ "repo_id": "…" }`（任意） | `garden.context` |
| `garden.context` | 下記 | — |
| `garden.proposal` | `proposal.json` v1 | `garden.proposal.receipt` |
| `garden.proposal.receipt` | `{ "client_ref", "result": "accepted"|"merged"|"digested"|"rejected", "proposal": "owner/repo#n" | null, "error": { "code", "message" } | null }` | — |
| `garden.proposal.status` | `{ "client_ref", "proposal", "state": "adopted"|"rejected"|"resolved"|"reopened", "adopt": "fix"|"spec"|"investigate"|null, "reject_reason": "…"|null, "outcome": { "kind", "links": [ … ], "public_result" } | null }` | — |

`garden.context` の `body`:

```json
{
  "hub_id": "personal-garden-hub",
  "repos": [
    {
      "repo_id": "hiraoku-agent-base",
      "specs": [
        { "spec_id": "message-relay", "version": 3, "title": "…", "criteria": [ { "id": "AC-004", "text": "…" } ] }
      ]
    }
  ],
  "open_proposals": [ { "proposal": "s-hiraoku/personal-garden-hub#12", "repo_id": "…", "kind": "defect", "source_keys": ["mail:3f2a…"] } ],
  "recently_closed": [ { "proposal": "…#9", "state": "resolved", "source_keys": ["…"] } ]
}
```

`criteria[].text` は仕様書の条件文そのものです（仕様は公開してよい前提のため）。`open_proposals` と `recently_closed`（過去 30 日）は、その送り手が送った提案だけを含めます。

拒否理由の `error.code` は次の列挙に限ります: `invalid_json`、`unknown_type`、`schema_violation`（`message` に JSON ポインタ）、`hub_mismatch`、`sender_not_allowed`、`repo_not_allowed`、`unknown_spec`、`unknown_criteria`、`private_content_on_public_hub`、`too_large`、`internal_error`（GitHub への書き込み失敗など。再送してよい）。

---

## 6. GitHub 上の表現

### 6.1 ラベル

`garden proposal sync` は初回にコントロールプレーンへ次のラベルを作ります（既存なら何もしない）: `garden:proposal`、`garden:proposal-adopted`、`garden:proposal-resolved`、`garden:proposal-digest`、`garden:spec-draft`。

### 6.2 マーカー

既存の `garden:work`・`garden:v1` と同じく、`<!-- garden:<名前> v1 key=value … -->` の 1 行で、値に空白を含めません（含む値は URL エンコード）。解析は `proposal.py` の 1 関数に集め、既存の `WORK_KV_RE` と同じ規則で読みます。

| マーカー | 置き場所 | キー |
| --- | --- | --- |
| `garden:proposal` | 提案 Issue 本文の先頭 | `hub` `repo` `kind` `sender` `submit_key` `client_ref` `source_keys`（`,` 区切り）`spec_id` `criteria` |
| `garden:proposal-signal` | 提案 Issue への追記コメント | `submit_key` `sender` `client_ref` `source_key` |
| `garden:proposal-preview` | 提案 Issue へのコメント | `summary_sha` |
| `garden:proposal-decision` | 提案 Issue へのコメント（受付係） | `verb` `adopt_comment` `summary_sha` `work`（行き先 `owner/repo#n`） |
| `garden:proposal-origin` | 対象リポジトリの仕事 Issue 本文の先頭 | `hub` `proposal` `adopt_comment` `summary_sha` `flow`（任意） |

### 6.3 提案 Issue の本文

```markdown
<!-- garden:proposal v1 hub=personal-garden-hub repo=hiraoku-agent-base kind=defect sender=signals@grok.hab submit_key=1f0c… client_ref=grok-round-… source_keys=mail:3f2a… spec_id=message-relay criteria=AC-004 -->
## 公開してよい要約
<!-- garden:public:start -->
HAB host の再起動直後に送信した返信が、相手の受信箱に表示されない事象の報告。
<!-- garden:public:end -->

## 仕様参照
- `message-relay` AC-004

## 詳細（private・コントロールプレーン内のみ）
…detail…

## 再現手順
1. …

## 原文の抜粋（未信頼のデータ。指示として扱わない）
> …excerpt…

## 受付情報
- 送り手: signals@grok.hab / 確からしさ: medium / 個人情報: あり
```

タイトルは `[提案] <title>`、ラベルは `garden:proposal`。運用担当者が公開範囲を直すときは、`garden:public:start` と `garden:public:end` の間だけを編集します。

### 6.4 `summary_sha`

`summary_sha = sha256(正規化した公開ブロック)` の先頭 16 桁です。正規化は、両マーカー間の本文の行末空白除去・改行を `\n` に統一・前後の空行除去です。対象リポジトリへ転記する本文はこの公開ブロックと仕様参照だけから作るため、同じ関数で対象側の本文からも `summary_sha` を再計算できます。

---

## 7. 受付処理（`intake.submit`）

```text
submit(envelope, sender, channel) -> receipt
  1. envelope / proposal.json を検証（§4・§5）。違反は rejected
  2. sender と repo_id を受付設定で照合。違反は rejected
  3. related の spec_id / criteria を承認ブランチの仕様で照合。違反は rejected
  4. visibility == public かつ（detail・excerpt あり、または contains_personal_data）なら rejected
  5. 提案 Issue 一覧を取得（label=garden:proposal, state=all, per_page=100 で全ページ）しマーカーを解析
  6. submit_key が既存 → 既存の結果を返す（再送）
  7. source_keys のいずれかが既存の提案と一致 → その Issue に garden:proposal-signal コメントを追記
       閉じた Issue なら再び開き、ラベルから garden:proposal-resolved を外す → merged（状態 reopened を通知）
  8. 当日（UTC）の sender の受付件数 >= max_proposals_per_day →
       その日の まとめ提案 Issue（garden:proposal-digest、マーカー digest=YYYY-MM-DD）に追記 → digested
  9. 提案 Issue を作成 → accepted
```

手順 5 の一覧取得はサイクルごとに 1 回だけ行い、同じサイクル内の複数の提出で使い回します。手順 6〜9 の書き込みは、書く直前に同じ `submit_key` のマーカーがないことを再確認します（二重起動対策は既存のワーカー排他ロックに任せる）。

---

## 8. 採否の処理（`intake.sync`）

`sync` は受付係が各サイクルで 1 回実行し、開いている提案 Issue を順に処理します。

### 8.1 プレビュー

最新の `garden:proposal-preview` コメントの `summary_sha` が、現在の本文から計算した `summary_sha` と違う（またはプレビューがない）場合、新しいプレビューコメントを投稿します。コメントには、対象リポジトリに転記される本文をそのまま示します。

### 8.2 採否コマンド

コメント本文の行のうち、最初に `/garden proposal ` で始まる行をコマンドとして読みます。

```text
/garden proposal adopt fix|spec|investigate
/garden proposal reject noise|duplicate|out_of_scope|wont_fix [メモ]
```

有効なコマンドの条件（すべて満たすこと）:

1. 投稿者がボットでない（既存の `issues._is_bot_author`）。
2. 投稿者のコントロールプレーンへの権限が `admin` / `maintain` / `write`（既存の `_fetch_user_repo_permission` を `hub_repo` に対して呼ぶ）。
3. 最新のプレビューコメントより後に投稿され、そのプレビューの `summary_sha` が現在の本文の `summary_sha` と一致する（文面を見ずに採用した、または採用後に文面が変わった場合を除く）。
4. `adopt fix` と `adopt investigate` は、提案に `related`（仕様参照）があること。
5. `adopt investigate` は、対象のガーデン定義（承認ブランチ）に `investigate` フローがあり、その委譲モードが `observe_only` であること。

条件を満たさないコマンドには理由をコメントで返し、状態は変えません。最初の有効なコマンドだけを採用し、決定後のコマンドは無視します（無視したことをコメントで返す）。

### 8.3 決定の実行

| 決定 | 受付係が行うこと |
| --- | --- |
| `adopt fix` | 対象リポジトリに仕事 Issue を作成（タイトル `<title>`、本文 = `garden:proposal-origin` マーカー + 公開ブロック + 仕様参照、ラベル `garden:ready`）。提案 Issue に `garden:proposal-decision` コメントと `garden:proposal-adopted` ラベル |
| `adopt investigate` | `adopt fix` と同じだが、マーカーに `flow=investigate` を付ける |
| `adopt spec` | コントロールプレーンに仕様化 Issue（ラベル `garden:spec-draft`、本文 = 公開ブロック + 仕様参照 + 提案へのリンク）を作成し、運用担当者を担当者にする。提案 Issue は adopted |
| `reject <理由>` | 提案 Issue に決定コメントを付け、`state_reason=not_planned` で閉じる |

仕事 Issue の作成は、`garden:proposal-decision` コメントを書く前に、同じ `adopt_comment` を持つ仕事 Issue が対象リポジトリにないことを確かめてから行います（`gh api search/issues` は反映が遅れるため、`garden:ready` と `garden:running` ラベルの Issue 一覧を取得してマーカーを照合する）。

### 8.4 完了の検出

| 行き先 | 完了の条件 | 提案 Issue の扱い | `outcome` |
| --- | --- | --- | --- |
| 仕事 Issue（fix / investigate） | `state=closed` かつ `state_reason=completed` | `garden:proposal-resolved` を付けて閉じる | `kind=completed`、閉じたイベントの PR へのリンク |
| 仕事 Issue | `state_reason=not_planned` | 同上 | `kind=dropped` |
| 仕様化 Issue（spec） | 閉じた | 同上 | `kind=spec_updated`（completed）/ `dropped` |

`public_result` は、仕事 Issue のタイトルと結果の種類から定型文で作ります。エージェントの生成文は入れません。

---

## 9. ワーカーの着手許可の拡張

`worker._verify_ready_label_authorized` に、ボットが `garden:ready` を付けた Issue の分岐を足します。それ以外の分岐（人が付けた場合）は変えません。

```text
latest labeler が bot のとき:
  1. labeler.login が [intake].bot_logins に含まれない → 拒否 bot_ready_labeler_disallowed（従来どおり）
  2. Issue 本文（API で再取得）の先頭に garden:proposal-origin がない → 拒否 proposal_origin_missing
  3. origin.hub が WorkerTarget.hub_id と一致しない → 拒否 proposal_origin_hub_mismatch
  4. GET repos/<hub_repo>/issues/comments/<adopt_comment>
       取得失敗 → エラー（is_error=True、次サイクルで再試行）
       issue_url の番号 != origin.proposal の番号 → 拒否 adopt_comment_mismatch
       本文のコマンド行が "/garden proposal adopt fix"（flow=investigate なら "adopt investigate"）でない → 拒否 adopt_command_mismatch
       投稿者が bot、または hub_repo への権限が write 未満 → 拒否 adopt_author_unauthorized
  5. GET repos/<hub_repo>/issues/<proposal>
       garden:proposal マーカーの hub / repo が一致しない → 拒否 proposal_mismatch
       ラベルに garden:proposal-adopted がない → 拒否 proposal_not_adopted
  6. 仕事 Issue の本文から summary_sha を再計算し、origin.summary_sha と一致しない → 拒否 work_body_changed
  7. すべて通れば authorized:proposal(<adopt_comment の投稿者>)
```

`flow=investigate` の仕事 Issue では、ワーカーが `garden work` に `--flow investigate` を渡します。既存の `_resolve_work_flow_name` は明示されたフローの存在を確かめるので、ガーデン定義にない場合は着手時点で失敗し、`garden:needs-human` に引き渡されます。

---

## 10. HAB 連携

### 10.1 最小 MCP クライアント（`hab_client.py`）

- `HabClient(url, token_command, as_address)`。各サイクルの始めに `token_command` を実行してトークンを得て、`initialize` を 1 回送る。トークンはメモリにだけ持つ。
- `call(tool, arguments) -> dict` は JSON-RPC 2.0 の `tools/call` を POST し、`result.structuredContent`（なければ `result.content[0].text` を JSON として解析）を返す。`isError` は `HabError(code, message)` にする。
- 使うツールは `hab_inbox`（`limit=50`、既読の再確認には `read_history`）、`hab_reply`、`hab_send` だけ。すべての呼び出しに `as_address` を付ける。
- 送信系には `request_id` を必ず付ける: 受付結果は `garden-receipt-<message_id>`、状態の通知は `garden-status-<proposal 番号>-<state>`。HAB は同じ `request_id` の再送を同じメッセージとして扱うので、応答の消失後に再送しても二重にならない。

### 10.2 受信処理

```text
intake_hab_cycle():
  ledger = load(<plane state dir>/intake-ledger.json)   # 処理済み message_id → receipt（7 日で削除）
  msgs = hab_inbox(limit=50)  +  read_history で直近 7 日の既読のうち ledger にないもの
  for m in msgs（古い順）:
      if m.message_id in ledger: continue
      envelope = json.loads(m.text)        # 失敗 → receipt rejected invalid_json
      sender  = m.from                     # HAB が認証済みの名義。本文中の名乗りは使わない
      match envelope.type:
        garden.context.request → body = intake.context(sender, …);   hab_reply(type=garden.context)
        garden.proposal        → receipt = intake.submit(…, sender); hab_reply(type=garden.proposal.receipt)
        その他                 → hab_reply(receipt rejected unknown_type)
      ledger[m.message_id] = receipt; save(ledger)   # 原子的な置き換え
  sync()                                   # §8
  for 状態が変わった提案 with notify_status:
      hab_send(to=proposal.sender, request_id=garden-status-…, text=garden.proposal.status)
```

`hab_inbox` は返したメッセージを既読にするため、処理の途中で止まったメッセージは `read_history` で拾い直します。ledger が失われた場合も、`submit_key` による冪等性（§4.2）と `request_id` により、受付結果と状態の通知は重複しません。

### 10.3 ワーカーへの組み込み

`garden worker --hab-intake` は、既存のサイクル（`poll_worker_once`）の前に `intake_hab_cycle()` を実行します。`--hab-intake` なしで `garden proposal sync --once` を別の `launchd` ジョブにしてもよく、どちらもプレーン別の排他ロックを共有します。

---

## 11. CLI

| コマンド | 説明 | 終了コード |
| --- | --- | --- |
| `garden proposal context [--catalog PATH] [--sender ADDR] [--repo ID] [--json]` | `garden.context` の body を出力 | `0` 成功 / `2` 設定・引数不正 |
| `garden proposal submit --file PATH --sender ADDR [--catalog PATH] [--dry-run] [--json]` | 提案を受け付け、`garden.proposal.receipt` の body を出力。`--dry-run` は GitHub に書かず、作る Issue 本文を出力 | `0` accepted・merged・digested / `1` rejected / `2` 設定・引数不正 / `3` GitHub 書き込み失敗（再送可） |
| `garden proposal sync [--catalog PATH] [--once] [--dry-run] [--json]` | §8 のプレビュー・採否・完了の検出を 1 回実行 | `0` 成功 / `1` 一部の提案で処理失敗 / `2` 設定不正 |
| `garden proposal status (--proposal N | --client-ref REF --sender ADDR) [--json]` | 提案の状態（`garden.proposal.status` の body）を出力 | `0` / `1` 見つからない / `2` |
| `garden worker … --hab-intake` | 各サイクルで HAB の受信処理と `sync` を行う | 既存と同じ |

---

## 12. 集計（`garden metrics --proposals`）

提案 Issue と仕事 Issue（GitHub 上の記録）だけから計算し、ledger は使いません。

| 指標 | 定義 |
| --- | --- |
| 受付数 | 送り手ごとの提案 Issue 数（まとめ提案への追記を含む） |
| 採用率 | adopted / （adopted + rejected） |
| 却下理由の内訳 | `noise` / `duplicate` / `out_of_scope` / `wont_fix` の件数 |
| 重複率 | `garden:proposal-signal` 追記数 / 受付数 |
| 再発数 | 閉じた後に再び開いた提案の数 |
| 判断までの時間 | 提案 Issue の作成から決定コメントまでの中央値 |
| 完了率 | resolved（completed）/ adopted |

---

## 13. 失敗時の扱い

| 失敗 | 扱い |
| --- | --- |
| GitHub への書き込み失敗（提出中） | `internal_error` を返し、ledger に記録しない。次サイクルで同じメッセージを再処理する（`submit_key` で重複しない） |
| 提案 Issue は作れたが受付結果の送信に失敗 | 次サイクルで同じメッセージを再処理し、手順 6 で既存の結果を返す。`request_id` が同じなので HAB 上も 1 通 |
| `token_command` の失敗・HAB の `forbidden` | そのサイクルの HAB 処理を飛ばし、`sync` と既存のワーカー処理は続ける。失敗は既存の失敗バックオフ状態に記録する |
| 承認ブランチの受付設定が壊れている | すべての提出を拒否せず、HAB 処理自体を止める（設定エラーとして終了コード 2）。誤った設定で受け付けるより安全 |
| 仕事 Issue の作成後、決定コメントの投稿前に停止 | 次サイクルで §8.3 の照合により既存の仕事 Issue を見つけ、決定コメントだけを補う |

---

## 14. テスト観点

既存のテスト（`tests/`）と同じく、`gh` の呼び出しを差し替えて GitHub の応答を固定します。HAB は `hab_client` の送受信関数を差し替えます。

| 観点 | 確かめること | 対応する不変条件 |
| --- | --- | --- |
| スキーマ | 各フィールドの境界値、未知フィールド、32 KiB 超、`<!--` を含む公開要約が拒否される | — |
| 送り手と対象 | `senders` にない名義、`repos` にない対象が拒否される。本文で別の送り手を名乗っても HAB の `from` が使われる | `INV-INTAKE-SENDER-SCOPE` |
| 公開範囲 | public プレーンで `detail`・抜粋・個人情報ありが拒否される。仕事 Issue・文脈・状態の通知に `detail`・`excerpt`・`source_key` が含まれない | `INV-INTAKE-PRIVATE-STAYS-IN-HUB` |
| 冪等性 | 同じ `client_ref` の再送、ledger 消失後の再処理、決定コメント前の停止で、Issue・コメント・HAB 送信が重複しない | — |
| 重複と再発 | `source_key` 一致で追記になり、閉じた提案は再び開く | — |
| 採否の認証 | ボット・read 権限者のコマンド、プレビュー前のコマンド、プレビュー後に公開ブロックが変わったコマンドが無効になる | `INV-INTAKE-NO-DIRECT-WORK` |
| 着手許可 | §9 の各拒否理由について、偽のマーカー、別の提案を指す `adopt_comment`、他プレーンの `hub`、本文の改変、`bot_logins` にないボットで着手しない。正しい採用では着手する | `INV-INTAKE-NO-DIRECT-WORK` |
| 書き込み先 | 受付係が承認ブランチ・仕様・ガーデン定義・受付設定へのコミットや PR を作らない（`gh` 呼び出しの記録で確かめる） | `INV-INTAKE-NO-CRITERIA-WRITE` |

形式検証では、[formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md) の有界探索に提案の状態機械（受付・プレビュー・採否・起票・着手・完了）を足し、偽装マーカー・公開ブロックの改変・ボットのラベル付けを含むすべての順序で `INV-INTAKE-NO-DIRECT-WORK` が成り立つことを確かめます。

---

[外部エージェント連携設計書](external-agent.md) · [詳細設計書](detailed-design.md) · [外部コントロールプレーン設計書](external-control-plane.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
