# 現在の MVP 設計（MVP-4 完了時点）

この文書は、[概要設計書](../design/overview.md) と [詳細設計書](../design/detailed-design.md) に定義した**最終形**に対して、**現在の MVP（MVP-4 完了時点）でどこまで実装されており、何を意図的に割り切っているか**を記録する設計スナップショットである。

今後の段階的な進化計画は [MVP 成長プラン](roadmap.md) を参照する。

---

## 1. 現在地サマリー

- **現在の到達段階**: **MVP-4 完了（MVP-5 進行中）**
- **稼働実績**
  - **ナーサリー自身（自己ドッグフーディング）**: `.garden/garden.toml` と `docs/specs/nursery-cli.md` により、[Garden Self-Dogfood](../../.github/workflows/garden-dogfood.yml)（本体検証と `reusable-smoke`）が `main` push、手動実行、および `.garden/**`・`docs/specs/**`・対象ワークフロー・形式検証スキルを変更する PR で `SATISFIED` として稼働している。初回タグ `v0.1.0` を発行済み。
  - **1 号目の実対象リポジトリ（HAB）**: `s-hiraoku/hiraoku-agent-base`（`cli/v1`）でローカル実行および実 GitHub Actions（PR #291・`workflow_dispatch`）の MVP-4 完了判定 3 条件を実証した（[HAB 実証記録](evidence/mvp4-hab/README.md)）。
  - **2 号目・3 号目の対象リポジトリ（MVP-5 展開中）**: `s-hiraoku/kobitokey-studio`（`web-frontend/v1`・`@v0.1.0`・実 Actions Run `45772548303` `SATISFIED`）と `s-hiraoku/shift-log`（`http-api/v1`・`@v0.1.0`・PR #140 で実 Actions `SATISFIED`）をカタログ登録し、実 GitHub Actions での稼働を確認済み。
  - **形式検証**: `python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py` で、決定論的ステートマシン・結実ゲート・委譲厳格化・反映ゲート・極薄 TOML 合成フローの 8 不変条件（52,202 状態）を検証している。

---

## 2. 最終形（7 工程）と現在の MVP の対照

| 工程 | 最終形の姿（`docs/design/`） | 現在の MVP（MVP-4）での実装 | 現在の割り切り・未到達点 |
| --- | --- | --- | --- |
| **① 仕事の発見・受付** | Issue、ラベル、PR、スケジュール、CI 失敗など多様なイベントを受け、重複と対象を照合してフローを起動する | `[[triggers]]` の `auto` 解決、`garden-reusable.yml`（PR・PR 上の `/garden resume`・`workflow_dispatch`）、ローカルと HTML マーカーの冪等スキップ、`garden worker`（`garden:ready` / `garden:priority` / `garden:paused` のラベルポーリング・権限検証・排他ロック）を実装済み | 実対象リポジトリでの `garden worker` による Issue → マージ可能 PR の通し実証は次フェーズ（MVP-7 仕上げ）で実施する |
| **② 仕様化** | 人が承認した仕様の原本と委譲範囲を基準に、改定時は影響差分を解析して仕事を組み替える | `docs/specs/*.md` のフロントマターと `AC-*` / `INV-*` 抽出、保護ブランチ基準の Trust Anchor 照合、`garden spec-diff` を実装済み | `spec-diff` は CLI として実装済みだが、仕様改定 PR 時の自動影響再検証ワークフローへの組み込みは MVP-8 で扱う |
| **③ 実行管理** | 必須スキルと必須 MCP を含むハーネス環境を検証したうえで、着手順・分割・対象の版・権限を管理して隔離環境で実行する | 宣言的ステートマシン、`git worktree` 隔離と `verified_commit` 永続化、委譲厳格化バリデーター、必須スキル・必須 MCP の設定確認と任意の実接続確認（`--probe-mcp`）、`garden harness list` / `guide` / `sync`（`pstack`・`mattpocock-skills` 等の複数併用）、Preflight `INCONCLUSIVE` 停止を実装済み | 3 段階ラベルによる着手順（`garden:ready` / `garden:priority:high\|middle\|low` / `garden:paused`）は `garden worker` で実装済み。仕事の自動分割と `plan.json` は未実装（MVP-8）で、単一リポジトリ・単一フロー単位に割り切っている |
| **④ 調査・実装・修正** | 許可範囲内で再現、調査、実装、修正を行い、仕様判断が必要なら人へ問いを返す | `codex` / `claude` / `gemini` / `antigravity` / `custom` / `mock` の各アダプターと事後ガード（`guard.py`）を実装済み。HAB 隔離クローン上で実 `codex-cli` による `fix_and_retry` → `guard.py` → `SATISFIED` と曖昧仕様 `NEEDS_HUMAN` 停止を実証済み（[Phase 4 実証記録](evidence/phase4-autonomous-e2e/README.md)） | 実 GitHub リポジトリ上での `propose_pr` 本番運用（`garden worker` → 実 PR → `garden pr-watch`）は実対象への導入時に進める |
| **⑤ 検証** | 必須チェック、実挙動シナリオ、形式検証を同じ版で実行し、2 層判定と構造化証拠を残す | `check` / `formal_check` の 2 層判定、`required_evidence` / `formal.json` 検証、ナーサリー自身の有界全状態探索を実装済み | 対象リポジトリ側の形式検証適用は MVP-8 で扱う。複数リポジトリをまたぐ結合シナリオも未対応 |
| **⑥ 反映・再修正・人への引き渡し** | 委譲範囲内の自動反映、再修正、証拠付きの結実通知、例外のエスカレーションを自律的に振り分ける | `garden report`（要約、HTML マーカー、ラベル自動作成、Artifacts URL）、`garden reflect`（祖先および差分検証・リポジトリ照合付き PR 作成・自動マージゲート）、`garden pr-watch`（CI・コンフリクト・レビュー指摘の監視と隔離自動修正）、`garden work`（Issue → マージ可能 PR の 1 コマンド実行）を実装済み | 実対象リポジトリは安全な `observe_only` で運用中。`propose_pr` / `auto_merge` および `garden work` / `pr-watch` の実対象リポジトリ実証は MVP-7、結実後のリリース・デプロイ連携は MVP-8 で扱う |
| **⑦ 工程そのものの改善** | 介入記録とメトリクスから再発防止を検証し、有効な知見を共通テンプレートへ還元する | `garden feedback`（CLI / `/garden feedback` コメント解析・PR 永続化）、`garden metrics`、`garden upgrade`、`garden template-gate` を実装済み | 介入から対象固有のハーネス改善までの 1 周は HAB で実証済み。複数ガーデンから共通テンプレート `v2` への還元実績は MVP-8 で扱う |

---

## 3. 現在の実装構成と検証コマンド

Python 3.11 以上・標準ライブラリのみで動作する。モジュール構成の詳細は [詳細設計書 §1.2](../design/detailed-design.md#12-ナーサリーのディレクトリ構成)、全サブコマンド仕様は [詳細設計書 §8](../design/detailed-design.md#8-cli-リファレンスgarden-サブコマンド一覧) を参照する。

- **テンプレート（4 型 × `v1` / `v2`）**: `templates/{cli,web-frontend,http-api,library}/{v1,v2}/`（既定の `v2` は `[flows.*]` / `[[triggers]]` 省略の極薄 `.garden/garden.toml` ＋ Flow スキル対応、`v1` は後方互換と `garden upgrade` 用に不変維持。各版に `template.toml`、`garden.toml.tmpl`、`spec.md.tmpl`、`workflow.yml.tmpl`、`release-evidence.json` を同梱）
- **標準 Flow スキル（`skills/garden-flow/SKILL.md`）**: ナーサリー同梱の確率論的開発手順（Trust Anchor による対象リポジトリ上書き対応）
- **共通の開発ハーネスマニフェスト（`harnesses/*.toml`）**: `harnesses/pstack.toml`・`harnesses/mattpocock-skills.toml`（`pinned_ref` 管理、`[skills].core` の必須検証、`skill_subpaths` による階層探索、`garden harness list` / `sync`、および `[[common_harnesses]]` 複数併用に対応）
- **GitHub Actions ワークフロー（4 本）**:
  - `.github/workflows/garden-reusable.yml`（対象リポジトリから呼ぶ汎用検証・報告ワークフロー）
  - `.github/workflows/garden-feedback-reusable.yml`（`/garden feedback` コメントからの介入記録ワークフロー）
  - `.github/workflows/ci.yml`（ナーサリー単体・結合テスト CI）
  - `.github/workflows/garden-dogfood.yml`（ナーサリー自己ドッグフーディングと `reusable-smoke`）
- **現在の検証コマンド**（最新の件数と合否は以下で再確認できる）:
  ```sh
  python3 -m unittest test_garden.py -v
  python3 -m unittest discover -s tests -v
  python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py
  ```

---

## 4. 現在の割り切りと既知の制約

MVP-4 時点で意図的に割り切っている点と既知の制約をまとめる。各制約の解消手順と完了条件は [MVP 成長プラン](roadmap.md#4-今後の成長フェーズmvp-5mvp-8-と最終形) に記載している。

1. **実対象リポジトリでの必須スキル・必須 MCP の手元＋CI 横断実証（対応予定: MVP-6 完了確認）**
   `.garden/garden.toml` の `required_skills`・`required_mcp` 宣言、`garden doctor --strict-harness --probe-mcp`、Preflight `INCONCLUSIVE` 停止、`garden harness guide` / `sync-pstack`、`garden-reusable.yml` の `sync_pstack` 入力、および 4 テンプレートの `[standard_harness]` 標準パターンはナーサリー側で実装済みである。残作業は 2 つ以上の実対象リポジトリで手元と CI の両方で同じ必須要件を診断する実運用確認である。
2. **実対象リポジトリの既定モードは `observe_only`（対応予定: MVP-7）**
   全テンプレートと対象リポジトリの既定委譲モードを `observe_only` に固定している。`propose_pr` と `auto_merge` では既定設定・フロー上書きとも空の `allowed_paths` を設定エラー（終了コード `2`）として拒否するようになり、`claude` / `gemini` / `codex` / `antigravity` アダプターと Issue 駆動実装（`--fetch-issue` / `--issue-file` → `Closes #<N>` PR 作成）が利用可能である。HAB の隔離クローン上で実 `codex-cli` による修正→事後ガード→再検証 `SATISFIED`→`reflect`（`propose_pr`）および曖昧仕様での `NEEDS_HUMAN` 停止を実証済みであり（[Phase 4 実証記録](evidence/phase4-autonomous-e2e/README.md)）、残作業は実 GitHub 上での `garden worker` → 実 PR → `garden pr-watch` 本番稼働確認である。
3. **非公開ナーサリー利用時のトークン要件（運用制約）**
   非公開ナーサリーから別の非公開リポジトリの再利用ワークフローを実行する場合は、ナーサリー側の Actions アクセス許可と、呼び出し側での `secrets.nursery_token`（Contents 読み取り権限）設定が必要である。
4. **単一リポジトリ評価への割り切り（対応予定: MVP-5 以降）**
   `garden run` と `garden check` は各対象リポジトリ単体の作業ツリーを評価単位としており、複数リポジトリをまたぐ結合シナリオは未対応である。
5. **PR 検証と結実の分離（一部実装済み・追跡 Issue 連携は MVP-8）**
   PR トリガー（`pull_request` / `pull_request_target` / `issue_comment`）および未マージ候補コミットでは `kind=verified`（`garden:harvest-ready` を付けず、条件 ID を承認コミット上の仕様行へリンク）を出力し、承認ブランチ上の統合版検証のみ `kind=harvest`（結実）とする分離は実装済みである。仕様フロントマターの `tracking_issue` 連動と `spec_results` 単位の結実通知は MVP-8 で扱う（[詳細設計書 §6.5](../design/detailed-design.md#65-結実の単位と判定する版)）。
6. **仕事の分割と Flow スキル / 極薄 TOML（ナーサリー側＋テンプレート `v2` 実装済み・仕事分割と HAB 移行は随時）**
   `garden:ready` / `garden:priority:high|middle|low` / `garden:paused` ラベルによる着手順制御と、HAB 実 GitHub 上での Issue #314 → 実 `agy` → PR #316（`garden:pr-ready`）自律ループ完走は確認済みである。また、[Flow スキルと極薄 TOML 設計書](../design/flow-skill-and-thin-toml.md) の **Step 1（道具箱カタログ自動注入および `step.skill` / `step.skills` の解決パス注入）**・**Step 2（ナーサリー同梱の標準 `garden-flow` スキル、`[workflow].flow_skill`、承認ブランチ Trust Anchor 読み込み・改ざん検知）**・**Step 3（`[flows.*]` / `[[triggers]]` 省略時の標準 `verify` / `implement` 自動合成と `doctor` / `work` / `worker` / `pr-watch` / 形式検証 8 不変条件拡張）**・**Step 4 ナーサリー側（4 型テンプレート `v2` の極薄 TOML 化と `garden template-gate --all` 公開ゲート通過）** は実装・検証済みである。一方、[詳細設計書 §4.5](../design/detailed-design.md#45-仕事の分割と着手順) の追跡 Issue による仕事分割（`plan.json` / `garden:work`）は未実装であり、実対象リポジトリ（HAB 等）の極薄 TOML 移行は対象側の運用判断で順次実施する。
7. **1 号目 HAB の対象固有のハーネス改善候補（対応予定: MVP-5）**
   HAB のデモスクリプトは失敗時に構造化 JSON を出力しないため、`UNSATISFIED` の要約から失敗段階まで直接読み取れない（詳細: [HAB 実証記録](evidence/mvp4-hab/README.md#今後の改善候補post-mvp)）。

---

## 5. 実証記録

- [HAB での MVP-4 実証記録](evidence/mvp4-hab/README.md)（1 号目の実対象リポジトリでのローカル実証と GitHub Actions 稼働記録）
- [Phase 4 実エージェント E2E 実証記録](evidence/phase4-autonomous-e2e/README.md)（HAB 隔離クローン上での実 `codex-cli` による `fix_and_retry`・事後ガード・`reflect`・`NEEDS_HUMAN` 安全停止の実証記録）

---

[リポジトリ概要](../../README.md) · [MVP 成長プラン](roadmap.md) · [概要設計書](../design/overview.md) · [詳細設計書](../design/detailed-design.md) · [使い方](../guides/usage.md) · [用語集](../../GLOSSARY.md)
