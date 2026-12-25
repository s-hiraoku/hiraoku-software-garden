# エージェント Hook 設計書（ガーデンの出来事をパーソナルエージェントに知らせる）

この文書は、ガーデンで起きた出来事を Hook（Webhook またはメール）で外へ送り、Grok Bot や Orca Bots などのパーソナルエージェントを呼び出す仕組みの設計です。用語は [用語集（ユビキタス言語）](../../GLOSSARY.md) に従います。

> **文書の状態（v0.11.0 で実装）**
> 2026-12-25 に運用担当者から示された「Hook だけを用意し、呼ばれた後の振る舞いはエージェントに任せる」という方針に沿っています。実際の製品での受信と起動は、まだ確かめていません（§7）。設定の手順は [クラウドワーカー運用ガイド](../guides/worker-cloud.md) の §3.5 にあります。

---

## 1. 考え方

ソフトウェアガーデンが用意するのは、**出来事を知らせる Hook だけ** です。呼ばれたエージェントが何をするかは、エージェント側の指示文と権限で決めます。

| | ソフトウェアガーデン | パーソナルエージェント |
| --- | --- | --- |
| 決めること | どの出来事を、どの宛先に送るか | 通知を受けて何をするか |
| 持つもの | 宛先の URL と鍵 | 外部サービスとの接続、記憶、GitHub などの権限 |
| 知らないこと | 相手の製品、処理の結果 | ガーデンの内部の状態 |

製品ごとの登録手順、見回りの定義、動いているかの監視は作りません。エージェントの起動時刻や、メールやチャットの見回りも、各製品の機能で設定します。

### ほかの経路との関係

- **エージェントからガーデンを起こす**: 今ある起床通知（`garden hub wake`）を使う。Hook はその逆向きにあたる。
- **エージェントから仕事を提案する**: 今ある受付箱を使う（[外部エージェント連携設計書](external-agent.md)）。人が採用するまで仕事にならない点も変えない。同書はガーデンから外部エージェントへの送信手段を持たないとしているが、Hook はそこに一方通行の通知だけを足す。
- **GitHub の出来事で直接起こす**: Grok Bot と Orca Bots は、PR や CI の出来事を GitHub から直接受け取れる。それで足りる仕事に Hook は要らない。Hook が役立つのは、ワーカーの判断や運用ループの停止のように、ガーデンが知っている出来事である。

---

## 2. 送る出来事

| 名前 | いつ送るか |
| --- | --- |
| `pr_ready` | ワーカーが PR に `garden:pr-ready` を付けた |
| `needs_human` | ワーカーが自分では進められず、PR か Issue に `garden:needs-human` を付けた |
| `loop_stale` | 一度は動いた運用ループが、`stale_after` を過ぎても動いていない |
| `ping` | `garden hook test` で試しに送った |

同じ状態が続く間は、一度しか送りません。

- `pr_ready` と `needs_human` は、ワーカーがラベルを付けたときだけ送る。ワーカーはこのラベルが付いた PR と Issue を選ばないので、ラベルが外れて仕事に戻るまで、もう一度送ることはない。
- `loop_stale` は、停止ごとに一度送る。どの Hook に送ったかを、状態ストアの運用ループの記録（`stale_told`）に残す。届かなかった Hook には次の実行で送る。止まっている間も、互いを見張るほかの運用ループが動いていなければ送れない。

### 本文

```json
{
  "schema": "garden-hook/1",
  "id": "5f0c2b7e9a41",
  "event": "needs_human",
  "hub": "example-garden-hub",
  "repo": "example-org/example-app",
  "number": 42,
  "url": "https://github.com/example-org/example-app/pull/42",
  "at": "2026-12-25T04:40:00Z"
}
```

- 題名、コメント、エラーの文章は入れない。外から来た文章がエージェントへの指示として読まれることと、非公開リポジトリの内容が製品に渡ることを防ぐためである。詳しい内容は、エージェントが自分の権限で `url` を読む。
- `loop_stale` では `repo` と `number` の代わりに `loop` を入れ、`url` はコントロールプレーンの実行ページにする。
- `id` は出来事ごとに同じ値にする。送り直しや `finish` の再実行で二重に届いたとき、受け手が見分けられる。
- リポジトリと URL は `garden.toml` の登録内容から作る。エージェントを動かしたジョブの結果からは、ガーデンの ID、番号、ラベルだけを使い、形も確かめる。

---

## 3. 設定

コントロールプレーンの `garden.toml` に書きます。

```toml
[hooks.grok]
events = ["pr_ready", "needs_human"]
url_env = "GARDEN_HOOK_GROK_URL"
auth = "bearer"
secret_env = "GARDEN_HOOK_GROK_SECRET"
```

| キー | 意味 |
| --- | --- |
| `events` | 送る出来事 |
| `via` | `webhook`（既定）か `mail`（§3.1） |
| `url_env` | 宛先の URL を入れた環境変数の名前。URL を知っていれば呼び出せる製品があるので、URL も秘密として扱い、設定には書かない。環境変数の名前は、どれも `GARDEN_HOOK_` で始める |
| `auth` | `bearer`（`Authorization: Bearer`）、`hmac`（`X-Webhook-Timestamp` の時刻と本文を `.` でつないだものの HMAC-SHA256 を `X-Webhook-Signature-V2` に入れる）、`none`（URL だけで認証する製品） |
| `secret_env` | 鍵を入れた環境変数の名前。`none` では書かない |
| `repos` | 対象のガーデン。省略すると登録済みの全部 |

`[hooks]` がなければ、今と同じ動きをします。製品名は設定に現れないので、Webhook かメールを受けられる製品なら、宛先を書くだけで足せます。

### 3.1 メールで送る

Webhook の受け口がなく、メールなら受け取れる製品には、メールで送ります。対象は Meta Muse（Muse Mail、`@muse.ai`）と dots（Dotmail、`@dotmail.com`）です。下は Muse の例で、dots も宛先を変えるだけです。

```toml
[hooks.muse]
via = "mail"
events = ["pr_ready", "needs_human", "loop_stale"]
to_env = "GARDEN_HOOK_MUSE_TO"
from_env = "GARDEN_HOOK_MUSE_FROM"
smtp_env = "GARDEN_HOOK_MUSE_SMTP"       # smtps://<利用者名>:<パスワード>@<ホスト>:465
```

- 件名は `[garden] needs_human example-app#42` の形に固定し、本文は §2 の JSON だけにする。何をしてほしいかはメールに書かず、エージェント側の指示として先に覚えさせる。
- 送信元には、Muse に登録して確認を済ませたアドレスを使う。Muse は、そのアドレスからのメールを **利用者本人の指示** として扱う（[Muse のヘルプ](https://www.meta.com/help/superintelligence/1149305437517250/)）。
- そのため、送信元には **この通知だけに使うメールアカウント** を用意する。普段のアカウントの鍵を GitHub に置くと、漏れたときに、受信箱を読まれることと、Muse に本人として指示されることの両方が起こりうる。
- 送信元のアカウントは Muse と dots で共用できる。
- `url_env`、`auth`、`secret_env` は書かない。

---

## 4. 送り方

- **場所**: `worker.yml` の `finish` ジョブと、手元の `garden worker` の終わりに送る。`finish` はレーンの結果を集めるだけで、エージェントを動かさない。Hook の鍵をここだけに渡せば、実装や PR の世話をするエージェントからは見えない。
- **失敗**: 10 秒で打ち切る。返事がないとき、HTTP の 5xx と 429、SMTP の 4xx（一時的な受信拒否を含む）は、一回だけ送り直す。429 以外の HTTP 4xx と SMTP の 5xx は断られたとみなし、送り直さない。届かなかった Hook には、その実行の残りの出来事も送らない。どちらも実行要約に注意を出し、ワーカーの結果は失敗にしない。
- **制限**: Webhook の宛先は `https` だけ、メールは TLS の接続だけにし、リダイレクトには従わない。URL、鍵、応答の本文はログに出さない。
- **確認**: `garden hook test <名前>` か、`worker.yml` の手動起動の入力 `hook_test` で `ping` を送り、HTTP か SMTP の応答コードを表示する。成功は「受け付けられた」ことだけを示し、エージェントの処理が終わったことは示さない。

ガーデンが Hook を送るのにトークンは使いません。受けたエージェントは一回ごとに契約の枠を使うので、出来事は必要なものだけを選びます。

---

## 5. 製品ごとの受け方（2026-12-25 の調査）

| 製品 | Hook で直接呼べるか | 受け方 |
| --- | --- | --- |
| **Grok Bot** | 呼べる | ルーティンの Webhook。`auth = "bearer"`。JSON の本文が指示文と一緒に渡る（[起動条件](https://docs.grok.com/grok-bot/routine-triggers)） |
| **Orca Bots** | 呼べる | 自動化の Webhook。URL で認証するので `auth = "none"`。署名の鍵も足せるが、署名の形式は未確認。コンピューターが眠っている間は最大 1 日保留される（[接続](https://orca.dev/docs/bots/connectors)、[安全](https://orca.dev/docs/bots/security)） |
| **Hermes Agent** | 呼べる | Webhook の受け口。`auth = "hmac"`。インターネットから届く場所で動かす必要がある（[Webhook](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/messaging/webhooks.md)） |
| **dots** | メールなら送れる | `via = "mail"` で dots のメールアドレス（Dotmail）に送り、メールの受信イベントで起動する。実機では未確認（§5.2） |
| **Claude Duet** | 受け口は見つからない | 公式ヘルプにあるのは時刻による起動だけ（[ヘルプ](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)）。Webhook はないという利用者の報告もある（[記事](https://benenewton.com/blog/muse-claude-duet-comms-without-webhook)） |
| **Meta Muse** | メールなら送れる | `via = "mail"` で Muse Mail に送る。Webhook の受け口はないと、Muse 自身も運用担当者に答えている。Muse の回答では、メールは 15 分ごとの確認で拾うので、動き始めるまで最大 15 分かかる。公式ヘルプに記載はなく、実機では未確認（[ヘルプ](https://www.meta.com/help/superintelligence/1149305437517250/)） |

いずれも公式の文書と公開記事、Muse の回答による調査で、Hook は実機では試していません。

### 5.1 確認しに来る製品

Muse は、自分のスクリプトで定期的に確認し、変化があったときだけ起きることもできます。メールで起きない場合や、メールアカウントを用意しない場合はこの方法を使います。`pr_ready` と `needs_human` は GitHub のラベルとして見えるので、ガーデンに読み出し口を足さなくても、エージェント側の小さなスクリプトで気付けます。変化がなければ何も出力しないので、見回りだけでエージェントを動かさずに済みます。

```bash
#!/bin/bash
# 新しく加わった行だけを出力する。変化がなければ何も出力しない。
set -euo pipefail
owner=example-org
state="$HOME/.garden-notice"

now=$(for kind in issue pull-request; do
  gh api -X GET search/issues -f per_page=100 \
    -f q="user:$owner is:open is:$kind label:\"garden:needs-human\",\"garden:pr-ready\"" \
    --jq '.items[] | .html_url as $url | .labels[].name
          | select(. == "garden:needs-human" or . == "garden:pr-ready") | "\(.) \($url)"' || exit 1
done | LC_ALL=C sort)
touch "$state"
printf '%s\n' "$now" | LC_ALL=C comm -13 "$state" -
printf '%s\n' "$now" > "$state"
```

- GitHub への読み取り権限だけで動く。対象のリポジトリを読める `gh` のログインが要る。
- 最初の一回は、その時点で当てはまるものをすべて出力する。
- 一度に見るのは、Issue と PR のそれぞれ 100 件までとする。
- 確認の合間に付いて外れたラベルには気付かない。今の状態を知るためのもので、出来事の記録ではない。
- `loop_stale` はラベルに現れないので、この方法では分からない。

Claude Duet も、GitHub を読める接続があれば定期実行で同じラベルを見られます。ただし、スクリプトだけで変化を確かめられるかは未確認で、できなければ確認のたびに契約の枠を使います。

### 5.2 dots

通知専用のアカウントから dots のメールアドレス（Dotmail）に送り、その受信イベントで起動します。Muse と同じ仕組みで、宛先だけが違います。

```text
ガーデンの Hook（via = "mail"）
  → Dotmail
  → メールの受信イベント（利用者が先に作っておくタスク）
  → dots が GitHub の今の状態を確かめて動く
```

- Dotmail で仕事を頼めるのは、ChatGPT のアカウントに登録した本人のアドレスだけとされています（[解説記事](https://maccus.fr/en/chatgpt-dot-email/)。元の[公式ヘルプ](https://help.openai.com/en/articles/20001732)は確認時に開けなかった）。通知専用のアドレスから届くメールは、**指示ではなくデータ** として扱われます。
- そこで、何をするかは、利用者が受信イベントのタスクとして先に dots に頼んでおきます。メールはそのタスクを起動する知らせとしてだけ使うので、本人のメールの鍵を GitHub に置く必要はありません。
- タスクには、送信元と件名の `[garden]` を確かめ、同じ `id` の通知は一度だけ扱うように書きます。送信元と件名は偽れるので、一致しても作業の許可とはみなしません。
- `pr_ready`、`needs_human`、`loop_stale` の 3 つとも届きます。
- 受信イベント（`dotmail_message_received`）を使えることは、dots 自身の回答によるもので、公式の文書では確かめていません。通知専用のアドレスからのメールで起動するかも、実機で確かめます。

起動しない場合の代わりの方法は、次の順に試します。

1. 利用者の Gmail に送り、ChatGPT の Gmail 新着イベントで起動する。送信元か件名で絞り込める（[公式の文書](https://learn.chatgpt.com/docs/automations.md)）。ガーデンでは宛先を変えるだけで済む。
2. 通常の Webhook をガーデンの外の中継に送り、中継から MCP Events に対応したメッセージ基盤を通して起動する。

---

## 6. 権限の注意

エージェントが自由に振る舞うということは、**できることの範囲は、エージェントに渡した権限で決まる** ということです。ガーデンの一日の上限、サンドボックス、検証の証拠は、外で動くエージェントには効きません。

- Orca Bots のように利用者の `gh` のログインで動く製品は、GitHub からは利用者本人に見える。`garden:ready` を付ければワーカーは人の指示として着手し、マージもできてしまう。避けたい場合は、権限を絞った別のアカウントを使うか、製品の承認の設定を有効にする。
- `pr_ready` と `needs_human` は、ワーカーがその PR から手を離した時点で送る。それより前にエージェントが同じブランチへ push すると、ワーカーの修正とぶつかることがある。

### 安全不変条件

次を回帰テストで固定します。

- **Hook は知らせるだけ**: 送信の成否と応答は、着手、ラベル、PR の判断を変えない。
- **外の文章を運ばない**: 本文に入るのは、§2 の決まった項目だけである。
- **鍵をエージェントに渡さない**: Hook の URL と鍵は、レーンのジョブとエージェントの環境変数に入らない。`GARDEN_HOOK_` で始まる環境変数は、`env_allow` に書いてもエージェントとチェックに渡らない。

---

## 7. 実際の製品での確かめ方

送る側は、手元の TLS のサーバーを相手に、Webhook とメールの送信を自動テストで確かめています。Muse と dots がメールで動き始めるかは、運用担当者の判断で、動く前提で先に実装しました。

1. Muse は、登録済みのアドレスから Muse Mail に送り、頼まれなくても動き始めること。dots は、Dotmail のアドレスを有効にして受信イベントのタスクを作り、通知用のアドレスから送って起動すること。どちらも `ping` で確かめる。
2. 本物の `needs_human` で、エージェントが PR の内容を読んで知らせてくること。

メールで動き始めない場合は、§5.1 と §5.2 の代わりの方法を使います。ガーデンの実装は変わりません。

---

[ドキュメント案内](../README.md) · [外部エージェント連携設計書](external-agent.md) · [運用ループ設計書](operation-loops.md) · [ワーカーのクラウド実行設計書](cloud-worker.md) · [用語集](../../GLOSSARY.md)
