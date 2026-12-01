# Agent fix loop and post-agent guard

Agent fix loop and post-agent guard lets a flow invoke an external agent adapter (`mock`, `codex`, `claude`, `gemini`, `antigravity`, or `custom`) to fix a failing check inside an isolated worktree while deterministically enforcing path boundaries, cost caps, verified-commit retention, and spec-decision escalations.

## Sub-features

- `agent-fix-recovery` runs `fix_and_retry`, lets the adapter repair an allowed file (`src/**`), invalidates cached check results, commits verified edits onto `garden/<run_id>` (`run.verified_commit`), and passes the final gate (`SATISFIED`, exit `0`).
- `guard-blocks-forbidden` catches edits to forbidden/unapproved paths (such as `[spec].paths` entry `docs/specs/sample-cli.md`, `.garden/**`, or paths outside `allowed_paths`) via `git diff --no-renames -z <target_commit>` and halts with `NEEDS_HUMAN` (exit `4`).
- `agent-spec-question` transitions to `NEEDS_HUMAN` (exit `4`) with a `kind=spec_question` summary when the adapter returns `outcome: "needs_spec_decision"`.

## How to get to it (user POV)

- Run `python3 garden.py run verify_and_fix --target <repo> [--keep-worktree] [--json]` in a terminal.
- Inspect the resulting `run.json`, `summary.md`, and `steps/*-fix_unit/{request.json,response.json,step.json}`.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` has `verify_and_fix` wired to `scripts/mock_agent.py` with `mode = "propose_pr"` and `allowed_paths = ["src/**"]`).

- **Prove fix_and_retry recovery and verified commit.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py mutate set-app BROKEN` and `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature agent-fix-recovery --label agent-fix-ok -- run verify_and_fix --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `0`; top-level `"verdict": "SATISFIED"`, `run.retries_used == 1`, `run.verified_commit` is a non-null 40-char SHA on `run.worktree_branch` (`garden/<run_id>`), and the original `$GARDEN_VERIFY_DIR/sample-cli/src/app.txt` remains `BROKEN` (confirming worktree isolation).
- **Prove forbidden-path guard.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py mutate set-agent-mode tamper` and `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature guard-blocks-forbidden --label agent-guard-block -- run verify_and_fix --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `4`; top-level `"verdict": "NEEDS_HUMAN"` with `run.escalation.reason == "delegation_violation"`.
- **Prove spec-decision escalation.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py mutate set-agent-mode question` and `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature agent-spec-question --label agent-spec-question -- run verify_and_fix --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `4`; `run.escalation.reason == "needs_spec_decision"`; snapshot `run_dir` and verify `summary.md` starts with `<!-- garden:v1 kind=spec_question ` and contains `Keep latest or merge?`.

## Gotchas

- `guard.py` never trusts `response.json`'s `changed_files` list; even if the adapter reports `changed_files: []` or commits its edits, `git diff --name-only --no-renames -z <target_commit>` (plus untracked-file diff) still catches the violation.
- Write modes (`propose_pr`, `auto_merge`) require non-empty `allowed_paths` in `.garden/garden.toml`, while `observe_only` requires empty `allowed_paths = []`.
- Non-`mock` adapters (`codex`, `claude`, `gemini`, `antigravity`, `custom`) trigger an enforced preflight harness check (`required_skills` / `required_mcp`), halting with `INCONCLUSIVE` (`harness_requirements_missing`) if prerequisites are absent; adapters that do not report monetary cost (such as `gemini`) require `allow_unknown_cost = true` (and no `max_cost_usd` cap) or fail closed in `guard.py`.
- If `verify_and_fix` is run while `src/app.txt` is already `OK`, `s_unit` passes on the first try and `fix_unit` (`run_on_demand = true`) is never invoked. Always run `mutate set-app BROKEN` first.
