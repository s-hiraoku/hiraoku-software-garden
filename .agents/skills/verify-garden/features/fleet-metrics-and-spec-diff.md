# Fleet status, operational metrics, and spec-diff

Fleet status, operational metrics, and spec-diff lets an operator aggregate run/intervention metrics for a target repository (`garden metrics`), inspect health across all registered Gardens (`garden status`), and map spec changes to impacted checks and flows (`garden spec-diff`).

## Sub-features

- `metrics-aggregation` computes verdict rates, retries, cost, recurring failure criteria (`>= 2` failures), and intervention closure metrics from `.garden/runs/` and `.garden/interventions/`, supporting `--limit`.
- `fleet-status-dashboard` summarizes `doctor`, template versions, latest run, and metrics across a catalog and exits `1` when any Garden reports errors.
- `spec-diff-impact` compares `--base` spec criteria against working tree or `--head`, exiting `0` when aligned and `1` with `requires_garden_update: true` when criteria are added without checks or removed while still referenced.

## How to get to it (user POV)

- Run `python3 garden.py metrics --target <repo> [--limit <N>]` in a terminal.
- Run `python3 garden.py [--catalog <file>] [--workspace <dir>] status [--approval-branch <branch>] [--no-self] [--skip-network] [--json]` in a terminal.
- Run `python3 garden.py spec-diff --target <repo> [--base <ref>] [--head <ref>]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` and `$GARDEN_VERIFY_DIR/catalog.toml` are ready).

- **Aggregate metrics across passing and recurring failures.** Run `verify_all` once on `OK` (`--label metrics-seed-ok`), then `mutate set-app BROKEN` and run `verify_all` twice with distinct trigger IDs (`--trigger-id fail-1 --force` and `--trigger-id fail-2 --force`), then run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature metrics-aggregation --label metrics-all -- metrics --target "$GARDEN_VERIFY_DIR/sample-cli"`. Exit code `0`; top-level `total_runs_recorded >= 3` and `"AC-001"` appears in `recurring_failure_criteria`. Verify windowing and bounds with `--label metrics-limit-1 -- metrics --target "$GARDEN_VERIFY_DIR/sample-cli" --limit 1` (exit `0`, top-level `window_size == 1`) and `--label metrics-limit-bad -- metrics --target "$GARDEN_VERIFY_DIR/sample-cli" --limit 0` (exit `2`).
- **Inspect fleet status across error and healthy states.** While `sample-cli`'s latest run is `UNSATISFIED`, run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature fleet-status-dashboard --label status-error -- --catalog "$GARDEN_VERIFY_DIR/catalog.toml" --workspace "$GARDEN_VERIFY_DIR" status --skip-network --no-self --json` (exit `1`; `has_errors: true`, `sample-cli` health is `"error"`). Restore `mutate set-app OK`, run `verify_all`, and re-run `status` (`--label status-ok`, exit `0`; `has_errors: false`, `sample-cli` health is `"warn"` under `--skip-network` because `branch_protection` is skipped).
- **Verify spec-diff on clean and drifted specs.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature spec-diff-impact --label spec-diff-clean -- spec-diff --target "$GARDEN_VERIFY_DIR/sample-cli" --base main` (exit `0`; `impact.requires_garden_update: false`). Then append `- **AC-003**: extra uncovered rule.` and remove `INV-001` from `$GARDEN_VERIFY_DIR/sample-cli/docs/specs/sample-cli.md` (uncommitted working tree) and re-run `--label spec-diff-changed -- spec-diff --target "$GARDEN_VERIFY_DIR/sample-cli" --base main`. Exit code `1`; `impact.requires_garden_update: true`, `"AC-003"` in `impact.uncovered_added_criteria`, and `formal_inv` appears as `check` in `impact.orphaned_checks`. Restore the file with `git -C "$GARDEN_VERIFY_DIR/sample-cli" checkout -- docs/specs/sample-cli.md`.

## Gotchas

- `--catalog` and `--workspace` must appear **before** `status`.
- Always pass `--skip-network` during offline `status` verification; without it, `run_doctor` attempts live GitHub branch-protection API calls.
- Because `status` checks `catalog.parent / ".garden/garden.toml"` for `nursery-self`, passing `$GARDEN_VERIFY_DIR/catalog.toml` with `--no-self` isolates fleet output from the real Nursery checkout.
- `run_id` has 1-second UTC resolution (`<YYYYMMDDTHHMMSSZ>-<idem[:8]>`); when seeding multiple runs on the same commit rapidly, pass distinct `--trigger-id` values so their `run_dir` paths do not collide within the same second.
