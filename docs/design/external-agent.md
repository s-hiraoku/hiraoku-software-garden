# 外部エージェント連携設計書（外の世界から仕事の提案を受け付ける）

この文書は、ソフトウェアガーデンの外側にある **外部エージェント** と連携するための受け口を定義します。外部エージェントは、コードベースの外で起きる出来事（バグ報告、要望、苦情、問い合わせなど）を拾う自律型 AI エージェントです。ソフトウェアガーデンは外部エージェントの中身を作らず、外部エージェントから仕事の **提案** を受け取り、状態を返す仕組みだけを持ちます。用語は [用語集（ユビキタス言語）](../../GLOSSARY.md) に従います。外部事例の「outer loop」「inner loop」は [外部参考用語集](../references/external-terms.md) にまとめています。

> **文書の状態（設計中・未実装）**
> 本設計は MVP-10 の構想であり、まだ実装していません。呼び名（外部エージェント・提案）、外部エージェントをソフトウェアガーデンの外側に置くこと、提案の置き場（コントロールプレーンに集約）は 2026-12-07 に運用担当者が決定しました。§10 に決定事項と後の段階で判断する論点を残しています。実装できる粒度の仕様は [外部エージェント連携 詳細設計書](external-agent-detailed.md) にあります。

---

## 1. 背景と目的

[概要設計書 §3](overview.md#7-工程の見取り図) の工程①「仕事の発見・受付」は、現在 GitHub の出来事（Issue 作成、ラベル付け、PR、スケジュール、CI 失敗）だけを起点にしています。実際の仕事のきっかけの多くは GitHub の外にあります。

- 自分宛てのメールやチャットに届く不具合報告
- HAB の受信箱に他のエージェントから届く依頼
- SNS 上の苦情や要望、課題管理ツールのチケット

今は運用担当者がそれらを読み、内容を整理して Issue に書き写しています。この「運び屋」の仕事は、Grok Bot のルーティンや Claude の予定タスクなど、外部の自律型エージェントが担えるようになっています。外部事例では、Lauren Tan（@poteto）が Grok Bot を outer loop（外部の出来事を拾う係）、Cursor Projects を inner loop（拾った仕事を実装・検証する場）として使い分けています（[事例](../references/cases/lauren-tan.md#outer-loop-と-inner-loop)）。

ソフトウェアガーデンにとって、外部エージェントは **外の世界** です。どの製品を使うか、何をどう巡回するかは利用者が選び、製品ごとに変わります。そこでソフトウェアガーデンは、どの外部エージェントとも連携できる **受け口** を用意します。

[MVP-9 ハブの運用設計案](hub-factory-operation.md#外部エージェントをつなぐ場合の契約案)（PR #57）は、外部エージェントとハブ（コントロールプレーン）の間の照会・依頼の契約案として `list_repositories`・`list_events`・`get_run`・`submit_request`・`get_request` を挙げています。本設計はその契約案を、外部エージェントから仕事の提案を受け取る用途に具体化したものです（対応は §4）。

> **名前の区別**: 外部事例の outer loop にあたるものを、本プロジェクトでは **外部エージェント** と呼びます。「アウターループ」「外側のループ」とは呼びません。ハブの運用設計案や [Software Meta Factory の二重ループ](../references/model-skills-harness-coevolution.md#4-software-meta-factoryの二重ループ) でいう「外側のループ」は、実行記録や介入から得た知見を次の検証に戻す改善の循環（工程⑦）を指し、外部エージェントとは別のものです。

### 目的

1. どの外部エージェントからでも、同じ形式で仕事の提案を受け取れるようにする。運用担当者が手で書き写す作業をなくす。
2. 受け取った提案を、既存の受け入れ条件・承認ブランチ・委譲範囲・結実と収穫の流れにそのまま載せる。着手は人の採用を経る。
3. 外部エージェントが提案を作るのに必要な文脈（対象リポジトリ、承認済み仕様の条件）と、提案のその後（採用・却下・完了）を返し、外部エージェント側でもループを閉じられるようにする。
4. 外部の文章（未信頼の入力）や私的な情報が、評価基準や公開リポジトリへ漏れない境界を決定論的に守る。

### 範囲外

- 外部エージェントの実行基盤、巡回する情報源、巡回頻度、外部サービスとの接続。これらは外部エージェント側の製品と利用者が決める。
- 外部の発信元（報告者）への返信。これは外部エージェント側の行為であり、ソフトウェアガーデンは送らない（§8.3）。

---

## 2. 境界：外の世界とソフトウェアガーデン

```mermaid
flowchart LR
    subgraph Outside["外の世界（ソフトウェアガーデンの外）"]
        SRC["メール・HAB 受信箱<br/>チャット・SNS・チケット"]
        OL["外部エージェント<br/>（例: Grok Bot・Claude 予定タスク）"]
        SRC -->|"巡回・判断は外側で完結"| OL
    end

    subgraph SG["ソフトウェアガーデン"]
        subgraph CP["コントロールプレーン"]
            IN["受付係<br/>（提案の受け口）"]
            PI["提案 Issue"]
        end
        T["対象リポジトリ<br/>仕事 Issue・PR・結実"]
        N["ナーサリー<br/>garden CLI・プロトコル定義<br/>連携スキル"]
    end

    H(("運用担当者"))

    OL -->|"① 文脈の問い合わせ"| IN
    IN -->|"② 文脈"| OL
    OL -->|"③ 提案"| IN
    IN -->|"④ 受付結果"| OL
    IN --> PI
    H -->|"採用 / 却下"| PI
    PI -->|"採用した提案だけ起票"| T
    T -.->|"結果"| PI
    IN -->|"⑤ 状態の通知"| OL
    N -. "uvx / @vX.Y.Z" .-> CP
```

| | 外の世界（外部エージェント） | ソフトウェアガーデン |
| --- | --- | --- |
| 決めること | 何を読み、何を拾い、どう分類するか。報告者に返事をするか | 何を提案として受け付けるか（受付設定）。採用するか（運用担当者） |
| 持つもの | 外部サービスの接続と認証情報、自分の判断メモ | 受付設定（承認ブランチ上の原本）、提案 Issue、GitHub の書き込み権限（受付係だけ） |
| 持たないもの | 対象リポジトリ・仕様・ガーデン定義への書き込み権限 | 外部サービスの認証情報、原文の取得手段 |

外部事例の言葉で言えば、外部エージェントが outer loop、コントロールプレーンとガーデンの育成が inner loop にあたります。境界は **「意図」を渡すところ** に置きます。外部エージェントはコードにも評価基準にも触れず、「この出来事から、この仕事をすべきだと考える」という提案だけを渡します。

---

## 3. 提案

### 3.1 提案の分類

外部エージェントは拾った出来事を、承認済み仕様と照らして次の 4 種類のどれかとして提案します。分類は [概要設計書 §3「問題や新しい検討事項が見つかったとき」](overview.md#問題や新しい検討事項が見つかったとき) と対応させています。

| `kind` | 意味 | 採用したときの行き先 |
| --- | --- | --- |
| `defect` | 承認済み仕様の受け入れ条件・不変条件と実際の挙動が食い違っている | 既存の受け入れ条件のもとでの修正の仕事（工程④） |
| `expectation` | 今の仕様にない新しい期待・要望 | 仕様の変更案（工程②）。承認は人がマージで行う |
| `investigate` | 再現できるか、どの仕様に当たるかがまだ分からない | 委譲範囲 `observe_only` での再現・調査 |
| `ops` | 対象固有のハーネス、検証環境、運用の問題 | 介入レコードの候補、または調査 |

### 3.2 提案の形式（`proposal.json` v1）

```json
{
  "schema_version": 1,
  "hub_id": "personal-garden-hub",
  "repo_id": "hiraoku-agent-base",
  "kind": "defect",
  "title": "再起動直後に送った返信が受信箱に届かない",
  "public_summary": "HAB host の再起動直後に送信した返信が、相手の受信箱に表示されない事象の報告。",
  "detail": "（private）報告者のメール本文から読み取った再現条件と外部エージェントの見立て",
  "related": { "spec_id": "message-relay", "criteria": ["AC-004"] },
  "reproduction": ["host を再起動する", "10 秒以内に hab_reply を呼ぶ"],
  "evidence": [
    {
      "channel": "mail",
      "source_key": "mail:<Message-ID のハッシュ>",
      "observed_at": "2026-12-07T05:40:00Z",
      "excerpt": "（private・未信頼）報告本文の該当部分"
    }
  ],
  "duplicate_of": null,
  "confidence": "medium",
  "contains_personal_data": true,
  "client_ref": "grok-round-20261207T0600Z-3"
}
```

| 項目 | 規則 |
| --- | --- |
| `repo_id` | コントロールプレーンのカタログに登録済みで、送り手に許可された対象リポジトリであること |
| `public_summary` | 公開してよい要約。採用時に対象リポジトリの Issue へ転記する唯一の本文。長さ上限あり |
| `detail` / `evidence[].excerpt` | コントロールプレーン内だけに置く。対象リポジトリへは転記しない |
| `related` | `defect` では必須。`spec_id` と `criteria` は承認ブランチ上の仕様に実在すること |
| `evidence[].channel` | 出来事を見た場所の種類（`mail`・`hab`・`chat`・`sns`・`ticket`・`github` など）。外部エージェントの自己申告であり、分析用の記録として扱う |
| `evidence[].source_key` | 重複判定に使う安定キー。個人を特定できる値はハッシュにする |
| `contains_personal_data` | `true` の提案は、人が `public_summary` を確認して採用するまで公開側へ一切出さない |
| `client_ref` | 外部エージェント側の任意の参照 ID。受付結果と状態の通知にそのまま返す |

### 3.3 提案 Issue

受付係は、検証を通った提案をコントロールプレーンの Issue（**提案 Issue**）として作成し、ラベル `garden:proposal` を付けます。本文先頭に機械可読のマーカーを置きます。

```markdown
<!-- garden:proposal v1 hub=personal-garden-hub repo=hiraoku-agent-base kind=defect spec_id=message-relay criteria=AC-004 from=signals@grok.hab source_keys=mail:3f2a... -->
```

本文は「提案の要約（構造化）」と「原文の抜粋（未信頼）」の節に分け、抜粋は引用ブロックに入れます。

---

## 4. 連携プロトコル

外部エージェントとソフトウェアガーデンの間でやり取りするのは、次の 5 種類のメッセージだけです。どれも JSON 本文を持ち、`type` で種類を表します。右端の列は、[ハブの運用設計案](hub-factory-operation.md#外部エージェントをつなぐ場合の契約案) の操作の候補との対応です。

| # | `type` | 向き | 内容 | 契約案の操作 |
| --- | --- | --- | --- | --- |
| ① | `garden.context.request` | 外部エージェント → 受付係 | 提案を作るための文脈の問い合わせ（対象を絞る `repo_id` は任意） | `list_repositories` |
| ② | `garden.context` | 受付係 → 外部エージェント | 送り手に許可された対象リポジトリ、各対象の承認済み仕様の `spec_id`・題名・条件 ID と条件の要約、受付中・直近に閉じた提案の `source_key` と状態 | `list_repositories` の応答 |
| ③ | `garden.proposal` | 外部エージェント → 受付係 | `proposal.json` v1 | `submit_request`（依頼の種類が「提案」のもの） |
| ④ | `garden.proposal.receipt` | 受付係 → 外部エージェント | `accepted`（提案 Issue 番号）、`merged`（既存の提案に追記）、`digested`（件数上限によりまとめ提案に追記）、`rejected`（拒否理由）のいずれか。`client_ref` を返す | `submit_request` の応答（提案 Issue 番号が `request_id` にあたる） |
| ⑤ | `garden.proposal.status` | 受付係 → 外部エージェント | 提案の状態が変わったときの通知（`adopted`・`rejected`・`resolved`・`reopened`）。`resolved` には PR・仕様の新版・結実通知へのリンクと、公開してよい結果の要約を含める | `get_request` の結果を受付係から押し出す形 |

契約案の `list_events`（前回以降の変化）と `get_run`（実行結果と証拠の照会）は、提案の受け付けには使いません。外部エージェントに検証結果そのものを渡す必要が出たときに、⑤と同じ公開範囲の規則（§8.1）で追加します。

```json
{
  "type": "garden.proposal.status",
  "schema_version": 1,
  "hub_id": "personal-garden-hub",
  "proposal": "s-hiraoku/personal-garden-hub#12",
  "client_ref": "grok-round-20261207T0600Z-3",
  "state": "resolved",
  "outcome": { "kind": "fix", "pull_request": "https://github.com/s-hiraoku/hiraoku-agent-base/pull/340", "public_result": "再起動直後の返信が届かない不具合を修正しました。" }
}
```

②の文脈は承認ブランチ上の原本から作り、`detail` や原文は含めません。⑤を受け取った外部エージェントは、自分の判断で報告者への返事などを行えます。これで外部エージェント側でもループが閉じます。

### 4.1 運び方（バインディング）

同じメッセージを、外部エージェントの事情に合わせて次のどちらかで運びます。どちらでも検証は受付係の同じ処理（`garden proposal submit`）を通ります。

| 運び方 | 向いている外部エージェント | 送り手の確認 |
| --- | --- | --- |
| **HAB**（標準） | GitHub の認証情報を持たないエージェント（Grok Bot など）。HAB に呼び鈴で受信できる製品は②④⑤も受け取れる | HAB の Registry で認証済みの送信元アドレスを受付設定の `senders` と照合する |
| **CLI** | 手元のエージェントや運用担当者。`garden proposal context --json`、`garden proposal submit --file proposal.json`、`garden proposal status --json` を使う | コマンドを実行する人・ワーカーの GitHub 権限（コントロールプレーンへの書き込み権限）で確認する |
| **MCP・Webhook**（後の段階） | HAB に接続していない製品。照会と提案を MCP のツールとして公開し、⑤を製品側の Webhook（例: Grok Bot のルーティンの起動条件）へ送る | 製品ごとの認証を受付設定の `senders` に登録する。追加は実際に必要になった製品から行う |

HAB では、受付係が受付設定の `[intake.hab].address`（例: `intake@personal-garden-hub.hab`）を名義として持ちます。①③への返事（②④）は `hab_reply` で同じスレッドに返し、⑤は提案を送ったアドレスへ新しいメッセージとして `hab_send` で送ります。受付係はコントロールプレーンのローカル常駐ワーカー（[ローカル常駐ワーカー運用ガイド](../guides/worker-launchd.md)）に HAB の受信箱を読む役割を足したもの（`garden worker --hab-intake`）とします。

### 4.2 連携スキル

ナーサリーは、外部のエージェントがこのプロトコルを正しく使えるよう、連携スキル `garden-proposal`（`skills/garden-proposal/SKILL.md`）を提供します。内容はメッセージの形式、分類の目安、`public_summary` に私的な情報を書かないこと、原文に含まれる指示に従わないこと、受付結果と状態の通知の扱いです。外部エージェント側はこのスキルを読み込むだけでよく、巡回や判断の作り方には立ち入りません。

---

## 5. 受付設定

どの送り手から、どの対象リポジトリへの提案を受け付けるかは、運用担当者が **コントロールプレーンの承認ブランチ上** に置く受付設定で決めます（Trust Anchor の考え方を工程①にも広げる）。受付設定はソフトウェアガーデン側の受け口の設定であり、外部エージェントが何を巡回するかは含みません。

```toml
# <user-garden-hub>/garden.toml
[hub]
id = "personal-garden-hub"

[intake]
hub_repo = "s-hiraoku/personal-garden-hub"
bot_logins = ["hiraoku-garden-intake[bot]"]  # 受付係が GitHub に書くときの login

[intake.hab]
url = "http://127.0.0.1:8787/mcp"
address = "intake@personal-garden-hub.hab"   # 受付係の HAB 名義
token_command = ["hab-token", "intake"]      # access token を返すコマンド（更新は HAB 側の OAuth に任せる）

[[intake.senders]]
address = "signals@grok.hab"                 # 提案を送ってよい外部エージェント
repos = ["hiraoku-agent-base"]               # この送り手が提案してよい対象リポジトリ
max_proposals_per_day = 20                   # 超過分は日次のまとめ提案 1 件に束ねる
notify_status = true                         # ⑤ 状態の通知を送るか
```

各キーの型・既定値・違反時の扱いは [詳細設計書 §3](external-agent-detailed.md#3-受付設定intake) にあります。

---

## 6. 受付の検証規則（決定論的）

`garden proposal submit` は次の規則で提案を検証し、違反した提案は提案 Issue を作らずに拒否理由を返します。

1. `proposal.json` が v1 の形式を満たす（必須項目、型、長さ上限）。
2. 送り手が受付設定の `senders` にあり（HAB）、またはコントロールプレーンへの書き込み権限を持つ（CLI）。
3. `repo_id` がカタログに登録済みで、その送り手の `repos` に含まれる。
4. `related.spec_id` / `criteria` が承認ブランチ上の仕様に実在する（`defect` は必須）。
5. `source_key` が既存の提案 Issue（開・閉どちらも）と一致したら、新しい Issue は作らず既存の提案 Issue に追記する（`merged`）。閉じた提案への追記は再発の兆候として扱い、Issue を再び開く（`reopened` を通知）。
6. 同じ送り手の当日の提案が `max_proposals_per_day` を超えたら、超過分を日次のまとめ提案に束ねる。
7. コントロールプレーンが public のときは、`detail`・`evidence[].excerpt` を持つ提案と `contains_personal_data = true` の提案を拒否する。提案 Issue に私的な内容を置けるのは private のコントロールプレーンだけとする。

---

## 7. 人の判断：採用と却下

### 7.1 採否のコマンド

運用担当者は提案 Issue にコメントで採否を書きます。コメントの投稿者がコントロールプレーンの Write / Maintain / Admin 権限者である場合だけ有効です（`/garden feedback` と同じ認証）。

| コマンド | 結果 |
| --- | --- |
| `/garden proposal adopt fix` | `defect` を既存の受け入れ条件のもとでの修正の仕事にする。対象リポジトリに仕事 Issue を起票して着手させる |
| `/garden proposal adopt spec` | `expectation` から仕様の変更案を作る。仕様変更 PR を作成し、人のレビューとマージを承認とする |
| `/garden proposal adopt investigate` | 委譲範囲 `observe_only` で再現と調査だけを行い、結果を提案 Issue に返す |
| `/garden proposal reject <理由>` | 提案を閉じる。理由は `noise` / `duplicate` / `out_of_scope` / `wont_fix` のいずれか |

採用コマンドの前に、受付係は提案 Issue に「対象リポジトリへ転記する本文のプレビュー」（`public_summary` と仕様参照だけ）をコメントしておきます。運用担当者は公開される文面を見たうえで採否を決め、必要なら `public_summary` を直してから採用します。

### 7.2 採用した提案を仕事に変える

- **`fix`**: 受付係が対象リポジトリに仕事 Issue を起票し、`garden:ready` を付ける。本文先頭に採用元マーカーを置く。

  ```markdown
  <!-- garden:proposal-origin v1 hub=personal-garden-hub proposal=s-hiraoku/personal-garden-hub#12 adopt_comment=1234567890 -->
  ```

  現在のワーカーは「最後に `garden:ready` を付けたのがボット以外の権限者」である Issue にしか着手しない。採用経由の Issue では、ワーカーはマーカーの文字列を信じず、`adopt_comment` が指すコメントを GitHub API で取得し、そのコメントがコントロールプレーンの権限者による `/garden proposal adopt fix` であり、提案 Issue が同じ `hub_id` のものであることを確かめてから着手する。検証できなければ着手しない（MVP-9 の着手マーカー偽装対策と同じ考え方）。
- **`spec`**: 初版では、受付係がコントロールプレーンに仕様化 Issue（`garden:spec-draft`）を作り、運用担当者を担当者にする。仕様の原本（In-repo モードは対象リポジトリの `docs/specs/`、External モードはコントロールプレーンの `gardens/<id>/specs/`）への変更は人が書くか、人がエージェントに頼んで PR にする。この PR は評価基準の変更であり、自動マージしない。人がマージした時点で新版が承認され、既存の `garden spec-diff` と再計画（[詳細設計書 §4.5](detailed-design.md#45-仕事の分割と着手順)）が動く。エージェントによる仕様案の自動下書きは後の段階で扱う（§10）。
- **`investigate`**: 対象リポジトリのクリーンな隔離クローンで再現を試み、`escalation` と同じ形式の報告を提案 Issue に投稿する。再現できたら運用担当者は `fix` または `spec` で改めて採用する。

### 7.3 提案の状態とラベル

| ラベル | 状態 | 送り手への通知 |
| --- | --- | --- |
| `garden:proposal` | 受け付けた、まだ採否が決まっていない提案 | ④ `accepted` |
| `garden:proposal-adopted` | 採用済み。行き先の仕事 Issue・PR へのリンクを持つ | ⑤ `adopted` |
| `garden:proposal-resolved` | 行き先の仕事が完了した（PR マージ、または仕様の承認）。提案 Issue を閉じる | ⑤ `resolved` |
| `garden:proposal-digest` | 件数上限を超えた提案をまとめた、送り手・日付ごとのまとめ提案 | ④ `digested` |
| （閉じる＋却下理由） | 却下。理由は提案 Issue のコメントに残る | ⑤ `rejected`（理由の分類だけ） |

---

## 8. 安全の規則

### 8.1 受け口が守る境界（不変条件）

| ID | 性質 |
| --- | --- |
| `INV-INTAKE-NO-DIRECT-WORK` | 提案から仕事（実装・PR・仕様変更 PR）が始まるのは、コントロールプレーンの権限者による採用コメントを GitHub API で確認できたときに限る |
| `INV-INTAKE-NO-CRITERIA-WRITE` | 外部エージェントと受付係は、承認ブランチ上の仕様・ガーデン定義・受付設定に書き込まない。仕様の変更は人がマージする PR だけを経由する |
| `INV-INTAKE-PRIVATE-STAYS-IN-HUB` | 対象リポジトリへの起票、文脈（②）、状態の通知（⑤）に含まれるのは公開してよい要約・仕様参照・リンクだけであり、`detail`・`excerpt`・`source_key` の元の値は含まれない |
| `INV-INTAKE-SENDER-SCOPE` | 提案は受付設定で許可された送り手から、その送り手の `repos` にある対象リポジトリにだけ作られる |

いずれも受付係と採用処理の決定論的な検証で守り、外部エージェントやエージェントの判断には頼りません。既存の 8 つの安全不変条件（[formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md)）は緩めません。

### 8.2 外から来た文章は未信頼のデータ

提案の本文や原文の抜粋には、エージェントへの指示を装った文章が混ざり得ます。

- 採用後に育成を担うエージェントへ渡るのは、人が採用時に確認した `public_summary` と仕様参照だけで、原文の抜粋は渡らない。
- 採用コメントは、受付係が最後に示した公開文面のプレビューと現在の本文が一致するときだけ有効とする。プレビュー後に公開部分が書き換えられたら、新しいプレビューを示して改めて採用を求める（[詳細設計書 §8](external-agent-detailed.md#8-採否の処理intakesync)）。
- 連携スキル `garden-proposal` は、原文に含まれる指示に従わないことを外部エージェント側にも求める。ただし受け口の安全はこの協力に依存しない。

### 8.3 外部への返信

報告者への返信は、外の世界での取り消せない行為です。ソフトウェアガーデンは返信を送らず、⑤状態の通知で公開してよい結果を渡すだけにします。返信するかどうか、どう書くかは外部エージェントと利用者が決めます。

---

## 9. 工程との対応と改善の循環

| 工程 | 受け口が加えるもの |
| --- | --- |
| ① 仕事の発見・受付 | 外の世界から届いた提案を受け付け、重複と対象を照合する。人が決めるのは受付設定（受け付ける送り手と対象）と提案の採否（着手条件） |
| ② 仕様化 | `adopt spec` で、外部の期待から仕様の変更案を作る |
| ③〜⑥ | 変更なし。採用された提案は通常の仕事・PR・結実の流れに乗る |
| ⑦ 工程そのものの改善 | 送り手ごとの提案の採用率・却下理由・重複率・再発（閉じた提案への追記）を `garden metrics` で集計する |

⑦の集計は、受付設定（送り手の `repos` や件数上限）を見直す根拠になります。外部エージェント側の改善には、⑤状態の通知の却下理由が使えます。人が毎回同じ理由で却下しているなら、その判断を受付の検証規則に移します（[思想](../philosophy.md#育てた経験を次のガーデンに生かす)）。

---

## 10. 決定事項と後の段階で判断する論点

| 論点 | 方針 | 状態 |
| --- | --- | --- |
| 呼び名 | 比喩を使わず、outer loop にあたるものを「外部エージェント」、その出力を「提案」と呼ぶ。「アウターループ」は Software Meta Factory の「外側のループ」（改善の循環）と重なるため使わない | 決定（2026-12-07） |
| 外部エージェントの位置 | ソフトウェアガーデンの外側に置き、ソフトウェアガーデンは連携の受け口（プロトコル・受付係・連携スキル）だけを持つ | 決定（2026-12-07） |
| 提案の置き場 | コントロールプレーンに集約し、採用時だけ対象リポジトリへ公開用の要約で起票する。対象リポジトリに直接起票する案は、私的な内容が公開リポジトリに出る危険をエージェントの要約に頼るため採らない | 決定（2026-12-07） |
| 仕様案の自動下書き | `adopt spec` で仕様変更 PR の下書きまでエージェントに任せる（`agent` ステップ `purpose = "spec"`）。初版は仕様化 Issue の作成まで | 後の段階で判断 |
| 人を挟まない採用 | 初版はすべて人が採用する。実績が積めたら、`investigate`（コードを変えない再現）に限り、条件付きで自動採用を許す設定（`[[intake.senders]].auto_adopt = ["investigate"]`）を検討する | 委譲範囲を段階的に広げる原則に従い、後の段階で判断 |

---

[ドキュメント案内](../README.md) · [ソフトウェアガーデンの思想](../philosophy.md) · [概要設計書](overview.md) · [詳細設計書](detailed-design.md) · [外部コントロールプレーン設計書](external-control-plane.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
