# Garden init and doctor

Garden init and doctor lets an operator onboard a target repository by auto-detecting a Nursery template (`cli`, `http-api`, `library`, or `web-frontend`), scaffolding safe initial Garden files, and running the 9-point diagnostic check (10 points when `--approval-branch` differs from `[spec].approval_branch`) before executing flows.

## Sub-features

- `init-autodetect` inspects an uninitialized repository, selects the matching template (supporting `--nursery-ref` and `--with-standard-harness`), and generates `.garden/garden.toml`, `.garden/.gitignore`, `docs/specs/<slug>.md`, and `.github/workflows/garden.yml`.
- `init-overwrite-guard` refuses to overwrite existing generated files unless `--force` is passed.
- `doctor-unapproved-draft` flags freshly generated `status: draft` specs as an error before approval.
- `doctor-healthy` reports `exit_code: 0` across all 9 checks (`git_repo`, `garden_definition`, `specs_and_trust`, `check_commands`, `common_harness`, `required_skills`, `required_mcp`, `garden_gitignore`, `branch_protection`) once the spec and `.garden/garden.toml` are approved and committed on `main`.

## How to get to it (user POV)

- Run `python3 garden.py init --target <repo> [--type <template>] [--version <int>] [--nursery-ref <ref>] [--with-standard-harness] [--force]` in a terminal.
- Run `python3 garden.py doctor --target <repo> [--approval-branch <branch>] [--json] [--skip-network] [--strict-harness] [--probe-mcp] [--trust-project-mcp]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/fresh-cli` is an uninitialized Git repo with `pyproject.toml`).

- **Initialize fresh repository.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature init-autodetect --label init-fresh -- init --target "$GARDEN_VERIFY_DIR/fresh-cli" --nursery-ref main --with-standard-harness`. Exit code `0`; stdout JSON shows `"template": "cli"`, `"version": 1`, and 4 created files.
- **Verify overwrite guard.** Re-run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature init-overwrite-guard --label init-no-overwrite -- init --target "$GARDEN_VERIFY_DIR/fresh-cli"`. Exit code `2`; stderr refuses to overwrite existing files without `--force`.
- **Snapshot generated definition.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py snapshot "$GARDEN_VERIFY_DIR/fresh-cli/.garden/garden.toml" fresh-init-garden.toml`. Confirm `mode = "observe_only"` and populated `required_skills` in the snapshotted file.
- **Run doctor on unapproved draft.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature doctor-unapproved-draft --label doctor-draft -- doctor --target "$GARDEN_VERIFY_DIR/fresh-cli" --skip-network --json`. Exit code `1`; `specs_and_trust` has `"status": "error"` because the spec is not yet approved on `main`.
- **Run doctor on approved sample-cli.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature doctor-healthy --label doctor-sample -- doctor --target "$GARDEN_VERIFY_DIR/sample-cli" --approval-branch main --skip-network --json`. Exit code `0`; 9 diagnostic items are emitted (`git_repo`, `garden_definition`, `specs_and_trust`, `check_commands`, `required_skills`, `required_mcp`, and `garden_gitignore` report `"ok"`; `branch_protection` reports `"warn"` under `--skip-network`; `common_harness` reports `"ok"` when `pstack` is installed or `"warn"` otherwise).

## Gotchas

- Omit `--skip-network` only when `gh` is authenticated and the target remote is a real GitHub repository; against disposable `example.invalid` remotes, `branch_protection` reports `"warn"` (which does not fail `doctor`).
- `--skip-network` skips the GitHub branch-protection API check only; it does **not** disable `--probe-mcp`.
- `--strict-harness` promotes missing `pstack` core skills from `"warn"` to `"error"` even for `observe_only` / `mock`-only definitions.
- `--probe-mcp` refuses to launch project-local stdio MCP commands or project-scoped authenticated HTTP MCP configs unless `--trust-project-mcp` is explicitly passed.
- `garden init` always starts in `observe_only` mode with a `draft` spec so nothing runs with write authority before human review.
