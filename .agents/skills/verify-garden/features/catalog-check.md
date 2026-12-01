# Catalog list, check, and register

Catalog list, check, and register lets an operator inspect repositories registered in a Nursery catalog (`garden.toml`), register new target repositories safely, and execute each target repository's registered check command with fetch-URL validation and dirty-tree reporting.

## Sub-features

- `catalog-list` prints the registered `[repositories]` JSON map from a catalog file.
- `catalog-check-pass` executes a registered repository's check command and reports `passed` with `commit` and `dirty` status.
- `catalog-check-dirty` detects untracked files as `"dirty": true` even when Git hides untracked files via config.
- `catalog-check-remote-mismatch` refuses to execute the check command and reports `unavailable` when no fetch remote matches the catalog `remote`.
- `catalog-register` adds a target Git repository to a catalog with derived `path`/`remote`, persists valid TOML, and refuses duplicate IDs unless `--force` is passed.

## How to get to it (user POV)

- Run `python3 garden.py [--catalog <file>] list` in a terminal.
- Run `python3 garden.py [--catalog <file>] [--workspace <dir>] check <repo-id> [<repo-id> ...]` in a terminal.
- Run `python3 garden.py [--catalog <file>] [--workspace <dir>] register <target> [--id <id>] [--description <text>] [--remote <url>] [--check <cmd...>] [--force]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/catalog.toml` registers `sample-cli`, and `$GARDEN_VERIFY_DIR/fresh-cli` is a seeded Git repository).
- `$GARDEN_VERIFY_DIR/sample-cli` is clean on `main` with `src/app.txt` containing `OK`.

- **List catalog entries.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature catalog-list --label catalog-list -- --catalog "$GARDEN_VERIFY_DIR/catalog.toml" list`. Exit code `0`; stdout JSON contains `"sample-cli"` with `path`, `remote`, `description`, and `check`.
- **Run passing catalog check.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature catalog-check-pass --label catalog-check-pass -- --catalog "$GARDEN_VERIFY_DIR/catalog.toml" --workspace "$GARDEN_VERIFY_DIR" check sample-cli`. Exit code `0`; stdout JSON array entry has `"status": "passed"`, `"dirty": false`, and a 40-char `"commit"`.
- **Verify dirty detection.** Create an untracked file with `touch "$GARDEN_VERIFY_DIR/sample-cli/untracked.tmp"` and re-run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature catalog-check-dirty --label catalog-check-dirty -- --catalog "$GARDEN_VERIFY_DIR/catalog.toml" --workspace "$GARDEN_VERIFY_DIR" check sample-cli`. Exit code `0`; stdout JSON reports `"dirty": true`. Remove the temp file afterward (`rm "$GARDEN_VERIFY_DIR/sample-cli/untracked.tmp"`).
- **Verify remote-mismatch protection.** Copy `$GARDEN_VERIFY_DIR/catalog.toml` to `$GARDEN_VERIFY_DIR/bad-catalog.toml`, replace the remote URL with `https://example.invalid/wrong.git`, and run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature catalog-check-remote-mismatch --label catalog-check-mismatch -- --catalog "$GARDEN_VERIFY_DIR/bad-catalog.toml" --workspace "$GARDEN_VERIFY_DIR" check sample-cli`. Exit code `1`; stdout JSON reports `"status": "unavailable"` and `detail` mentions fetch URL mismatch.
- **Register a target repository and verify duplicate guard.** Copy `$GARDEN_VERIFY_DIR/catalog.toml` to `$GARDEN_VERIFY_DIR/reg-catalog.toml`, run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature catalog-register --label catalog-register -- --catalog "$GARDEN_VERIFY_DIR/reg-catalog.toml" --workspace "$GARDEN_VERIFY_DIR" register "$GARDEN_VERIFY_DIR/fresh-cli" --description "Fresh CLI" --check python3 -c "print('ok')"` (exit code `0`; stdout JSON shows `"repo": "fresh-cli"`), confirm persistence with `list` (`--label catalog-register-list`, exit code `0`, `"fresh-cli"` present), and re-run `register` without `--force` (`--label catalog-register-dup`, exit code `2`).

## Gotchas

- `--catalog` and `--workspace` must appear **before** the `list`, `check`, or `register` subcommand (`argparse` rejects them after the subcommand).
- Passing a catalog file whose `[repositories]` table is empty causes `check` to exit `2` (the Nursery's own `garden.toml` is pre-populated and must not be mutated during verification).
- `--check` on `register` uses `argparse.REMAINDER` and must be passed last on the command line (or omit `--check` only when `<target>/.garden/garden.toml` already exists).
- Check stdout is JSON on `stdout` while the target check command's output streams to `stderr`.
