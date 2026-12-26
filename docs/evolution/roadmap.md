# MVP 成長プラン（ロードマップ）

この文書は、ソフトウェアガーデンを小さな決定論的コア（MVP-1）から段階的に育て、[概要設計書](../design/overview.md) および [詳細設計書](../design/detailed-design.md) に描く**最終形**へ到達させるための成長プランである。

現在の実装範囲と割り切りについては [現在の MVP 設計](current-mvp.md) を参照する。

---

## 1. 育て方の原則

1. **決定論的な品質ゲートを先に固める。** 自動化やエージェントの自律性を広げる前に、承認済み仕様の照合、2 層判定（失敗と判定不能の区別）、事後ガードなどの安全境界を機械的に強制できるようにする。
2. **1 つの仕事と 1 つの対象リポジトリで一周させてから広げる。** 抽象的な汎用化を先行せず、実対象リポジトリで実証できた仕組みをテンプレートへ還元する。
3. **必須の道具立て（スキル・MCP・ハーネス）をそろえてから自律編集を解放する。** 実エージェントに修正を任せる前に、必要なスキルと MCP サーバーの宣言・導入・診断を標準化し、再現できる実行基盤を固める。
4. **委譲範囲は段階的に広げる。** `observe_only`（観測と検証のみ）から始め、証拠と実績を積み上げてから `propose_pr`（許可範囲での修正と証拠付き PR 提案）、条件付き `auto_merge`（事前承認範囲での自動取り込み）へ権限を広げる。

## 2. 成長ロードマップ全体像

```mermaid
flowchart LR
    M1["MVP-1〜4 (完了)<br/>決定論的コア・ガード<br/>テンプレート・実対象実証"] --> M5["MVP-5〜6 (中核完了)<br/>多リポ展開・版固定<br/>ハーネス標準化"]
    M5 --> M7["MVP-7 (中核完了)<br/>自律育成ループ<br/>propose_pr 実証"]
    M7 --> M75["MVP-7.5 / v0.3.0 (完了)<br/>Flowスキル・道具箱<br/>極薄TOML・v2・実対象移行"]
    M75 --> M8["MVP-8 (コア完了)<br/>仕事分割・spec-diff<br/>収穫連携・形式検証横展開"]
    M8 --> M9["MVP-9 (コア完了)<br/>外部コントロールプレーン<br/>複数リポ監視・対象無汚染"]
    M9 --> M10["MVP-10 (実装済み・運用実証前)<br/>外部エージェント連携<br/>外の世界からの提案の受け口"]
    M10 --> M11["MVP-11 (実装済み・残りの確認も完了)<br/>ワーカーのクラウド実行<br/>手元の機械なしで着手から PR まで"]
    M11 --> M12["MVP-12 (実装済み・並列は運用実証中)<br/>ワーカーの実行計画<br/>順番と直列・並列を自動で決める"]
    M12 --> M13["MVP-13 (実装済み・実運用実証中)<br/>核と実行アダプタの境界固定<br/>Issue沈殿・自己改善ループ"]
    M13 --> M14["MVP-14 (計画中)<br/>Policy as Code・実行時強制<br/>マルチエージェント収束"]
    M14 --> M15["MVP-15 (計画中)<br/>garden.lock 再現性固定<br/>証拠・介入スキーマ標準化"]
    M15 --> M16["MVP-16 (計画中)<br/>Harness Eval<br/>ハーネス変更の回帰ベンチマーク"]
    M16 --> T["最終形 (Target)<br/>docs/design/ の完成像"]
```

### 段階ごとの広がり

| 段階 | 状態 | 対象リポジトリ | 既定の委譲モード | 主な到達点 |
| --- | --- | --- | --- | --- |
| **MVP-1〜3** | 完了 | フィクスチャ・ナーサリー自身 | `observe_only`（テストでは `propose_pr` も検証） | コアエンジン、事後ガード、4 型テンプレート、再利用ワークフロー、形式検証基盤 |
| **MVP-4** | 完了 | 1 号目（CLI 型） | `observe_only` | 実対象での 3 条件実証と実 GitHub Actions 継続稼働 |
| **MVP-5** | 中核完了（残りは実 CI 細部確認） | 複数型（Web / API / Library 追加） | `observe_only` | タグ付き版固定（`v0.1.0`〜`v0.3.0`）、運用ハードニング実装、複数ガーデン稼働・横断監視 |
| **MVP-6** | 実装完了（残りは複数実リポ横断確認） | 共通の開発ハーネス＋対象固有のハーネス | `observe_only` | 必須スキル・必須 MCP の宣言スキーマ、`garden doctor` 厳格検査、導入導線の標準化 |
| **MVP-7** | 中核実証済み（一部残作業は MVP-8 へ移記） | 実対象リポジトリ群 | `propose_pr`（最終マージは人） | 実 GitHub 自律ループ完走（1 号目の対象リポジトリの Issue #314 → PR #316 `garden:pr-ready`）、仕様リンク化・PR `verified` 分離、マニフェスト駆動 `harnesses/*.toml`（`mattpocock-skills` 追加）、3 段階 `garden:priority`（仕事分割と `spec-diff` CI 自動化は MVP-8 へ移記） |
| **MVP-7.5（`v0.3.0`）** | 完了（`v0.3.0` 発行・実対象リポジトリで実証済み） | 全管理対象リポジトリ | `observe_only` / `propose_pr`（極薄 TOML） | **Flow スキル ＋ 極薄 TOML**: 進め方・例外判断を標準 `garden-flow` スキル＋道具箱（スキルカタログ）へ委譲し、`[flows.*]` 省略可能な極薄 `.garden/garden.toml` と 4 型テンプレート `v2` を整備。1 号目の対象リポジトリの PR #321 で極薄移行・実 Actions（Run `47360570653`）および隔離クローン上の実 `agy` 自律実装（`SATISFIED`）を実証（[設計書](../design/flow-skill-and-thin-toml.md)） |
| **MVP-8** | コア実装済み（実運用定着中） | 複数ガーデンとナーサリーの循環 | `propose_pr` / `auto_merge` | 介入知見のテンプレート還元、形式検証の横展開、追跡 Issue 仕事分割（`plan.json` / `garden:work`）・`spec-diff` CI 自動化、結実から収穫への連携 |
| **MVP-9** | コア実装済み（実運用実証中） | ユーザー作成コントロールプレーン × 複数対象リポジトリ | リポジトリごとに選択 | **外部コントロールプレーン**: ユーザー作成の管理リポジトリ（複数並走可）から対象リポジトリを一切汚さずに横断監視・検証・PR 提案・Commit Status 書き戻しを行う 3 層・`N:M` 構成（[設計書](../design/external-control-plane.md)） |
| **MVP-10** | Step 1〜4 実装済み（実際の外部エージェントでの運用実証はこれから） | コントロールプレーン × 外部エージェント | 提案は人が採用（採用後は対象リポジトリの委譲モードに従う） | **外部エージェント連携**: ソフトウェアガーデンの外側にある自律型 AI エージェントが、自分の手段でコントロールプレーンの受付箱に仕事の提案を置き、運用担当者が採用した提案だけを仕事にし、状態ファイルで結果を返す受け口（[設計書](../design/external-agent.md)） |
| **MVP-11** | Step 1〜4 実装済み・残りの確認も完了（クラウドのワーカーが Issue #97 → PR #100 で、2026-12-22 に人の修正なしで `garden:pr-ready` に到達） | コントロールプレーン × クラウドの実行基盤 | 対象リポジトリの委譲モードに従う（自動マージはしない） | **ワーカーのクラウド実行**: `garden worker` を使い捨ての CI ランナーで動かす。実行者 ID・有効期限付きの着手マーカー、許可リスト方式の環境変数、状態ストアと一日の上限、提案ストアの写し、起床通知（[設計書](../design/cloud-worker.md)・[運用ガイド](../guides/worker-cloud.md)） |
| **MVP-12** | 実装済み・並列は運用実証中 | コントロールプレーン × 複数対象リポジトリ | 対象リポジトリの委譲モードに従う（自動マージはしない） | **ワーカーの実行計画**: ワーカーが `garden:ready` の Issue の依存と変更ファイルの重なりを調べ、順番と直列・並列を自分で決めて処理する（[設計書](../design/worker-schedule.md)） |
| **MVP-13** | Phase 1〜4 実装済み（`core/`・`control/` パッケージ分離完了・実運用実証中） | ナーサリー自身 × コントロールプレーン × ガーデン群 | 改善 PR の最終承認・マージは人 | **核・実行アダプタ境界と自己改善ループ（[ADR-0001](../adr/0001-nursery-as-core-asset-and-self-improvement.md)）**: `module-direction` と `core/`・`control/` 分離による核と配管の依存遮断、Issue 完了条件の決定論的仕様への沈殿、教訓レコード自動収集、過去事例リプレイ検証（`garden replay`）、資産の剪定と配管の引き算（[設計書](../design/self-improvement-and-core-boundary.md)） |
| **MVP-14** | 計画中 | ナーサリー（`core/`）× 複数エージェントランタイム | Policy コンパイル＋Drift 修復は宣言準拠 | **実行時 Policy as Code と宣言的収束**: `.garden/garden.toml` の権限・パス・予算制約を各エージェント（Claude Code / Codex / Gemini 等）の Hooks・Sandbox 設定へコンパイルして実行時に物理遮断し、Drift を検知・修復する |
| **MVP-15** | 計画中 | ナーサリー × 各対象ガーデン | 再現ダイジェスト一致・スキーマ合格を結実前提にする | **厳密ロック（`garden.lock`）と観測スキーマ（Observability as Code）**: ハーネス・スキル・テンプレート・MCP のダイジェストを `garden.lock` に固定し、証拠・介入理由の JSON Schema 契約を結実ゲートへ統合する |
| **MVP-16** | 計画中 | ナーサリー（ハーネス変更 PR） | Eval 結果を確認して人が昇格承認 | **Harness Eval（回帰ベンチマーク）**: 代表タスクセットでスキル・プロンプト・ハーネス変更時のタスク成功率・介入回数・コストの変化を自動比較し、デグレを防ぐ |
| **最終形** | 目標 | 全管理対象リポジトリ | 仕事ごとの委譲ポリシー | 日常変更はイベント起点で結実まで自律進行し、人は仕様・収穫・例外判断に集中する |

---

## 3. 達成済みフェーズ（MVP-1〜MVP-4）

### MVP-1: 決定論的コアと垂直スライス（完了）
- **実装内容**
  - `pyproject.toml` と `src/garden/` のパッケージ化、および `garden.py` 後方互換シム。
  - `.garden/garden.toml` ローダーと厳格バリデーター（委譲厳格化・`forbidden_paths` 強制）。
  - 仕様書のフロントマター解析、`AC-*` / `INV-*` 抽出、信頼できる承認ブランチ（Trust Anchor）照合。
  - `garden doctor` および `garden run`（2 層判定、`run.json` / `step.json` / `summary.md` 生成）。
- **検証済み完了条件**: 正常系 `SATISFIED`（`0`）、挙動不一致 `UNSATISFIED`（`1`）、環境不備・証拠欠損・形式検証未完了 `INCONCLUSIVE`（`3`）、仕様未承認 `NEEDS_HUMAN`（`4`）を結合テストで実証した。

### MVP-2: エージェントアダプター・修正ループ・Worktree 分離・介入記録（完了）
- **実装内容**
  - Agent Adapter 契約（`request.json` / `response.json`）と `codex` / `claude` / `antigravity` / `custom` / `mock` アダプター。
  - 事後ガード（`guard.py` による `forbidden_paths` / `allowed_paths` / `observe_only` / 履歴改変 / コスト・時間上限の検査）。
  - `fix_and_retry` ループ、冪等キーによる重複スキップ、ローカル `git worktree` 隔離と `verified_commit` 永続化。
  - 介入レコード（`garden feedback`）とメトリクス集計（`garden metrics`）。
- **検証済み完了条件**: 許可範囲内修正からの再検証 `SATISFIED`、禁止パス改変の `guard.py` 検知による `NEEDS_HUMAN`、`needs_spec_decision` 時の問い付き `NEEDS_HUMAN` を実証した。

### MVP-3: テンプレート導入・更新と GitHub Actions 連携（完了）
- **実装内容**
  - `harnesses/pstack.toml` と全 4 型のテンプレート（`templates/{cli,web-frontend,http-api,library}/v1/`）。
  - `garden init`、`garden upgrade`（独自設定を保ち新規チェックを `proposed` として提案）、`garden template-gate`（公開ゲート）、`uvx` / `pipx run` によるインストール不要の実行。
  - `garden report`（HTML マーカーによる重複スキップ、ラベル遷移）、`garden reflect`（工程⑥反映ゲート）、`garden status`（複数ガーデンの横断表示）、`/garden feedback` コメント解析、`garden metrics`。
  - 再利用可能ワークフロー（`garden-reusable.yml`）、ナーサリー自己ドッグフーディング、有界全状態形式検証（`python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py` で 8 不変条件・48,720 状態を検証）。

### MVP-4: 1号目の実対象リポジトリ接続と完了判定 3 条件（完了）
1 号目の実対象リポジトリ（CLI 型）へ `templates/cli/v1` を導入し、カタログへ登録したうえで、最初の到達点となる次の 3 条件を実証した。

- **実装内容**（1 号目の対象リポジトリでのローカル実証の後、実 GitHub Actions での完了判定までに追加したもの）
  - 再利用ワークフローの Node 準備、`garden register`（カタログ登録）、`garden spec-diff`（承認済み仕様との条件単位差分）。
  - 再利用可能な介入記録ワークフロー（`garden-feedback-reusable.yml`、`open_pr: true` による PR 永続化を含む）。
  - `garden init --nursery-ref` と再利用ワークフローの `nursery_ref` による版固定、非公開ナーサリー向けの `secrets.nursery_token`、`python3 -m garden`、自己ドッグフーディングの `reusable-smoke` ジョブ。
  - `garden report` のラベル自動作成と Workflow Artifacts URL の表示。

| 完了条件 | 確認したこと | 実証結果 |
| --- | --- | --- |
| **1. 普段の確認を任せられる** | 定義した事象から実行が始まり、人が同じ操作をやり直さずに証拠から判断できる | ローカル（`pull_request` / `opened`）および実 GitHub Actions（PR #291・`workflow_dispatch`）で `SATISFIED` と結実通知を確認した |
| **2. 問題時に判断を引き継げる** | 挙動不一致と環境不備による判定不能を区別し、観測事実と未確認段階を渡せる | 回帰注入で `UNSATISFIED`、Node バージョン不備で `INCONCLUSIVE` を明確に区別した |
| **3. 人の手直しが次に効く** | 介入レコードから切り分け手順を対象固有のハーネスへ取り込み、再発時に根拠付きで報告できる | 介入記録後に対象固有のハーネス v2 で `toolchain-diagnostic.json` を出力し、再実行で原因を証拠付き報告、`verified_rate = 1.0` を確認した |

- 実証記録の詳細: [1 号目の対象リポジトリでの MVP-4 実証記録](evidence/mvp4-hab/README.md)

---

## 4. 今後の成長フェーズ（MVP-5〜MVP-16 と最終形）

### MVP-5: 安定運用と多リポジトリ展開（中核完了）
- **目的**: ナーサリーの配布・版管理と運用信頼性を固め、CLI 以外の型を含む複数リポジトリで日常的に継続稼働させる。
- **主な取り組み**
  1. **ナーサリーの版固定リリース運用（`v0.1.0` 発行済み）**: 初回タグ（`v0.1.0`）を発行し、対象リポジトリの `garden init --nursery-ref v0.1.0` および再利用ワークフローのタグ固定運用を標準化する。
  2. **報告・ラベル運用のハードニング（5 件実装済み、実 CI 再現確認待ち）**:
     - `garden report` で新ラベル追加失敗時に旧ラベルを削除しない安全なラベル遷移へ改める。
     - 同一 PR の `auto` と `/garden resume` に同じ `concurrency.group` を使い、ラベル更新を直列化する。グループはリポジトリと Issue/PR 単位とし、`queue: max` で複数の待機ジョブを保持する。
     - 過去実行の再表示時に無関係な Actions URL が混入しないよう、`artifacts_url` は `garden run` の記録作成時のみ解決する。
     - 既存ラベルの色と説明を上書きしないよう `gh label create` から `--force` を外す。
     - 実行開始時に `garden:running` を付け、終了時の報告（および重複スキップ・異常終了時）で外す。
  3. **2 号目以降の対象リポジトリ接続（2 号目・3 号目で実 Actions `SATISFIED` 確認済み）**: 2 号目（`web-frontend/v1`）と 3 号目（`http-api/v1`）の対象リポジトリへ `@v0.1.0` 固定で導入し、カタログ登録と GitHub Actions 継続稼働を確認する。3 号目で得た `pnpm@*` および `node_version` の知見を `garden-reusable.yml` へ還元する。
  4. **対象固有のハーネス改善**: 1 号目の対象リポジトリのデモスクリプトで失敗段階の構造化 JSON を出力するなど、MVP-4 で挙がった改善候補を工程⑦サイクルで反映する。
  5. **複数ガーデンの横断監視**: `garden status` を定常運用し、全対象リポジトリの診断結果・テンプレート版・直近判定を一望できるようにする。
- **完了条件**
  - タグ固定（`v0.1.0` 以降）で 2 つ以上の異なる型の対象リポジトリが GitHub Actions 上で継続稼働している。
  - 上記 5 件の報告・ラベル運用ハードニングが回帰テスト付きで解消されている。
  - 旧コミットの `auto` 実行中に、新コミットの PR 検証が待機し、その後に `/garden resume` が入るケースを再現する。新コミットの必須チェックが取り消されずに実行され、合格できることを確認する。
  - `garden status` でナーサリー自身と登録済み全ガーデンの状態が正確に集約される。

### MVP-6: ハーネス標準化（必須スキル・必須 MCP の定義と検証・進行中）
- **目的**: 実エージェントに自律的な実装・修正を委譲する前提として、共通の開発ハーネスと対象固有のハーネスに必要なスキルおよび MCP サーバーを明示的に定義し、機械的に診断・準備できる基盤を整える。
- **主な取り組み**
  1. **必須スキル・必須 MCP の宣言スキーマ整備（実装済み）**: [詳細設計書 §7.2](../design/detailed-design.md#72-共通の開発ハーネスpstackマニフェストharnessespstacktoml) の分担に従い、`harnesses/pstack.toml` の `[skills].core` を全ガーデン共通の必須スキルとして扱い、`.garden/garden.toml` の `[common_harness].required_skills`・`[target_harness].required_skills`・`[target_harness].required_mcp` を読み込んで検証できるようにする。
  2. **`garden doctor` と Preflight の厳格化（実装済み）**: 明示宣言された必須スキル・必須 MCP（および実エージェント利用時・`--strict-harness` 時の `[skills].core`）が未導入、未設定、または無効化の場合、`doctor` では `error`（終了コード `1`）、実行前検査では `INCONCLUSIVE`（終了コード `3`）として検出し、不足物と導入手順を明示する。`garden doctor --probe-mcp` で stdio / HTTP MCP サーバーの `initialize` 実接続確認も行える。
  3. **導入導線・MCP 疎通確認・再現性の整備（実装済み）**: `garden harness guide`、`garden harness sync-pstack`（固定 SHA 検証付き同期）、`garden-reusable.yml` の `sync_pstack` 入力、および [ハーネス導入ガイド](../guides/harness-setup.md) により、Antigravity / Cursor / Claude Code / Codex / CI への再現性の高い導入導線を整える。
  4. **テンプレート別のハーネス標準パターン策定（実装済み）**: `cli`、`web-frontend`（`playwright` MCP 等）、`http-api`、`library` の各 `template.toml` に `[standard_harness]` パターンを定義し、`garden init --with-standard-harness` および `garden harness guide` と連携させる。
- **完了条件**
  - `.garden/garden.toml` で `required_skills` と `required_mcp` を宣言でき、欠損環境では `garden doctor` が終了コード `1`、不足解消後は終了コード `0` を返すことを単体・結合テストで実証する。
  - 2 つ以上の実対象リポジトリで、手元と CI の両方で同じ必須スキル・必須 MCP 要件を診断できる。

### MVP-7: 自律育成ループと委譲拡大（`observe_only` から `propose_pr` へ・中核実証済み）
- **目的**: 検証して報告するだけのガーデンから、標準化されたハーネス上で許可範囲を修正し、再検証し、証拠付き PR を提案できるガーデンへ成長させる。
- **達成済みの取り組み**
  1. **実エージェントによる実装・`fix_and_retry` 実証（完了）**: 1 号目の対象リポジトリの隔離クローン上の実 `codex-cli`（[Phase 4 実証記録](evidence/phase4-autonomous-e2e/README.md)）および実 GitHub 上の実 `agy`（1 号目の対象リポジトリの Issue #314 → PR #316）で、実装・事後ガード・再検証 `SATISFIED`・曖昧仕様時の `NEEDS_HUMAN` 安全停止を実証した。
  2. **工程⑥ `garden reflect`・`garden pr-watch`・`garden work` / `worker` の実運用（完了）**: `propose_pr` モードで `verified_commit` から `Closes #<N>` 付き PR を作成し、CI・コンフリクト・レビュー監視後に `garden:pr-ready` を付与する自律ループを 1 号目の対象リポジトリで完走させた（`garden work` / `worker` / `pr-watch` は常に `allow_auto_merge = false`）。
  3. **運用性・拡張性の拡充（完了）**: 条件 ID の承認コミット行リンク化と PR `verified` / 結実の分離（PR #39）、マニフェスト駆動の共通の開発ハーネス（`harnesses/*.toml`・`mattpocock-skills` 追加、PR #40）、3 段階 `garden:priority:high|middle|low`（PR #41）を完了し、1 号目の対象リポジトリの PR #317 で稼働を確認した。
  4. **コスト・時間・権限ガードの厳格化（完了）**: `propose_pr` / `auto_merge` で空の `allowed_paths` を設定エラー（終了コード `2`）とし、単体テストと形式検証で確認した。
- **MVP-8 へ移記した残作業**
  - `spec-diff` の仕様改定 PR 時自動影響解析のワークフロー組み込み（MVP-8 で実装済み）
  - 追跡 Issue からの仕事分割（`plan.json` / `garden:work` ラベル、一時停止・部分再計画。MVP-8 でコア実装済み）
  - 複数リポジトリ運用を通じたコスト・時間上限ガイドラインの標準化
- **完了条件（中核達成済み）**
  - 1 つ以上の実対象リポジトリで、Issue 起点の実装・修正からガード検証、再検証 `SATISFIED`、証拠付き PR 提案、PR 監視（`garden:pr-ready`）までが人手なしで完走し、仕様判断が必要なケースでは `NEEDS_HUMAN` へ安全に停止することを実証済み。
  - `propose_pr` と `auto_merge` では、既定設定とフロー上書きの両方で空の `allowed_paths` が設定エラー（終了コード `2`）になることを確認済み。

### MVP-7.5（`v0.3.0`・完了）: Flow スキルと極薄 TOML
- **目的**: 実運用で見えた `[flows.*]` ボイラープレート肥大化と固定手順の硬直性を解消し、開発の進め方・例外処理は確率論的な **Flow スキル ＋ 道具箱（スキルカタログ）** に委ね、`.garden/garden.toml` は承認済み仕様・決定的チェック・権限境界だけの極薄契約にする。
- **設計書**: [Flow スキルと極薄 TOML 設計書](../design/flow-skill-and-thin-toml.md)
- **達成済みの取り組み（全 4 段階＋実対象リポジトリでの実証完了）**:
  1. 宣言済み共通の開発ハーネス・対象固有のハーネスから `name` / `description` / 解決済み `SKILL.md` パスを自動抽出し、`request.json` と `prompt.md` の道具箱カタログへ注入（PR #43）。
  2. 標準 Flow スキル（`skills/garden-flow/SKILL.md`）をナーサリーへ同梱し、`[workflow].flow_skill` と対象リポジトリ上書き時の Trust Anchor 読み込み・改ざん検知を実装（PR #44）。
  3. `[flows.*]` / `[[triggers]]` 省略時の標準モード（`verify` / `implement`）自動合成を `definition.py` に追加し、`engine` / `work` / `worker` / `pr-watch` / `doctor` と形式検証 8 不変条件（`52,202` 状態）へ拡張（PR #45）。
  4. 4 型の `templates/*/v2` を極薄 TOML ＋ Flow スキル構成（`v1` 後方互換維持）として公開ゲート（`garden template-gate --all`）を通過（PR #46）、`v0.3.0` タグを発行し、1 号目の対象リポジトリ（PR #321・185 行 → 70 行）での実 GitHub Actions（`verify` / PR `auto`）および隔離クローン上での実 `agy` 合成 `implement` 完走（道具箱 22 スキル自動注入・`SATISFIED`）を実証。

### MVP-8（コア実装済み・実運用定着中）: 工程⑦の改善循環・形式検証の深化・仕事分割・収穫連携
- **目的**: 一つのガーデンで得た知見が他のガーデンを強くする循環（工程⑦）を回し、仕様改定連動・仕事分割・形式検証・結実から人の収穫（リリース）までの流れを定着させる。
- **主な取り組み**
  1. **知見の共通テンプレート還元（`v1` から `v2` へ・継続中）**: 複数ガーデンの介入レコード（`/garden feedback`）と `garden metrics` から共通の失敗パターンを抽出し、`template-gate` の公開条件を満たした新版テンプレートを公開して既存ガーデンへ `garden upgrade` で適用する。
  2. **形式検証の横展開（継続中）**: ナーサリー自身で実績のある有界探索（9 不変条件）に加えて、対象リポジトリの重要な不変条件（状態遷移、データ整合、プロトコル等）に TLA⁺ / Quint / Lean 4 / 有界探索を適用し、`formal.json` による証拠付き検証を広げる。
  3. **仕様改定フローの自動化と仕事の分割（コア実装済み）**: 承認済み仕様の改定時に `garden spec-diff` の影響解析を `garden run` / `summary.md` / `$GITHUB_STEP_SUMMARY` へ自動記録する仕組みと、[詳細設計書 §4.5](../design/detailed-design.md#45-仕事の分割と着手順) の追跡 Issue による仕事分割（`purpose="plan"` の `plan.json` 決定論的検証、`garden plan validate|apply|replan`、`garden:work` の依存・追跡 Issue 一時停止ゲート・部分再計画）を実装した。
  4. **結実から収穫（リリース）への接続（仕様単位結実通知を実装済み・リリース連携は継続中）**: [詳細設計書 §6.5](../design/detailed-design.md#65-結実の単位と判定する版) に沿って、承認ブランチ上の統合版（`target.commit == approval_commit`）で `spec_results` を判定し、追跡 Issue へ `garden:harvest-ready` を通知・取り下げする仕組みを実装した。結実通知を受けた人が完成を判断してリリースおよびデプロイ後検証へ進める標準手順をテンプレートに組み込む（小範囲での条件付き `auto_merge` も `garden reflect` 経路で検証する）。
- **完了条件**
  - 実運用の介入レコードから導かれた改善が、公開ゲートを通過した新版テンプレートとしてリリースされ、既存ガーデンが独自設定を壊さずに `garden upgrade` で取り込めている。
  - 複数の対象リポジトリで、工程⑦のメトリクス（介入解消率・再発率）が継続的に追跡されている。

### MVP-9（コア実装済み・実運用実証中）: 外部コントロールプレーン（複数リポジトリ監視・対象無汚染）
- **目的**: ナーサリー本体（汎用エンジン）から利用者の監視対象一覧・運用状態を切り離し、ユーザーが作成したコントロールプレーンリポジトリ（複数並走可）から対象リポジトリを一切汚さずに横断監視・検証・PR 提案できるようにする。
- [外部コントロールプレーン設計書](../design/external-control-plane.md) · [MVP-9 ハブの運用設計案](../design/hub-factory-operation.md)
- **達成済みの取り組み（全 3 段階コア実装完了）**
  1. `garden hub init` / `garden hub add` および `--garden-dir`（External モード）により、コントロールプレーンの承認ブランチを Trust Anchor としつつ対象リポジトリのクリーンな隔離クローンを検証・育成できるようにした（既存の In-repo モードと 100% 両立）。
  2. プレーン別排他ロック・失敗バックオフ・クリーン隔離クローンキャッシュ・`hub=<hub_id>` マーカーおよび `garden:claim` マーカー（TTL・信頼投稿者フィルタ・レース調停・解放）を実装し、複数コントロールプレーンの安全な並走と「書き込み系 1 オーナー原則」を担保した。
  3. `garden status` / `feedback` / `metrics` / `spec-diff` / `plan` / `pr-watch` / `work` を External モードへ統合し、`garden report --post-commit-status` で対象リポジトリにワークフローを置かずに Commit Status（`garden/<hub_id>/<flow>`）を書き戻せるようにした。

### MVP-10（Step 1〜4 実装済み・運用実証前）: 外部エージェント連携（外の世界からの提案の受け口）
- **目的**: 運用担当者がメールやチャットを読んで仕事に書き写している「運び屋」の仕事を、ソフトウェアガーデンの外側にある外部エージェントに任せられるよう、どの外部エージェントとも連携できる受け口を用意する。渡す手段は外部エージェントの側で確立し、ソフトウェアガーデンは受付箱の置き場所と形式、読む側の検査、人の採否、状態ファイルだけを定める。
- **設計書**: [外部エージェント連携設計書](../design/external-agent.md)・[詳細設計書](../design/external-agent-detailed.md)（段階ごとの完了の確かめ方は詳細設計書 §1）
- **取り組み（段階）**
  1. **受け口**: 受付箱、提案ファイル（`garden-proposal/1`）、`garden proposal scan`（決定論的検査・重複追記・件数上限）、提案ストア、文脈ファイルと状態ファイル、`garden proposal adopt|reject`、`[intake]` 受付設定。
  2. **引き渡し**: 引き渡しアダプター `github_issue`、採用元マーカーを提案ストアの採否の記録と照合してから着手するワーカーの拡張、完了の検出。
  3. **連携スキル**: 外部エージェント向けの `garden-proposal` と、実際の外部エージェントとの連携。
  4. **改善の循環**: 送り手ごとの採用率・却下理由・重複率・再発を `garden metrics --proposals` で集計する。
- **実装の状況**
  - 段階 1〜4 はナーサリーに実装済み（PR #72・#73・#77・#78、`v0.5.0` で発行）で、フィクスチャと `gh` を差し替えたテストで確かめている。段階 3 のスキル（`skills/garden-proposal/SKILL.md`）は、スキルに載せた例の提案ファイルで「文脈ファイルを読む → 提案ファイルを置く → 状態ファイルを読む」の 1 往復をテストで確かめた。
  - 残りは、実際の外部エージェントにスキルを読ませた往復と、実際の対象リポジトリで提案から PR または仕様の新版までを 1 件通すこと（下の完了条件）。
- **完了条件**
  - 外部エージェントが置いた提案が、人の採用を経て対象リポジトリの PR または仕様の新版になり、状態ファイルが `resolved` になって外部エージェントがそれを読めている。
  - 採用の記録がない仕事、許可されていない送り手・対象リポジトリからの提案、私的な内容の外への転記が、受付の検査と着手の検証で拒否されることを確かめている。

### MVP-11（Step 1〜4 実装済み・残りの確認も完了）: ワーカーのクラウド実行
- **目的**: 手元の機械で動かしている `garden worker` を、手元の機械に依存しないクラウドの実行基盤で動かす。安全規則（書き込み権限者による `garden:ready` の確認、事後ガード、反映ゲート、自動マージをしない）は一つも緩めない。
- **設計書**: [ワーカーのクラウド実行設計書](../design/cloud-worker.md)
- **取り組み（段階）**
  1. **使い捨てに耐える**: 実行者 ID と有効期限付きの着手マーカー、着手マーカーへの失敗保留の記録、エージェントとチェックへの許可リスト方式の環境変数、PR の世話を次の実行に回す分離、`[worker]` 設定。
  2. **CI ランナー型**: `worker.yml` の雛形、機械用の身元、`garden doctor` の前提確認、状態ストアと一日の費用・回数の上限。
  3. **提案ストアの移し替え**: 外部エージェント連携の提案ストアを非公開の状態ストアへ移す。
  4. **起床通知と他の基盤**: イベントによる早い起動、常駐ホスト型の手順。
- **実装の状況**
  - Step 1（PR #68・#69）: `runner_id`・`expires` 付きの着手マーカー、着手マーカーへの失敗保留、許可リスト方式の環境変数、PR の世話と `--no-watch` の分離、`[worker]` 設定。
  - Step 2（PR #70）: 差し替えられる状態ストア（`git_branch` / `directory` / `command`）、一日の費用・回数の台帳、`worker.yml` の雛形、`garden doctor --cloud-worker`、`garden status` の実行要約。
  - Step 3（PR #82）: `[intake].store_backend = "state_store"` による提案ストアの状態ストアへの写し、`garden proposal migrate-store`、状態ストアが読めないときに提案由来の Issue に着手しない検査、`garden doctor --cloud-worker` の提案ストア確認。
  - Step 4（PR #82）: `worker.yml` の起床通知（`repository_dispatch` の `garden-wake`、本文は読まない）と `garden hub wake`、既存のコントロールプレーンに `worker.yml` を足す `garden hub worker-workflow`、ランナーへのエージェント CLI と共通の開発ハーネスの導入、対象の絞り込み（`GARDEN_WORKER_REPOS`・`doctor --repo`）、[運用ガイド](../guides/worker-cloud.md)の常駐ホスト型の手順。Claude Code の認証は `ANTHROPIC_API_KEY` に加えて、契約の利用枠に結びついた `CLAUDE_CODE_OAUTH_TOKEN` も使える。
  - Step 1・2 は `v0.5.0`、Step 3・4 は `v0.6.0` で発行した。
  - 実運用の結果: クラウドのワーカー（CI ランナー型）が Issue #86 に着手し、修正 PR #87 を作った。PR #87 はマージ済み。ただし PR #87 のレビュー指摘は人が直してマージした。
  - 実運用で見つかった不具合を直した版:
    - `v0.6.1`（PR #89）: クラウドで承認ブランチをジョブの読み取りトークンで取得する。
    - `v0.6.2`（PR #92・#93）: CI ランナーに git の作者情報がなくても、PR の世話の修正を commit できる。
    - `v0.6.3`（PR #94）: PR の世話で、対応したレビュー会話に返信して resolve する。
    - `v0.6.4`（PR #102）: ワーカーの PR の世話で、チェックがコントロールプレーンの git リポジトリを誤って見つける不具合を直した。
  - あわせて、PR #88（`garden hub wake-workflow`）、PR #91・#96（`worker.yml` の下限版。#96 で `garden.__version__` から導出するようにした）を入れた。
  - `v0.7.0`: Issue の受け入れ条件ごとの報告を PR 本文に出し（#107）、取り消されたチェックを失敗と数えないようにし（#108）、レビューが付くまで `garden:pr-ready` を待つ設定 `[pr_watch] require_review` を足した（#109）。
  - 残っていた確認の結果: Issue #97 から作った PR #100 で、ワーカーが CodeRabbit の指摘を自分で直して会話を解決し、2026-12-22 に人の修正なしで `garden:pr-ready` に達した。PR #100 はマージ済み。
- **完了条件**
  - 実際の対象リポジトリで、`garden:ready` から修正 PR、`garden:pr-ready` までが手元の機械を使わずに完走している。
  - 同じコントロールプレーンの手元とクラウドが重なっても二重着手しないこと、エージェントとチェックのプロセスに対象への書き込みの鍵が渡らないことを回帰テストで確かめている。

### MVP-12（実装済み・並列は運用実証中）: ワーカーの実行計画（順番と直列・並列）
- **目的**: 人が `garden:ready` を付ける時期を調整しなくても、ワーカーが効率のよい順番と、直列・並列の分け方を自分で決めて処理できるようにする。着手の安全規則と一日の上限は緩めない。
- **設計書**: [ワーカーの実行計画設計書](../design/worker-schedule.md)（計画の経緯は Issue #112）
- **取り組み（段階）**
  1. **計画を作る**: 依存と変更ファイルの重なりから、決定論的に計画を作る。`garden schedule` で確認できる。
  2. **直列で使う**: 計画の順に着手し、重なる Issue は先の PR がマージされるか閉じるまで待たせる。
  3. **早く起動する**: `garden:ready` の付与と、ワーカーの PR のマージかクローズで起床通知を送る。
  4. **エージェントの調査**: 変えそうなファイルと依存を読み取り専用で調べる。記録だけの段階で一致率を確かめる。
  5. **ガーデンをまたぐ並列**: レーンごとのジョブで、別のガーデンの仕事を同時に進める。
  6. **同じガーデンの中の並列**: 一致率を見て、始めるかを決める。
- **実装の状況**
  - 段階 1〜3 はナーサリーに実装済み（#115〜#118、`v0.8.0` で発行）: `garden schedule`、`[worker.schedule] mode = off|shadow|on`、早い起動。
  - 段階 4〜6 もナーサリーに実装済み（#119〜#122、`v0.9.0`）: `analysis = "agent"`、`max_parallel`、`max_parallel_per_garden`、三つのジョブに分けた `worker.yml`。実運用での並列の確認はこれから。
  - 2026-12-23 に、段階 2（`on`）をナーサリー自身で動かした。#128 → #129 → #130 の順に着手し、後の二つは、先の PR がマージされるまで待ってから自動で始まった（PR #131〜#133）。
- **完了条件**
  - 実際の対象リポジトリで、重なる Issue が直列に、別のガーデンの Issue が並列に処理され、人が順番のためにラベルを付け外ししていない。
  - 並列でも二重着手がなく、一日の上限を超えないことを回帰テストで確かめている。

### MVP-13（Phase 1〜4 実装済み・実運用実証中）: 核と実行アダプタの境界固定・Issue 沈殿・自己改善ループ
- **目的**: [ADR-0001](../adr/0001-nursery-as-core-asset-and-self-improvement.md) に基づき、唯一の恒久資産であるナーサリーの核を実行アダプタ（配管）から構造分離したうえで、「確率論 → 決定論」への沈殿（4 段階沈殿ラダー）と過去事例リプレイ検証つきの自己改善ループを 1 周通す。完了までは実行アダプタの新規機能増築を凍結する。
- **設計書**: [自己改善ループと核・実行アダプタ境界の設計書](../design/self-improvement-and-core-boundary.md)
- **取り組み（段階）**:
  1. **Phase 1（境界固定）**: `garden.layout` の切り出しと `scripts/check_repo_invariants.py` の `check_module_direction()` による一方向依存の CI 強制（[samwise の台帳](../samwise/ledger.md) の `module-direction` を `pass` にする）。
  2. **Phase 2（Issue 沈殿）**: `CriterionReport` の検証マッピング拡張と `skills/garden-flow/SKILL.md` の指針追加により、Issue（Delta）を PR で決定論的テスト・living spec（State）へ沈殿させる。
  3. **Phase 3（教訓の自動収集）**: `garden lesson collect|list|candidates|promote` で失敗・ガード違反・介入から再現条件つき教訓レコード（`garden-lesson/1`）を自動蓄積し、ノイズを抑えて改善候補を抽出する。
  4. **Phase 4（過去事例リプレイ検証）**: `garden replay` で過去の失敗検出 100%・正常誤検知 0% を機械証明（`replay-evidence.json`）し、資産の剪定・実行アダプタの引き算・3 層還流（ナーサリー昇格）の土台を完成させる。
- **完了条件**:
  - `check_module_direction()` が CI で核への逆流を阻止し、`tests/test_lessons.py`・`tests/test_replay.py` で教訓抽出からリプレイ検証ゲートまでが実証されている。
  - ナーサリー自身のリポジトリで `lesson collect` → `lesson candidates` → `replay` を 1 周実行し、証拠を残している。

### MVP-14（計画中）: 実行時 Policy as Code とマルチエージェント宣言的収束（Reconciliation）
- **目的**: 事後検証（`guard.py`）への偏重を解消し、**Harnesses as Code** としての実行時強制力とマルチエージェント環境の一貫性を確立する。`.garden/garden.toml` の宣言（Desired State）を唯一の原本として、各エージェントランタイム（Claude Code / Codex CLI / Gemini CLI 等）の実行時制約へコンパイルし、手動改変や環境差異（Drift）を検知・修復できるようにする。
- **取り組み（段階）**:
  1. **Policy 宣言スキーマ拡張**: `.garden/garden.toml` に実行時制約（書き込み許可/禁止パス、禁止コマンド、ネットワーク制限、最大ステップ・トークン/費用予算）を宣言する契約を `src/garden/core/` へ追加する。
  2. **マルチエージェント・コンパイラ**: 単一の宣言からエージェント固有のランタイム設定（Hooks / Sandbox / 許可ツール・MCP 定義）を生成するトランスパイラを実装する。
  3. **Drift 検知と収束ループ（Reconciliation）**: `garden doctor` および収束コマンドで生成済み設定の Drift を機械検出し、宣言状態へ自動修復できるようにする。
- **完了条件**:
  - 禁止パスへの書き込みや禁止コマンドの実行が、エージェント完了後の `guard.py` ではなく**実行時（ランタイム）で事前遮断**されることを結合テストで実証する。
  - 複数エージェント設定への Drift 注入が `garden doctor` で検出され、収束コマンドで宣言状態へ復元できる。

### MVP-15（計画中）: ハーネス構成の厳密ロック（`garden.lock`）と観測スキーマ標準化（Observability as Code）
- **目的**: 「どのハーネス・スキル・テンプレート・MCP・ナーサリー版の組み合わせで結実したか」を厳密に再現・ロールバック可能にし、結実の証拠と人の介入理由を機械可読な標準スキーマで強制する。
- **取り組み（段階）**:
  1. **`garden.lock` の導入**: 対象ガーデンが参照するナーサリー版、テンプレート版・ダイジェスト、共通ハーネス（`harnesses/*.toml` の固定 SHA）、スキル、MCP 設定のコンテンツダイジェストを `garden.lock` へ記録し、`run.json` にロックハッシュを紐づける。
  2. **サイレント変化の検出とロールバック**: `garden doctor` / Preflight でロック不一致（スキルやプロンプトの無断更新）を検出し、再現不能な実行を安全に止める。
  3. **証拠・介入スキーマの標準化（JSON Schema）**: 既存の `run.json` / `step.json` / `CriterionReport` / `garden-lesson/1` に明示的な JSON Schema を与え、人間の介入理由コードの標準タクソノミを定義したうえで、スキーマ違反のまま「結実（`harvest`）」へ遷移できないゲートを `core/artifacts.py` に統合する。
- **完了条件**:
  - `garden.lock` のダイジェスト不一致が `garden doctor` / Preflight で確実に検出され、一致時のみ `run.json` に再現用ダイジェストが記録される。
  - 既存の証跡・教訓出力が JSON Schema 検証を通り、スキーマ不備の実行は結実ゲートで拒否される。

### MVP-16（計画中）: ハーネス変更の回帰ベンチマーク（Harness Eval）
- **目的**: ナーサリーのスキル（`SKILL.md`）・テンプレート・Policy 定義を変更した際、決定論的チェックの回帰（`garden replay`）に加えて、実際のエージェント実行におけるタスク成功率・介入回数・消費コストのデグレを自動比較できるようにする。
- **取り組み（段階）**:
  1. **代表ベンチマークコーパスの定義**: 実運用で蓄積した代表的な Issue・失敗パターン（正常実装系・曖昧仕様停止系・ガード阻止系）を固定の Eval タスクセットとして定義する。
  2. **Eval ランナーとベースライン比較**: ハーネス変更 PR に対し、固定タスクセットのベースライン比較（タスク成功率、平均リトライ数、介入トリガー率、消費コスト）を構造化レポートとして出力する。
  3. **昇格ゲートへの接続**: `garden template-gate` やナーサリー昇格 PR の証拠として、決定論的 `garden replay` と軽量 Harness Eval の結果を併記できる運用を確立する。
- **完了条件**:
  - 固定ベンチマークタスクに対してベースラインと変更後ハーネスの比較レポートを出力でき、意図的に劣化させたスキル変更で成功率低下・介入増加を検出できる。

### 最終形（Target Architecture）
[ソフトウェアガーデン概要設計書](../design/overview.md) および [ソフトウェアガーデン詳細設計書](../design/detailed-design.md) が定義する到達状態である。

- 日常の変更や定期確認は、イベントを起点に検証、許可範囲での修正、反映まで自律的に進む。
- 仕様を満たした機能・改善は証拠付きで**結実**が通知され、人は仕様の決定、**収穫**（リリース判断）、例外対応を担う。
- 複数ガーデンの介入記録と再発防止チェックが公開ゲート経由でナーサリーのテンプレートと共通の開発ハーネスへ還元される。

---

[リポジトリ概要](../../README.md) · [現在の MVP 設計](current-mvp.md) · [概要設計書](../design/overview.md) · [詳細設計書](../design/detailed-design.md) · [使い方](../guides/usage.md) · [用語集](../../GLOSSARY.md)
