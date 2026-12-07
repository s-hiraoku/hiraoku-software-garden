# Lauren Tan（poteto）の outer loop と inner loop — 発言の記録

Lauren Tan（ハンドル: poteto）が、Grok Bot を outer loop、Cursor Projects を inner loop として使い分ける運用について述べた発言と、その出典をまとめます。ソフトウェアガーデンでの受け止め方は [外部エージェント連携設計書](../../../design/external-agent.md) と [Lauren Tan の事例メモ](../../cases/lauren-tan.md#outer-loop-と-inner-loop) にあります。

## 出典と確かさ

| 出典 | 日付 | 内容 | 確かさ |
| --- | --- | --- | --- |
| [Matt Pocock のライブ配信「LIVE: Poteto (creator of pstack) on shipping 1,000's of PR's a month at SpaceX」](https://www.youtube.com/watch?v=MN9dGgmLyso) | 2026-10-02 | outer loop / inner loop、coordinator agent、PR 数の内訳などを話した約 65 分の対談 | 本文の引用は二次資料（[postgrok の要約ページ](https://postgrok.com/sources/2026-10-05-youtube-poteto-software-factory)）が自動生成字幕から起こしたもの。動画本体とは未照合 |
| [AI Engineer の講演「All Code Is Slop (Except Mine)」](https://www.youtube.com/watch?v=O_zcc6Xl12g) | 2026 | 検証基盤が整った後の自動化として、Grok Bot で outer loop を作れると述べた | 字幕をこのリポジトリに保存済み（[講演資料](../all-code-is-slop/README.md)） |
| [Tan の LinkedIn 投稿（Cursor のクラウドエージェント公開時）](https://www.linkedin.com/posts/laurenelizabethtan_cloud-agents-and-cursor-harness-improvements-activity-7495972438262853632-bLQ5) | 不明 | Grok Bot のルーティンが outer loop に Slack のバグ、X の苦情、機能案を集めるという説明 | 二次資料（[aiidelist の解説](https://aiidelist.com/blog/lauren-tan-grok-bot-pstack-workflow)）による言い換え。投稿本文は未確認 |
| 2026-12-07 にユーザーが共有した日本語の要約 | 2026-12-07 | outer loop / inner loop の定義、具体的な使い方、運び屋の比喩 | 要約であり逐語ではない。下の「受領した要約」に原状保存 |

自動生成字幕からの引用は、語の認識に誤りがある可能性があります。設計の根拠に使うときは、動画の該当時刻で原文を確かめてから使います。

## 発言（Matt Pocock のライブ配信、2026-10-02）

時刻は動画内の位置です。引用は二次資料に載っている字幕の文言をそのまま写しています。

| 時刻 | 発言（英語） | 日本語の意味 |
| --- | --- | --- |
| 5:09 | （要約）エージェントと Chrome DevTools の間を取り持つ「meat proxy」になっていた | 人が仲介役をしていた不満が、今のやり方の出発点になった |
| 7:17 | "the bottleneck is no longer the agent. It becomes your ability to express your intent and your goals." | ボトルネックはもうエージェントではない。意図と目標を表現する人の力になる |
| 16:24 | "the single most important skill that should be in your toolkit is verification." | 道具箱で最も重要なスキルは検証である |
| 17:50 | "the agent is able to verify its own work, and that takes you out of the equation." | エージェントが自分の作業を検証できれば、人は流れから外れられる |
| 35:32 | "my inner loop is my agent engineers working on the code toward an intent, or a snapshot of my intent." | inner loop は、エージェントが意図（または意図のスナップショット）に向かってコードを書く場である。スナップショットは古くなりうる |
| 36:51 | （要約）Slack の MCP を使い、バグ報告を Cursor のプロジェクトに入れている | outer loop から inner loop への具体的なつなぎ方 |
| 38:37 | "That removes me from the equation." | 二つのループをつなぐことで、自分を流れから外せる |
| 39:10 / 42:52 | coordinator agent は "has its own computer"、"doesn't do the work itself"。"is a manager of agents. It's like your executive chef, your chief of staff." "It delegates and orchestrates." | プロジェクトの coordinator agent は自分の実行環境を持つエージェントの管理役で、自分では作業せず、委譲とまとめを行う |
| 41:40 | "context not control." | エージェントに渡すのは統制ではなく文脈 |
| 42:13 | "Cursor projects are my inner loop and Grok bot is my outer loop." | Cursor Projects が inner loop、Grok Bot が outer loop |
| 44:33 | （要約）1 タスク 1 エージェントで起動すると "loses the thread between them" ので、関連するバグはまとめて渡す | 外から拾った仕事は、関連するものを束ねて渡す |
| 46:01 | "The 2,500 PRs are not 2,500 features." | 大量の PR の多くは新機能ではなく手入れ（gardening）である |
| 47:45 | "You almost want a buffer, a queue." | outer loop と inner loop の間には緩衝となる待ち行列がほしい |
| 49:34–50:33 | （要約）レビューは抜き取りで行い、個々のエージェントではなく環境の側を直す | 人の確認の置き方 |
| 52:02 | "I have the equivalent of more than ten chiefs of staff, each working on a different area." | 領域ごとに 10 以上の coordinator を持っている |

## 受領した要約（2026-12-07、原状保存）

> **Lauren Tan（@poteto）の場合、Grok Botを「outer loop」、Cursor Projectsを「inner loop」として使い分けています。**
>
> - **Outer loop**: コードベースの外にある「世界の出来事」。Slackのバグ報告、Xでの苦情・要望、Linearのチケット、メール、カレンダーなど、外部から入ってくるフィードバックやシグナル。
> - **Inner loop**: 実際に仕事（主にコーディング）を進める場所。エージェントたちが「意図のスナップショット」に向かってコードを書く工程。
>
> 彼女の言葉では：
>
> > "Cursor projects are my inner loop and Grok Bot is my outer loop. Grok Bot takes all the external context and gives it to the projects."
>
> 1. **Grok Botでouter loopを回す**: ルーティン（定期実行）を設定して、Slack・X・メール・Linearなどを監視させる。関連するバグ報告やフィードバックを見つけたら、それを拾って整理する。
> 2. **Cursor Projectsに渡す**: Grok Botから直接Cursor Projectにメッセージを送って仕事を渡す（エディタを開かなくても起動できる）。Projectは「coordinator agent」（chief of staffやexecutive chefのような役割）で、自分のコンピュータを持ち、サブエージェントやcloud agentに作業を委譲・オーケストレーションする。実際の実装・検証はpstack（potato modeなど）を使ったinner loop側で進む。
>
> - 以前は自分が「courier（運び屋）」になって、SlackやXを見てコンテキストを集め、手動でエージェントに渡していた。
> - それをGrok Botに任せることで、自分を方程式から外せる。
> - 外部のシグナルを自動で拾ってProjectsに流し込むことで、大量のPR（彼女自身は月に数千規模を言及）を回しやすくしている。

照合メモ:

- 引用文の前半 "Cursor projects are my inner loop and Grok Bot is my outer loop." は、ライブ配信 42:13 の字幕と一致します。後半 "Grok Bot takes all the external context and gives it to the projects." は、照合できた資料にはまだ見つかっていません。
- 「courier（運び屋）」という語は、照合できた資料にはありません。近い発言は 5:09 の「meat proxy」（人が仲介役になっていた）です。
- 「エディタを開かなくても起動できる」の直接の発言は未確認です。

## ソフトウェアガーデンに取り入れた点、取り入れなかった点

| 発言から読み取れること | ソフトウェアガーデンでの扱い |
| --- | --- |
| 外の世界の出来事を拾う役（outer loop）と、意図に向けて実装・検証する場（inner loop）を分ける | 取り入れる。outer loop にあたるものを **外部エージェント** と呼び、ソフトウェアガーデンの外側に置く。ソフトウェアガーデンは提案を受け取る受付箱だけを持つ |
| 人が運び屋をやめ、流れから外れる | 取り入れる。外部エージェントが提案を届け、人は採否だけを判断する |
| 間に待ち行列を置き、関連する仕事は束ねて渡す | 取り入れる。受付箱と提案ストアが待ち行列になり、`source_keys` の一致で重複を束ねる |
| 渡すのは文脈であって統制ではない | 取り入れる。受付箱の文脈ファイルで、承認済み仕様の条件を外部エージェントに渡す |
| Bot に「このプロジェクトに送って」と頼めば渡せる（渡す手段は Bot の側にある） | 取り入れる。渡す手段は外部エージェントの側で確立し、ソフトウェアガーデンは受付箱の置き場所と形式だけを定める |
| outer loop が拾った仕事をそのまま inner loop が始める | 取り入れない。着手は人の採用を経る。外部の文章は未信頼の入力であり、私的な情報が公開リポジトリに出る危険もあるため |
| エージェントが自分の PR をマージし、人は取り込んだ後に抜き取りで確かめる | 現時点では取り入れない。委譲範囲は `observe_only` から段階的に広げる（[MVP 成長プラン](../../../evolution/roadmap.md)） |
| outer loop と呼ぶ | 呼び名は変える。本プロジェクトの「外側のループ」は改善の循環（工程⑦）を指すため、外の世界のエージェントは「外部エージェント」と呼ぶ |
