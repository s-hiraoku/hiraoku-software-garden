# 外部参考用語集（参考事例・外部ツール）

ここには、外部の資料・講演・ツールで定義された用語をまとめています。hiraoku-software-garden 自身のユビキタス言語は [用語集（GLOSSARY.md）](../../GLOSSARY.md) を参照してください。

意味は出典の定義に従い、見分けやすいように要点とソフトウェアガーデンとの関係だけを書いています。ソフトウェアガーデンで採用しているもの（現状は `pstack` のみ）と、参考にとどめているものを区別して使います。

| 用語 | 定義 | ソフトウェアガーデンとの関係 | 出典 |
| --- | --- | --- | --- |
| pstack | Lauren Tan が公開した開発スキル集。`/correct`、`/poteto-mode`、`create-verification-skill`、`maintain-verification-skill` などを含む。 | **採用済み**。共通の開発ハーネスとして [harnesses/pstack.toml](../../harnesses/pstack.toml) で `pinned_ref` を管理し、`garden doctor` で導入を確認する。 | [使い方ガイド](../guides/usage.md), [lauren-tan.md](cases/lauren-tan.md) |
| Home Repo Pattern | Matt Pocock が示した、複数リポジトリの作業を一つの拠点リポジトリから始めるやり方。 | ナーサリー構成の土台。ただし、このリポジトリは Home Repo とは呼ばず「ナーサリー」と呼ぶ。 | [使い方ガイド](../guides/usage.md) |
| ミシュランの厨房 | Lauren Tan の比喩。自動化より先に、コードベースの設計、型、lint、決定的なチェック、動作の検証を整える開発環境。 | 「品質ゲートを先に固める」というソフトウェアガーデンの優先順位の根拠。 | [lauren-tan.md](cases/lauren-tan.md) |
| 逆ピラミッド | Tan の優先順位。①コードベースと API の改善、②lint や型などの静的チェック、③文章のルールやスキル、④人間のレビュー。 | 参考（設計書 §5「信頼と改善」の指針）。 | [software-factory-timeline.md](software-factory-timeline.md), [lauren-tan.md](cases/lauren-tan.md) |
| Outer loop / Inner loop | Lauren Tan の使い分け。outer loop はコードベースの外の出来事（Slack、X、Linear、メールなど）を拾って仕事を渡す係、inner loop は渡された仕事を実装・検証する場。Tan は Grok Bot を outer loop、Cursor Projects を inner loop にしている。 | 参考。ソフトウェアガーデンでは outer loop にあたるものを「外部エージェント」と呼び、ソフトウェアガーデンの外側にあるものとして扱う（改善の循環を指す「外側のループ」と区別するため「アウターループ」とは呼ばない）。ソフトウェアガーデンは提案を受け取る受け口だけを持ち、着手は人の採用を経る点が異なる。inner loop はコントロールプレーンとガーデンの育成にあたる。 | [lauren-tan.md](cases/lauren-tan.md#outer-loop-と-inner-loop), [外部エージェント連携設計書](../design/external-agent.md) |
| Grok Bot | ルーティン（定期実行）とコネクターで外部サービスを監視し、Cursor のプロジェクトやクラウドエージェントを起動できるエージェント。 | 参考。外部エージェントの候補の一つ。 | [lauren-tan.md](cases/lauren-tan.md#outer-loop-と-inner-loop) |
| Cursor Projects / coordinator agent | 自分の実行環境を持つ coordinator agent（chief of staff 役）が、サブエージェントやクラウドエージェントに作業を委譲してまとめる Cursor の仕組み。 | 参考。ソフトウェアガーデンではコントロールプレーンのワーカーと Flow スキルが同じ位置にある。 | [lauren-tan.md](cases/lauren-tan.md#outer-loop-と-inner-loop) |
| Dune | Grok Bot チームが Electron アプリ向けに作った、設計制約や lint を組み込んだフレームワーク（例: `useEffect` の禁止）。 | 参考。制約を API や lint に組み込む実例。 | [lauren-tan.md](cases/lauren-tan.md) |
| タスク / run / ランナー / オーケストレーター | Pocock の `software-factory` スキルの語彙。繰り返す仕事、その一回分の実行、実行環境、トリガーを受けて仕事を割り振る役。 | 参考。ソフトウェアガーデンでは「フロー」「実行記録」「実行環境」「トリガー」として独自に定義している。 | [matt-pocock-software-factory.md](cases/matt-pocock-software-factory.md) |
| Sandcastle | `sandcastle.run()` で分離されたサンドボックス上のエージェントに作業を渡す TypeScript ライブラリ（Pocock）。 | 参考。 | [matt-pocock-software-factory.md](cases/matt-pocock-software-factory.md) |
| Ralph Wiggum | エージェントが小さなタスクを選び、実装し、型チェックやテストで確かめ、コミットすることをループで繰り返す使い方。 | 参考。 | [software-factory-timeline.md](software-factory-timeline.md) |
| Dark Factory | 仕様を入力するとソフトウェアができあがる最終段階を自動運転になぞらえた Dan Shapiro の言葉。 | 参考。ソフトウェアガーデンは最後の完成・出荷判断を人に残す点で異なる。 | [software-factory-timeline.md](software-factory-timeline.md) |
| Harness Engineering | OpenAI の記事。エージェントがバグの再現、修正前後の記録、PR と CI の追跡までできる環境を整える考え方。 | 参考。 | [openai.md](cases/openai.md) |
| Claude Code のフック（`PreToolUse` / `PostToolUse` / `Stop`） | Claude Code がツール実行の前後や終了時に決まったコマンドを走らせる仕組み。実行前の安全ゲート、編集直後の品質ループ、終了時の完了ゲートに使われる。 | 参考。テンプレートと共通の開発ハーネスには未導入。 | [harness-engineering.md](methods/harness-engineering.md) |
| 最小実行可能ハーネス（MVH） | 短い AGENTS.md、コミット前フック、自動整形などの最小限から始め、ミスのたびにテストやルールを足して育てるハーネス導入の進め方。 | 参考。 | [harness-engineering.md](methods/harness-engineering.md) |
| Symphony | イシュートラッカーを読み、チケットごとに作業環境を用意してエージェントに割り当てる OpenAI の公開仕様。`WORKFLOW.md` で設定する。 | 参考。 | [openai.md](cases/openai.md) |
| Attractor / `goal_gate` | StrongDM の公開仕様。Graphviz DOT で工程と遷移を定義し、`goal_gate` で重要工程の結果を終了時に確認する。 | 参考。 | [strongdm.md](cases/strongdm.md) |
| Factories-as-code（`factory.yaml`） | Warp の考え方。ワークフロー、スキル、MCP、モデル選択などをコードとしてバージョン管理する。 | 参考。対象リポジトリの `.garden/garden.toml`（ガーデン定義）と発想が近い。 | [warp.md](cases/warp.md) |
| Spec Kit / `converge` | GitHub の仕様駆動開発ツール。仕様を計画、タスク、コードにつなげ、`converge` で実装と仕様の整合を確かめる。 | 参考。 | [specification.md](methods/specification.md) |
| knowledge-compiler | 資料や作業の記録を、相互にリンクした Markdown のノートにまとめる Google Cloud のツール。書式の検査（`vault-lint`）と検索（`vault-query`）を備え、スキルの改善案が評価に落ちたときは、案を戻しても理由は残す。 | 参考（未採用）。「だめだった案と理由を残し、次の案を作る前に読む」という考え方だけを借りる。ノートが少ないうちは普通の Markdown とファイル検索で足り、導入すると専用の書式とフォルダの決まりが増えるため採用しない。ノートが増えて、ファイル検索では見つけにくくなったら見直す。2026-12-28 に v1.4.7（コミット `006bede`）を4件のノートで試し、検査に通り、日本語でも検索できた。 | [knowledge-compiler](https://github.com/GoogleCloudPlatform/knowledge-compiler) |
| DORA 指標 | 変更リードタイム、デプロイ頻度、復旧時間、変更失敗率、デプロイの手戻り率の五つ。 | 参考。将来の測定候補。 | [release-and-improvement.md](methods/release-and-improvement.md) |
| 自作自演のオールグリーン | AI が実装とテストの両方を作り、同じ思い違いが両方に入ったままテストが通ってしまう問題。 | 検証を人の承認済み仕様（Trust Anchor）から組み立てる理由。 | [specification-and-formal-verification.md](specification-and-formal-verification.md) |
| 決定的なチェック（品質ゲート） | 型、lint、静的解析、テストのように、制約に違反すると毎回同じように失敗するチェック。 | 文書のルールや人のレビューより先に整える。「決定論的」とも書かれる。 | [software-factory-foundations.md](software-factory-foundations.md) |
| TLA⁺ / TLC | 並行実行やイベントの順序が変わっても不変条件が守られるかを、有限モデルの状態探索で調べる仕様言語とモデル検査器。 | 形式検証ツールの候補（`formal_check` 対応）。対象はモデルであって実装ではない。 | [formal-verification.md](methods/formal-verification.md) |
| Quint | 状態遷移の仕様を書いてシミュレートし、不変条件が破れる実行を探す言語。Apalache で記号的モデル検査もできる。 | 形式検証ツールの候補（`formal_check` 対応）。反例の再現用シードが得られる。 | [formal-verification.md](methods/formal-verification.md) |
| Lean 4 | 関数やアルゴリズムが定義した前提のもとで性質を満たすことを証明する定理証明支援系。 | 形式検証ツールの候補（`formal_check` 対応）。証拠の範囲は命題の定義と仮定で決まる。 | [formal-verification.md](methods/formal-verification.md) |
| デプロイ / リリース / 運用中の検証 | PR や CI の後、配置・公開・運用の各段階で確かめること。 | 対象リポジトリの配布形態に合わせて設計する。 | [verification-lifecycle.md](sources/all-code-is-slop/verification-lifecycle.md) |
