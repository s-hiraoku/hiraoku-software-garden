---
name: formal-verify-garden-engine
description: "Formally verify the safety invariants of hiraoku-software-garden's deterministic state-machine engine (`src/garden/core/engine.py`), harvest/report trust gate (`src/garden/core/artifacts.py`), and delegation strictness validator (`src/garden/core/definition.py`) via bounded exhaustive real-code exploration. Use whenever changing flow transitions, retry caps, check cache invalidation, verdict precedence, harvest gating, or delegation merging."
---

# Formally verify Garden engine & delegation invariants

This skill runs a bounded exhaustive verifier directly against the real Python production code in `src/garden/core/engine.py`, `src/garden/core/artifacts.py`, `src/garden/core/definition.py`, `src/garden/core/guard.py`, and `src/garden/core/publish.py` (52,202 reachable scenarios and combinations including thin-TOML synthesized `verify` / `implement` flows, zero external dependencies).

## Covered code

- **Covered files and functions:**
  - `src/garden/core/engine.py`: `run_flow`, `_evaluate_criteria`, `_apply_effective_delegation`, `resolve_flow_for_trigger`, `VERDICT_EXIT_CODES`
  - `src/garden/core/artifacts.py`: `resolve_report_kind`
  - `src/garden/core/definition.py`: `load_definition_bytes`, `_merge_strict_delegation`, `_synthesize_default_flows`, `_synthesize_default_triggers`, `MODE_RANK`
  - `src/garden/core/guard.py`: `match_glob`, `_strip_dot_slash`
  - `src/garden/core/publish.py`: `evaluate_reflect_gate`
  - `src/garden/control/intake.py`: `verify_adoption`
  - `src/garden/control/worker.py`: `_verify_ready_label_authorized`
  - `src/garden/control/handoff/__init__.py`: `parse_proposal_origin_marker`

`scripts/verify_invariants.py` stores a sha256 fingerprint of each covered file. The hash is taken after converting CRLF to LF, so a checkout that rewrites line endings does not fail the gate when the text is unchanged. CI runs that script with no arguments. When a fingerprint does not match the file on disk, the script exits `1` before exploring states and tells you to revisit the invariants, then refresh the fingerprints with `--update-fingerprint`. There is no sync-commit SHA to copy forward.

Fingerprints cover only those five modules. The verifier also imports types from `garden.core.harness`, `garden.core.spec`, `garden.core.checks`, and `garden.core.adapters`. Those modules are outside the fingerprint. A signature change there fails at import or at runtime.

## Invariants checked (plain English)

1. **`INV-VERDICT-SOUNDNESS`** — *Property:* Any run with an unapproved spec, a post-agent guard violation, a `needs_spec_decision` outcome, or an unresolved `inconclusive` criterion never produces `SATISFIED`, and exit codes always match the final verdict. *Harm if broken:* Broken or unverified code silently passes CI and can be merged.
2. **`INV-HARVEST-TRUST`** — *Property:* Whenever `evaluation_criteria_changed` is true, `auto_merge` is never retained and `resolve_report_kind` never emits `harvest`; `harvest` is emitted only when `verdict == "SATISFIED"`, `scope == "all_specs"`, `evaluation_criteria_changed == False`, the trigger is not a PR event (`pull_request`, `pull_request_target`, `issue_comment`), and there is no unmerged `verified_commit` diff. *Harm if broken:* A PR that alters `.garden/garden.toml`/specs or an unmerged PR branch could self-approve or trigger premature harvest.
3. **`INV-CACHE-FRESHNESS`** — *Property:* After any `agent` step mutates files in the worktree, a subsequent `gate` step never passes using a stale pre-mutation cached check result; every required check in the final gate must have run at the latest worktree generation. *Harm if broken:* A fix breaks an earlier check while the gate silently reuses the stale pre-fix `passed` result.
4. **`INV-RETRY-BOUND`** — *Property:* `retries_used` never exceeds `effective_delegation.max_retries` across any combination of `on_fail`, `on_inconclusive`, and retry limits (`0..2`). *Harm if broken:* Runaway retry loops burn the subscription and the time limit.
5. **`INV-DELEGATION-MONOTONICITY`** — *Property:* Flow-level `[flows.<name>.delegation]` overrides can never relax `mode`, expand `allowed_paths`, raise `max_retries` / `max_duration_sec`, remove `require_checks`, or drop mandatory `forbidden_paths` (`.garden/**` and `[spec].paths`). *Harm if broken:* A flow definition silently escalates its own write or auto-merge authority beyond repo policy.
6. **`INV-OBSERVE-ONLY-NO-AGENT`** — *Property:* When Trust Anchor downgrades `effective_delegation.mode` to `observe_only` at runtime (e.g., on a spec-modifying PR), `fix_and_retry` never invokes a mutating `agent` step. *Harm if broken:* The engine spends agent tokens/time and attempts edits on a read-only run instead of halting cleanly.
7. **`INV-GUARD-PATH-SOUNDNESS`** — *Property:* `match_glob` preserves leading dots on hidden directories (`.garden/**`, `.github/workflows/**`) and strips only leading `./`, never confusing `garden/` with `.garden/` or missing nested forbidden paths. *Harm if broken:* Forbidden paths slip past the guard or unrelated directories trigger false blocks.
8. **`INV-REFLECT-GATE-SOUNDNESS`** — *Property:* `evaluate_reflect_gate` permits `auto_merge` only when `verdict == "SATISFIED"`, `mode == "auto_merge"`, `worktree_branch` and `verified_commit` (`!= target_commit`) are present, `target_on_base` holds, `evaluation_criteria_changed == False`, `flow_scope == "all_specs"`, and every criterion is `satisfied`; `propose_pr` / `auto_merge` are never allowed without a `verified_commit` diff on the target base branch, and non-`SATISFIED` or `observe_only` runs are always `blocked`. *Harm if broken:* Unverified, empty, unreviewed PR, or criteria-mutating branches could be queued for PR creation or auto-merge.
9. **`INV-INTAKE-NO-DIRECT-WORK`** — *Property:* A bot or machine user listed in `[intake.handoff].bot_logins` (or any unlisted bot) can authorize work through `worker._verify_ready_label_authorized` if and only if the labeler is listed in `bot_logins`, the Issue starts with a valid `garden:proposal-origin` marker matching `hub_id`, the Control Plane Proposal Store holds an active `adopted` record matching `decision_id`, `verb == origin.flow`, `summary_sha`, and `handed_off.work_ref`, the Issue's full repository identity (host, owner, and name) matches the approved catalog remote of the proposal's repository, the live Issue title and body reproduce `summary_sha`, and `investigate` flows are `observe_only`. A decision superseded by a later adoption of the same proposal never authorizes work. A human labeler with write access authorizes ordinary work, but an Issue whose leading marker for this hub claims `flow=investigate` runs only after the same verification, under the verified `investigate` flow. *Harm if broken:* A forged or tampered Issue or an external agent could trigger autonomous work without human adoption or bypass `observe_only` constraints.

## Tool choice, bounds, and what is NOT covered

- **Tool:** Pure Python 3.11+ bounded exhaustive state-space verifier ([scripts/verify_invariants.py](scripts/verify_invariants.py)) executing the real production functions directly with deterministic I/O boundary stubs (`run_check`, `run_mock_adapter`, `verify_post_agent_guard`, `verify_trust_anchor`).
- **Why this tool:** Neither a Java Runtime (for TLA+/TLC), Quint, Lean 4, nor Z3 is installed in this environment, and the Nursery repository intentionally maintains zero third-party dependencies. Running exhaustive exploration directly against the real Python functions avoids hand-model drift and runs in ~2 seconds on every developer machine and CI runner.
- **Explicit bounds:**
  - `engine.py` / `artifacts.py`: 12,840 combinations across `specs_approved ∈ {True, False}`, `eval_changed ∈ {True, False}`, `force_observe_only ∈ {True, False}`, `scope ∈ {all_specs, flow_checks}`, `on_fail ∈ {abort, escalate, retry, fix_and_retry}`, `on_inconclusive ∈ {escalate, retry, abort}`, `max_retries ∈ {0, 1, 2}`, cache-primed vs unprimed flows, 6 bounded check-outcome sequences, 3 second-check outcomes, and 5 agent/guard outcomes.
  - `definition.py`: 32,805 combinations across 3 modes, 3 `allowed_paths` sets, 3 `max_retries` values, 3 `max_duration_sec` values, and 3 `require_checks` sets.
  - `guard.py`: 195 `(path, pattern)` combinations across hidden directories (`.garden/**`, `.github/workflows/**`), lookalike directories (`garden/...`), `./` prefixes, and nested files.
  - `publish.py`: 2,880 combinations across 5 verdicts, 3 delegation modes, branch presence, 3 `verified_commit` states (`None`, `target_commit`, changed commit), `target_on_base ∈ {True, False}`, `evaluation_criteria_changed`, `flow_scope`, and 4 criteria-completeness shapes.
  - Synthesized thin-TOML flows (`definition.py` / `engine.py` / `artifacts.py` / `publish.py`): 3,482 states across thin-TOML synthesis monotonicity, default trigger routing, and real-code `run_flow` exploration on synthesized `verify` and `implement`.
- **Out of scope (not proved by this check):**
  - Subprocess I/O, Git CLI behavior, symlink/OS filesystem semantics, and real `git diff --no-renames` execution (covered instead by `tests/test_guard.py`, `tests/test_engine.py`, and `.agents/skills/verify-garden/`).
  - Multi-step flows with more than 2 distinct checks, `max_retries > 2`, or concurrent multi-process execution across separate OS processes.
  - Phase 2/3 orchestration and PR/worker safety logic (`src/garden/control/pr_watch.py`, `src/garden/control/work.py`, and `src/garden/control/worker.py` other than the intake authorization path `_verify_ready_label_authorized` → `intake.verify_adoption` that `INV-INTAKE-NO-DIRECT-WORK` covers), `publish.reflect_run(..., allow_auto_merge=False)`, and `guard.verify_post_agent_guard(..., ignore_paths=...)` (currently covered by unit/integration tests in `tests/test_pr_watch_and_work.py` and `tests/test_worker.py`).

## Run the verifier

```sh
.agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py
```

Expected passing output: exit code `0`, all nine invariants `"PROVED_WITHIN_BOUNDS"`, and `"counterexamples": {}`. `total_states_checked` grows as cases are added, so read it from a passing run instead of comparing it with a fixed number. When `GARDEN_EVIDENCE_DIR` is set, it also writes `$GARDEN_EVIDENCE_DIR/formal.json` for native `kind = "formal_check"` integration.

## Interpreting failures (real bug vs verifier drift)

A fingerprint mismatch exits `1` with no JSON body: follow that error, revisit the invariants, and refresh the fingerprints. When the verifier exits `1` after exploring states, inspect `"counterexamples"` in the JSON output. Each entry lists:
- `description`: the exact invariant violated.
- `trace`: the ordered sequence of check, agent, and guard events (`check:c2@s_c2_pre->gen0:passed`, `agent:completed:mutates=True->gen1`, ...).
- `meta`: the exact flow parameters and outcome sequences that reproduced it.

Distinguish real bugs from verifier drift:
- **Real bug:** The trace violates one of the eight plain-English promises above under current design rules (`docs/design/detailed-design.md`). Fix the production code (or report the finding without weakening the invariant).
- **Verifier drift:** You intentionally changed a function signature, patched symbol name, or new valid verdict/mode in `src/garden/`. Update `scripts/verify_invariants.py` to match the new contract, confirm the updated invariant catches a deliberately broken variant, and then refresh the stored fingerprints with `--update-fingerprint`.

## Updating after intended changes

1. Update `scripts/verify_invariants.py` so every invariant and boundary stub remains true to the code.
2. Temporarily introduce a one-line regression (e.g., disable `check_cache.clear()` or relax a delegation check) and verify the script exits `1` with a counterexample; revert the scratch regression immediately.
3. Re-run `.agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py` and confirm exit `0`. A fingerprint mismatch exits `1` before the state exploration and names the files; revisit the invariants for those files before refreshing the fingerprints.
4. Refresh the stored fingerprints only after that confirmation. The flag only rewrites the hashes. In the commit message or pull request body, name the invariants you revisited:

```sh
.agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py --update-fingerprint
```
