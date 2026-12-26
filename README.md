# hiraoku-software-garden

ソフトウェアを植物として捉え、それぞれの対象リポジトリに育成環境（ガーデン）を整えるための開発拠点（**ナーサリー**）です。  
**Harnesses as Code** の考え方に立ち、AI エージェントが安全かつ再現性高く開発するための外枠（仕様契約・編集ガード・決定論的チェック・テンプレート・スキル・自己改善ループ）をコードとして管理・進化させ、複数のガーデンへ再利用します。

このリポジトリに蓄えた育て方のテンプレート、共通 CLI（`garden`）、再利用可能ワークフロー、共通の開発ハーネス（pstack）の設定を対象リポジトリへ適用することで、対象ごとのガーデンを立ち上げて育てます。

## はじめる

自分のリポジトリに導入し、Issue を 1 件実装させて PR にするまでは、[最短手順](docs/guides/quickstart.md)のとおりに進めます。

## 目指すソフトウェアファクトリー

1. **人が仕様を定める。** 誰のどんな願いをかなえるのか、守るべき不変条件と受け入れ条件を決めます。
2. **ガーデンが育てる。** イベントをきっかけに、承認済み仕様の範囲で AI が実装と検証を繰り返します。すべての条件を満たしたと確かめたら、成果物と証拠を添えて**結実**を人に知らせます。
3. **人が収穫を決める。** 成果物と証拠を確かめ、最終的にリリースできる状態（**収穫**）と認めて出荷するか、さらに手を入れるかを決めます。

基本方針は [ソフトウェアガーデンの思想](docs/philosophy.md)、用語の定義は [用語集（ユビキタス言語）](GLOSSARY.md) にまとめています。

## このリポジトリ（ナーサリー）の役割

| 場所 | 役割 |
| --- | --- |
| **ナーサリー**（このリポジトリ） | 育て方のテンプレート、共通 CLI（`garden`）、再利用可能ワークフロー、共通の開発ハーネス（pstack）のマニフェスト、対象リポジトリのカタログ（`garden.toml`）を管理する |
| **対象リポジトリ（ガーデン）** | プロダクトコード、承認済み仕様（`docs/specs/`）、ガーデン定義（`.garden/garden.toml`）、対象固有のハーネスと依存関係を管理する |

一つのガーデンで得られた再発防止や検証の知見が他のガーデンでも役立つと確かめられたら、ナーサリーの共通テンプレートへ還元します。

## リポジトリ構成

```text
hiraoku-software-garden/
├── src/garden/           # ナーサリー CLI（garden）本体
│   ├── core/             # 永続資産: 検証・ガード・状態機械・テンプレート・自己改善ループ（Harnesses as Code 本体）
│   └── control/          # 差し替え可能な実行配管: GitHub 連携・コントロールプレーン・ワーカー・スケジュール
├── garden.py             # ローカル互換エントリポイント（python3 garden.py）
├── garden.toml           # 対象リポジトリのカタログ
├── templates/            # 種類別テンプレート（cli / web-frontend / http-api / library）
├── harnesses/            # 共通の開発ハーネス定義（pstack.toml / mattpocock-skills.toml）
├── skills/               # 標準 Flow（garden-flow）、外部エージェント向け（garden-proposal）、導入と点検（garden-setup / garden-hub-setup / garden-doctor）のスキル
├── .github/workflows/    # 再利用可能ワークフロー・自リポジトリ CI・自己ドッグフーディング
├── tests/                # 単体・結合・ワークフロー検証テスト
├── GLOSSARY.md           # 用語集（ユビキタス言語）
└── docs/                 # 思想・最終形の設計・使い方・MVP の現在地と成長プラン・参考資料
```

## ドキュメント案内

このリポジトリの文書は、**最終形の設計**と**現在の進化段階（MVP）および成長プラン**を分けて管理しています。

| 分類 | 文書 | 内容 |
| --- | --- | --- |
| 思想・用語 | [ソフトウェアガーデンの思想](docs/philosophy.md) | 仕様、形式検証、結実と収穫、知見還元の基本方針 |
| 思想・用語 | [ADR 一覧](docs/adr/README.md) | ナーサリー＝唯一の恒久資産（Harnesses as Code）と自己改善ループ等の設計判断（[ADR-0001](docs/adr/0001-nursery-as-core-asset-and-self-improvement.md)） |
| 思想・用語 | [用語集（ユビキタス言語）](GLOSSARY.md) | 人とエージェントで意味をそろえるための用語定義 |
| 最終形の設計 | [ソフトウェアガーデン概要設計書](docs/design/overview.md) | 最終目的、7 工程の流れ、委譲、結実と収穫、テンプレートと改善の全体設計 |
| 最終形の設計 | [ソフトウェアガーデン詳細設計書](docs/design/detailed-design.md) | アーキテクチャ、`.garden/garden.toml` スキーマ、Trust Anchor、ステートマシン、エージェント契約、CLI 仕様 |
| 設計 | [Flow スキルと極薄 TOML 設計書](docs/design/flow-skill-and-thin-toml.md) | 開発の進め方を Flow スキルと道具箱へ委ね、`.garden/garden.toml` を決定論的な境界と合否条件に絞る構成 |
| 設計 | [外部コントロールプレーン設計書](docs/design/external-control-plane.md) | 対象リポジトリを汚さずに、外に置いたハブから複数の対象リポジトリを監視・検証・育成する構成 |
| 設計 | [外部エージェント連携設計書](docs/design/external-agent.md) | ソフトウェアガーデンの外側にある外部エージェントから仕事の提案を受け付ける受け口 |
| 設計 | [ワーカーのクラウド実行設計書](docs/design/cloud-worker.md) | `garden worker` を手元の機械に依存しないクラウドの実行基盤で動かすための契約 |
| 設計 | [ワーカーの実行計画設計書](docs/design/worker-schedule.md) | ワーカーが `garden:ready` の Issue の順番と直列・並列を自分で決めるための設計 |
| 設計 | [運用ループ設計書](docs/design/operation-loops.md) | PR の世話などの繰り返す仕事を定義し、外部のスケジューラーに登録して、動いているかを確かめるための設計 |
| 使い方 | [ナーサリーとガーデンの使い方](docs/guides/usage.md) | 対象リポジトリへの導入、実行、GitHub Actions 連携、カタログ管理、ナーサリー開発手順 |
| 使い方 | [ハーネス導入ガイド](docs/guides/harness-setup.md) | 必須スキル・必須 MCP・共通の開発ハーネスの準備と診断 |
| 運用 | [ローカル常駐ワーカー運用ガイド](docs/guides/worker-launchd.md)・[クラウドワーカー運用ガイド](docs/guides/worker-cloud.md) | `garden worker` を手元の機械またはクラウドの実行基盤で動かす手順と、実運用の確認チェックリスト |
| 現在の MVP と成長 | [MVP 成長プラン（ロードマップ）](docs/evolution/roadmap.md) | MVP-1〜MVP-11 の実績と、最終形へ育てる今後の成長段階 |
| 現在の MVP と成長 | [現在の MVP 設計](docs/evolution/current-mvp.md) | 最終形との差分、現在の実装範囲、割り切り、既知の制約 |
| 現在の MVP と成長 | [設計評価と自律運用の改善提案（2026年12月12日）](docs/evolution/2026-12-12-design-review.md) | MVP-11 実装時点の定期検証の結果と、人の介入を仕事単位で測るための実証案 |
| 現在の MVP と成長 | [1 号目の対象リポジトリでの MVP-4 実証記録](docs/evolution/evidence/mvp4-hab/README.md) | 1 号目の対象リポジトリでのローカル実行と GitHub Actions 実証結果 |

### ドキュメント一覧と参考資料

- [ドキュメント案内（読む順番）](docs/README.md) で全文書の配置と読む順番を確認できます。
- [ソフトウェアファクトリーの参考資料](docs/references/README.md) に外部事例、手法、講演資料、外部参考用語集をまとめています。

## ライセンス

[MIT License](LICENSE) です。ただし、`docs/references/sources/` にある講演の書き起こしなどの外部資料は対象外で、権利は元の権利者にあります。
