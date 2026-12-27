# Reflect gate, single-Issue work, and PR/worker automation

Reflect gate, single-Issue work, and PR/worker automation lets an operator evaluate Phase-6 PR reflection eligibility in dry-run mode (`garden reflect` without `--execute`), run the single-Issue orchestrator in offline dry-run mode (`garden work`), and verify upfront safety/validation boundaries for `garden pr-watch` and `garden worker`. While standalone `garden reflect --execute` can enable auto-merge when all policy preconditions hold (`allow_auto_merge=True` by default), `garden work`, `garden pr-watch`, and `garden worker` never enable auto-merge.

## Sub-features

- `reflect-gate-dry-run` blocks `observe_only` and non-`SATISFIED` runs (exit `1`) and approves verified `propose_pr` worktree commits with Git ancestry/diff verification (`git_verified: true`, exit `0`).
- `work-offline-dry-run` executes `garden work --issue-file <json> --flow verify_and_fix --dry-run --json` end-to-end through `run_flow` and `reflect` (with `allow_auto_merge=False`) without touching GitHub, and rejects invalid arguments upfront (`exit 2`).
- `automation-validation-and-boundaries` proves upfront option validation for `pr-watch` and `worker` (`exit 2`) and target remote rejection in `worker` (`status: "no_targets"`, `exit 1`) without calling `gh`.

## How to get to it (user POV)

- Run `python3 garden.py reflect <run-dir> [--base <branch>] [--execute]` in a terminal.
- Run `python3 garden.py work --target <repo> (--issue <N> | --issue-file <path>) [--flow <name>] [--agent <name>] [--base <branch>] [--approval-branch <branch>] [--no-watch] [--dry-run] [--force] [--no-issue-updates] [--json]` in a terminal.
- Run `python3 garden.py pr-watch <pr-number> --target <repo> [--flow <name>] [--agent <name>] [--approval-branch <branch>] [--poll-interval <sec>] [--max-rounds <N>] [--max-wait-sec <sec>] [--dry-run] [--once] [--json]` in a terminal.
- Run `python3 garden.py worker [--target <repo> ...] [--repo <id> ...] [--once] [--max-issues <N>] [--interval <sec>] [--lock-file <path>] [--dry-run] [--json]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` is ready on `main`).

- **Prove reflect blocks observe_only and approves verified propose_pr.** Run `verify_all` on `OK` (`--label reflect-seed-obs`), extract `run_dir`, and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature reflect-gate-dry-run --label reflect-blocked-obs -- reflect "<obs_run_dir>" --base main` (exit `1`; `"allowed_action": "blocked"`, `"mode_observe_only"` in `reasons`). Next run `mutate set-app BROKEN`, run `verify_and_fix` (`--label reflect-seed-fix`), extract `run_dir`, and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature reflect-gate-dry-run --label reflect-propose-pr -- reflect "<fix_run_dir>" --base main` (exit `0`; `"allowed_action": "propose_pr"`, `"git_verified": true`, `"dry_run": true`).
- **Prove offline work dry-run and option validation.** Write `{"number": 42, "title": "Fix app.txt", "body": "Restore OK"}` to `$GARDEN_VERIFY_DIR/issue-42.json`, ensure `sample-cli` has `BROKEN` (`mutate set-app BROKEN`), and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature work-offline-dry-run --label work-dry-run -- work --target "$GARDEN_VERIFY_DIR/sample-cli" --issue-file "$GARDEN_VERIFY_DIR/issue-42.json" --flow verify_and_fix --dry-run --json` (exit `0`; `"verdict": "SATISFIED"`, `reflect.allowed_action == "propose_pr"`, `"dry_run": true`). Also verify missing-issue rejection with `--label work-missing-issue -- work --target "$GARDEN_VERIFY_DIR/sample-cli" --dry-run --json` (exit `2`).
- **Prove pr-watch and worker offline guardrails.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature automation-validation-and-boundaries --label pr-watch-bad-opt -- pr-watch 1 --target "$GARDEN_VERIFY_DIR/sample-cli" --poll-interval 0 --json` (exit `2`), `--label worker-bad-opt -- worker --target "$GARDEN_VERIFY_DIR/sample-cli" --interval 0 --once --json` (exit `2`), and `--label worker-no-targets -- worker --target "$GARDEN_VERIFY_DIR/sample-cli" --once --dry-run --json` (exit `1`; `"status": "no_targets"` because `https://example.invalid/sample-cli.git` is not a recognized GitHub/GHE `owner/repo` remote).

## Gotchas

- Progress labels on Issue and PR lists (worker-cloud guide §3.7) need GitHub, so drive them with the fake: `PYTHONPATH=src python3 -m unittest tests.test_progress_labels tests.test_pr_watch_require_review tests.test_pr_watch_cancelled_checks`.
- The following live GitHub API paths are `verified-unreachable` offline (prerequisite: authenticated `gh` CLI and a writable real GitHub repository with open Issues/PRs) and must never be run against real production repos during local verification:
  - `garden reflect --execute` (`git push` + `gh pr create` / `gh pr merge --auto`)
  - Live `garden pr-watch` snapshot fetching, sandboxed fix pushes, and `garden:pr-ready` / `garden:needs-human` label transitions
  - Live `garden work --issue <N>` fetching, Issue comment/label updates, PR creation, and `pr-watch` handoff
  - Live `garden worker` GitHub Issue polling, labeler write-permission verification, pre-execution state re-checks, and `work_issue` dispatch
- `garden work` (and `garden worker` via `work`) always caps `reflect_run` with `allow_auto_merge=False`, even if the target repo's `.garden/garden.toml` allows `auto_merge`; standalone `garden reflect --execute` uses `allow_auto_merge=True` by default and enables auto-merge if all gate preconditions pass.
