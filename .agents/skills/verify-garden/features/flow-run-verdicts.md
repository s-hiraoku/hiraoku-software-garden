# Flow execution and verdicts

Flow execution and verdicts lets an operator run a declarative Garden flow against a target repository and receive deterministic exit codes (`SATISFIED=0`, `UNSATISFIED=1`, `INCONCLUSIVE=3`, `NEEDS_HUMAN=4`, `ABORTED=5`), structured Run Artifacts, HTML-marked summaries, offline Issue context injection, and idempotent duplicate skipping (local or via comment markers).

## Sub-features

- `run-satisfied` executes `verify_all` (`check` + `gate` + `formal_check`), produces `SATISFIED` (exit `0`), and writes `.garden/runs/<run-id>/` with a `kind=harvest` marker.
- `run-duplicate-skip` skips an identical second run when a `SATISFIED` record already exists for the same `idempotency_key` (or when `--existing-comments-file` contains a matching `verdict=SATISFIED` marker, returning `run_dir: null`), and `--force` overrides the skip.
- `run-issue-file` loads offline Issue JSON via `--issue-file`, records sanitized `issue` metadata in `run.json`, and hashes it into `idempotency_key`.
- `run-unsatisfied` reports `UNSATISFIED` (exit `1`) on assertion failure without misclassifying unexecuted downstream criteria as `INCONCLUSIVE`.
- `run-inconclusive` reports `INCONCLUSIVE` (exit `3`) when a check exits with `75` (environment unavailable).
- `run-unapproved-spec` halts in Preflight with `NEEDS_HUMAN` (exit `4`) when the spec on `main` is `draft`.

## How to get to it (user POV)

- Run `python3 garden.py run <flow|auto> --target <repo> [--approval-branch <branch>] [--trigger-event <ev>] [--trigger-id <id>] [--trigger-action <act>] [--trigger-label <lbl>] [--issue <N>] [--fetch-issue | --issue-file <path>] [--check-github-markers] [--existing-comments-file <path>] [--include-proposed] [--force] [--keep-worktree] [--no-worktree] [--json]` in a terminal.
- Inspect `$TARGET/.garden/runs/<run-id>/run.json` and `summary.md`.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` is on `main` with `src/app.txt = OK` and `status: approved`).

- **Execute passing flow.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-satisfied --label run-satisfied -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `0`; stdout JSON reports `"verdict": "SATISFIED"` and `"skipped_duplicate": false`, with a non-empty `run_dir`.
- **Snapshot Run Artifacts.** Extract `run_dir` from `$GARDEN_PROOF_DIR/run-satisfied.json` and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py snapshot "<run_dir>" run-satisfied-artifacts`. Verify `run.json` marks `AC-001`, `AC-002`, and `INV-001` as `"satisfied"`, and `summary.md` starts with `<!-- garden:v1 kind=harvest `.
- **Confirm duplicate skip, comment-marker skip, and force.** Re-run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-duplicate-skip --label run-duplicate-skip -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json` (exit `0`, `"skipped_duplicate": true`), then run with `--force` (`--label run-forced`, exit `0`, `"skipped_duplicate": false`). To prove offline comment-marker deduplication, write a JSON array containing the `<!-- garden:v1 ... -->` line from `summary.md` to `$GARDEN_VERIFY_DIR/comments.json`, clear `.garden/runs/`, and run with `--existing-comments-file "$GARDEN_VERIFY_DIR/comments.json"` (`--label run-marker-skip`, exit `0`, `"skipped_duplicate": true`, `"run_dir": null`, `run.skipped_source == "github_comment_marker"`).
- **Prove offline Issue context injection.** Write `{"number": 7, "title": "Verify sample-cli", "body": "Keep OK"}` to `$GARDEN_VERIFY_DIR/issue-7.json` and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-issue-file --label run-issue-file -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --issue-file "$GARDEN_VERIFY_DIR/issue-7.json" --json`. Exit code `0`; `run.issue.number == 7` and `skipped_duplicate` is `false` (distinct `idempotency_key` from the non-issue run).
- **Prove UNSATISFIED verdict.** Mutate the fixture with `.agents/skills/verify-garden/scripts/verify-garden-harness.py mutate set-app BROKEN`, then run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-unsatisfied --label run-unsatisfied -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `1`; `"verdict": "UNSATISFIED"`.
- **Prove INCONCLUSIVE verdict.** Mutate with `.agents/skills/verify-garden/scripts/verify-garden-harness.py mutate set-app TEMPFAIL`, then run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-inconclusive --label run-inconclusive -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `3`; `"verdict": "INCONCLUSIVE"`.
- **Prove NEEDS_HUMAN on draft spec.** Restore `OK` (`mutate set-app OK`), mark spec draft (`mutate set-spec-status draft`), and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature run-unapproved-spec --label run-needs-human -- run verify_all --target "$GARDEN_VERIFY_DIR/sample-cli" --json`. Exit code `4`; `"verdict": "NEEDS_HUMAN"` with `run.escalation.reason == "spec_not_approved"`.

## Gotchas

- `garden run` executes inside an isolated `git worktree` of `HEAD` by default; uncommitted edits to `src/app.txt` will not affect the run unless committed (which `mutate` does) or `--no-worktree` is passed.
- Always snapshot `run_dir` before calling `cleanup`, because `.garden/runs/` lives inside `$GARDEN_VERIFY_DIR`.
- `UNSATISFIED`, `INCONCLUSIVE`, `NEEDS_HUMAN`, and `ABORTED` runs are intentionally never duplicate-skipped so retries work immediately after fixing code or environment issues.
- `--fetch-issue` and `--check-github-markers` call the live `gh` CLI and require an authenticated GitHub repository (`verified-unreachable` offline); prove the equivalent logic locally with `--issue-file` and `--existing-comments-file`.
- `auto` flow trigger routing (`[[triggers]]`), `ABORTED` (`on_fail = "abort"` -> exit `5`), and `--include-proposed` require definitions declaring those fields (not configured in default `sample-cli`).
