# 現在の MVP 設計（MVP-11 実装時点）

この文書は、[概要設計書](../design/overview.md) と [詳細設計書](../design/detailed-design.md) に定義した**最終形**に対して、**現在（MVP-11 実装時点）でどこまで実装されており、何を意図的に割り切っているか**を記録する設計スナップショットである。

今後の段階的な進化計画は [MVP 成長プラン](roadmap.md) を参照する。

---

## 1. 現在地サマリー

- **現在の到達段階**: **MVP-1〜MVP-11 のナーサリー側の実装と、MVP-12（ワーカーの実行計画）の全段階の実装が完了した（最新版は `v0.12.2`）。MVP-11 の残りの確認も終わった。Issue #97 から作った PR #100 で、クラウドのワーカー（CI ランナー型）が CodeRabbit の指摘を自分で直して会話を解決し、2026-12-22 に人の修正なしで `garden:pr-ready` に達した（PR #100 はマージ済み）**。
  - **MVP-9**: 外部コントロールプレーン（`garden hub init|add`、対象リポジトリ無汚染の External モード全 CLI 統合、複数プレーン並走安全・`garden:claim`・クリーン隔離クローンキャッシュ・Commit Status 書き戻し）を実装済み。実コントロールプレーンリポジトリでの定期検証が稼働している（結果は [設計評価と自律運用の改善提案](2026-12-12-design-review.md)）。
  - **MVP-10**: 外部エージェント連携（受付箱・`garden proposal`・提案ストア・引き渡しアダプター `github_issue`・採用元マーカーを照合するワーカー・連携スキル `garden-proposal`・`garden metrics --proposals`）を `v0.5.0` で実装済み。実際の外部エージェントと対象リポジトリでの運用実証はこれから。
  - **MVP-11**: ワーカーのクラウド実行（着手マーカーの拡張・許可リスト方式の環境変数・状態ストアと一日の上限・提案ストアの写し・`worker.yml` と起床通知 `garden hub wake`・`CLAUDE_CODE_OAUTH_TOKEN` による Claude Code の認証）を `v0.6.0` で実装済み。実運用で見つかった不具合を `v0.6.1`（クラウドで承認ブランチをジョブの読み取りトークンで取得）、`v0.6.2`（git の作者情報がない CI ランナーでも PR の世話の修正を commit できる）、`v0.6.3`（PR の世話で、対応したレビュー会話に返信して resolve する）で直した。`v0.6.4` で、ワーカーの PR の世話でチェックがコントロールプレーンの git リポジトリを誤って見つける不具合を直した（PR #102）。`v0.7.0` で、Issue の受け入れ条件ごとの報告を PR 本文に出し（#107）、取り消されたチェックを失敗と数えないようにし（#108）、レビューが付くまで `garden:pr-ready` を待つ設定 `[pr_watch] require_review` を足した（#109）。残っていた確認として、Issue #97 から作った PR #100 で、ワーカーが CodeRabbit の指摘を自分で直して会話を解決し、2026-12-22 に人の修正なしで `garden:pr-ready` に達した（PR #100 はマージ済み）。
  - **MVP-12**: ワーカーの実行計画（[設計書](../design/worker-schedule.md)）の段階 1〜3 を `v0.8.0` で入れた（#115〜#118。`garden schedule`、`[worker.schedule] mode = off|shadow|on`、早い起動）。段階 4〜6（#119〜#122。エージェントによる変更ファイルの見積もり、ガーデンをまたぐ並列、同じガーデンの中の並列）は `v0.9.0` で実装した。実運用での並列の確認はこれから。2026-12-23 に、段階 2（`on`）をナーサリー自身で動かした。#128 → #129 → #130 の順に着手し、後の二つは、先の PR がマージされるまで待ってから自動で始まった（PR #131〜#133）。
  - **運用ループ**: PR の世話を実装から分け、GitHub Actions と Mac の `launchd` に登録する機能（[設計書](../design/operation-loops.md)）の段階 1 と 2 を `v0.10.0` で実装した。実運用での確認はこれから。
  - **MVP-13（ADR-0001: 核・実行アダプタ境界と自己改善ループ）**: [ADR-0001](../adr/0001-nursery-as-core-asset-and-self-improvement.md) および [設計書](../design/self-improvement-and-core-boundary.md) の Phase 1〜4 を実装済み。Phase 1（`garden.layout` 切り出しと `check_module_direction()` による一方向依存 CI 強制・PR #159）、Phase 2（`CriterionReport` の `verification_kind` / `verification_ref` と `garden-flow` 沈殿指針・PR #160）、Phase 3（`garden lesson collect|list|candidates|promote` の教訓レコード自動収集・PR #161）、Phase 4（過去事例リプレイ検証ゲート `garden replay` と 1 周実証）を完了した。Phase 3 と 4 は `v0.12.2` に入った。
- **稼働実績**
  - **ナーサリー自身（自己ドッグフーディング）**: `.garden/garden.toml` と `docs/specs/nursery-cli.md` により、[Garden Self-Dogfood](../../.github/workflows/garden-dogfood.yml)（本体検証と `reusable-smoke`）が `main` push、手動実行、および `.garden/**`・`docs/specs/**`・対象ワークフロー・形式検証スキルを変更する PR で `SATISFIED` として稼働している。さらに `.garden/garden.toml` の `implement` フロー（委譲 `propose_pr`・PR 作成まで、マージは人）により、`garden:ready` を付けたナーサリー自身の Issue を `garden work` / `garden worker --target <ナーサリーのチェックアウト>` で自律修正できる（PR の自己ドッグフーディング `verify_all` は引き続き `observe_only`）。最新リリースは `v0.12.2`。
  - **1 号目の実対象リポジトリ（CLI 型）**: MVP-4 完了判定 3 条件（[1 号目の対象リポジトリの実証記録](evidence/mvp4-hab/README.md)）、MVP-7 の実 GitHub 自律ループ完走（Issue #314 → PR #316 `garden:pr-ready`）、さらに `v0.3.0` 極薄 TOML（`cli/v2`・185 行 → 70 行、PR #321）への移行と実 Actions（Run `47360570653`・PR #322 `auto` → 合成 `verify`）および隔離クローンでの実 `agy` 合成 `implement`（道具箱 22 スキル自動注入・`SATISFIED`）を実証済み。
  - **2 号目・3 号目の対象リポジトリ（MVP-5 展開中）**: 2 号目（`web-frontend/v1`・`@v0.1.0`・実 Actions Run `45772548303` `SATISFIED`）と 3 号目（`http-api/v1`・`@v0.1.0`・PR #140 で実 Actions `SATISFIED`）をカタログ登録し、実 GitHub Actions での稼働を確認済み。
  - **形式検証**: `python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py` で、決定論的ステートマシン・結実ゲート・仕様単位結実ゲート・External モード結実/仕様リンク整合・委譲厳格化・反映ゲート・極薄 TOML 合成フロー・仕事分割計画（`validate_work_plan`）・提案からの着手許可（`INV-INTAKE-NO-DIRECT-WORK`）の 9 不変条件を有界全状態探索で検証している。

---

## 2. 最終形（7 工程）と現在の MVP の対照

| 工程 | 最終形の姿（`docs/design/`） | 現在の MVP での実装 | 現在の割り切り・未到達点 |
| --- | --- | --- | --- |
| **① 仕事の発見・受付** | Issue、ラベル、PR、スケジュール、CI 失敗など多様なイベントを受け、重複と対象を照合してフローを起動する | `[[triggers]]` の `auto` 解決、`garden-reusable.yml`（PR・PR 上の `/garden resume`・`workflow_dispatch`）、ローカルと HTML マーカーの冪等スキップ、`garden worker`（`garden:ready` / `garden:priority` / `garden:paused` のラベルポーリング・権限検証・排他ロック）を実装済み | 実対象リポジトリでの `garden worker` による Issue → マージ可能 PR の通し実証は、手元の機械で動かすワーカーで完了した（1 号目の対象リポジトリの Issue #314 → PR #316 `garden:pr-ready`）。クラウドの実行基盤でも、Issue #97 から作った PR #100 で、ワーカーがレビュー指摘を自分で直して `garden:pr-ready` に達することを確かめた（MVP-11） |
| **② 仕様化** | 人が承認した仕様の原本と委譲範囲を基準に、改定時は影響差分を解析して仕事を組み替える | `docs/specs/*.md` のフロントマター（`tracking_issue` 含む）と `AC-*` / `INV-*` 抽出、保護ブランチ基準の Trust Anchor 照合、`garden spec-diff --format json\|md` および仕様改定 PR の `garden run` / `summary.md` / `$GITHUB_STEP_SUMMARY` への自動影響解析を実装済み | 仕様改定時の自動部分再計画から子仕事 Issue 更新までの実運用通し検証はこれから実施する |
| **③ 実行管理** | 必須スキルと必須 MCP を含むハーネス環境を検証したうえで、着手順・分割・対象の版・権限を管理して隔離環境で実行する | 宣言的ステートマシン、`git worktree` 隔離と `verified_commit` 永続化、委譲厳格化バリデーター、必須スキル・必須 MCP の設定確認と任意の実接続確認（`--probe-mcp`）、`garden harness list` / `guide` / `sync`（`pstack`・`mattpocock-skills` 等の複数併用）、Preflight `INCONCLUSIVE` 停止、3 段階ラベル着手順、`purpose="plan"` の `plan.json` 決定論的検証、`garden plan validate\|apply\|replan`（`observe_only` 時の追跡 Issue コメントのみ・`propose_pr` 以上の冪等 Issue 作成/更新）、`garden:work` の依存（`CLOSED` かつ `COMPLETED`）・追跡 Issue `garden:paused` ゲートを実装済み | `garden run` は `run.json["plan"]` の検証記録までを担当し、`garden:work` Issue 作成・追跡 Issue 投稿は明示的な `garden plan apply --execute` 呼び出しに分離している。実対象リポジトリ上での連続分割実行・部分再計画の実証と、複数リポジトリ横断の外部コントロールプレーン（MVP-9）は今後の課題 |
| **④ 調査・実装・修正** | 許可範囲内で再現、調査、実装、修正を行い、仕様判断が必要なら人へ問いを返す | `codex` / `claude` / `gemini` / `antigravity` / `custom` / `mock` の各アダプターと事後ガード（`guard.py`）を実装済み。1 号目の対象リポジトリの隔離クローン上で実 `codex-cli` による `fix_and_retry` → `guard.py` → `SATISFIED` と曖昧仕様 `NEEDS_HUMAN` 停止を実証済み（[Phase 4 実証記録](evidence/phase4-autonomous-e2e/README.md)） | 実 GitHub リポジトリ上での `propose_pr` 本番運用（`garden worker` → 実 PR → `garden pr-watch`）は実対象への導入時に進める |
| **⑤ 検証** | 必須チェック、実挙動シナリオ、形式検証を同じ版で実行し、2 層判定と構造化証拠を残す | `check` / `formal_check` の 2 層判定、`required_evidence` / `formal.json` 検証、ナーサリー自身の有界全状態探索を実装済み | 対象リポジトリ側の形式検証適用は MVP-8 で扱う。複数リポジトリをまたぐ結合シナリオも未対応 |
| **⑥ 反映・再修正・人への引き渡し** | 委譲範囲内の自動反映、再修正、証拠付きの結実通知、例外のエスカレーションを自律的に振り分ける | `garden report`（要約、HTML マーカー、ラベル自動作成、Artifacts URL）、`garden reflect`（祖先および差分検証・リポジトリ照合付き PR 作成・自動マージゲート）、`garden pr-watch`（CI・コンフリクト・レビュー指摘の監視と隔離自動修正）、`garden work`（Issue → マージ可能 PR の 1 コマンド実行）を実装済み | 実対象リポジトリは安全な `observe_only` で運用中。`propose_pr` / `auto_merge` および `garden work` / `pr-watch` の実対象リポジトリ実証は MVP-7、結実後のリリース・デプロイ連携は MVP-8 で扱う |
| **⑦ 工程そのものの改善** | 介入記録とメトリクスから再発防止を検証し、有効な知見を共通テンプレートへ還元する | `garden feedback`（CLI / `/garden feedback` コメント解析・PR 永続化）、`garden metrics`、`garden upgrade`、`garden template-gate` を実装済み | 介入から対象固有のハーネス改善までの 1 周は 1 号目の対象リポジトリで実証済み。複数ガーデンから共通テンプレート `v2` への還元実績は MVP-8 で扱う |

---

## 3. 現在の実装構成と検証コマンド

Python 3.11 以上・標準ライブラリのみで動作する。モジュール構成の詳細は [詳細設計書 §1.2](../design/detailed-design.md#12-ナーサリーのディレクトリ構成)、全サブコマンド仕様は [詳細設計書 §8](../design/detailed-design.md#8-cli-リファレンスgarden-サブコマンド一覧) を参照する。

- **テンプレート（4 型 × `v1` / `v2`）**: `templates/{cli,web-frontend,http-api,library}/{v1,v2}/`（既定の `v2` は `[flows.*]` / `[[triggers]]` 省略の極薄 `.garden/garden.toml` ＋ Flow スキル対応、`v1` は後方互換と `garden upgrade` 用に不変維持。各版に `template.toml`、`garden.toml.tmpl`、`spec.md.tmpl`、`workflow.yml.tmpl`、`release-evidence.json` を同梱）
- **標準 Flow スキル（`skills/garden-flow/SKILL.md`）**: ナーサリー同梱の確率論的開発手順（Trust Anchor による対象リポジトリ上書き対応）
- **外部エージェント向けスキル（`skills/garden-proposal/SKILL.md`）**: ソフトウェアガーデンの外側の外部エージェントが、文脈ファイルを読み、提案ファイルを受付箱に置き、状態ファイルを読むための手順。既定の設定ではワーカーの道具箱に入らない（`GARDEN_SKILL_PATHS` にナーサリーの `skills` を明示した場合は、ほかのスキルと同じく道具箱に並ぶ）
- **共通の開発ハーネスマニフェスト（`harnesses/*.toml`）**: `harnesses/pstack.toml`・`harnesses/mattpocock-skills.toml`（`pinned_ref` 管理、`[skills].core` の必須検証、`skill_subpaths` による階層探索、`garden harness list` / `sync`、および `[[common_harnesses]]` 複数併用に対応）
- **GitHub Actions ワークフロー（5 本）**:
  - `.github/workflows/garden-reusable.yml`（対象リポジトリから呼ぶ汎用検証・報告ワークフロー）
  - `.github/workflows/garden-feedback-reusable.yml`（`/garden feedback` コメントからの介入記録ワークフロー）
  - `.github/workflows/ci.yml`（ナーサリー単体・結合テスト CI）
  - `.github/workflows/garden-dogfood.yml`（ナーサリー自己ドッグフーディングと `reusable-smoke`）
  - `.github/workflows/version-tag.yml`（`v*` タグと `garden.__version__` の一致確認）
- **現在の検証コマンド**（最新の件数と合否は以下で再確認できる）:
  ```sh
  python3 -m unittest test_garden.py -v
  python3 -m unittest discover -s tests -v
  python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py
  ```

---

## 4. 現在の割り切りと既知の制約

MVP-11 実装時点で意図的に割り切っている点と既知の制約をまとめる。各制約の解消手順と完了条件は [MVP 成長プラン](roadmap.md#4-今後の成長フェーズmvp-5mvp-11-と最終形) に記載している。

1. **実対象リポジトリでの必須スキル・必須 MCP の手元＋CI 横断実証（対応予定: MVP-6 完了確認）**
   `.garden/garden.toml` の `required_skills`・`required_mcp` 宣言、`garden doctor --strict-harness --probe-mcp`、Preflight `INCONCLUSIVE` 停止、`garden harness guide` / `sync-pstack`、`garden-reusable.yml` の `sync_pstack` 入力、および 4 テンプレートの `[standard_harness]` 標準パターンはナーサリー側で実装済みである。残作業は 2 つ以上の実対象リポジトリで手元と CI の両方で同じ必須要件を診断する実運用確認である。
2. **テンプレートの既定モードは `observe_only`（`propose_pr` は対象リポジトリごとに選ぶ）**
   全テンプレートが生成するガーデン定義の初期値は、既定委譲モード `observe_only` である。導入先の対象リポジトリでは、ガーデン定義で `propose_pr` などに変えられる。`propose_pr` と `auto_merge` では既定設定・フロー上書きとも空の `allowed_paths` を設定エラー（終了コード `2`）として拒否するようになり、`claude` / `gemini` / `codex` / `antigravity` アダプターと Issue 駆動実装（`--fetch-issue` / `--issue-file` → `Closes #<N>` PR 作成）が利用可能である。1 号目の対象リポジトリの隔離クローン上で実 `codex-cli` による修正→事後ガード→再検証 `SATISFIED`→`reflect`（`propose_pr`）および曖昧仕様での `NEEDS_HUMAN` 停止を実証済みであり（[Phase 4 実証記録](evidence/phase4-autonomous-e2e/README.md)）、実 GitHub 上でも `garden worker` → 実 PR → `garden pr-watch` → `garden:pr-ready` の自律ループを 1 号目の対象リポジトリで完走した（Issue #314 → PR #316）。既定を `propose_pr` へ広げるかは、複数の対象リポジトリでの実績を見て判断する。
3. **非公開ナーサリー利用時のトークン要件（運用制約）**
   非公開ナーサリーから別の非公開リポジトリの再利用ワークフローを実行する場合は、ナーサリー側の Actions アクセス許可と、呼び出し側での `secrets.nursery_token`（Contents 読み取り権限）設定が必要である。
4. **単一リポジトリ評価への割り切り（対応予定: MVP-5 以降）**
   `garden run` と `garden check` は各対象リポジトリ単体の作業ツリーを評価単位としており、複数リポジトリをまたぐ結合シナリオは未対応である。
5. **PR 検証と仕様ごとの結実（コア実装済み・リリース連携は運用実証中）**
   PR トリガー（`pull_request` / `pull_request_target` / `issue_comment`）および未マージ候補コミットでは `kind=verified` とし、承認ブランチ上の統合版検証（`target.commit == approval_commit`）のみ `spec_results` 単位で `tracking_issue` へ結実通知・取り下げを行う仕組み（`garden report --notify-tracking-issues` および `garden-reusable.yml` 自動実行）を実装済みである（[詳細設計書 §6.5](../design/detailed-design.md#65-結実の単位と判定する版)）。結実通知後の実リリース・デプロイ後検証のテンプレート組み込みは継続課題である。
6. **仕事の分割と外部コントロールプレーン（コア実装済み・実運用実証中）**
   `garden:ready` / `garden:priority:high|middle|low` / `garden:paused` ラベルによる着手順制御、[Flow スキルと極薄 TOML 設計書](../design/flow-skill-and-thin-toml.md) の全 4 段階、`spec-diff` 自動影響解析、[詳細設計書 §4.5](../design/detailed-design.md#45-仕事の分割と着手順) の仕事分割（`purpose="plan"` の `plan.json` 検証、`garden plan validate|apply|replan`、`garden:work` の依存・追跡 Issue `garden:paused` ゲート）、および [外部コントロールプレーン設計書](../design/external-control-plane.md) のコア機能（`garden hub init|add|watch`、`--garden-dir` External モード全 CLI 統合、`garden:claim` による複数プレーン並走安全、クリーン隔離クローンキャッシュ、`garden report --post-commit-status`、External モードでの統合版結実判定およびコントロールプレーン基準の仕様リンク解決）を実装済みである。残作業は実ユーザー管理の外部コントロールプレーンリポジトリでの継続運用実証である。[MVP-9 ハブの運用設計案](../design/hub-factory-operation.md)
7. **1 号目の対象固有のハーネス改善候補（対応予定: MVP-5）**
   1 号目の対象リポジトリのデモスクリプトは失敗時に構造化 JSON を出力しないため、`UNSATISFIED` の要約から失敗段階まで直接読み取れない（詳細: [1 号目の対象リポジトリの実証記録](evidence/mvp4-hab/README.md#今後の改善候補post-mvp)）。
8. **外部エージェント連携は運用実証前（対応予定: MVP-10 の完了確認）**
   受付箱から採用・引き渡し・状態ファイルまで（MVP-10）と、CI ランナー上の `garden worker`（MVP-11）は、フィクスチャと `gh` を差し替えたテストで確かめている。実際の外部エージェントとの往復は、まだ確かめていない。クラウドのワーカーについては、Issue #97 から作った PR #100 で、ワーカー自身が指摘を直して `garden:pr-ready` に達することを確かめた。手順は [クラウドワーカー運用ガイド](../guides/worker-cloud.md) §5 にある。

---

## 5. 実証記録

- [1 号目の対象リポジトリでの MVP-4 実証記録](evidence/mvp4-hab/README.md)（1 号目の実対象リポジトリでのローカル実証と GitHub Actions 稼働記録）
- [設計評価と自律運用の改善提案（2026年12月12日）](2026-12-12-design-review.md)（一つの外部コントロールプレーンでの連続 6 回の定期検証の集計と、実証の改善案）
- [Phase 4 実エージェント E2E 実証記録](evidence/phase4-autonomous-e2e/README.md)（1 号目の対象リポジトリの隔離クローン上での実 `codex-cli` による `fix_and_retry`・事後ガード・`reflect`・`NEEDS_HUMAN` 安全停止の実証記録）

---

[リポジトリ概要](../../README.md) · [MVP 成長プラン](roadmap.md) · [概要設計書](../design/overview.md) · [詳細設計書](../design/detailed-design.md) · [使い方](../guides/usage.md) · [用語集](../../GLOSSARY.md)
