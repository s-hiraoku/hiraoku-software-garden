# 外部コントロールプレーン設計書（複数リポジトリ監視・対象無汚染モード）

この文書は、[ソフトウェアガーデンの思想](../philosophy.md) と [概要設計書 §4](overview.md#4-ナーサリー対象リポジトリ実行環境の責務)（専用作業リポジトリ構成の許容）を土台に、対象リポジトリへ `.garden/` やワークフローを置かずに複数リポジトリを横断監視・育成する **外部コントロールプレーン（ユーザー作成リポジトリ）構成** の設計を簡潔に定義します。用語は [用語集（ユビキタス言語）](../../GLOSSARY.md) に従います。

> **文書の状態（MVP-9 コア実装済み）**
> 本設計のコア機能（コントロールプレーン初期化 `garden hub init|add`、External モード Trust Anchor、`--garden-dir` の全主要コマンド統合、複数プレーン並走安全規則、`garden report --post-commit-status` 書き戻し）は実装済みです。現行の実装範囲は [現在の MVP 設計](../evolution/current-mvp.md) を参照してください。本設計で導入した用語（コントロールプレーン、External モード／In-repo モード、受付ラベル、`hub_id`）は [用語集](../../GLOSSARY.md) に登録済みです。

生成する `hub-watch.yml` はカタログを定期・手動で表示する雛形です。PR の巡回・検証・報告をどう組み合わせるか、開発で得た知見をどう還元するかは [MVP-9 ハブの運用設計案](hub-factory-operation.md) を参照してください。

---

## 1. 背景と動機

現行の標準方式（対象リポジトリ内に `.garden/garden.toml` と `.github/workflows/garden.yml` を配置する **In-repo モード**）を複数リポジトリで運用する中で、次の 4 つの構造的課題が見えてきました（外部事例として [Mastra Factory](../references/cases/mastra.md) の「専用環境から複数リポジトリを監視し対象リポジトリを汚さない構成」も参考にしています）。

1. **対象リポジトリの汚染**: プロダクト側のリポジトリに `.garden/` や `chore(garden): ...` PR、ワークフロー版上げ PR が混ざる。他者管理の OSS やチーム共有リポジトリには導入しにくい。
2. **ナーサリー本体と個人／チーム運用状態の混在**: 汎用ツール・テンプレートを提供するナーサリー（`hiraoku-software-garden`）の `garden.toml` に、特定の利用者が監視している対象リポジトリ一覧が同居している。
3. **評価基準の物理的分離**: 現状でも承認ブランチ（Trust Anchor）で改ざんを検知しているが、対象リポジトリとは別のリポジトリに評価基準を置けば、対象側 PR やエージェントから評価基準へ触れること自体を物理的に防げる。
4. **手元チェックアウトの dirty 問題**: ローカル `ghq` 配下のチェックアウトは開発中で未コミット変更や古い版になりやすく、`garden status` や `garden worker` の安定監視と干渉する。

---

## 2. 3 層・`N : M` アーキテクチャ

役割を **ナーサリー（`1`）**・**コントロールプレーン（`N`・ユーザー作成リポジトリ）**・**対象リポジトリ（`M`）** の 3 層に分離します。

```mermaid
flowchart LR
    N["① ナーサリー (1)<br/>hiraoku-software-garden<br/>汎用CLI・テンプレート・共通の開発ハーネス"]
    CP1["② コントロールプレーン A<br/>(ユーザー作成・例: personal-garden-hub)"]
    CP2["② コントロールプレーン B<br/>(ユーザー作成・例: team-garden-hub)"]
    T1["③ 対象リポジトリ 1<br/>(External: 無汚染)"]
    T2["③ 対象リポジトリ 2<br/>(External: 無汚染)"]
    T3["③ 対象リポジトリ 3<br/>(In-repo: 既存互換)"]

    N -. "uvx / @vX.Y.Z" .-> CP1
    N -. "uvx / @vX.Y.Z" .-> CP2
    CP1 --> T1
    CP1 --> T2
    CP2 --> T2
    CP2 --> T3
```

| 層 | 所有者 | 持つもの |
| --- | --- | --- |
| **① ナーサリー** | 共通ツール（OSS） | CLI エンジン、テンプレート、共通の開発ハーネスマニフェスト（`harnesses/*.toml`）、標準 Flow スキル。特定利用者の監視対象一覧は持たない |
| **② コントロールプレーン（複数可）** | ユーザー／チーム（private / public 自由） | 監視対象カタログ（`garden.toml`）、各対象の外部ガーデン定義・承認済み仕様・対象固有のハーネス・介入レコード、定期監視ワークフロー／ローカルワーカー設定 |
| **③ 対象リポジトリ** | プロダクト開発者 | プロダクトコード本体。リポジトリごとに **External モード（無汚染）** と **In-repo モード（現行互換）** を選択できる |

コントロールプレーンはステートレスなナーサリー CLI から呼ばれる **ただの Git リポジトリ** であり、専用サーバーや専用 DB を必須としません。個人用・チーム用・OSS 用・実験用など、用途・権限・コスト上限ごとにいくつでも独立して作成できます。

---

## 3. ユーザー作成コントロールプレーンの構成と想定 UX

### 3.1 ディレクトリ構成イメージ

```text
<user-garden-hub>/                  # ユーザーが作成するコントロールプレーンリポジトリ
├── garden.toml                     # コントロールプレーン識別子と監視対象カタログ
├── gardens/
│   ├── hiraoku-agent-base/
│   │   ├── garden.toml             # 極薄ガーデン定義（対象リポには置かない）
│   │   ├── specs/
│   │   │   └── message-relay.md    # 承認済み仕様原本（このリポの main マージで承認）
│   │   ├── harness/                # 対象固有のハーネス（外向き契約を検証）
│   │   └── interventions/          # 介入レコード
│   └── shift-log/
│       └── ...
└── .github/
    └── workflows/
        └── hub-watch.yml           # ハブのカタログを定期・手動で表示する雛形
```

### 3.2 ハブの初期化と External モードの実行

ハブのルートで実行します。`NURSERY_REF` はハブ機能を含むナーサリーの固定 SHA または既存タグ、`TARGET_PATH` は対象リポジトリのクローンです。`RUN_ID` は `garden run` の実行結果に含まれる ID です。

```sh
# 1. ユーザーが作成した空リポジトリをコントロールプレーンとして初期化
garden hub init --target . --nursery-ref "$NURSERY_REF"

# 2. 対象リポジトリを External（無汚染）モードで登録
garden hub add https://github.com/s-hiraoku/hiraoku-agent-base.git --type cli

# 3. ハブの承認ブランチに仕様とチェックを取り込んだ後に診断・実行
garden doctor --target "$TARGET_PATH" --garden-dir gardens/hiraoku-agent-base
garden run verify --target "$TARGET_PATH" --garden-dir gardens/hiraoku-agent-base

# 4. 対象への書き込みを委譲している場合に実行結果を返す
garden report "gardens/hiraoku-agent-base/runs/$RUN_ID" --post-commit-status --repo s-hiraoku/hiraoku-agent-base

# 5. ワーカーの着手候補を確認
garden --catalog garden.toml worker --clean-clone-cache .garden/clones --once --dry-run
```

- **Trust Anchor**: External モードでは、仕様書と `garden.toml` の原本を **コントロールプレーンの承認ブランチ（既定 `main`）** から読み込み、実行ワークツリーだけを **対象リポジトリのクリーンな隔離クローン** で作成します。
- **後方互換性**: `--garden-dir` を使わない既存の In-repo モードは 100% そのまま動作します。

---

## 4. 複数コントロールプレーン並走時の安全規則

複数のコントロールプレーンが独立稼働する（あるいは一部で同じ対象リポジトリを参照する）前提で、次の 3 点を仕様として固定します。

1. **ローカル状態のプレーン別分離**
   - `garden worker` の排他ロック、失敗バックオフ状態、クリーンなクローンキャッシュは、コントロールプレーン識別子（`garden.toml` の `[hub].id`、未指定時はローカル専用のカタログ正規化パスハッシュ）ごとのサブディレクトリへ分離し、複数ワーカーの並走を許容する。
2. **GitHub 側の識別子分離とマーカー後方互換**
   - `observe_only`（検証・監査）は何個のコントロールプレーンが同一対象リポジトリを監視しても安全に並走できる。
   - GitHub 側に書き出す識別子（HTML マーカー・Commit Status コンテキスト名）は、実行環境に依存しない **`garden.toml` の明示 ID（`[hub].id`）** を使用する（ローカルパスハッシュはチェックアウト場所や CI ランナーごとに変わるため GitHub 側には絶対に使わない）。
   - HTML マーカーは既存の `<!-- garden:v1 ... -->` 形式に任意属性 `hub=<hub_id>` を追加する方式とし、既存の `v1` キー＝値パーサーとの完全な後方互換を保つ（`hub` 未指定は In-repo モードとして扱う）。
3. **書き込み系（`propose_pr` / `garden worker`）の「対象リポジトリ×受付ラベル」1 オーナー原則と機械的検知**
   - 同一対象リポジトリの同一受付ラベル（例: `garden:ready`）を複数の書き込み系プレーンが同時監視すると二重着手になり得る。書き込み系は原則 1 プレーン担当とし、複数プレーンを併用する場合は別ラベル（例: `garden-sec:ready`）で棲み分ける。
   - 運用ルールだけに頼らず、着手時のマーカーコメント（または `garden:running` 付与と併記する着手マーカー）へ担当 `hub=<hub_id>` を記録し、別プレーンが他プレーンの担当マーカーを検知した場合は自動で手を引く（スキップする）仕組みと既存のオープン PR 重複ガードで二重着手を防ぐ。

---

## 5. トレードオフと既存 8 不変条件の維持

- **コードと検証の版対応**: 対象リポジトリの大規模リファクタと外部ハーネスの更新が 2 リポジトリにまたがるため、外部ハーネスは内部実装ではなく **外向き契約（CLI・HTTP API・画面操作）** を検証対象にする。実行記録（`run.json`）には「コントロールプレーンの承認コミット SHA」と「対象リポジトリのコミット SHA」の双方を記録して版対応を追跡する。
- **無汚染と書き戻し権限の線引き**: 他者管理の OSS など対象リポジトリへの書き込み権限がない場合は、**読み取り専用の観察モード**（検証結果・履歴はコントロールプレーン側へ保存）となる。対象 PR への Commit Status 書き戻しやブランチ保護連携は、対象リポジトリへの書き込み権限（`statuses: write` 等）を持つトークンを用意できる対象に限られる。
- **イベント即時性とポーリング遅延**。External モードはハブ側で定期的に対象の状態を照合する構成から始める。応答時間は巡回間隔と起動・検証に要する時間に依存する。即時起動が必要な対象には GitHub App の Webhook で同じ照合処理を起動する案があり、対象リポジトリ内の PR チェックは既存の In-repo モードも使える。[起動と観測する変化](hub-factory-operation.md#観測する変化と実行の起点)
- **安全不変条件**: [formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md) が検証する既存の 8 つの安全不変条件（`INV-VERDICT-SOUNDNESS` 〜 `INV-REFLECT-GATE-SOUNDNESS`）は External モードでも一切緩和しない。

---

## 6. 実装状況（MVP-9 完了済みコア）

本設計は MVP-8 の基本機能完了後、以下の 3 段階でコア実装を完了しました（既存の In-repo モードは 100% 後方互換を維持）。

1. **Step 1（コントロールプレーン基盤と無汚染実行）**: `garden hub init|add`、External Trust Anchor（`--garden-dir` による `doctor` / `run` のゼロ汚染実行）、カタログの `mode = "external"` 対応、[用語集](../../GLOSSARY.md) 更新。
2. **Step 2（複数コントロールプレーン並走安全）**: `hub=<hub_id>` マーカー、`garden:claim` マーカー（TTL・信頼投稿者フィルタ・レース調停・`finally` 解放）、クリーンな隔離クローンキャッシュ（`sync_clean_clone`）、プレーン別排他ロック・失敗状態分離。
3. **Step 3（全 CLI の External モード完全統合）**: `garden status` の External 完全診断・メトリクス統合、`garden feedback` / `metrics` / `spec-diff` / `plan` / `pr-watch` / `work` の `--garden-dir` 対応、`garden report --post-commit-status` による Commit Status 書き戻し。

---

[ドキュメント案内](../README.md) · [ソフトウェアガーデンの思想](../philosophy.md) · [概要設計書](overview.md) · [Flow スキルと極薄 TOML 設計書](flow-skill-and-thin-toml.md) · [MVP 成長プラン](../evolution/roadmap.md) · [用語集](../../GLOSSARY.md)
