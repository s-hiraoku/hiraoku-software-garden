# Report rendering, feedback, and upgrade

Report rendering, feedback, and upgrade lets an operator render structured Issue/PR summaries from Run Artifacts, record/parse/update/aggregate human intervention reasons for Phase 7 improvement, and inspect or apply non-destructive template upgrades.

## Sub-features

- `report-render` prints Markdown (with HTML machine-readable marker) or JSON from a completed `.garden/runs/<run-id>/` directory.
- `feedback-record-summary` writes structured intervention records under `.garden/interventions/` via `feedback add` and `feedback from-comment`, mutates existing records via `feedback update`, and aggregates counts by category and status via `feedback summary`.
- `upgrade-plan` compares the target repository's `[template].version` against available Nursery template versions without modifying custom checks (`upgrade`), and `upgrade-apply` (`--apply`) appends new template checks with `status = "proposed"` while preserving existing active checks.

## How to get to it (user POV)

- Run `python3 garden.py report [<run-dir>] [--format md|json] [--post-github-issue <N>] [--mark-running <N> | --clear-running <N>]` in a terminal.
- Run `python3 garden.py feedback add|from-comment|update|summary --target <repo> ...` in a terminal.
- Run `python3 garden.py upgrade --target <repo> [--to <ver>] [--apply]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` is ready).
- At least one completed `run_dir` exists from `garden run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json`.

- **Render Markdown and JSON report.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature report-render --label report-md -- report "<run_dir>" --format md` and `--label report-json -- report "<run_dir>" --format json`. Both exit `0`; Markdown contains `<!-- garden:v1 kind=harvest `, JSON parses with `"verdict": "SATISFIED"`.
- **Record, update, and parse human interventions.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature feedback-record-summary --label feedback-add -- feedback add --target "$GARDEN_VERIFY_DIR/sample-cli" --run-id "<run_id>" --category harness_bug --summary "startup crash misclassified" --triage-step "inspected stderr" --preventive-action "check exit status" --status open` (exit `0`; capture `record.intervention_id`), update it via `--label feedback-update -- feedback update --target "$GARDEN_VERIFY_DIR/sample-cli" --id "<intervention_id>" --status verified` (exit `0`; `record.status == "verified"`), and parse a comment via `--label feedback-from-comment -- feedback from-comment --target "$GARDEN_VERIFY_DIR/sample-cli" --run-id "<run_id>" --body "/garden feedback spec_gap missing flag spec"` (exit `0`; `record.category == "spec_gap"`).
- **Confirm persisted aggregation.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature feedback-record-summary --label feedback-summary -- feedback summary --target "$GARDEN_VERIFY_DIR/sample-cli"`. Exit code `0`; stdout JSON shows `"total": 2`, `"by_category": {"harness_bug": 1, "spec_gap": 1}`, `"by_status": {"open": 1, "verified": 1}`. Snapshot `$GARDEN_VERIFY_DIR/sample-cli/.garden/interventions`.
- **Inspect and apply template upgrade.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature upgrade-plan --label upgrade-plan -- upgrade --target "$GARDEN_VERIFY_DIR/sample-cli"` (exit `0`; stdout JSON shows `"template": "cli"`, `"from_version": 1`, `"to_version": 1`, `"applied": false`, custom checks in `preserved_custom_checks`, and `smoke` in `proposed_new_checks` without modifying `.garden/garden.toml`). Then run `--feature upgrade-apply --label upgrade-apply -- upgrade --target "$GARDEN_VERIFY_DIR/sample-cli" --apply` (exit `0`; `"applied": true`), snapshot `.garden/garden.toml`, and confirm `[checks.smoke]` was appended with `status = "proposed"` while `unit`/`e2e`/`formal_inv` remain intact.

## Gotchas

- Do not pass `--post-github-issue`, `--mark-running`, or `--clear-running` against a live repository during local verification; report those live GitHub API paths as `verified-unreachable` offline unless run against a dedicated sandbox issue.
- `garden upgrade` without `--apply` is strictly read-only; verify `.garden/garden.toml` remains unchanged after planning.
- Applying `upgrade --apply` modifies `$GARDEN_VERIFY_DIR/sample-cli/.garden/garden.toml` in the working tree, so run `upgrade --apply` last (or re-launch) before any clean-tree check.
