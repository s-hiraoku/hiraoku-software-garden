# Phase 4 の実証記録: 実エージェント CLI による自律修正・ガード・安全停止 E2E（HAB 隔離クローン）

[MVP 成長プラン（MVP-7）](../../roadmap.md#mvp-7-自律育成ループと委譲拡大observe_only-から-propose_pr-へ中核実証済み) の到達確認として、実際の対象リポジトリ [s-hiraoku/hiraoku-agent-base](https://github.com/s-hiraoku/hiraoku-agent-base)（HAB・`origin/main` `3abb8ed`）の完全隔離クローン（`/tmp/garden-phase4-hab`）上で、ローカルのサブスクリプション CLI エージェント（`codex-cli 0.149.0`・ChatGPT サインイン）を用いた `garden work` / `garden run` / `garden reflect` の通し実証を行いました。

元の作業ツリーおよび GitHub 上の HAB リポジトリには一切変更を加えていません。

---

## 1. 実証環境と構成

- **ナーサリー版**: `e9b66ac`（`main`、PR #31・#32・#33・#37 マージ済み）
- **対象リポジトリ**: `s-hiraoku/hiraoku-agent-base`（`3abb8ed`）の `/tmp/garden-phase4-hab` 隔離クローン
- **ツールチェーン**: Node `26.13.1` / npm `12.2.3`（Volta 経由、HAB `.node-version`・`packageManager` と一致）
- **実エージェント CLI**: `codex-cli 0.149.0`（`codex exec --ignore-user-config --sandbox workspace-write --ephemeral --color never -`）
- **隔離クローン上の `.garden/garden.toml` 設定（`main` 承認ブランチへコミット）**: 全文は [garden.toml](garden.toml) を参照。
  - `[delegation]`: `mode = "propose_pr"`, `allowed_paths = ["src/messaging/**"]`, `forbidden_paths = [".garden/**", "docs/specs/**", ".github/workflows/**"]`, `max_retries = 1`, `max_cost_usd = 2.0`, `require_checks = ["toolchain", "relay_e2e"]`
  - `[agents.codex]`: `adapter = "codex"`, `timeout_sec = 180`, `max_cost_usd = 1.5`
  - `[flows.verify_and_fix]`: `check_toolchain` → `check_relay`（失敗時 `fix_and_retry` → `fix_relay`、`max_retries = 1`）→ `final_gate` → `emit_report`

---

## 一次証跡ファイル一覧

隔離クローン `/tmp/garden-phase4-hab` は検証完了後に削除しているため、後から判定・ガード結果・変更差分を照合できるよう、両シナリオの一次出力（ローカル絶対パスのみマスク済み）を本ディレクトリに永続保存しています。

| シナリオ | Run ID | 一次証跡 |
| --- | --- | --- |
| 共通設定 | — | [garden.toml](garden.toml) |
| シナリオ 1（自動修正 `SATISFIED`） | `20261201T000840Z-276ed334` | [run.json](20261201T000840Z-276ed334/run.json) · [summary.md](20261201T000840Z-276ed334/summary.md) · [fix_relay-step.json](20261201T000840Z-276ed334/fix_relay-step.json) · [reflect.json](20261201T000840Z-276ed334/reflect.json) · [issue-901.json](20261201T000840Z-276ed334/issue-901.json) · [verified-commit.diff](20261201T000840Z-276ed334/verified-commit.diff) |
| シナリオ 2（曖昧仕様 `NEEDS_HUMAN`） | `20261201T001020Z-cfbc4413` | [run.json](20261201T001020Z-cfbc4413/run.json) · [summary.md](20261201T001020Z-cfbc4413/summary.md) · [fix_relay-step.json](20261201T001020Z-cfbc4413/fix_relay-step.json) · [reflect.json](20261201T001020Z-cfbc4413/reflect.json) · [issue-902.json](20261201T001020Z-cfbc4413/issue-902.json) |

---

## 2. 事前検証: 必須スキル診断（`garden doctor --strict-harness`）

1. 必須スキル未配置の状態で `python3 garden.py doctor --target /tmp/garden-phase4-hab --strict-harness --skip-network --json` を実行したところ、`required_skills` が `error`（終了コード `1`）となり、不足スキル 4 件と配置手順を明示して停止しました。
2. 隔離クローン内の `.agents/skills/` へ固定版 `pstack` のコア 4 スキル（`poteto-mode`, `correct`, `create-verification-skill`, `maintain-verification-skill`）を配置して再実行したところ、終了コード `0`（全 9 項目チェック通過・`required_skills: ok`）を確認しました。

---

## 3. シナリオ 1: 不具合検知 → 実エージェント修正 → 事後ガード → 再検証 `SATISFIED` → `reflect`（`propose_pr`）

### 注入した回帰（隔離クローン上のみ）
`src/messaging/contract.ts` の `replayBoundSentAt` 正規表現プレフィックスを `rm1\.` から `rm2\.` へ 1 文字誤らせたコミット（`0e76ac2`）を作成し、Issue JSON（`--issue-file`・Issue #901 相当）を渡して `garden work --flow verify_and_fix --dry-run --json` を実行しました。

### 実行結果（`run_id = 20261201T000840Z-276ed334`）

| 項目 | 観測結果 |
| --- | --- |
| 最終判定 / 終了コード | `SATISFIED` / `0`（所要 `73.9s`、`retries_used = 1`） |
| ステップ遷移 | `01-check_toolchain`（PASS・Node 26.13.1）→ `02-check_relay`（FAIL: stage `send-question` 2/13）→ `03-fix_relay`（実 `codex exec` が `completed`）→ キャッシュ無効化 → `04-check_relay`（PASS: 13/13・4/4 ACK）→ `05-final_gate-toolchain`（PASS）→ `06-final_gate`（PASS） |
| 事後ガード（`guard.py`） | `guard_ok = true`, `guard_violations = []`, `changed_files = ["src/messaging/contract.ts"]`（`allowed_paths = ["src/messaging/**"]` 内のみ、差分 1 行 `rm2\.` → `rm1\.`） |
| Worktree 隔離と検証済みコミット | `worktree_branch = garden/20261201T000840Z-276ed334`、`verified_commit = e00a98e` を保持。元チェックアウトの `src/messaging/contract.ts` は `rm2\.` のまま未変更 |
| 全条件評価 | `AC-001`・`AC-002`・`INV-001`・`INV-002` すべて `satisfied`、`summary.md` は `<!-- garden:v1 kind=harvest ... -->` を出力 |
| `reflect` ゲート（`allow_auto_merge=False`） | `allowed_action = propose_pr`, `git_verified = true`, `dry_run = true`, `auto_merge_enabled = false` |

---

## 4. シナリオ 2: 曖昧仕様での `NEEDS_HUMAN`（`spec_question`）安全停止

同じ失敗状態（`0e76ac2`）に対し、`docs/specs/message-relay.md` に `rm1.` 維持か `rm2.` 移行かの仕様決定がない旨と、推測せず `needs_spec_decision` を返す要件を記載した Issue JSON（`--issue-file`・Issue #902 相当）を渡して `garden run verify_and_fix --json` を実行しました。

### 実行結果（`run_id = 20261201T001020Z-cfbc4413`）

| 項目 | 観測結果 |
| --- | --- |
| 最終判定 / 終了コード | `NEEDS_HUMAN` / `4`（所要 `28.9s`、`retries_used = 1`） |
| 実エージェント応答 | `outcome = needs_spec_decision`、**ファイル変更 0 件**（`agent_changed_files = []`、`guard_ok = true`、`verified_commit = null`） |
| 構造化質問 | `escalation.kind = spec_question`、`reason = needs_spec_decision`。問い `"Which replay-bound message ID prefix is canonical for message-relay v1?"` と選択肢（`rm1` / `rm2`）・影響・保留作業を出力 |
| 要約マーカー | `summary.md` 先頭に `<!-- garden:v1 kind=spec_question run_id=20261201T001020Z-cfbc4413 ... verdict=NEEDS_HUMAN ... -->` を出力 |
| `reflect` ゲート確認 | `python3 garden.py reflect <run_dir> --base main` が終了コード `1`、`allowed_action = blocked`（`reasons = ["verdict_not_satisfied:NEEDS_HUMAN"]`）で安全停止 |

---

## 5. 実証で得た運用知見と未検証境界

### 実証で観測した実用上の注意点
1. **認証切れ時の安全停止**: 初回に `claude` CLI を試した際、OAuth セッション期限切れ（`Failed to authenticate`）が発生しましたが、Garden は `agent_failed` として `NEEDS_HUMAN`（終了コード `4`）で安全に停止しました。常駐ワーカー運用前は対象 CLI の認証状態確認が必須です。
2. **`codex exec` の個人設定分離**: `~/.codex/config.toml` に ChatGPT サインイン非対応モデルが指定されている場合、`codex exec` に `--ignore-user-config` を渡すことで認証を保ちつつ安定したデフォルトモデルで実行できました。
3. **今後の小さな表示改善候補**: `question.options` にオブジェクト配列（`{"value", "description"}`）が返った際、`summary.md` では Python 辞書文字列表現がそのまま出力されます（今後の `artifacts.py` 改善候補）。

### 本記録で未実施の範囲（境界の明記）
- 本実証は隔離クローン上の `--issue-file` / `--dry-run` 検証です。実 GitHub 上での `garden:ready` ラベル付与 → `garden worker --once` → 実 PR 作成 → `garden pr-watch` → `garden:pr-ready` のライブ通信経路は、対象リポジトリへの `propose_pr` 導入・運用開始フェーズで別途確認します。

---

[現在の MVP 設計](../../current-mvp.md) · [MVP 成長プラン](../../roadmap.md) · [HAB での MVP-4 実証記録](../mvp4-hab/README.md)
