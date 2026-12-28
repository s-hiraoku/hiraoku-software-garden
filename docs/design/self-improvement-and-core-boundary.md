# 自己改善ループと核・実行アダプタ境界の設計書

この文書は、[ADR-0001: ナーサリーを唯一の恒久資産とし、確率論から決定論への自己改善ループを中核に据える](../adr/0001-nursery-as-core-asset-and-self-improvement.md) を実装可能な粒度へ落とし込んだ技術設計書です。用語は [用語集（ユビキタス言語）](../../GLOSSARY.md) に従います。

> **文書の状態（Phase 1〜4 実装済み）**
> §5.2 の収集ソースのうち、PR のレビュー指摘と人手の修正コミットの収集は未実装です。§3.1 の表は、`src/garden/core/`（第 0・1 層）と `src/garden/control/`（第 2 層）へ分けた後の現在のモジュール名です。§3.2 と §7 は設計時の記録なので、分割前の名前（`src/garden/hub.py` など）のまま残しています。実行アダプタ（ワーカー・PR 監視・並列レーン・外部受付箱）の新規機能増築は、本設計の中核が 1 周通るまで凍結します。

---

## 1. 背景と目的

Software Garden が作りたいものは、**garden に入れたものを確率論的な試行錯誤から決定論的な仕組みへ沈殿させ、自己改善し続ける仕組み**です。

3 層の役割と資産の帰属は次のとおりです。

| 層 | 役割 | 新たに拡張するときに使い回せるか |
| --- | --- | --- |
| **ナーサリー（このリポジトリ）** | 思想・設計論・使いまわせる共通基盤 | **使い回せる（唯一の恒久資産）** |
| **コントロールプレーン** | 設定されるガーデン群に合わせてナーサリーから都度仕立てられ、思想をガーデンへ伝える仲介・運用層 | 使い回さない（対象群ごとに新しく仕立てる） |
| **ガーデン** | 実際に育っていく対象プロダクト | 使い回さない（個別に育つ） |

運用で出た問題は 3 層すべての適切な場所へ反映します。そして、コントロールプレーンやガーデンで効力を実証できた汎用知見は、次の拡張で再利用できるよう **必ずナーサリーへ還流（昇格）** させます。

### 本設計の 3 つの柱

1. **Part A（核と実行アダプタの境界固定）**: ナーサリー内部のモジュール依存方向を「実行アダプタ → 核」の一方向に機械強制し、AI 基盤やホスティング環境が変わっても資産本体が腐らない構造を固定する（[samwise の台帳](../samwise/ledger.md) の `module-direction` を `pass` にする）。
2. **Part B（Issue → 決定論的仕様への沈殿）**: 日常の Issue 駆動（Delta）の軽快さを保ったまま、実装 PR の出口で完了条件を「実行可能なテスト／チェック」と「現在仕様（living spec）の差分」（State）へ沈殿させる契約を整える。
3. **Part C（自己改善ループと過去事例リプレイ検証）**: 失敗・ガード違反・レビュー指摘・人の手修正から教訓レコードを自動蓄積し、4 段階沈殿ラダーに沿って決定論化 PR を提案し、**過去事例リプレイ検証ゲート**を通過したものだけを人が承認・3 層へ還流する最小パイプラインを通す。

### 範囲外

- 自己改善 PR の自動マージ（すべての改善 PR・ナーサリー還元 PR の最終承認とマージは人が行う）。
- 実行アダプタ（`worker.py`・`pr_watch.py`・`loops.py`・`intake.py`）の別リポジトリ分離や大規模書き直し（まずは同一リポジトリ内の依存方向ルールで境界を守る）。
- 既存の 9 安全不変条件（[formal-verify-garden-engine](../../.agents/skills/formal-verify-garden-engine/SKILL.md)）の緩和。

---

## 2. 全体像

```mermaid
flowchart TD
    subgraph Nursery["ナーサリー（唯一の恒久資産）"]
        subgraph Core["腐らない核（Core Asset）"]
            DEF["定義・仕様・Trust Anchor<br/>definition / spec / spec_diff / layout"]
            VER["検証・ガード・実行エンジン<br/>checks / guard / engine / artifacts / publish"]
            IMP["自己改善・沈殿エンジン（新設）<br/>lessons / replay / issue_criteria"]
            KNW["思想・ADR・テンプレート・ハーネス知見<br/>docs/adr / templates / harnesses / skills"]
        end
        subgraph Adapters["差し替え可能な実行アダプタ（Execution Adapters）"]
            GH["GitHub / ハブ / ワーカー / PR 監視 / 運用ループ<br/>hub / worker / pr_watch / loops / schedule_* / intake"]
        end
        Adapters -->|"一方向のみ許可"| Core
    end

    subgraph Runtime["運用（コントロールプレーン × ガーデン群）"]
        IS["Issue（変更仕様・Delta）"] --> PR["実装 PR<br/>テスト・チェック＋living spec 差分（State）"]
        PR --> SIG["自動観測シグナル<br/>失敗・ガード違反・レビュー指摘・人の手修正"]
        SIG --> LES["教訓レコード自動蓄積<br/>(garden-lesson/1)"]
        LES -->|"同種複数回 / 重大"| PROP["決定論化 PR 候補<br/>(4 段階沈殿ラダー上位へ)"]
        PROP --> REP["過去事例リプレイ検証ゲート<br/>失敗検出 100% ＆ 正常誤検知 0%"]
        REP -->|"証拠付き PR（人が承認）"| TGT["ガーデン / コントロールプレーンへ反映"]
        TGT -->|"複数ガーデン共通 / 一般化可能"| KNW
    end
```

---

## 3. Part A：核と実行アダプタのモジュール依存境界（`module-direction`）

### 3.1 モジュール層分類

`src/garden/` 配下の全モジュールを次の 5 層に分類し、**上位層 → 下位層（および同層内）のみ**の import を許可します。下位層から上位層への import は禁止します。部品だけは、どの層からも（ほかの部品からも）import できません。登録簿の `garden.control.parts` が、設定で選ばれた部品だけを読み込みます（[ADR-0002](../adr/0002-control-as-base-and-parts.md)）。

| 層（下から上） | 役割 | 所属モジュール |
| --- | --- | --- |
| **0. Foundation** | 外部環境に依存しない純粋ユーティリティ | `garden`, `garden.core`, `garden.core.fs_utils`, `garden.core.git_utils`, `garden.core.repo_identity`, `garden.core.process_utils`, `garden.core.env_sanitize`, `garden.core.resources`, `garden.core.proposal`, `garden.core.feedback` |
| **1. Core Asset（腐らない核）** | 定義・仕様・Trust Anchor・ガード・チェック・エンジン・成果物・テンプレート・自己改善コア | `garden.core.definition`, `garden.core.layout`, `garden.core.spec`, `garden.core.spec_diff`, `garden.core.guard`, `garden.core.checks`, `garden.core.harness`, `garden.core.issue_criteria`, `garden.core.artifacts`, `garden.core.templates`, `garden.core.adapters`, `garden.core.adapters.base`, `garden.core.adapters.command`, `garden.core.adapters.fallback`, `garden.core.adapters.mock`, `garden.core.adapters.providers`, `garden.core.plan_core`, `garden.core.engine`, `garden.core.partial_work`, `garden.core.publish`, `garden.core.lessons`, `garden.core.replay`, `garden.core.harness_setup` |
| **2. Execution Adapters（実行アダプタ）** | GitHub API・コントロールプレーン・ワーカー・PR 監視・並列計画・運用ループ・外部受付箱・状態ストア | `garden.control`, `garden.control.catalog`, `garden.control.issues`, `garden.control.report`, `garden.control.planner`, `garden.control.release_gate`, `garden.control.hub`, `garden.control.hub_watch`, `garden.control.wake`, `garden.control.state_store`, `garden.control.partial_work_store`, `garden.control.work`, `garden.control.pr_watch`, `garden.control.worker`, `garden.control.worker_state`, `garden.control.loops`, `garden.control.loop_schedulers`, `garden.control.change_regions`, `garden.control.schedule`, `garden.control.schedule_analysis`, `garden.control.schedule_estimates`, `garden.control.schedule_inputs`, `garden.control.schedule_lanes`, `garden.control.intake`, `garden.control.handoff`, `garden.control.handoff.github_issue`, `garden.control.proposal_store`, `garden.control.proposal_store_sync`, `garden.control.doctor`, `garden.control.health`, `garden.control.fleet`, `garden.control.metrics`, `garden.control.work_metrics`, `garden.control.parts` |
| **3. Parts（部品）** | 設定で選ぶ機能 | `garden.control.parts.hooks` |
| **4. Entrypoint** | CLI 統合エントリポイント | `garden.cli`, `garden.cli_parser`, `garden.__main__` |

### 3.2 現状の逆流（違反）と段階的な解消方針

`b8a1b0b` 時点の静的 import 解析では、**Core 層の大部分（`definition`, `spec`, `guard`, `checks`, `harness`, `templates`, `adapters.*`, `issue_criteria`）はすでに Execution Adapters への依存がゼロ**です。一方、次の限られた箇所にだけ逆流が存在します。

| 現状の逆流 | 原因 | 解消方針 |
| --- | --- | --- |
| `engine` / `spec_diff` → `hub` | `resolve_garden_layout` のみを `hub.py` から参照している | `resolve_garden_layout`（外部/In-repo のパス解決のみ）を `garden.layout`（Core 層）へ切り出し、`hub.py` は再エクスポートする |
| `engine` / `planner` / `publish` → `issues` / `report` | GitHub Issue 取得・マーカー照合・PR 反映のヘルパーを直接呼んでいる | 段階 1 では明示的な許可リスト（`ALLOWED_LEGACY_CORE_EDGES`、理由コメント付き）として凍結し、新規逆流の増加を即座に禁止する。段階 2 以降でコールバック／プロトコル注入へ寄せて空にする |
| `release_gate` → `doctor` | 公開ゲートが診断関数を直接呼んでいる | 同上（許可リストで新規増加を止め、将来コア診断へ分離する） |

### 3.3 `scripts/check_repo_invariants.py` への強制実装

[docs/samwise/ledger.md](../samwise/ledger.md) の `module-direction` 行の検証条件に一致するよう、[scripts/check_repo_invariants.py](../../scripts/check_repo_invariants.py) に `check_module_direction()` を追加します。

- `src/garden/**/*.py` を AST で走査し、`garden.*` へのすべての `import` / `from ... import` を抽出する。
- **未分類モジュールエラー**: `src/garden/` に新しい `.py` ファイルを追加したのに層分類表に登録されていない場合もエラーにし、分類漏れを防ぐ。
- **逆方向依存エラー**: `Foundation → Core/Adapter/Entrypoint`、`Core → Adapter/Entrypoint`、`Adapter → Entrypoint` を違反として検出し、具体的な違反ファイル・行番号・解消ガイドを出力する（`ALLOWED_LEGACY_CORE_EDGES` に明記された既存エッジのみ一時許容し、解消後にリストから消す）。
- 実装後、[docs/samwise/ledger.md](../samwise/ledger.md) の `module-direction` 行の `check` コマンドを実行して `pass` を確認し、台帳を更新する。

---

## 4. Part B：Issue（Delta）→ 決定論的仕様（State）への沈殿契約

日常の仕様駆動では、人が Issue に仕様と完了条件を書く軽快さ（[.github/ISSUE_TEMPLATE/worker-task.md](../../.github/ISSUE_TEMPLATE/worker-task.md)）を維持します。そのうえで、**Issue に書かれた一時的な差分（Delta）が、PR マージを通じて Git 上の決定論的な検証・仕様（State）へ沈殿する**ように契約を拡張します。

### 4.1 完了条件ごとの検証マッピング（`CriterionReport` の拡張）

[src/garden/core/issue_criteria.py](../../src/garden/core/issue_criteria.py) と [src/garden/core/adapters/base.py](../../src/garden/core/adapters/base.py) の `CriterionReport` は、`criterion` / `confirmed` / `evidence` に加えて、省略できる `verification_kind` と `verification_ref`（既定はどちらも空文字）を持ちます。この 2 つは、後方互換を保ったまま Phase 2 で追加しました。

```json
{
  "criterion": "不正な入力を拒否する",
  "confirmed": true,
  "verification_kind": "test",
  "verification_ref": "tests/test_example.py::TestParser::test_rejects_invalid_input",
  "evidence": "python3 -m unittest tests/test_example.py -v で passed (1 test)"
}
```

| フィールド | 値 | 意味 |
| --- | --- | --- |
| `verification_kind` | `"test"` \| `"check"` \| `"command"` \| `"manual"` \| `""`（省略可） | 完了条件をどの手段で確かめたか。`manual` は Issue で「（人が確認）」と明記された条件に限る |
| `verification_ref` | テスト識別子・チェック名・コマンド文字列（省略可） | 次回以降の回帰ゲートとして追跡できる具体参照 |

- 既存の `CriterionReport`（`verification_kind` / `verification_ref` なし）はそのまま受理し、PR 本文の表では `verification_kind` が空の行を「未分類（自己申告）」として明示する。
- **決定論的判定の原則は変えない**: `issue_criteria.py` の自己申告は引き続き `verdict`（合否）を直接変えず、PR レビュー時に人が「各完了条件が本当に決定論的テスト・チェックへ沈殿しているか」を一目で確かめる根拠として使う。

### 4.2 `skills/garden-flow/SKILL.md` への沈殿指針追加

[skills/garden-flow/SKILL.md](../../skills/garden-flow/SKILL.md) の §3（実装と自己検証）および §4（セルフレビュー）に次を明記します。

1. Issue の「完了条件 / 受け入れ条件」のうち機械検証できるものは、可能な限り**決定論的なテストまたはチェック**としてコード化し、`verification_kind` と `verification_ref` に紐づける。
2. 変更によって対象リポジトリの公開契約や不変条件が更新される場合で、`allowed_paths` に対象の仕様書・ドキュメントが含まれているなら、現在仕様（living spec）の更新案も同じ PR に含める（`forbidden_paths` に含まれる承認済み仕様書には触れず、PR 要約に「仕様書更新の提案」として記載する）。

---

## 5. Part C：自己改善ループと過去事例リプレイ検証

### 5.1 4 段階の沈殿ラダー

運用で起きた失敗・ガード違反・レビュー指摘・人の手修正は、次の 4 段階ラダーの**一段でも上（より決定論的）の層へ押し上げる**ことを自己改善の目標にします。

| 段 | 名称 | 具体例 |
| --- | --- | --- |
| **Level 1** | **構造・型** | 型定義・API 設計・単一ヘルパー化で誤り自体を書けなくする |
| **Level 2** | **静的・形式検証** | `scripts/check_repo_invariants.py` の AST/シグネチャ検査、型検査、有界全状態探索（`verify_invariants.py`） |
| **Level 3** | **実行時チェック・ガード＋再現ケース** | 単体/結合テスト、対象固有チェック（`[checks.*]`）、`guard.py`、失敗再現フィクスチャ |
| **Level 4** | **スキル・手順** | まだ機械化できない判断だけを `SKILL.md` や `AGENTS.md` に残す（将来の Level 3〜1 昇格候補） |

### 5.2 教訓レコード（`garden-lesson/1`）と自動収集

手動の `garden feedback` だけに頼らず、既存データから **教訓レコード（Lesson Record）** を自動生成・蓄積します。

- **置き場所**:
  - In-repo モード: `.garden/lessons/<lesson-id>.json`
  - External モード（コントロールプレーン）: `gardens/<repo-id>/lessons/<lesson-id>.json`（または状態ストアの `lessons` 区画）
- **収集ソース（決定論的抽出）**:
  1. `run.json` の非合格終了（`UNSATISFIED` / `INCONCLUSIVE` / `NEEDS_HUMAN`）、事後ガード違反（`guard.violations`）、`retries_used > 0` からの自動抽出。
  2. （未実装）`garden pr-watch` が処理した PR のレビュー指摘（信頼レビュアー・CodeRabbit・Codex）および、ワーカー PR に対して**人が手で追加した修正コミット**（ボット以外の author によるコミット）の差分要約。
  3. 既存の介入レコード（`.garden/interventions/*.json`）。
- **最小スキーマ（`schema: "garden-lesson/1"`）**:

```json
{
  "schema": "garden-lesson/1",
  "lesson_id": "L-20261225-a1b2c3d4",
  "created_at": "2026-12-25T06:00:00Z",
  "repo_id": "hiraoku-software-garden",
  "source": "run_failure",
  "signal_fingerprint": "guard:forbidden_path:.garden/garden.toml",
  "severity": "high",
  "target_commit": "b8a1b0b...",
  "pr_number": 100,
  "run_id": "20261225T000209Z-31f6a8a3",
  "current_ladder_level": 4,
  "target_ladder_level": 2,
  "summary": "要約（秘密情報・個人情報を含めない）",
  "reproduction": {
    "kind": "git_commit",
    "bad_ref": "<失敗を再現するコミット SHA またはフィクスチャパス>",
    "good_ref": "<修正後の正常コミット SHA またはフィクスチャパス>",
    "check_command": ["python3", "scripts/check_repo_invariants.py"]
  },
  "status": "open",
  "promotion": {
    "target_layer": "garden",
    "pr_url": null
  }
}
```

- **ノイズ抑制ルール（決定論的）**:
  - 同じ `(repo_id, signal_fingerprint)` の重複発生は新規レコードを乱立させず、既存レコードの `occurrences`（発生回数）と `recent_refs` を更新する。
  - **昇格候補の条件**: 次のいずれかを満たす `open` レコードだけを改善候補として抽出する。
    1. `occurrences >= 2`（同種パターンが 2 回以上再発した）
    2. `severity == "high"`（安全境界違反・データ破損・認証漏れ等の重大事象）
    3. 人が明示的に `garden lesson promote <lesson-id>` で指定した

### 5.3 過去事例リプレイ検証ゲート（`garden replay`）

AI が提案する決定論的チェック・AST ルール・ガード・テストが「形だけのチェック」や「過剰な誤検知」にならないよう、決定論的な **過去事例リプレイ検証（Retrospective Gate）** を通します。

- **入力（リプレイ仕様 JSON または CLI 引数）**:
  - `check_command`: 新しく追加・強化した決定論的チェックのコマンド配列（例：`["python3", "scripts/check_repo_invariants.py"]` や特定のテストコマンド）
  - `fail_cases`: 検出・阻止すべき過去事例（最低 1 件必須）。各ケースは「隔離 worktree でチェックアウトする過去コミット SHA」または「フィクスチャディレクトリ／パッチ適用」で指定する
  - `pass_cases`: 誤検知してはならない正常事例（最低 1 件必須。通常は現行の承認ブランチ `HEAD` および過去の正常コミット群）
- **実行方式（決定論的・隔離）**:
  - 既存の `git worktree` 隔離と `env_sanitize.py` の環境変数許可リストを再利用し、対象リポジトリの作業ツリーを汚さずに各ケースを実行する。
  - **「新ルールだけを持ち込んで過去コードを検査する」**: 過去の `bad_ref` には新しいチェックコード自体が存在しないため、リプレイランナーは現在のブランチ（提案 PR 側）の指定検査ファイル／テスト群を隔離オーバーレイまたは明示パスで実行し、過去の対象コードに対して評価する。
- **合格条件（すべて満たしたときのみ `passed`）**:
  1. すべての `fail_cases` で `check_command` が **非ゼロ終了（かつ `inconclusive_exit_codes` 以外）** すること（＝過去の失敗を確実に検出できる）。
  2. すべての `pass_cases` で `check_command` が **終了コード 0** であること（＝既存の正常コードを誤検知しない）。
  3. タイムアウトや環境不備があれば `INCONCLUSIVE` とし、決して `passed` にしない。
- **証拠出力（`replay-evidence.json`）**:
  - 実行したコマンド、各 `fail_cases` / `pass_cases` の SHA・終了コード・標準エラー抜粋・所要時間、最終判定（`passed` / `failed` / `inconclusive`）を JSON で出力し、改善 PR の本文および Artifacts へ添付する。

### 5.4 3 層還流とナーサリー昇格基準

1. **一次反映（ガーデンまたはコントロールプレーン）**:
   - まずは問題が起きた対象（ガーデン固有のコード／テスト、またはコントロールプレーン側の対象固有ハーネス・設定）へ、リプレイ検証つきの決定論化 PR を提案し、人が承認してマージする。
2. **ナーサリー昇格（唯一の資産への還流）**:
   - 次のいずれかを満たした教訓・決定論化ルールだけを、ナーサリー（`hiraoku-software-garden`）への還元候補としてマークする（`promotion.target_layer = "nursery"`）：
     - **複数ガーデン共通**: 2 つ以上の異なるガーデンで同一または同種の `signal_fingerprint` が観測され、一次反映で効力が実証されている。
     - **共通基盤・思想への一般化**: テンプレート（`cli` / `web-frontend` / `http-api` / `library`）、共通の開発ハーネス、またはナーサリーの核エンジン・安全不変条件の弱点に起因している。
   - ナーサリーへの還元 PR も、既存の `garden template-gate`・`scripts/check_repo_invariants.py`・`verify_invariants.py` および過去事例リプレイ検証を通過したうえで人が承認・マージする。
3. **運用ループとの接続**:
   - [運用ループ設計書 §8](operation-loops.md#8-ほかの運用ループ) の週次点検（`run = "prompt"`）は、直近の `lessons/` を集計して「昇格候補の教訓一覧・推奨ラダー段・対象層（ガーデン／コントロールプレーン／ナーサリー）」を人へレポートする読み取り専用の入り口としてそのまま接続する。

### 5.5 剪定と引き算（資産の圧縮と実行アダプタの薄化）

チェックやスキルを足し続けるだけでは、遅いテスト・重複ルール・肥大化した配管が溜まり、資産の純度が落ちます。自己改善ループには「増やす」だけでなく**「圧縮して減らす（剪定・引き算）」**も組み込みます。

- **資産の剪定（上位ラダーへの圧縮）**:
  - Level 4（スキル・手順）や Level 3（重い実行時テスト）で増えた対策を、定期的に Level 2（静的・形式検証）や Level 1（構造・型）へ統合・圧縮できないか見直す。
  - **削除してよい条件**: 上位ラダーのルールが `garden replay`（過去の `fail_cases` 全件検出・`pass_cases` 誤検知ゼロ）を引き続き通過すると機械的に証明できた場合に限り、重複する下位のルール・手順・冗長なテストを削除して資産を薄く強く保つ。
- **実行アダプタの引き算（配管の薄化・廃止）**:
  - 核と実行アダプタの依存境界（Part A）を維持することで、将来 GitHub やエージェント実行基盤側が PR 監視・並列実行・スケジューリング等を標準で十分に担えるようになった時点で、核を壊さずに該当の実行アダプタ（`pr_watch.py`・`schedule_*.py` 等）を薄い橋渡しへ置き換え、あるいは削除できるようにする。
  - **置き換え・削除してよい条件**: 既存の 9 安全不変条件（Trust Anchor・事後ガード・自動マージ禁止・権限再照合等）が新しい基盤または薄い橋渡しでも維持されることを回帰テスト・形式検証で確認してから行う。
  - 週次点検（`run = "prompt"`）では、新規の決定論化候補とあわせて「上位ラダーへ圧縮できる既存ルール」「使われておらず削除可能な実行アダプタ・オプション」も人へ提案する。

---

## 6. 安全不変条件

本設計の実装にあたり、既存の 9 安全不変条件を維持したうえで次の 4 点を回帰テストおよび静的検査で固定します。

1. **`INV-MODULE-DIRECTION`**: 核（Core）および Foundation のモジュールが、許可リスト外で Execution Adapters / Entrypoint を import しないこと（`scripts/check_repo_invariants.py` で CI 強制）。
2. **`INV-CRITERIA-NON-AUTHORITATIVE`**: Issue 完了条件の自己申告（`verification_kind` / `verification_ref` を含む）が `engine.py` の `verdict` を単独で `SATISFIED` へ引き上げないこと。
3. **`INV-REPLAY-GATE-SOUNDNESS`**: `fail_cases` が空、`pass_cases` が空、いずれかの `fail_cases` が終了コード 0（見逃し）、いずれかの `pass_cases` が非ゼロ（誤検知）、または環境不備（`inconclusive`）の場合、`replay` ゲートは決して `passed` を返さないこと。
4. **`INV-SELF-IMPROVEMENT-HUMAN-APPROVAL`**: 教訓収集・改善提案・リプレイ検証のいずれも、承認ブランチや Trust Anchor の自動書き換え・自動マージを行わないこと。

---

## 7. 段階的実装プラン（Claude Code 向け Issue 分割案）

各 Phase は独立した 1 PR で完結し、既存の単体・結合テストと形式検証を壊さずに進められる粒度に切っています。

### Phase 1: `module-direction` の導入と `garden.layout` 切り出し（Part A）
- **対象ファイル**:
  - 新設: `src/garden/layout.py`（`hub.py` から `resolve_garden_layout` 等のパス解決のみを移動し、`hub.py` からは後方互換のため再エクスポート）
  - 変更: `src/garden/engine.py`, `src/garden/spec_diff.py`, `src/garden/hub.py`, `scripts/check_repo_invariants.py`, `docs/samwise/ledger.md`
  - テスト: `tests/test_repo_invariants.py`（既存または新設）
- **やること**:
  1. `resolve_garden_layout` を `src/garden/layout.py` へ切り出し、`engine.py` / `spec_diff.py` の `garden.hub` 依存を除去する。
  2. `scripts/check_repo_invariants.py` に `check_module_direction()` を追加し、§3.1 の 4 層分類と禁止方向・未分類モジュール検出を実装する（残る既存逆流は `ALLOWED_LEGACY_CORE_EDGES` に最小限で明記）。
  3. `docs/samwise/ledger.md` の `module-direction` チェックを実行して `pass` を確認し、台帳を更新する。
- **完了条件**:
  - `python3 scripts/check_repo_invariants.py` が終了コード 0 で通る。
  - 核モジュールから `garden.worker` を import する一時テスト（またはフィクスチャ）で `check_module_direction()` が確実に失敗することを単体テストで検証する。
  - `python3 -m unittest test_garden.py`、`python3 -m unittest discover -s tests`、`python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py` がすべて通る。
- **範囲外**: `worker.py` や `pr_watch.py` の大規模ファイル分割、`engine` → `issues`/`report` の完全分離（別 Phase で実施）。

### Phase 2: Issue 完了条件の検証マッピング拡張（Part B）
- **対象ファイル**:
  - 変更: `src/garden/adapters/base.py`, `src/garden/adapters/providers.py`, `src/garden/issue_criteria.py`, `src/garden/artifacts.py`, `src/garden/report.py`, `skills/garden-flow/SKILL.md`
  - テスト: `tests/test_issue_criteria.py`
- **やること**:
  1. `CriterionReport` に任意フィールド `verification_kind` と `verification_ref` を追加する（未指定時の後方互換を維持）。
  2. PR 本文の受け入れ条件表に検証手段・参照を表示し、未指定時は「自己申告（検証参照なし）」と分かるようにする。
  3. `skills/garden-flow/SKILL.md` に、完了条件の決定論的テスト化・living spec 差分同梱の指針を追記する。
- **完了条件**:
  - `tests/test_issue_criteria.py` で新旧フォーマット双方のパース・レンダリングと、`INV-CRITERIA-NON-AUTHORITATIVE`（自己申告が `verdict` を変えないこと）を確認する。
  - 既存テスト・形式検証・`check_repo_invariants.py` がすべて通る。
- **範囲外**: `verdict` 判定ロジックの変更。

### Phase 3: 教訓レコード（`garden-lesson/1`）の自動収集と一覧・昇格候補抽出（Part C 前半）
- **対象ファイル**:
  - 新設: `src/garden/lessons.py`
  - 変更: `src/garden/cli.py`（`garden lesson collect|list|candidates|promote` サブコマンド追加）
  - テスト: `tests/test_lessons.py`
- **やること**:
  1. `run.json`（失敗・`INCONCLUSIVE`・ガード違反・リトライ）および `.garden/interventions/*.json` から `garden-lesson/1` を決定論的に抽出・重複統合（`signal_fingerprint` による `occurrences` 加算）する `garden lesson collect` を実装する。
  2. `occurrences >= 2` または `severity == "high"` の昇格候補を抽出する `garden lesson candidates`（JSON / Markdown 出力）を実装する。
  3. 秘密情報・未信頼文字列のサニタイズと、原子的 0600 書込（`garden.fs_utils.atomic_write_private_bytes`）を徹底する。
- **完了条件**:
  - 1 回だけの失敗は候補に出ず、同種 2 回目または `severity="high"` で候補に昇格することを `tests/test_lessons.py` で実証する。
  - `src/garden/lessons.py` が Core 層に属し、`check_module_direction()` を通過すること。
- **範囲外**: PR レビューコメント・人手修正コミットの GitHub API 収集（Phase 4 以降で実行アダプタ側から `lessons.py` へ入力を渡す形で接続する）。

### Phase 4: 過去事例リプレイ検証ゲート（`garden replay`）の実装と 1 周実証（Part C 後半）
- **対象ファイル**:
  - 新設: `src/garden/replay.py`
  - 変更: `src/garden/cli.py`（`garden replay` サブコマンド追加）、`docs/evolution/current-mvp.md`、`docs/evolution/roadmap.md`
  - テスト: `tests/test_replay.py`
- **やること**:
  1. 隔離 worktree 上で `fail_cases`（全件非ゼロ終了）と `pass_cases`（全件終了コード 0）を評価し、`replay-evidence.json` を出力する `garden replay` を実装する。
  2. `INV-REPLAY-GATE-SOUNDNESS`（空ケース・見逃し・誤検知・`inconclusive` で決して `passed` にしない）を単体・結合テストで検証する。
  3. ナーサリー自身のリポジトリで、実際の過去バグ修正（または意図的に用意した最小フィクスチャ）に対して `lesson collect` → `lesson candidates` → `replay` を 1 周実行し、証拠を記録する。
- **完了条件**:
  - `tests/test_replay.py` で `passed` / `failed`（見逃し・誤検知）/ `inconclusive` の全分岐を検証し、既存の全テスト・形式検証・`check_repo_invariants.py` が通る。
  - `src/garden/replay.py` が Core 層に属し、`check_module_direction()` を通過すること。
- **範囲外**: 改善 PR の自動作成・自動マージ（まず決定論的ゲートと証拠生成を完成させてから、運用ループ §8 の週次点検やワーカーと接続する）。

---

[ADR-0001](../adr/0001-nursery-as-core-asset-and-self-improvement.md) · [ドキュメント案内](../README.md) · [ソフトウェアガーデンの思想](../philosophy.md) · [samwise の台帳](../samwise/ledger.md) · [運用ループ設計書](operation-loops.md) · [用語集](../../GLOSSARY.md)
