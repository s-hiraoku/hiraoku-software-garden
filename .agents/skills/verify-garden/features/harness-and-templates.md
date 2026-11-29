# Harness setup and template release gate

Harness setup and template release gate lets an operator inspect adapter-specific skill/MCP setup gaps (`garden harness guide`), plan pinned `pstack` synchronization (`garden harness sync-pstack`), and execute the end-to-end template release gate (`garden template-gate`) across all Nursery templates.

## Sub-features

- `harness-guide-inspect` reports installed/missing skills, MCP requirements, template standard-harness gaps, and adapter setup snippets in JSON or Markdown.
- `harness-sync-pstack-plan` validates `harnesses/pstack.toml` and target `[common_harness].ref` alignment in read-only dry-run mode and rejects conflicting `--adapter auto --dest` flags.
- `template-release-gate` runs fresh init (pass + fail) and template upgrade verification in isolated temp repos for all 4 templates (`cli`, `http-api`, `library`, `web-frontend`) and writes `release-evidence.json`.

## How to get to it (user POV)

- Run `python3 garden.py harness guide --target <repo> [--adapter all|antigravity|cursor|claude|codex|gemini] [--strict-harness] [--probe-mcp] [--trust-project-mcp] [--json]` in a terminal.
- Run `python3 garden.py harness sync-pstack [--adapter auto|antigravity|cursor|claude|codex|gemini|repo] [--dest <dir>] [--target <repo>] [--approval-branch <branch>] [--flow <name>] [--source <url>] [--apply] [--force] [--json]` in a terminal.
- Run `python3 garden.py template-gate [--all | --type <name> [--version <int>]] [--output <path>]` in a terminal.

## Driving it with verify-garden-harness

Preconditions:

- `launch` and `doctor` succeeded (`$GARDEN_VERIFY_DIR/sample-cli` pins `[common_harness].ref` matching `harnesses/pstack.toml`).

- **Inspect harness setup guide.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature harness-guide-inspect --label harness-guide-json -- harness guide --target "$GARDEN_VERIFY_DIR/sample-cli" --json` (exit `0`; stdout JSON includes `status`, `pstack`, `environments`, and `template.standard_harness`), then run `--label harness-guide-md -- harness guide --target "$GARDEN_VERIFY_DIR/sample-cli" --adapter codex` (exit `0`; renders Markdown setup instructions).
- **Plan pinned pstack sync (dry-run) and check flag guard.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature harness-sync-pstack-plan --label harness-sync-plan -- harness sync-pstack --target "$GARDEN_VERIFY_DIR/sample-cli" --approval-branch main --adapter repo --json` (exit `0`; `"applied": false`, `"pinned_ref"` matches `harnesses/pstack.toml`). Verify invalid flag rejection with `--label harness-sync-bad-args -- harness sync-pstack --target "$GARDEN_VERIFY_DIR/sample-cli" --adapter auto --dest "$GARDEN_VERIFY_DIR/out"` (exit `2`).
- **Run full template release gate.** Run `.agents/skills/verify-garden/scripts/verify-garden-harness.py cli --feature template-release-gate --label template-gate-all -- template-gate --all --output "$GARDEN_PROOF_DIR/release-evidence.json"`. Exit code `0`; stdout JSON and `$GARDEN_PROOF_DIR/release-evidence.json` report `"overall_passed": true` with all 4 templates verified.

## Gotchas

- `garden harness sync-pstack --apply` fetches upstream `https://github.com/cursor/plugins` at `pinned_ref` and modifies the destination directory; it is `verified-unreachable` offline (and should never target default `$HOME` plugin directories during verification).
- Passing `--strict-harness` to `harness guide` returns exit `1` if `pstack` core skills are not installed on the machine executing the verification.
- Never omit `--output` into `$GARDEN_PROOF_DIR` (or `/tmp`) if you want a durable evidence copy without dirtying the Nursery working tree.
