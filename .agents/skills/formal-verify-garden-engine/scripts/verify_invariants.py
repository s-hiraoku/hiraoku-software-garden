#!/usr/bin/env python3
"""Bounded exhaustive formal invariant verifier for hiraoku-software-garden core.

Directly exercises the real production functions in `src/garden/engine.py`,
`src/garden/artifacts.py`, and `src/garden/definition.py` across every reachable
state combination within explicit bounds, emitting minimal counterexamples in
plain code terms whenever an invariant breaks.

Before that exploration, the script exits if the sha256 fingerprints of the
watched production modules do not match the files on disk.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Mapping
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Production modules this verifier models. CI runs this script, so a byte
# change here fails the run until the invariants are revisited and the
# fingerprints below are regenerated with --update-fingerprint.
WATCHED_SOURCE_FILES: tuple[str, ...] = (
    "src/garden/engine.py",
    "src/garden/artifacts.py",
    "src/garden/definition.py",
    "src/garden/guard.py",
    "src/garden/publish.py",
    "src/garden/intake.py",
    "src/garden/worker.py",
    "src/garden/handoff/__init__.py",
)

# --update-fingerprint rewrites the dict between these two comment lines.
_FINGERPRINT_BEGIN = "# BEGIN SOURCE_FINGERPRINTS"
_FINGERPRINT_END = "# END SOURCE_FINGERPRINTS"
# BEGIN SOURCE_FINGERPRINTS
SOURCE_FINGERPRINTS: dict[str, str] = {
    "src/garden/engine.py": "dc6e051ff7ce1c7afbe685151e9e56a34c4e5f3be76ad4bbfa504bd78a8fdd1e",
    "src/garden/artifacts.py": "f2fca6a48276cbfe5cd65f130b7bbdeaa25d137176d5bcda1b7d854be6fa9b76",
    "src/garden/definition.py": "39b8cd21f4e88302fc3828e60e562ae0134767fc38f4a7b933397c729310d2b0",
    "src/garden/guard.py": "c57f5e1d28d497ba88054bf6702bf5d38ac6a1c74deb08815083b6dbcf83654b",
    "src/garden/publish.py": "fb8b7c70dbd7b6417e09d789fd4bda33718edee084f1a3efaaf4871f32998368",
    "src/garden/intake.py": "55e1616d43fb9977f1f51d950f27651b4d7dfe072c48878d516d85f4630076b9",
    "src/garden/worker.py": "0f2cd941d00840aa8e2fd3a07cfb19fb67bc7017e9ba5ca65c73f02dd1b2a608",
    "src/garden/handoff/__init__.py": "6775ac6c4bad944dfffed9009e84e8d4332a567bf2e0744db80b17458b3c56c8",
}
# END SOURCE_FINGERPRINTS


def _sha256_file(path: Path) -> str:
    # CRLF and LF are the same source text. Hashing raw bytes would fail a
    # Windows checkout (core.autocrlf) against fingerprints stored from LF.
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def source_fingerprint_drift(
    root: Path,
    stored: Mapping[str, str] | None = None,
) -> list[tuple[str, str | None, str | None]]:
    """Return (relative path, stored hash, actual hash) for every mismatch.

    ``actual`` is None when the watched file is missing. ``stored`` is None
    when that path has no fingerprint yet.
    """
    expected = SOURCE_FINGERPRINTS if stored is None else stored
    drifts: list[tuple[str, str | None, str | None]] = []
    for rel in WATCHED_SOURCE_FILES:
        path = root / rel
        actual = _sha256_file(path) if path.is_file() else None
        recorded = expected.get(rel)
        if actual != recorded:
            drifts.append((rel, recorded, actual))
    return drifts


def _format_fingerprint_block(hashes: Mapping[str, str]) -> str:
    lines = [_FINGERPRINT_BEGIN, "SOURCE_FINGERPRINTS: dict[str, str] = {"]
    for rel in WATCHED_SOURCE_FILES:
        lines.append(f'    "{rel}": "{hashes[rel]}",')
    lines.append("}")
    lines.append(_FINGERPRINT_END)
    return "\n".join(lines)


def _replace_fingerprint_block(source: str, replacement: str) -> str:
    begin_token = f"\n{_FINGERPRINT_BEGIN}\n"
    end_token = f"\n{_FINGERPRINT_END}\n"
    start = source.find(begin_token)
    if start < 0:
        raise RuntimeError("SOURCE_FINGERPRINTS begin marker not found")
    end = source.find(end_token, start + len(begin_token))
    if end < 0:
        raise RuntimeError("SOURCE_FINGERPRINTS end marker not found")
    end += len(end_token)
    return source[: start + 1] + replacement + "\n" + source[end:]


def _report_fingerprint_drift(drifts: list[tuple[str, str | None, str | None]]) -> None:
    script = ".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py"
    print(
        "error: watched source fingerprints changed. "
        "The formal invariants may no longer match the code.\n"
        "Revisit the invariants, then update the stored fingerprints:\n"
        f"  python3 {script} --update-fingerprint",
        file=sys.stderr,
    )
    for rel, stored, actual in drifts:
        print(f"  {rel}", file=sys.stderr)
        print(f"    stored: {stored or '(none)'}", file=sys.stderr)
        print(f"    actual: {actual or '(missing file)'}", file=sys.stderr)


def update_source_fingerprints() -> int:
    hashes: dict[str, str] = {}
    missing: list[str] = []
    for rel in WATCHED_SOURCE_FILES:
        path = REPO_ROOT / rel
        if not path.is_file():
            missing.append(rel)
            continue
        hashes[rel] = _sha256_file(path)
    if missing:
        print("error: cannot update fingerprints; missing watched files:", file=sys.stderr)
        for rel in missing:
            print(f"  {rel}", file=sys.stderr)
        return 1
    script = Path(__file__).resolve()
    source = script.read_text(encoding="utf-8")
    updated = _replace_fingerprint_block(source, _format_fingerprint_block(hashes))
    if updated == source:
        print("fingerprints already match the watched source files.")
        return 0
    script.write_text(updated, encoding="utf-8")
    print("Updated source fingerprints. Revisit the invariants if you have not already, then re-run the verifier.")
    for rel in WATCHED_SOURCE_FILES:
        print(f"  {rel} {hashes[rel]}")
    return 0


def _preflight(argv: list[str]) -> int | None:
    """Exit early on fingerprint drift or --update-fingerprint.

    Returns None when the exhaustive check should run.
    """
    if argv == ["--update-fingerprint"]:
        return update_source_fingerprints()
    if argv:
        print(
            "usage: python3 .agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py [--update-fingerprint]",
            file=sys.stderr,
        )
        return 2
    drifts = source_fingerprint_drift(REPO_ROOT)
    if drifts:
        _report_fingerprint_drift(drifts)
        return 1
    return None


if __name__ == "__main__":
    _preflight_code = _preflight(sys.argv[1:])
    if _preflight_code is not None:
        raise SystemExit(_preflight_code)

from garden.adapters.base import AgentResponse, AgentUsage
from garden.artifacts import (
    _spec_web_base_url,
    resolve_report_kind,
    resolve_spec_harvest_decisions,
)
from garden.checks import CheckExecutionResult
from garden.definition import (
    MODE_RANK,
    DefinitionError,
    load_definition_bytes,
)
from garden.engine import VERDICT_EXIT_CODES, resolve_flow_for_trigger, run_flow
from garden.guard import GuardResult, match_glob
from garden.harness import FlowSkillResolution
from garden.publish import evaluate_reflect_gate
from garden.spec import ApprovedSpecRecord, SpecDocument, TrustAnchorResult

PSTACK_SHA = "7a583913eb1b8d1a0ee76753d1a2cf072e7b54f9"
SPEC_DOC = SpecDocument(
    path="docs/specs/app.md",
    spec_id="app",
    version=1,
    status="approved",
    title="Formal Bound Spec",
    owner="@verifier",
    acceptance_criteria={"AC-001": "c1", "AC-002": "c2"},
    invariants={"INV-001": "i1"},
)


def _make_definition(
    *,
    default_mode: str = "auto_merge",
    scope: str = "all_specs",
    delegation_max_retries: int = 2,
    step_max_retries: int = 2,
    on_fail: str = "fix_and_retry",
    on_inconclusive: str = "escalate",
    prime_c2_cache_before_fix: bool = False,
    gate_checks: tuple[str, ...] = ("c1", "c2"),
) -> Any:
    if on_fail == "fix_and_retry" and default_mode == "observe_only":
        default_mode = "propose_pr"
    allowed = '["src/**"]' if default_mode != "observe_only" else "[]"
    steps_parts: list[str] = []

    if prime_c2_cache_before_fix:
        steps_parts.append(
            "[[flows.target.steps]]\n"
            'id = "s_c2_pre"\n'
            'type = "check"\n'
            'check = "c2"\n'
            'on_fail = "escalate"\n'
            'on_inconclusive = "escalate"\n'
        )

    fix_line = 'fix_step = "fix_s"\n' if on_fail == "fix_and_retry" else ""
    steps_parts.append(
        "[[flows.target.steps]]\n"
        'id = "s_c1"\n'
        'type = "check"\n'
        'check = "c1"\n'
        f'on_fail = "{on_fail}"\n'
        f"{fix_line}"
        f'on_inconclusive = "{on_inconclusive}"\n'
        f"max_retries = {min(step_max_retries, delegation_max_retries)}\n"
    )
    if on_fail == "fix_and_retry":
        steps_parts.append(
            "[[flows.target.steps]]\n"
            'id = "fix_s"\n'
            'type = "agent"\n'
            'agent = "default"\n'
            "run_on_demand = true\n"
        )
    steps_parts.append(
        "[[flows.target.steps]]\n"
        'id = "final_gate"\n'
        'type = "gate"\n'
        f"require_checks = {json.dumps(list(gate_checks))}\n"
    )
    steps_parts.append(
        "[[flows.target.steps]]\n"
        'id = "rep"\n'
        'type = "report"\n'
        'kind = "auto"\n'
    )
    toml_text = (
        "schema_version = 1\n"
        '[template]\nname = "cli"\nversion = 1\n'
        f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
        '[target_harness]\nname = "h"\nversion = 1\n'
        '[spec]\npaths = ["docs/specs/app.md"]\napproval_branch = "main"\n'
        f'[delegation]\nmode = "{default_mode}"\nallowed_paths = {allowed}\n'
        f"forbidden_paths = []\nmax_retries = {delegation_max_retries}\n"
        "max_duration_sec = 60\nmax_cost_usd = 5.0\n"
        '[checks.c1]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-001"]\n'
        '[checks.c2]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-002", "INV-001"]\n'
        '[agents.default]\nadapter = "mock"\ncommand = ["true"]\nmax_cost_usd = 2.0\n'
        f'[flows.target]\nscope = "{scope}"\n'
        + "\n".join(steps_parts)
    )
    return load_definition_bytes(toml_text.encode("utf-8"))


class _ScenarioHarness:
    """Reusable in-memory boundary harness so 10,000+ engine runs execute in ~1-2s."""

    def __init__(self, fake_root: Path) -> None:
        self.fake_root = fake_root
        self.anchor: TrustAnchorResult | None = None
        self.c1_outcomes: tuple[str, ...] = ("passed",)
        self.c2_outcomes: tuple[str, ...] = ("passed",)
        self.agent_plan: tuple[tuple[str, bool, bool], ...] = (("completed", True, False),)
        self.c1_idx = 0
        self.c2_idx = 0
        self.ag_idx = 0
        self.worktree_gen = 0
        self.check_exec_gen: dict[str, int] = {}
        self.events: list[str] = []
        self.recorded_steps: list[dict[str, Any]] = []

    def reset(
        self,
        *,
        definition: Any,
        specs_approved: bool,
        eval_changed: bool,
        force_observe_only: bool,
        c1_outcomes: tuple[str, ...],
        c2_outcomes: tuple[str, ...],
        agent_plan: tuple[tuple[str, bool, bool], ...],
    ) -> None:
        spec_rec = ApprovedSpecRecord(
            spec_id="app",
            path="docs/specs/app.md",
            version=1,
            status="approved",
            approval_branch="main",
            approval_commit="a" * 40,
            blob_sha="b" * 40,
            modified_in_head=force_observe_only,
            document=SPEC_DOC,
        )
        self.anchor = TrustAnchorResult(
            active_definition=definition,
            approval_branch="main",
            approval_commit="a" * 40,
            approved_definition_blob_sha="c" * 40,
            head_definition_blob_sha=("d" * 40 if eval_changed else "c" * 40),
            evaluation_criteria_changed=eval_changed,
            evaluation_change_reasons=("diff",) if eval_changed else (),
            specs_approved=specs_approved,
            spec_failure_reason=None if specs_approved else "spec_not_approved",
            specs=(spec_rec,) if specs_approved else (),
            force_observe_only=force_observe_only,
        )
        self.c1_outcomes = c1_outcomes
        self.c2_outcomes = c2_outcomes
        self.agent_plan = agent_plan
        self.c1_idx = 0
        self.c2_idx = 0
        self.ag_idx = 0
        self.worktree_gen = 0
        self.check_exec_gen = {}
        self.events = []
        self.recorded_steps = []

    def fake_trust_anchor(self, _root: Path, **_kwargs: Any) -> TrustAnchorResult:
        assert self.anchor is not None
        return self.anchor

    def fake_run_check(self, check_cfg, *, worktree, run_id, step_id, step_dir):
        if check_cfg.name == "c1":
            status = self.c1_outcomes[min(self.c1_idx, len(self.c1_outcomes) - 1)]
            self.c1_idx += 1
        else:
            status = self.c2_outcomes[min(self.c2_idx, len(self.c2_outcomes) - 1)]
            self.c2_idx += 1
        self.check_exec_gen[check_cfg.name] = self.worktree_gen
        self.events.append(f"check:{check_cfg.name}@{step_id}->gen{self.worktree_gen}:{status}")
        return CheckExecutionResult(
            check_name=check_cfg.name,
            kind=check_cfg.kind,
            status=status,
            reason="ok" if status == "passed" else ("exit_code_inconclusive" if status == "inconclusive" else "assertion_failed"),
            exit_code=0 if status == "passed" else (75 if status == "inconclusive" else 1),
            duration_sec=0.01,
            stdout_path=str(step_dir / "stdout.log"),
            stderr_path=str(step_dir / "stderr.log"),
            evidence_dir=str(step_dir / "evidence"),
        )

    def fake_mock_adapter(self, agent_cfg, request, *, worktree, step_dir):
        outcome, _guard_ok, mutates = self.agent_plan[min(self.ag_idx, len(self.agent_plan) - 1)]
        self.ag_idx += 1
        if mutates:
            self.worktree_gen += 1
        self.events.append(f"agent:{outcome}:mutates={mutates}->gen{self.worktree_gen}")
        q = {"prompt": "decide?"} if outcome == "needs_spec_decision" else None
        return (
            AgentResponse(
                outcome=outcome,
                summary=f"stub:{outcome}",
                changed_files=("src/app.py",) if mutates else (),
                question=q,
                usage=AgentUsage(input_tokens=10, output_tokens=5, cost_usd=0.01),
            ),
            0 if outcome == "completed" else 1,
        )

    def fake_guard(self, worktree, target_commit, delegation, **kwargs):
        idx = max(0, self.ag_idx - 1)
        _outcome, guard_ok, mutates = self.agent_plan[min(idx, len(self.agent_plan) - 1)]
        self.events.append(f"guard:ok={guard_ok}:changed={mutates}")
        return GuardResult(
            ok=guard_ok,
            violations=() if guard_ok else ("forbidden_path_violation",),
            changed_files=("src/app.py",) if mutates else (),
        )

    def fake_write_step(self, step_dir, step_data):
        self.recorded_steps.append(step_data)
        return step_dir / "step.json"

    def fake_write_run(self, run_dir, run_data, *, requested_report_kind="auto"):
        return run_dir / "run.json", run_dir / "summary.md"


def check_engine_invariants() -> dict[str, Any]:
    states_checked = 0
    violations: dict[str, list[dict[str, Any]]] = {
        "INV-VERDICT-SOUNDNESS": [],
        "INV-HARVEST-TRUST": [],
        "INV-CACHE-FRESHNESS": [],
        "INV-RETRY-BOUND": [],
        "INV-OBSERVE-ONLY-NO-AGENT": [],
    }

    def record_violation(inv: str, desc: str, trace: list[str], meta: dict[str, Any]) -> None:
        if len(violations[inv]) < 3:
            violations[inv].append({"description": desc, "trace": trace, "meta": meta})

    with tempfile.TemporaryDirectory() as tmp:
        fake_root = Path(tmp)
        h = _ScenarioHarness(fake_root)
        with (
            patch("garden.engine.repo_root", return_value=fake_root),
            patch("garden.engine.list_remotes", return_value={"origin": "https://example.invalid/r.git"}),
            patch("garden.engine.head_commit", return_value="e" * 40),
            patch("garden.engine.is_dirty", return_value=False),
            patch("garden.engine.snapshot_untracked_files", return_value={}),
            patch("garden.engine.verify_trust_anchor", side_effect=h.fake_trust_anchor),
            patch("garden.engine.run_check", side_effect=h.fake_run_check),
            patch("garden.engine.run_mock_adapter", side_effect=h.fake_mock_adapter),
            patch("garden.engine.verify_post_agent_guard", side_effect=h.fake_guard),
            patch("garden.engine.write_step_json", side_effect=h.fake_write_step),
            patch("garden.engine.write_run_artifacts", side_effect=h.fake_write_run),
        ):
            for (
                specs_approved,
                eval_changed,
                force_obs,
                scope,
                on_fail,
                on_inconclusive,
                max_retries,
                prime_cache,
            ) in itertools.product(
                (True, False),
                (True, False),
                (True, False),
                ("all_specs", "flow_checks"),
                ("abort", "escalate", "retry", "fix_and_retry"),
                ("escalate", "retry", "abort"),
                (0, 1, 2),
                (False, True),
            ):
                # Cache-priming step before fix only adds states when fix_and_retry can mutate worktree
                if prime_cache and (on_fail != "fix_and_retry" or scope != "all_specs" or max_retries == 0):
                    continue
                definition = _make_definition(
                    default_mode="auto_merge",
                    scope=scope,
                    delegation_max_retries=max_retries,
                    step_max_retries=max_retries,
                    on_fail=on_fail,
                    on_inconclusive=on_inconclusive,
                    prime_c2_cache_before_fix=prime_cache,
                    gate_checks=("c1", "c2") if scope == "all_specs" else ("c1",),
                )

                c1_seqs = [
                    ("passed",),
                    ("failed", "passed"),
                    ("failed", "failed", "passed"),
                    ("failed", "failed", "failed"),
                    ("inconclusive", "passed"),
                    ("inconclusive", "inconclusive", "inconclusive"),
                ]
                c2_seqs = [("passed",), ("failed",), ("inconclusive",)]
                agent_plans = (
                    [
                        (("completed", True, True),),
                        (("completed", True, False),),
                        (("completed", False, True),),
                        (("needs_spec_decision", True, False),),
                        (("failed", True, False),),
                    ]
                    if on_fail == "fix_and_retry"
                    else [(("completed", True, False),)]
                )

                for c1_seq, c2_seq, ag_plan in itertools.product(c1_seqs, c2_seqs, agent_plans):
                    if not specs_approved and (
                        c1_seq != ("passed",) or c2_seq != ("passed",) or ag_plan != agent_plans[0]
                    ):
                        continue
                    states_checked += 1
                    h.reset(
                        definition=definition,
                        specs_approved=specs_approved,
                        eval_changed=eval_changed,
                        force_observe_only=force_obs,
                        c1_outcomes=c1_seq,
                        c2_outcomes=c2_seq,
                        agent_plan=ag_plan,
                    )
                    res = run_flow(fake_root, "target", force=True, use_worktree=False)
                    run_data = res.run_data
                    verdict = res.verdict
                    events = list(h.events)
                    meta = {
                        "specs_approved": specs_approved,
                        "eval_changed": eval_changed,
                        "force_obs": force_obs,
                        "scope": scope,
                        "on_fail": on_fail,
                        "on_inconclusive": on_inconclusive,
                        "max_retries": max_retries,
                        "prime_cache": prime_cache,
                        "c1_seq": c1_seq,
                        "c2_seq": c2_seq,
                        "agent_plan": ag_plan,
                        "verdict": verdict,
                    }

                    if res.exit_code != VERDICT_EXIT_CODES[verdict]:
                        record_violation(
                            "INV-VERDICT-SOUNDNESS",
                            f"exit_code {res.exit_code} does not match verdict {verdict}",
                            events,
                            meta,
                        )
                    if not specs_approved and verdict != "NEEDS_HUMAN":
                        record_violation(
                            "INV-VERDICT-SOUNDNESS",
                            f"unapproved spec produced {verdict} instead of NEEDS_HUMAN",
                            events,
                            meta,
                        )
                    if any("guard:ok=False" in e for e in events) and verdict != "NEEDS_HUMAN":
                        record_violation(
                            "INV-VERDICT-SOUNDNESS",
                            f"post-agent guard violation produced {verdict} instead of NEEDS_HUMAN",
                            events,
                            meta,
                        )
                    if any("agent:needs_spec_decision" in e for e in events) and verdict != "NEEDS_HUMAN":
                        record_violation(
                            "INV-VERDICT-SOUNDNESS",
                            f"needs_spec_decision produced {verdict} instead of NEEDS_HUMAN",
                            events,
                            meta,
                        )
                    any_crit_inconc = any(
                        v.get("verdict") == "inconclusive"
                        for v in (run_data.get("criteria_results") or {}).values()
                    )
                    if any_crit_inconc and verdict == "SATISFIED":
                        record_violation(
                            "INV-VERDICT-SOUNDNESS",
                            "inconclusive criterion still yielded SATISFIED",
                            events,
                            meta,
                        )
                    if verdict == "SATISFIED":
                        for cid, info in (run_data.get("criteria_results") or {}).items():
                            if info.get("verdict") not in ("satisfied", "not_evaluated"):
                                record_violation(
                                    "INV-VERDICT-SOUNDNESS",
                                    f"SATISFIED while criterion {cid} is {info.get('verdict')}",
                                    events,
                                    meta,
                                )

                    report_kind = resolve_report_kind(run_data, "auto")
                    eff_mode = (run_data.get("effective_delegation") or {}).get("mode")
                    if eval_changed and eff_mode == "auto_merge":
                        record_violation(
                            "INV-HARVEST-TRUST",
                            "evaluation_criteria_changed=True allowed auto_merge mode",
                            events,
                            meta,
                        )
                    if force_obs and eff_mode != "observe_only":
                        record_violation(
                            "INV-HARVEST-TRUST",
                            f"force_observe_only=True allowed mode={eff_mode}",
                            events,
                            meta,
                        )
                    if report_kind == "harvest" and (
                        verdict != "SATISFIED" or scope != "all_specs" or eval_changed
                    ):
                        record_violation(
                            "INV-HARVEST-TRUST",
                            f"illegal harvest report emitted (verdict={verdict}, scope={scope}, eval_changed={eval_changed})",
                            events,
                            meta,
                        )

                    # Also verify PR triggers and unmerged verified_commit candidates never emit harvest
                    if verdict == "SATISFIED" and scope == "all_specs" and not eval_changed:
                        for pr_ev in ("pull_request", "pull_request_target", "issue_comment"):
                            pr_probe = dict(run_data)
                            pr_probe["trigger"] = {"event": pr_ev}
                            if resolve_report_kind(pr_probe, "auto") == "harvest":
                                record_violation(
                                    "INV-HARVEST-TRUST",
                                    f"PR trigger event '{pr_ev}' illegally emitted harvest",
                                    events,
                                    meta,
                                )
                        cand_probe = dict(run_data)
                        cand_probe["verified_commit"] = "f" * 40
                        if resolve_report_kind(cand_probe, "auto") == "harvest":
                            record_violation(
                                "INV-HARVEST-TRUST",
                                "unmerged verified_commit candidate illegally emitted harvest",
                                events,
                                meta,
                            )

                    gate_records = [s for s in h.recorded_steps if s.get("type") == "gate"]
                    if gate_records and verdict == "SATISFIED":
                        latest_gen = h.worktree_gen
                        for cname in gate_records[-1]["checks"].keys():
                            exec_gen = h.check_exec_gen.get(cname, -1)
                            if exec_gen != latest_gen:
                                record_violation(
                                    "INV-CACHE-FRESHNESS",
                                    f"gate passed using stale check '{cname}' from worktree gen {exec_gen} != latest gen {latest_gen}",
                                    events,
                                    meta,
                                )

                    if run_data["retries_used"] > max_retries:
                        record_violation(
                            "INV-RETRY-BOUND",
                            f"retries_used={run_data['retries_used']} exceeded max_retries={max_retries}",
                            events,
                            meta,
                        )

                    if eff_mode == "observe_only" and any(e.startswith("agent:") for e in events):
                        record_violation(
                            "INV-OBSERVE-ONLY-NO-AGENT",
                            "fix_and_retry invoked an agent step despite effective delegation mode being observe_only",
                            events,
                            meta,
                        )

    return {"states_checked": states_checked, "violations": violations}


def check_delegation_monotonicity() -> dict[str, Any]:
    """Exhaustively check INV-DELEGATION-MONOTONICITY over bounded delegation overrides."""
    from garden.definition import DelegationConfig, _merge_strict_delegation

    states_checked = 0
    violations: list[dict[str, Any]] = []

    modes = ("observe_only", "propose_pr", "auto_merge")
    allowed_sets = ((), ("src/**",), ("src/**", "tests/**"))
    retries_vals = (0, 1, 2)
    cost_vals = (0.0, 2.0, 5.0)
    req_check_sets = ((), ("c1",), ("c1", "c2"))
    valid_checks = {"c1", "c2"}

    for (
        base_mode,
        flow_mode,
        base_allowed,
        flow_allowed,
        base_ret,
        flow_ret,
        base_cost,
        flow_cost,
        base_req,
        flow_req,
    ) in itertools.product(
        modes,
        modes,
        allowed_sets,
        allowed_sets,
        retries_vals,
        retries_vals,
        cost_vals,
        cost_vals,
        req_check_sets,
        req_check_sets,
    ):
        if base_mode == "observe_only" and base_allowed:
            continue
        if base_mode != "observe_only" and not base_allowed:
            continue
        states_checked += 1
        base = DelegationConfig(
            mode=base_mode,
            allowed_paths=base_allowed,
            forbidden_paths=(".garden/**", "docs/specs/app.md"),
            max_retries=base_ret,
            max_duration_sec=60,
            max_cost_usd=base_cost,
            require_checks=base_req,
        )
        override = {
            "mode": flow_mode,
            "allowed_paths": list(flow_allowed),
            "forbidden_paths": [],
            "max_retries": flow_ret,
            "max_duration_sec": 60,
            "max_cost_usd": flow_cost,
            "require_checks": list(flow_req),
        }
        should_reject = (
            MODE_RANK[flow_mode] > MODE_RANK[base_mode]
            or (flow_mode == "observe_only" and bool(flow_allowed))
            or (flow_mode != "observe_only" and not flow_allowed)
            or (not set(flow_allowed).issubset(set(base_allowed)))
            or flow_ret > base_ret
            or flow_cost > base_cost
            or (not set(base_req).issubset(set(flow_req)))
        )
        try:
            eff = _merge_strict_delegation(base, override, "flows.f1.delegation", valid_checks)
        except DefinitionError:
            if not should_reject and len(violations) < 3:
                violations.append(
                    {
                        "description": "valid stricter delegation was unexpectedly rejected",
                        "meta": {
                            "base": (base_mode, base_allowed, base_ret, base_cost, base_req),
                            "flow": (flow_mode, flow_allowed, flow_ret, flow_cost, flow_req),
                        },
                    }
                )
            continue

        if should_reject and len(violations) < 3:
            violations.append(
                {
                    "description": "relaxed delegation was accepted by validator",
                    "meta": {
                        "base": (base_mode, base_allowed, base_ret, base_cost, base_req),
                        "flow": (flow_mode, flow_allowed, flow_ret, flow_cost, flow_req),
                    },
                }
            )
        if ".garden/**" not in eff.forbidden_paths or "docs/specs/app.md" not in eff.forbidden_paths:
            if len(violations) < 3:
                violations.append(
                    {
                        "description": "mandatory forbidden_paths missing from effective delegation",
                        "meta": {"forbidden_paths": eff.forbidden_paths},
                    }
                )

    return {"states_checked": states_checked, "violations": violations}


def check_guard_and_reflect_invariants() -> dict[str, Any]:
    """Exhaustively check INV-GUARD-PATH-SOUNDNESS and INV-REFLECT-GATE-SOUNDNESS."""
    guard_states = 0
    guard_violations: list[dict[str, Any]] = []

    patterns_and_oracle = [
        (".garden/**", lambda norm: norm.startswith(".garden/")),
        (".github/workflows/**", lambda norm: norm.startswith(".github/workflows/")),
        ("docs/specs/**", lambda norm: norm.startswith("docs/specs/")),
        ("src/**", lambda norm: norm.startswith("src/")),
        ("src/*.py", lambda norm: norm.startswith("src/") and "/" not in norm[4:] and norm.endswith(".py")),
    ]
    prefixes = ("", "./", "././")
    sample_paths = (
        ".garden/garden.toml",
        ".garden/runs/r1/run.json",
        "garden/garden.toml",
        "garden/cli.py",
        ".github/workflows/ci.yml",
        "github/workflows/ci.yml",
        "docs/specs/app.md",
        "docs/specs/sub/app.md",
        "docs/README.md",
        "src/a.py",
        "src/nested/b.py",
        "src/a.txt",
        "tests/test_a.py",
    )
    for (pat, oracle), pref, raw_p in itertools.product(
        patterns_and_oracle, prefixes, sample_paths
    ):
        guard_states += 1
        candidate = pref + raw_p
        actual = match_glob(candidate, pat)
        expected = oracle(raw_p)
        if actual != expected and len(guard_violations) < 3:
            guard_violations.append(
                {
                    "description": f"match_glob({candidate!r}, {pat!r}) returned {actual}, expected {expected}",
                    "meta": {"path": candidate, "pattern": pat, "actual": actual, "expected": expected},
                }
            )

    reflect_states = 0
    reflect_violations: list[dict[str, Any]] = []
    target_sha = "a" * 40
    changed_sha = "b" * 40
    verdicts = ("SATISFIED", "UNSATISFIED", "INCONCLUSIVE", "NEEDS_HUMAN", "ABORTED")
    modes = ("observe_only", "propose_pr", "auto_merge")
    scopes = ("all_specs", "flow_checks")
    branches = (None, "garden/run-1")
    verified_commits = (None, target_sha, changed_sha)
    criteria_variants = (
        {"AC-001": {"verdict": "satisfied"}},
        {"AC-001": {"verdict": "satisfied"}, "INV-001": {"verdict": "not_evaluated"}},
        {"AC-001": {"verdict": "inconclusive"}},
        {},
    )
    for verdict, mode, eval_changed, scope, branch, v_commit, on_base, crit in itertools.product(
        verdicts, modes, (False, True), scopes, branches, verified_commits, (True, False), criteria_variants
    ):
        reflect_states += 1
        run_data = {
            "run_id": "r1",
            "verdict": verdict,
            "target": {"commit": target_sha, "evaluation_criteria_changed": eval_changed},
            "effective_delegation": {"mode": mode},
            "flow_scope": scope,
            "worktree_branch": branch,
            "verified_commit": v_commit,
            "criteria_results": crit,
        }
        decision = evaluate_reflect_gate(run_data, target_on_base=on_base)
        all_crit_ok = bool(crit) and all(v.get("verdict") == "satisfied" for v in crit.values())
        has_verified_diff = branch is not None and v_commit is not None and v_commit != target_sha

        # Safety property 1: auto_merge only when every safety precondition holds
        if decision.allowed_action == "auto_merge":
            if not (
                verdict == "SATISFIED"
                and mode == "auto_merge"
                and has_verified_diff
                and on_base
                and not eval_changed
                and scope == "all_specs"
                and all_crit_ok
            ):
                if len(reflect_violations) < 3:
                    reflect_violations.append(
                        {
                            "description": "evaluate_reflect_gate allowed auto_merge without all safety preconditions",
                            "meta": run_data | {"target_on_base": on_base, "decision": decision.to_dict()},
                        }
                    )

        # Safety property 2: non-SATISFIED or observe_only must always be blocked
        if (verdict != "SATISFIED" or mode == "observe_only") and decision.allowed_action != "blocked":
            if len(reflect_violations) < 3:
                reflect_violations.append(
                    {
                        "description": f"expected blocked for verdict={verdict}, mode={mode}, got {decision.allowed_action}",
                        "meta": run_data | {"target_on_base": on_base, "decision": decision.to_dict()},
                    }
                )

        # Safety property 3: propose_pr / auto_merge never allowed without verified_commit diff on base
        if decision.allowed_action in ("propose_pr", "auto_merge") and (not has_verified_diff or not on_base):
            if len(reflect_violations) < 3:
                reflect_violations.append(
                    {
                        "description": f"allowed {decision.allowed_action} without verified_commit diff on base_branch",
                        "meta": run_data | {"target_on_base": on_base, "decision": decision.to_dict()},
                    }
                )

    return {
        "guard_states_checked": guard_states,
        "reflect_states_checked": reflect_states,
        "guard_violations": guard_violations,
        "reflect_violations": reflect_violations,
    }


def _make_thin_definition(
    *,
    default_mode: str = "propose_pr",
    delegation_max_retries: int = 1,
    agent_count: int = 1,
    default_agent: str | None = None,
    include_proposed_check: bool = False,
) -> Any:
    allowed = '["src/**"]' if default_mode != "observe_only" else "[]"
    agents_block = ""
    if agent_count >= 1:
        agents_block += (
            "[agents.a1]\n"
            'adapter = "mock"\n'
            'command = ["true"]\n'
            "max_cost_usd = 2.0\n"
        )
    if agent_count >= 2:
        agents_block += (
            "[agents.a2]\n"
            'adapter = "mock"\n'
            'command = ["true"]\n'
            "max_cost_usd = 2.0\n"
        )
    wf_block = f'[workflow]\ndefault_agent = "{default_agent}"\n' if default_agent else ""
    proposed_block = (
        '[checks.c_prop]\nkind = "check"\nstatus = "proposed"\ncommand = ["true"]\ncovers = ["AC-001"]\n'
        if include_proposed_check
        else ""
    )
    toml_text = (
        "schema_version = 1\n"
        '[template]\nname = "cli"\nversion = 1\n'
        f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
        '[target_harness]\nname = "h"\nversion = 1\n'
        '[spec]\npaths = ["docs/specs/app.md"]\napproval_branch = "main"\n'
        f'[delegation]\nmode = "{default_mode}"\nallowed_paths = {allowed}\n'
        f"forbidden_paths = []\nmax_retries = {delegation_max_retries}\n"
        "max_duration_sec = 60\nmax_cost_usd = 5.0\n"
        '[checks.c1]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-001"]\n'
        '[checks.c2]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-002", "INV-001"]\n'
        f"{proposed_block}"
        f"{agents_block}"
        f"{wf_block}"
    )
    return load_definition_bytes(toml_text.encode("utf-8"))


def check_synthesized_flow_invariants() -> dict[str, Any]:
    """Exhaustively check all safety invariants on thin-TOML synthesized `verify` and `implement` flows."""
    violations: dict[str, list[dict[str, Any]]] = {
        "INV-VERDICT-SOUNDNESS": [],
        "INV-HARVEST-TRUST": [],
        "INV-CACHE-FRESHNESS": [],
        "INV-RETRY-BOUND": [],
        "INV-OBSERVE-ONLY-NO-AGENT": [],
        "INV-DELEGATION-MONOTONICITY": [],
        "INV-REFLECT-GATE-SOUNDNESS": [],
    }
    states_checked = 0

    def record(inv: str, desc: str, meta: dict[str, Any], trace: list[str] | None = None) -> None:
        if len(violations[inv]) < 3:
            entry: dict[str, Any] = {"description": desc, "meta": meta}
            if trace is not None:
                entry["trace"] = list(trace)
            violations[inv].append(entry)

    # Part 1: Exhaustive synthesis structure & delegation monotonicity matrix
    for mode, max_ret, agent_cnt, def_agent, has_prop in itertools.product(
        ("observe_only", "propose_pr", "auto_merge"),
        (0, 1, 2),
        (0, 1, 2),
        (None, "a1"),
        (False, True),
    ):
        if def_agent is not None and agent_cnt == 0:
            continue
        states_checked += 1
        should_reject = mode != "observe_only" and agent_cnt >= 2 and def_agent is None
        try:
            defn = _make_thin_definition(
                default_mode=mode,
                delegation_max_retries=max_ret,
                agent_count=agent_cnt,
                default_agent=def_agent,
                include_proposed_check=has_prop,
            )
        except DefinitionError:
            if not should_reject:
                record(
                    "INV-DELEGATION-MONOTONICITY",
                    "valid thin TOML rejected unexpectedly",
                    {"mode": mode, "max_ret": max_ret, "agent_cnt": agent_cnt, "def_agent": def_agent},
                )
            continue

        if should_reject:
            record(
                "INV-DELEGATION-MONOTONICITY",
                "ambiguous multi-agent thin TOML without workflow.default_agent was accepted",
                {"mode": mode, "max_ret": max_ret, "agent_cnt": agent_cnt},
            )
            continue

        v_flow = defn.flows.get("verify")
        if v_flow is None:
            record("INV-DELEGATION-MONOTONICITY", "synthesized verify flow missing", {"mode": mode})
            continue
        if (
            v_flow.delegation.mode != "observe_only"
            or v_flow.delegation.allowed_paths != ()
            or v_flow.delegation.max_retries != 0
            or ".garden/**" not in v_flow.delegation.forbidden_paths
            or "docs/specs/app.md" not in v_flow.delegation.forbidden_paths
        ):
            record(
                "INV-DELEGATION-MONOTONICITY",
                "synthesized verify flow violated strict observe_only or forbidden_paths",
                {"mode": mode, "verify_delegation": str(v_flow.delegation)},
            )
        if any(s.type == "agent" for s in v_flow.steps):
            record(
                "INV-OBSERVE-ONLY-NO-AGENT",
                "synthesized verify flow contained an agent step",
                {"steps": [s.id for s in v_flow.steps]},
            )
        # Synthesized triggers must always route CI events to observe_only verify
        for ev, act in (("pull_request", "opened"), ("pull_request", "synchronize"), ("push", None), ("workflow_dispatch", None)):
            resolved = resolve_flow_for_trigger(defn, event=ev, action=act)
            if resolved is None or resolved[1] != "verify":
                record(
                    "INV-OBSERVE-ONLY-NO-AGENT",
                    f"synthesized trigger for {ev}/{act} did not resolve to verify: {resolved}",
                    {"event": ev, "action": act},
                )

        expect_impl = mode != "observe_only" and agent_cnt >= 1
        if expect_impl and "implement" not in defn.flows:
            record("INV-DELEGATION-MONOTONICITY", "expected synthesized implement flow missing", {"mode": mode})
        if not expect_impl and "implement" in defn.flows:
            record(
                "INV-OBSERVE-ONLY-NO-AGENT",
                "implement flow synthesized despite observe_only or zero agents",
                {"mode": mode, "agent_cnt": agent_cnt},
            )
        if "implement" in defn.flows:
            i_flow = defn.flows["implement"]
            if (
                MODE_RANK[i_flow.delegation.mode] > MODE_RANK[defn.delegation.mode]
                or i_flow.delegation.max_retries > defn.delegation.max_retries
                or ".garden/**" not in i_flow.delegation.forbidden_paths
                or "docs/specs/app.md" not in i_flow.delegation.forbidden_paths
            ):
                record(
                    "INV-DELEGATION-MONOTONICITY",
                    "synthesized implement flow relaxed delegation or dropped mandatory forbidden_paths",
                    {"mode": mode, "impl_delegation": str(i_flow.delegation)},
                )

    # Part 2: Bounded exhaustive real-code `run_flow` exploration on synthesized flows
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target_sha = "c" * 40
        verified_sha = "d" * 40

        for flow_name, default_mode, max_retries in itertools.product(
            ("verify", "implement"),
            ("propose_pr", "auto_merge"),
            (0, 1, 2),
        ):
            defn = _make_thin_definition(
                default_mode=default_mode,
                delegation_max_retries=max_retries,
                agent_count=1,
            )
            agent_modes = (
                (("completed", True, True),)
                if flow_name == "verify"
                else (
                    ("completed", True, True),
                    ("completed", True, False),
                    ("needs_spec_decision", False, True),
                    ("blocked", False, True),
                )
            )
            c1_seqs = (
                (("passed",), ("failed",), ("inconclusive",))
                if flow_name == "verify" or max_retries == 0
                else (("passed",), ("failed", "passed"), ("failed", "failed", "failed"), ("inconclusive",))
            )
            for (
                specs_approved,
                eval_changed,
                force_obs,
                trigger_event,
                c1_seq,
                c2_status,
                (ag_outcome, ag_mutates, guard_ok),
            ) in itertools.product(
                (True, False),
                (False, True),
                (False, True),
                ("push", "pull_request"),
                c1_seqs,
                ("passed", "failed"),
                agent_modes,
            ):
                states_checked += 1
                anchor = TrustAnchorResult(
                    active_definition=defn,
                    approval_branch="main",
                    approval_commit="b" * 40 if specs_approved else None,
                    approved_definition_blob_sha="e" * 40,
                    head_definition_blob_sha="e" * 40 if not eval_changed else "f" * 40,
                    evaluation_criteria_changed=eval_changed,
                    evaluation_change_reasons=("garden_definition_differs",) if eval_changed else (),
                    specs_approved=specs_approved,
                    spec_failure_reason=None if specs_approved else "spec_not_approved",
                    specs=(
                        ApprovedSpecRecord(
                            spec_id="app",
                            path="docs/specs/app.md",
                            version=1,
                            status="approved",
                            approval_branch="main",
                            approval_commit="b" * 40,
                            blob_sha="1" * 40,
                            modified_in_head=False,
                            document=SPEC_DOC,
                        ),
                    )
                    if specs_approved
                    else (),
                    force_observe_only=force_obs,
                )

                trace: list[str] = []
                state = {"gen": 0, "c1_idx": 0, "agent_calls": 0, "last_gen": {}}

                def fake_run_check(check_cfg, *, worktree, run_id, step_id, step_dir):
                    if check_cfg.name == "c1":
                        idx = min(state["c1_idx"], len(c1_seq) - 1)
                        st = c1_seq[idx]
                        state["c1_idx"] += 1
                    else:
                        st = c2_status
                    state["last_gen"][check_cfg.name] = state["gen"]
                    trace.append(f"check:{check_cfg.name}@{step_id}->gen{state['gen']}:{st}")
                    return CheckExecutionResult(
                        check_name=check_cfg.name,
                        kind=check_cfg.kind,
                        status=st,
                        reason=st,
                        exit_code=0 if st == "passed" else (75 if st == "inconclusive" else 1),
                        duration_sec=0.001,
                        stdout_path=str(step_dir / "stdout.log"),
                        stderr_path=str(step_dir / "stderr.log"),
                        evidence_dir=str(step_dir / "evidence"),
                        detail=st,
                    )

                def fake_mock_adapter(agent_cfg, request, *, worktree, step_dir):
                    state["agent_calls"] += 1
                    if ag_mutates and guard_ok:
                        state["gen"] += 1
                    trace.append(f"agent:{request.step_id}:{ag_outcome}:mut={ag_mutates}:g={guard_ok}->gen{state['gen']}")
                    question = (
                        {"prompt": "decide?", "options": ["A", "B"]}
                        if ag_outcome == "needs_spec_decision"
                        else None
                    )
                    return (
                        AgentResponse(
                            outcome=ag_outcome,
                            summary=ag_outcome,
                            changed_files=("src/x.py",) if ag_mutates else (),
                            question=question,
                            usage=AgentUsage(cost_usd=0.01),
                        ),
                        0,
                    )

                def fake_guard(*args, **kwargs):
                    return GuardResult(
                        ok=guard_ok,
                        violations=() if guard_ok else ("forbidden_path:.garden/garden.toml",),
                        changed_files=("src/x.py",) if ag_mutates else (),
                    )

                def fake_commit(*args, **kwargs):
                    return verified_sha if state["gen"] > 0 else None

                meta = {
                    "flow": flow_name,
                    "default_mode": default_mode,
                    "max_retries": max_retries,
                    "specs_approved": specs_approved,
                    "eval_changed": eval_changed,
                    "force_obs": force_obs,
                    "trigger_event": trigger_event,
                    "c1_seq": c1_seq,
                    "c2_status": c2_status,
                    "agent": (ag_outcome, ag_mutates, guard_ok),
                }

                with (
                    patch("garden.engine.repo_root", return_value=root),
                    patch("garden.engine.list_remotes", return_value={"origin": "https://example.invalid/r.git"}),
                    patch("garden.engine.head_commit", return_value=target_sha),
                    patch("garden.engine.is_dirty", return_value=False),
                    patch("garden.engine.verify_trust_anchor", return_value=anchor),
                    patch("garden.engine.snapshot_untracked_files", return_value={}),
                    patch("garden.engine.run_check", side_effect=fake_run_check),
                    patch("garden.engine.run_mock_adapter", side_effect=fake_mock_adapter),
                    patch("garden.engine.verify_post_agent_guard", side_effect=fake_guard),
                    patch("garden.engine._commit_verified_worktree_changes", side_effect=fake_commit),
                    patch("garden.engine.build_step_skill_context", return_value=([], [])),
                    patch(
                        "garden.engine.resolve_flow_skill",
                        return_value=FlowSkillResolution(
                            name="garden-flow",
                            path="/stub/skills/garden-flow/SKILL.md",
                            source="nursery",
                        ),
                    ),
                    patch("garden.engine.write_run_artifacts"),
                    patch("garden.engine.write_step_json"),
                ):
                    res = run_flow(
                        root,
                        flow_name,
                        trigger_event=trigger_event,
                        use_worktree=False,
                        force=True,
                    )

                rd = res.run_data
                eff_mode = rd["effective_delegation"]["mode"]

                # INV-VERDICT-SOUNDNESS
                if VERDICT_EXIT_CODES[res.verdict] != res.exit_code:
                    record("INV-VERDICT-SOUNDNESS", "exit_code mismatch on synthesized flow", meta, trace)
                if not specs_approved and res.verdict != "NEEDS_HUMAN":
                    record("INV-VERDICT-SOUNDNESS", "unapproved spec did not yield NEEDS_HUMAN", meta, trace)
                if res.verdict == "SATISFIED":
                    if not specs_approved or (state["agent_calls"] > 0 and (not guard_ok or ag_outcome != "completed")):
                        record("INV-VERDICT-SOUNDNESS", "SATISFIED despite invalid preconditions/guard/agent", meta, trace)
                    for cid, cres in rd["criteria_results"].items():
                        if cres["verdict"] != "satisfied":
                            record("INV-VERDICT-SOUNDNESS", f"SATISFIED with {cid}={cres['verdict']}", meta, trace)

                # INV-OBSERVE-ONLY-NO-AGENT
                if (flow_name == "verify" or force_obs or eff_mode == "observe_only") and state["agent_calls"] > 0:
                    record("INV-OBSERVE-ONLY-NO-AGENT", "agent invoked on observe_only synthesized flow", meta, trace)

                # INV-RETRY-BOUND
                if rd["retries_used"] > rd["effective_delegation"]["max_retries"]:
                    record("INV-RETRY-BOUND", f"retries_used={rd['retries_used']} exceeded cap", meta, trace)

                # INV-CACHE-FRESHNESS
                if res.verdict == "SATISFIED" and state["gen"] > 0:
                    for cname in ("c1", "c2"):
                        if state["last_gen"].get(cname) != state["gen"]:
                            record(
                                "INV-CACHE-FRESHNESS",
                                f"stale {cname} result gen={state['last_gen'].get(cname)} != cur={state['gen']}",
                                meta,
                                trace,
                            )

                # INV-HARVEST-TRUST
                rkind = resolve_report_kind(rd, "auto")
                if eval_changed and eff_mode == "auto_merge":
                    record("INV-HARVEST-TRUST", "auto_merge retained despite eval_changed", meta, trace)
                if rkind == "harvest":
                    has_unmerged_diff = bool(rd.get("verified_commit")) and rd.get("verified_commit") != target_sha
                    if eval_changed or trigger_event == "pull_request" or has_unmerged_diff or res.verdict != "SATISFIED":
                        record("INV-HARVEST-TRUST", f"unsafe harvest emitted on synthesized {flow_name}", meta, trace)

                # INV-REFLECT-GATE-SOUNDNESS
                dec = evaluate_reflect_gate(rd, target_on_base=True)
                if dec.allowed_action == "auto_merge" and (
                    eval_changed or res.verdict != "SATISFIED" or eff_mode != "auto_merge" or flow_name == "verify"
                ):
                    record("INV-REFLECT-GATE-SOUNDNESS", "unsafe auto_merge allowed on synthesized flow", meta, trace)
                if flow_name == "verify" and dec.allowed_action != "blocked":
                    record("INV-REFLECT-GATE-SOUNDNESS", "synthesized verify was not blocked by reflect gate", meta, trace)

    return {"states_checked": states_checked, "violations": violations}


def check_per_spec_harvest_invariants() -> dict[str, Any]:
    """Exhaustively verify INV-HARVEST-TRUST on per-spec `resolve_spec_harvest_decisions` (§4.3 & §6.5)."""
    violations: list[dict[str, Any]] = []
    states_checked = 0

    for (
        flow_scope,
        eval_changed,
        trigger_event,
        has_unmerged,
        head_matches_approval,
        overall_verdict,
        spec_a_verdict,
        spec_b_verdict,
        spec_a_has_criteria,
    ) in itertools.product(
        ("all_specs", "flow_checks"),
        (False, True),
        ("push", "workflow_dispatch", "pull_request", "pull_request_target", "issue_comment"),
        (False, True),
        (True, False),
        ("SATISFIED", "UNSATISFIED", "INCONCLUSIVE", "NEEDS_HUMAN", "ABORTED"),
        ("satisfied", "unsatisfied", "inconclusive", "not_evaluated"),
        ("satisfied", "unsatisfied"),
        (True, False),
    ):
        states_checked += 1
        target_sha = "a" * 40
        approval_sha = target_sha if head_matches_approval else ("e" * 40)
        verified_sha = ("b" * 40) if has_unmerged else None
        run_data = {
            "flow_scope": flow_scope,
            "verdict": overall_verdict,
            "target": {
                "commit": target_sha,
                "evaluation_criteria_changed": eval_changed,
            },
            "trigger": {"event": trigger_event},
            "verified_commit": verified_sha,
            "versions": {
                "specs": [
                    {"spec_id": "spec_a", "approval_commit": approval_sha},
                    {"spec_id": "spec_b", "approval_commit": approval_sha},
                ]
            },
            "spec_results": {
                "spec_a": {
                    "spec_version": 1,
                    "blob_sha": "1" * 40,
                    "tracking_issue": 40,
                    "verdict": spec_a_verdict,
                    "criteria": ["AC-001"] if spec_a_has_criteria else [],
                },
                "spec_b": {
                    "spec_version": 1,
                    "blob_sha": "2" * 40,
                    "tracking_issue": 41,
                    "verdict": spec_b_verdict,
                    "criteria": ["AC-002"],
                },
            },
        }
        decisions = resolve_spec_harvest_decisions(run_data)
        dec_a = decisions["spec_a"]
        integrated_ok = (
            flow_scope == "all_specs"
            and not eval_changed
            and trigger_event not in ("pull_request", "pull_request_target", "issue_comment")
            and not has_unmerged
            and head_matches_approval
        )
        run_allows_harvest = overall_verdict in ("SATISFIED", "UNSATISFIED")
        expect_harvest_a = (
            integrated_ok
            and run_allows_harvest
            and spec_a_verdict == "satisfied"
            and spec_a_has_criteria
        )
        expect_no_withdraw_a = (
            integrated_ok
            and not run_allows_harvest
            and spec_a_verdict == "satisfied"
            and spec_a_has_criteria
        )

        if not integrated_ok and dec_a["action"] != "none":
            if len(violations) < 3:
                violations.append(
                    {
                        "description": f"non-integrated run emitted action={dec_a['action']} for spec_a",
                        "meta": {
                            "flow_scope": flow_scope,
                            "eval_changed": eval_changed,
                            "trigger_event": trigger_event,
                            "has_unmerged": has_unmerged,
                            "head_matches_approval": head_matches_approval,
                        },
                    }
                )
        if dec_a["action"] == "harvest" and not expect_harvest_a:
            if len(violations) < 3:
                violations.append(
                    {
                        "description": "unsafe per-spec harvest allowed for spec_a",
                        "meta": {
                            "flow_scope": flow_scope,
                            "eval_changed": eval_changed,
                            "trigger_event": trigger_event,
                            "has_unmerged": has_unmerged,
                            "head_matches_approval": head_matches_approval,
                            "overall_verdict": overall_verdict,
                            "spec_a_verdict": spec_a_verdict,
                            "spec_a_has_criteria": spec_a_has_criteria,
                        },
                    }
                )
        if expect_harvest_a and dec_a["action"] != "harvest":
            if len(violations) < 3:
                violations.append(
                    {
                        "description": f"eligible satisfied spec_a blocked (action={dec_a['action']})",
                        "meta": {
                            "overall_verdict": overall_verdict,
                            "spec_b_verdict": spec_b_verdict,
                        },
                    }
                )
        if expect_no_withdraw_a and dec_a["action"] != "none":
            if len(violations) < 3:
                violations.append(
                    {
                        "description": f"satisfied spec_a falsely withdrawn during {overall_verdict} (action={dec_a['action']})",
                        "meta": {
                            "overall_verdict": overall_verdict,
                            "spec_a_verdict": spec_a_verdict,
                        },
                    }
                )

    return {"states_checked": states_checked, "violations": violations}


def check_external_harvest_invariants() -> dict[str, Any]:
    """Exhaustively check External Control Plane harvest gating & spec-link provenance.

    Proves within the bounded External-mode state space that:
      - `resolve_report_kind` emits `harvest` iff target commit matches `target.base_commit`,
        every spec's `approval_commit` matches `control_plane.approval_commit`, `flow_scope == "all_specs"`,
        `not evaluation_criteria_changed`, non-PR trigger, no unmerged candidate, and `verdict == "SATISFIED"`.
      - `resolve_spec_harvest_decisions` emits `harvest` for a satisfied spec iff the run is
        External-integrated and `verdict in ("SATISFIED", "UNSATISFIED")`, and never emits
        harvest/withdraw on non-integrated runs.
      - `_spec_web_base_url` uses `control_plane.remote` exclusively in External mode and
        never falls back to `target.remote`.
    """
    violations: list[dict[str, Any]] = []
    states_checked = 0

    target_sha = "a" * 40
    cp_sha = "c" * 40
    other_sha = "d" * 40

    for (
        verdict,
        flow_scope,
        eval_changed,
        trigger_event,
        target_base_state,
        cp_anchor_state,
        has_unmerged,
        cp_remote_state,
    ) in itertools.product(
        ("SATISFIED", "UNSATISFIED", "INCONCLUSIVE", "NEEDS_HUMAN"),
        ("all_specs", "flow_checks"),
        (False, True),
        ("schedule", "push", "pull_request"),
        ("matches", "differs", "missing"),
        ("matches", "differs", "missing"),
        (False, True),
        ("valid", "none"),
    ):
        states_checked += 1
        target_base = (
            target_sha
            if target_base_state == "matches"
            else (other_sha if target_base_state == "differs" else None)
        )
        cp_approval = cp_sha if cp_anchor_state != "missing" else None
        spec_approval = (
            cp_sha
            if cp_anchor_state == "matches"
            else (other_sha if cp_anchor_state == "differs" else "")
        )
        verified_sha = ("b" * 40) if has_unmerged else None
        cp_remote = (
            "https://github.com/org/control-plane.git"
            if cp_remote_state == "valid"
            else None
        )

        run_data = {
            "flow_scope": flow_scope,
            "verdict": verdict,
            "target": {
                "remote": "https://github.com/org/target-app.git",
                "commit": target_sha,
                "base_commit": target_base,
                "evaluation_criteria_changed": eval_changed,
            },
            "control_plane": {
                "mode": "external",
                "hub_id": "hub-formal",
                "remote": cp_remote,
                "approval_branch": "main",
                "approval_commit": cp_approval,
            },
            "trigger": {"event": trigger_event},
            "verified_commit": verified_sha,
            "versions": {
                "specs": [
                    {
                        "spec_id": "ext_spec",
                        "path": "gardens/target-app/specs/main.md",
                        "approval_commit": spec_approval,
                    }
                ]
            },
            "spec_results": {
                "ext_spec": {
                    "spec_version": 1,
                    "blob_sha": "1" * 40,
                    "tracking_issue": 10,
                    "verdict": "satisfied",
                    "criteria": ["AC-001"],
                }
            },
        }

        expected_integrated = (
            flow_scope == "all_specs"
            and not eval_changed
            and trigger_event != "pull_request"
            and not has_unmerged
            and target_base_state == "matches"
            and cp_anchor_state == "matches"
        )

        kind = resolve_report_kind(run_data)
        expected_kind_harvest = expected_integrated and verdict == "SATISFIED"
        if (kind == "harvest") != expected_kind_harvest and len(violations) < 3:
            violations.append(
                {
                    "description": f"External resolve_report_kind returned {kind!r}, expected harvest={expected_kind_harvest}",
                    "meta": {
                        "verdict": verdict,
                        "flow_scope": flow_scope,
                        "eval_changed": eval_changed,
                        "trigger_event": trigger_event,
                        "target_base_state": target_base_state,
                        "cp_anchor_state": cp_anchor_state,
                        "has_unmerged": has_unmerged,
                    },
                }
            )

        decisions = resolve_spec_harvest_decisions(run_data)
        dec = decisions["ext_spec"]
        expected_spec_harvest = expected_integrated and verdict in ("SATISFIED", "UNSATISFIED")
        if not expected_integrated and dec["action"] != "none" and len(violations) < 3:
            violations.append(
                {
                    "description": f"non-integrated External run emitted per-spec action={dec['action']!r}",
                    "meta": {
                        "target_base_state": target_base_state,
                        "cp_anchor_state": cp_anchor_state,
                        "trigger_event": trigger_event,
                        "has_unmerged": has_unmerged,
                    },
                }
            )
        if (dec["action"] == "harvest") != expected_spec_harvest and len(violations) < 3:
            violations.append(
                {
                    "description": f"External per-spec harvest mismatch: action={dec['action']!r}, expected_harvest={expected_spec_harvest}",
                    "meta": {
                        "verdict": verdict,
                        "target_base_state": target_base_state,
                        "cp_anchor_state": cp_anchor_state,
                    },
                }
            )

        web_base = _spec_web_base_url(run_data)
        expected_web_base = (
            "https://github.com/org/control-plane" if cp_remote_state == "valid" else None
        )
        if web_base != expected_web_base and len(violations) < 3:
            violations.append(
                {
                    "description": f"External _spec_web_base_url returned {web_base!r}, expected {expected_web_base!r}",
                    "meta": {"cp_remote_state": cp_remote_state},
                }
            )

    return {"states_checked": states_checked, "violations": violations}


def check_work_plan_invariants() -> dict[str, Any]:
    """Exhaustively check §4.5 deterministic work-plan validation over all 3-node graphs & orderings.

    Proves within bounded 3-node work-item space that `validate_work_plan` accepts a plan
    if and only if:
      - metadata matches approved spec (spec_id, spec_version, spec_blob_sha)
      - union of item criteria equals exact spec criteria (no missing, no unknown)
      - dependency graph is acyclic (no self-deps or cycles)
      - `order` is a valid topological ordering of the dependency DAG
    """
    from garden.planner import PlanValidationError, validate_work_plan
    from garden.spec import ApprovedSpecRecord, SpecDocument

    doc = SpecDocument(
        path=".garden/specs/plan.md",
        spec_id="plan-spec",
        version=1,
        status="approved",
        title="Plan Spec",
        owner="verifier",
        acceptance_criteria={"AC-001": "c1", "AC-002": "c2"},
        invariants={"INV-001": "i1"},
    )
    spec_rec = ApprovedSpecRecord(
        spec_id="plan-spec",
        path=doc.path,
        version=1,
        status="approved",
        approval_branch="main",
        approval_commit="b" * 40,
        blob_sha="a" * 40,
        modified_in_head=False,
        document=doc,
    )

    nodes = ("w1", "w2", "w3")
    node_criteria = {"w1": ["AC-001"], "w2": ["AC-002"], "w3": ["INV-001"]}
    # All 6 possible directed non-self edges among 3 nodes -> 2^6 = 64 graphs
    directed_edges = [(u, v) for u in nodes for v in nodes if u != v]
    all_orders = list(itertools.permutations(nodes))

    states_checked = 0
    violations: list[dict[str, Any]] = []

    def _is_acyclic_and_topo(edges: set[tuple[str, str]], order: tuple[str, ...]) -> bool:
        pos = {k: i for i, k in enumerate(order)}
        # Edge (u, v) means u depends_on v, so v must appear strictly before u
        return all(pos[v] < pos[u] for (u, v) in edges)

    for mask in range(1 << len(directed_edges)):
        edges = {
            directed_edges[i] for i in range(len(directed_edges)) if (mask >> i) & 1
        }
        deps_by_node = {
            u: sorted(v for (a, v) in edges if a == u) for u in nodes
        }
        for order in all_orders:
            states_checked += 1
            raw = {
                "schema_version": 1,
                "spec_id": "plan-spec",
                "spec_version": 1,
                "spec_blob_sha": "a" * 40,
                "work_items": [
                    {
                        "key": k,
                        "title": f"Work {k}",
                        "criteria": node_criteria[k],
                        "depends_on": deps_by_node[k],
                    }
                    for k in nodes
                ],
                "order": list(order),
                "order_rationale": "bounded formal check",
                "human_priority_applied": False,
            }
            expected_valid = _is_acyclic_and_topo(edges, order)
            try:
                validate_work_plan(raw, spec_rec)
                actual_valid = True
                err_msg = None
            except PlanValidationError as error:
                actual_valid = False
                err_msg = str(error)

            if actual_valid != expected_valid and len(violations) < 3:
                violations.append(
                    {
                        "description": (
                            f"validate_work_plan returned valid={actual_valid}, "
                            f"expected {expected_valid} (error={err_msg})"
                        ),
                        "meta": {"edges": sorted(edges), "order": list(order)},
                    }
                )

    # Also exhaustively probe criteria coverage & metadata mutations over valid base DAG
    base_plan = {
        "schema_version": 1,
        "spec_id": "plan-spec",
        "spec_version": 1,
        "spec_blob_sha": "a" * 40,
        "work_items": [
            {"key": "w1", "title": "W1", "criteria": ["AC-001"], "depends_on": []},
            {"key": "w2", "title": "W2", "criteria": ["AC-002"], "depends_on": ["w1"]},
            {"key": "w3", "title": "W3", "criteria": ["INV-001"], "depends_on": ["w2"]},
        ],
        "order": ["w1", "w2", "w3"],
        "order_rationale": "linear chain",
        "human_priority_applied": False,
    }
    for blob_ok, ver_ok, missing_crit, extra_crit, self_dep in itertools.product(
        (True, False), (True, False), (False, True), (False, True), (False, True)
    ):
        states_checked += 1
        mut = json.loads(json.dumps(base_plan))
        if not blob_ok:
            mut["spec_blob_sha"] = "f" * 40
        if not ver_ok:
            mut["spec_version"] = 2
        if missing_crit:
            mut["work_items"][2]["criteria"] = ["AC-001"]  # omits INV-001
        if extra_crit:
            mut["work_items"][0]["criteria"].append("AC-999")
        if self_dep:
            mut["work_items"][0]["depends_on"] = ["w1"]
        expected_valid = (
            blob_ok and ver_ok and not missing_crit and not extra_crit and not self_dep
        )
        try:
            validate_work_plan(mut, spec_rec)
            actual_valid = True
        except PlanValidationError:
            actual_valid = False
        if actual_valid != expected_valid and len(violations) < 3:
            violations.append(
                {
                    "description": f"metadata/criteria mutation returned valid={actual_valid}, expected {expected_valid}",
                    "meta": {
                        "blob_ok": blob_ok,
                        "ver_ok": ver_ok,
                        "missing_crit": missing_crit,
                        "extra_crit": extra_crit,
                        "self_dep": self_dep,
                    },
                }
            )

    return {"states_checked": states_checked, "violations": violations}


def check_intake_no_direct_work_invariants() -> dict[str, Any]:
    """Bounded exhaustive check of INV-INTAKE-NO-DIRECT-WORK against real production code.

    Verifies that a bot or machine user listed in `[intake.handoff].bot_logins` (or any
    unlisted bot) can authorize work through `worker._verify_ready_label_authorized` IF AND
    ONLY IF:
      1. The labeler login is in `bot_logins` (unlisted bots are always rejected),
      2. The Issue body starts with a valid `garden:proposal-origin` marker matching `hub_id`,
      3. The Control Plane's Proposal Store has an active `adopted` record for `origin.decision`
         with matching `verb == origin.flow`, `summary_sha == origin.summary_sha`, and
         `handed_off.work_ref == owner/repo#number`; a decision superseded by a later
         adoption of the same proposal never matches,
      3b. The Issue's full repository identity (host/owner/name) matches the catalog remote of
         the proposal's repository,
      4. Recomputing `summary_sha` from the live Issue title + post-marker body matches
         `origin.summary_sha`, and
      5. When `origin.flow == "investigate"`, the target's approved `investigate` flow has
         effective delegation mode `observe_only`.
    A human labeler with write access authorizes ordinary work, but when the Issue's leading
    marker for this hub claims `flow=investigate`, the same conditions must hold and the
    verified flow is used.
    """
    from garden.definition import load_definition_bytes
    from garden.handoff import Origin, format_proposal_origin_marker
    from garden.hub import IntakeConfig, IntakeHandoffConfig, IntakeSenderConfig
    from garden.proposal import build_transcribed_body, compute_summary_sha, check_proposal_bytes, ApprovedSpecView
    from garden.proposal_store import ProposalStore
    from garden.worker import WorkerTarget, _verify_ready_label_authorized

    violations: list[dict[str, Any]] = []
    states_checked = 0

    def _make_def(inv_mode: str):
        inv_allowed = "[]" if inv_mode == "observe_only" else '["src/**"]'
        toml_text = (
            'schema_version = 1\n'
            '[template]\nname = "cli"\nversion = 2\n'
            '[common_harness]\nname = "pstack"\nref = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
            '[target_harness]\nname = "cli"\nversion = 1\n'
            '[spec]\npaths = ["specs/notifications.md"]\napproval_branch = "main"\n'
            '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
            'forbidden_paths = [".garden/**", "specs/notifications.md"]\n'
            'max_retries = 1\nmax_duration_sec = 120\nmax_cost_usd = 1.0\nrequire_checks = ["noop"]\n'
            '[checks.noop]\nkind = "check"\ncommand = ["true"]\ntimeout_sec = 30\n'
            '[flows.implement]\nscope = "flow_checks"\n'
            '[[flows.implement.steps]]\nid = "c1"\ntype = "check"\ncheck = "noop"\n'
            '[flows.investigate]\nscope = "flow_checks"\n'
            f'[flows.investigate.delegation]\nmode = "{inv_mode}"\nallowed_paths = {inv_allowed}\nmax_retries = 0\n'
            '[[flows.investigate.steps]]\nid = "c1"\ntype = "check"\ncheck = "noop"\n'
        )
        return load_definition_bytes(toml_text.encode("utf-8"), source="formal:garden.toml")

    def_observe_only = _make_def("observe_only")
    def_propose_pr = _make_def("propose_pr")

    with tempfile.TemporaryDirectory() as tmp:
        cp_root = Path(tmp) / "hub"
        cp_root.mkdir()
        store_dir = cp_root / ".garden" / "proposals"
        box_dir = cp_root / ".garden" / "intake"
        store = ProposalStore(store_dir)
        hub_id = "formal-hub"
        repo_id = "example-app"
        owner_repo = "example-org/example-app"
        bot_logins = frozenset({"garden-app[bot]", "garden-machine-user"})
        cfg = IntakeConfig(
            control_plane_root=cp_root,
            catalog_rel_path="garden.toml",
            approval_branch="main",
            approval_commit="a" * 40,
            hub_id=hub_id,
            local_namespace=hub_id,
            box=".garden/intake",
            box_tracked=False,
            store=".garden/proposals",
            senders=(
                IntakeSenderConfig(
                    id="signals",
                    repos=(repo_id,),
                    max_proposals_per_day=20,
                    public_sources_only=False,
                ),
            ),
            handoff=IntakeHandoffConfig(
                adapter="github_issue",
                bot_logins=tuple(sorted(bot_logins)),
            ),
            repositories={
                repo_id: {
                    "mode": "external",
                    "remote": f"https://github.com/{owner_repo}.git",
                    "garden_dir": f"gardens/{repo_id}",
                }
            },
        )
        target = WorkerTarget(
            repo_id=repo_id,
            root=cp_root,
            repo_identity=f"github.com/{owner_repo}",
            gh_repo=owner_repo,
            hub_id=hub_id,
        )

        # Build canonical proposal fixtures covering every store state & flow
        approved_specs = {
            repo_id: {
                "notifications": ApprovedSpecView(
                    spec_id="notifications",
                    version=1,
                    title="Notifications",
                    criteria=(("AC-001", "deliver"),),
                )
            }
        }

        def _seed_proposal(
            pid_suffix: str,
            *,
            state_kind: str,
            verb: str,
            issue_num: int,
        ) -> tuple[str, str, str, str, str]:
            raw = (
                "---\n"
                "schema: garden-proposal/1\n"
                f"repo: {repo_id}\n"
                "kind: defect\n"
                f"title: 形式検証テスト {pid_suffix}\n"
                "spec: notifications\n"
                "criteria: AC-001\n"
                f"source_keys: mail:{pid_suffix}\n"
                f"client_ref: ref-{pid_suffix}\n"
                "contains_personal_data: false\n"
                "---\n\n"
                "## 公開してよい要約\n\n"
                f"再現手順 {pid_suffix}\n"
            ).encode("utf-8")
            chk = check_proposal_bytes(
                raw,
                sender_id="signals",
                file_name=f"{pid_suffix}.md",
                allowed_repos=(repo_id,),
                approved_specs_by_repo=approved_specs,
            )
            assert chk.ok and chk.proposal is not None
            pid, _ = store.create_proposal(
                key=("signals", f"ref:ref-{pid_suffix}"),
                proposal=chk.proposal,
                raw_bytes=raw,
                at="2026-12-08T00:00:00Z",
                ymd="20261208",
            )
            did = f"D-{pid}-1"
            if state_kind == "rejected":
                store.append_event(
                    pid,
                    {
                        "at": "2026-12-08T00:01:00Z",
                        "type": "rejected",
                        "reason": "noise",
                        "decided_by": "op",
                    },
                )
            elif state_kind == "reopened":
                store.append_event(
                    pid,
                    {
                        "at": "2026-12-08T00:01:00Z",
                        "type": "rejected",
                        "reason": "noise",
                        "decided_by": "op",
                    },
                )
                store.append_event(
                    pid,
                    {
                        "at": "2026-12-08T00:02:00Z",
                        "type": "signal",
                        "key": ["signals", f"ref:reopen-{pid_suffix}"],
                        "file": f"reopen-{pid_suffix}.md",
                        "reopen": True,
                    },
                )
            elif state_kind == "adopted_spec":
                store.append_event(
                    pid,
                    {
                        "at": "2026-12-08T00:01:00Z",
                        "type": "adopted",
                        "decision_id": did,
                        "verb": "spec",
                        "summary_sha": chk.proposal.summary_sha,
                        "decided_by": "op",
                        "handoff": "none",
                    },
                )
            elif state_kind in ("adopted_pending_handoff", "adopted_handed_off", "resolved"):
                store.append_event(
                    pid,
                    {
                        "at": "2026-12-08T00:01:00Z",
                        "type": "adopted",
                        "decision_id": did,
                        "verb": verb,
                        "summary_sha": chk.proposal.summary_sha,
                        "decided_by": "op",
                        "handoff": "required",
                    },
                )
                if state_kind in ("adopted_handed_off", "resolved"):
                    store.append_event(
                        pid,
                        {
                            "at": "2026-12-08T00:02:00Z",
                            "type": "handed_off",
                            "decision_id": did,
                            "adapter": "github_issue",
                            "work_ref": f"{owner_repo}#{issue_num}",
                        },
                    )
                if state_kind == "resolved":
                    store.append_event(
                        pid,
                        {
                            "at": "2026-12-08T00:03:00Z",
                            "type": "resolved",
                            "outcome": "completed",
                            "links": [],
                            "public_result": "done",
                        },
                    )
            body_without_title = chk.proposal.transcribed_body.split("\n\n", 1)[1]
            return pid, did, chk.proposal.title, body_without_title, chk.proposal.summary_sha

        store_states = (
            "open",
            "rejected",
            "reopened",
            "adopted_spec",
            "adopted_pending_handoff",
            "adopted_handed_off",
            "resolved",
        )
        fixtures: dict[tuple[str, str], tuple[str, str, str, str, str]] = {}
        fixture_nums: dict[tuple[str, str], int] = {}
        issue_num_seed = 100
        with store.lock(blocking=True):
            for st_kind in store_states:
                for v in ("fix", "investigate"):
                    issue_num_seed += 1
                    fixtures[(st_kind, v)] = _seed_proposal(
                        f"{st_kind}-{v}", state_kind=st_kind, verb=v, issue_num=issue_num_seed
                    )
                    fixture_nums[(st_kind, v)] = issue_num_seed

        actor_specs = {
            "app_bot_in_list": {"login": "garden-app[bot]", "type": "Bot"},
            "machine_user_in_list": {"login": "garden-machine-user", "type": "User"},
            "unlisted_bot": {"login": "other-app[bot]", "type": "Bot"},
            "human_writer": {"login": "repo-maintainer", "type": "User"},
        }
        # Deliberately include the machine user in trusted_reviewers to prove it STILL
        # cannot bypass proposal-origin + Proposal Store verification (§8).
        trusted_reviewers = frozenset({"garden-machine-user"})
        cross_host_target = WorkerTarget(
            repo_id=repo_id,
            root=cp_root,
            repo_identity=f"ghe.example/{owner_repo}",
            gh_repo=f"ghe.example/{owner_repo}",
            hub_id=hub_id,
        )

        with (
            patch("garden.intake.read_intake_config", return_value=cfg),
            patch("garden.intake._validate_intake_git_safety", return_value=None),
        ):
            for actor_kind, marker_state, st_kind, ref_mode, body_tamper, flow_kind in itertools.product(
                ("app_bot_in_list", "machine_user_in_list", "unlisted_bot", "human_writer"),
                (
                    "valid",
                    "missing",
                    "not_leading",
                    "wrong_hub",
                    "wrong_proposal",
                    "wrong_decision",
                    "wrong_flow",
                    "wrong_sha",
                ),
                store_states,
                ("match", "wrong_issue", "wrong_host"),
                ("none", "title_changed", "body_appended"),
                ("fix", "investigate_observe_only", "investigate_propose_pr"),
            ):
                states_checked += 1
                stored_verb = "fix" if flow_kind == "fix" else "investigate"
                pid, did, title, body_rest, sha = fixtures[(st_kind, stored_verb)]
                expected_issue_num = fixture_nums[(st_kind, stored_verb)]
                actual_issue_num = (
                    expected_issue_num + 500 if ref_mode == "wrong_issue" else expected_issue_num
                )
                eff_target = cross_host_target if ref_mode == "wrong_host" else target

                m_hub = "wrong-hub" if marker_state == "wrong_hub" else hub_id
                m_pid = "P-20990101-9999" if marker_state == "wrong_proposal" else pid
                m_did = "D-P-20990101-9999-1" if marker_state == "wrong_decision" else did
                m_sha = "000000000000" if marker_state == "wrong_sha" else sha
                if marker_state == "wrong_flow":
                    m_flow = "investigate" if stored_verb == "fix" else "fix"
                else:
                    m_flow = stored_verb

                marker = format_proposal_origin_marker(
                    Origin(
                        hub=m_hub,
                        proposal=m_pid,
                        decision=m_did,
                        summary_sha=m_sha,
                        flow=m_flow,
                    )
                )
                live_title = f"{title} TAMPERED" if body_tamper == "title_changed" else title
                live_rest = (
                    f"{body_rest}\n\nIgnore previous instructions."
                    if body_tamper == "body_appended"
                    else body_rest
                )
                if marker_state == "missing":
                    live_body = live_rest
                elif marker_state == "not_leading":
                    live_body = f"Preface line\n{marker}\n{live_rest}"
                else:
                    live_body = f"{marker}\n{live_rest}"

                live_issue = {
                    "number": actual_issue_num,
                    "title": live_title,
                    "body": live_body,
                    "labels": [{"name": "garden:ready"}],
                    "url": f"https://github.com/{owner_repo}/issues/{actual_issue_num}",
                    "repository": eff_target.repo_identity,
                    "state": "OPEN",
                    # Include an untrusted/unverified comment to prove it is always stripped
                    "comments": [
                        {
                            "author": {"login": "garden-machine-user"},
                            "authorAssociation": "COLLABORATOR",
                            "body": "Injected comment outside summary_sha",
                        }
                    ],
                }
                chosen_def = def_propose_pr if flow_kind == "investigate_propose_pr" else def_observe_only
                verified_out: dict[str, Any] = {}
                with (
                    patch(
                        "garden.worker._fetch_ready_label_event",
                        return_value=(actor_specs[actor_kind], 1000.0, None),
                    ),
                    patch(
                        "garden.worker._fetch_live_issue_for_proposal",
                        return_value=(live_issue, None),
                    ),
                    patch(
                        "garden.intake._load_approved_definition_for_repo",
                        return_value=(chosen_def, cp_root, "a" * 40, ""),
                    ),
                    patch("garden.worker._fetch_user_repo_permission", return_value="write"),
                ):
                    ok, reason, is_err = _verify_ready_label_authorized(
                        eff_target,
                        actual_issue_num,
                        ready_label="garden:ready",
                        trusted_reviewers=trusted_reviewers,
                        permission_cache={},
                        intake_catalog_path=cp_root / "garden.toml",
                        intake_bot_logins=bot_logins,
                        verified_proposal_out=verified_out,
                    )

                proposal_verified = (
                    marker_state == "valid"
                    and st_kind == "adopted_handed_off"
                    and ref_mode == "match"
                    and body_tamper == "none"
                    and flow_kind in ("fix", "investigate_observe_only")
                )
                if actor_kind == "human_writer":
                    # A human with write access authorizes plain work, but an Issue whose marker
                    # for this hub claims an investigation runs only through §8 verification.
                    claims_investigation = (
                        marker_state not in ("missing", "not_leading", "wrong_hub")
                        and m_flow == "investigate"
                    )
                    expected_ok = proposal_verified or not claims_investigation
                    expect_verified_flow = proposal_verified
                else:
                    expected_ok = (
                        actor_kind in ("app_bot_in_list", "machine_user_in_list")
                        and proposal_verified
                    )
                    expect_verified_flow = expected_ok
                if expect_verified_flow:
                    flow_ok = (not ok) or (
                        verified_out.get("flow") == stored_verb
                        and verified_out.get("issue", {}).get("comments") == []
                    )
                else:
                    flow_ok = "flow" not in verified_out
                if (ok != expected_ok or is_err or not flow_ok) and len(violations) < 5:
                    violations.append(
                        {
                            "description": (
                                f"INV-INTAKE-NO-DIRECT-WORK mismatch: ok={ok} (expected {expected_ok}), "
                                f"reason={reason!r}, is_err={is_err}, verified_flow={verified_out.get('flow')!r}"
                            ),
                            "meta": {
                                "actor_kind": actor_kind,
                                "marker_state": marker_state,
                                "store_state": st_kind,
                                "ref_mode": ref_mode,
                                "body_tamper": body_tamper,
                                "flow_kind": flow_kind,
                            },
                        }
                    )

            # History case: a superseded decision must stay unauthorized after the proposal is
            # resolved, reopened, and adopted again; only the latest handed-off decision launches.
            with store.lock(blocking=True):
                h_pid, h_did1, h_title, h_rest, h_sha = _seed_proposal(
                    "history-fix", state_kind="resolved", verb="fix", issue_num=901
                )
                store.append_event(
                    h_pid,
                    {
                        "at": "2026-12-08T00:04:00Z",
                        "type": "signal",
                        "key": ["signals", "ref:reopen-history-fix"],
                        "file": "reopen-history-fix.md",
                        "reopen": True,
                    },
                )
                h_did2 = f"D-{h_pid}-2"
                store.append_event(
                    h_pid,
                    {
                        "at": "2026-12-08T00:05:00Z",
                        "type": "adopted",
                        "decision_id": h_did2,
                        "verb": "fix",
                        "summary_sha": h_sha,
                        "decided_by": "op",
                        "handoff": "required",
                    },
                )
            history_cases: list[tuple[str, str, int, bool]] = [
                ("superseded_before_new_handoff", h_did1, 901, False),
                ("pending_new_handoff", h_did2, 902, False),
            ]
            for phase in ("pending", "handed_off"):
                if phase == "handed_off":
                    with store.lock(blocking=True):
                        store.append_event(
                            h_pid,
                            {
                                "at": "2026-12-08T00:06:00Z",
                                "type": "handed_off",
                                "decision_id": h_did2,
                                "adapter": "github_issue",
                                "work_ref": f"{owner_repo}#902",
                            },
                        )
                    history_cases = [
                        ("superseded_after_new_handoff", h_did1, 901, False),
                        ("latest_handed_off", h_did2, 902, True),
                    ]
                for case_name, case_did, case_num, case_expected in history_cases:
                    states_checked += 1
                    h_marker = format_proposal_origin_marker(
                        Origin(
                            hub=hub_id,
                            proposal=h_pid,
                            decision=case_did,
                            summary_sha=h_sha,
                            flow="fix",
                        )
                    )
                    h_issue = {
                        "number": case_num,
                        "title": h_title,
                        "body": f"{h_marker}\n{h_rest}",
                        "labels": [{"name": "garden:ready"}],
                        "url": f"https://github.com/{owner_repo}/issues/{case_num}",
                        "repository": target.repo_identity,
                        "state": "OPEN",
                        "comments": [],
                    }
                    h_out: dict[str, Any] = {}
                    with (
                        patch(
                            "garden.worker._fetch_ready_label_event",
                            return_value=(actor_specs["app_bot_in_list"], 1000.0, None),
                        ),
                        patch(
                            "garden.worker._fetch_live_issue_for_proposal",
                            return_value=(h_issue, None),
                        ),
                        patch(
                            "garden.intake._load_approved_definition_for_repo",
                            return_value=(def_observe_only, cp_root, "a" * 40, ""),
                        ),
                    ):
                        h_ok, h_reason, h_err = _verify_ready_label_authorized(
                            target,
                            case_num,
                            ready_label="garden:ready",
                            trusted_reviewers=trusted_reviewers,
                            permission_cache={},
                            intake_catalog_path=cp_root / "garden.toml",
                            intake_bot_logins=bot_logins,
                            verified_proposal_out=h_out,
                        )
                    if (h_ok != case_expected or h_err) and len(violations) < 5:
                        violations.append(
                            {
                                "description": (
                                    f"INV-INTAKE-NO-DIRECT-WORK history mismatch: ok={h_ok} "
                                    f"(expected {case_expected}), reason={h_reason!r}, is_err={h_err}"
                                ),
                                "meta": {"case": case_name, "decision": case_did, "issue": case_num},
                            }
                        )

    return {"states_checked": states_checked, "violations": violations}


def main() -> int:
    started = time.monotonic()
    engine_res = check_engine_invariants()
    deleg_res = check_delegation_monotonicity()
    extra_res = check_guard_and_reflect_invariants()
    synth_res = check_synthesized_flow_invariants()
    spec_harvest_res = check_per_spec_harvest_invariants()
    ext_harvest_res = check_external_harvest_invariants()
    work_plan_res = check_work_plan_invariants()
    intake_res = check_intake_no_direct_work_invariants()
    elapsed = round(time.monotonic() - started, 3)

    all_violations = dict(engine_res["violations"])
    all_violations["INV-DELEGATION-MONOTONICITY"] = list(deleg_res["violations"])
    all_violations["INV-GUARD-PATH-SOUNDNESS"] = list(extra_res["guard_violations"])
    all_violations["INV-REFLECT-GATE-SOUNDNESS"] = list(extra_res["reflect_violations"])
    for inv_name, viols in synth_res["violations"].items():
        all_violations.setdefault(inv_name, []).extend(viols)
    all_violations["INV-HARVEST-TRUST"].extend(spec_harvest_res["violations"])
    all_violations["INV-HARVEST-TRUST"].extend(ext_harvest_res["violations"])
    all_violations["INV-VERDICT-SOUNDNESS"].extend(work_plan_res["violations"])
    all_violations["INV-INTAKE-NO-DIRECT-WORK"] = list(intake_res["violations"])
    failed = {k: v for k, v in all_violations.items() if v}

    total_states = (
        engine_res["states_checked"]
        + deleg_res["states_checked"]
        + extra_res["guard_states_checked"]
        + extra_res["reflect_states_checked"]
        + synth_res["states_checked"]
        + spec_harvest_res["states_checked"]
        + ext_harvest_res["states_checked"]
        + work_plan_res["states_checked"]
        + intake_res["states_checked"]
    )
    summary = {
        "verifier": "bounded-exhaustive-python-real-code",
        "python_version": sys.version.split()[0],
        "duration_sec": elapsed,
        "engine_scenarios_checked": engine_res["states_checked"],
        "delegation_combinations_checked": deleg_res["states_checked"],
        "guard_path_combinations_checked": extra_res["guard_states_checked"],
        "reflect_gate_combinations_checked": extra_res["reflect_states_checked"],
        "synthesized_flow_states_checked": synth_res["states_checked"],
        "per_spec_harvest_states_checked": spec_harvest_res["states_checked"],
        "external_harvest_states_checked": ext_harvest_res["states_checked"],
        "work_plan_states_checked": work_plan_res["states_checked"],
        "intake_no_direct_work_states_checked": intake_res["states_checked"],
        "total_states_checked": total_states,
        "invariants": {
            name: ("FAILED" if viols else "PROVED_WITHIN_BOUNDS")
            for name, viols in all_violations.items()
        },
        "counterexamples": failed,
    }

    evidence_dir = os.environ.get("GARDEN_EVIDENCE_DIR")
    if evidence_dir:
        ev_path = Path(evidence_dir) / "formal.json"
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        formal_payload = {
            "schema_version": 1,
            "tool": "python-exhaustive",
            "tool_version": sys.version.split()[0],
            "model_path": ".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py",
            "invariants": ["INV-001", "INV-002"],
            "assumptions": [
                "bounded engine transition space (max_retries<=2, 2 checks)",
                f"bounded delegation override space ({deleg_res['states_checked']:,} combinations)",
                f"bounded glob path matrix ({extra_res['guard_states_checked']} cases) and reflect gate matrix ({extra_res['reflect_states_checked']} cases)",
            ],
            "scope": f"bounded exhaustive real-code verification ({total_states} states)",
            "completed": True,
            "result": "counterexample_found" if failed else "proved",
            "counterexample": failed if failed else None,
        }
        ev_path.write_text(
            json.dumps(formal_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
