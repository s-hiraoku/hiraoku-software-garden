"""Deterministic state-machine execution engine for Garden flows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from garden import __version__ as CLI_VERSION
from garden.core.adapters import (
    AgentRequest,
    AgentResponse,
    classify_agent_fallback_reason,
    resolve_agent_candidates,
    run_command_adapter,
    run_mock_adapter,
)
from garden.core.adapters.base import CriterionReport
from garden.core.artifacts import (
    detect_workflow_run_url,
    find_satisfied_marker,
    write_run_artifacts,
    write_step_json,
)
from garden.core.checks import CheckExecutionResult, run_check
from garden.core.definition import (
    AgentConfig,
    CheckConfig,
    DelegationConfig,
    DefinitionError,
    FlowConfig,
    GardenDefinition,
    StepConfig,
    ensure_flow_available,
)
from garden.core.git_utils import (
    GitError,
    git_run,
    head_commit,
    is_dirty,
    list_remotes,
    repo_root,
    resolve_branch_commit,
)
from garden.core.fs_utils import read_regular_file_bytes
from garden.core.guard import (
    hash_changes_since,
    snapshot_untracked_files,
    verify_post_agent_guard,
)
from garden.core.harness import (
    FlowSkillError,
    build_step_skill_context,
    evaluate_harness_requirements,
    flow_real_adapters,
    resolve_flow_skill,
)
from garden.core.layout import resolve_garden_layout
from garden.core.issue_criteria import extract_issue_criteria, match_criteria_reports
from garden.core.partial_work import (
    MAX_RESUMED_FAILURES,
    PartialWork,
    PartialWorkRefused,
    PartialWorkStore,
    apply_partial_patch,
    capture_partial_patch,
)
from garden.core.plan_core import PlanValidationError, validate_work_plan
from garden.core.spec import SpecError, TrustAnchorResult, verify_trust_anchor
from garden.core.spec_diff import analyze_spec_diff


VERDICT_EXIT_CODES = {
    "SATISFIED": 0,
    "UNSATISFIED": 1,
    "INCONCLUSIVE": 3,
    "NEEDS_HUMAN": 4,
    "ABORTED": 5,
}


@dataclass(frozen=True)
class EngineRunResult:
    exit_code: int
    verdict: str
    run_id: str
    run_dir: Path | None
    run_data: dict[str, Any]
    skipped_duplicate: bool = False


def compute_idempotency_key(
    *,
    canonical_remote: str,
    target_commit: str,
    trigger_event: str,
    trigger_id: str,
    flow_name: str,
    approved_definition_blob_sha: str | None,
    spec_blob_shas: list[str],
    issue_key: str | None = None,
    hub_id: str | None = None,
) -> str:
    parts = [
        canonical_remote,
        target_commit,
        trigger_event,
        trigger_id,
        flow_name,
        approved_definition_blob_sha or "",
        ",".join(sorted(spec_blob_shas)),
    ]
    if issue_key:
        parts.append(issue_key)
    if hub_id:
        parts.append(f"hub:{hub_id}")
    payload = "\n".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _find_existing_satisfied_run(
    runs_root: Path, idempotency_key: str
) -> tuple[Path, dict[str, Any]] | None:
    if not runs_root.is_dir():
        return None
    for run_json in sorted(runs_root.glob("*/run.json"), reverse=True):
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (
            isinstance(data, dict)
            and data.get("idempotency_key") == idempotency_key
            and data.get("verdict") == "SATISFIED"
        ):
            return run_json.parent, data
    return None


def _canonical_remote(remotes: dict[str, str], root: Path) -> str:
    if "origin" in remotes:
        return remotes["origin"]
    if remotes:
        first_key = sorted(remotes.keys())[0]
        return remotes[first_key]
    return str(root)


def _referenced_active_checks(
    definition: GardenDefinition, flow: FlowConfig
) -> set[str]:
    names: set[str] = set()
    for step in flow.steps:
        if step.type == "check" and step.check:
            names.add(step.check)
        elif step.type == "gate":
            names.update(step.require_checks)
    return {
        name
        for name in names
        if name in definition.checks and definition.checks[name].status == "active"
    }


def _evaluate_criteria(
    definition: GardenDefinition,
    flow: FlowConfig,
    anchor: TrustAnchorResult,
    executed_checks: dict[str, CheckExecutionResult],
    *,
    stopped_early: bool = False,
) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    all_spec_ids: list[str] = []
    for rec in anchor.specs:
        for cid in rec.document.all_criteria_ids:
            if cid not in all_spec_ids:
                all_spec_ids.append(cid)

    if flow.scope == "all_specs":
        eval_ids = set(all_spec_ids)
    else:
        eval_ids = set()
        for cname in _referenced_active_checks(definition, flow):
            eval_ids.update(definition.checks[cname].covers)

    results: dict[str, dict[str, Any]] = {}
    any_inconclusive = False
    any_unsatisfied = False

    for cid in all_spec_ids:
        if cid not in eval_ids:
            results[cid] = {
                "verdict": "not_evaluated",
                "checks": [],
                "reason": "outside_scope",
                "note": "outside flow scope (flow_checks)",
            }
            continue

        covering_executed = [
            (cname, res)
            for cname, res in executed_checks.items()
            if definition.checks[cname].status == "active"
            and cid in definition.checks[cname].covers
        ]
        if not covering_executed:
            if stopped_early:
                results[cid] = {
                    "verdict": "not_evaluated",
                    "checks": [],
                    "reason": "halted",
                    "note": "not executed because an earlier step halted the flow",
                }
            else:
                any_inconclusive = True
                results[cid] = {
                    "verdict": "inconclusive",
                    "checks": [],
                    "note": "no active check executed for this criterion",
                }
            continue

        check_names = [cname for cname, _ in covering_executed]
        statuses = [res.status for _, res in covering_executed]
        notes: list[str] = []
        for _, res in covering_executed:
            if res.formal and isinstance(res.formal, dict):
                scope_str = res.formal.get("scope")
                tool_str = res.formal.get("tool")
                if scope_str:
                    notes.append(f"{tool_str}: {scope_str}")
            elif res.detail and res.status != "passed":
                notes.append(res.detail)

        if "inconclusive" in statuses:
            any_inconclusive = True
            c_verdict = "inconclusive"
        elif "failed" in statuses:
            any_unsatisfied = True
            c_verdict = "unsatisfied"
        else:
            c_verdict = "satisfied"

        results[cid] = {
            "verdict": c_verdict,
            "checks": check_names,
            "note": "; ".join(notes) if notes else "なし",
        }

        for check_name, result in covering_executed:
            cases = (result.report or {}).get("test_cases")
            if not isinstance(cases, list):
                continue
            for case in cases:
                if not isinstance(case, dict) or case.get("criterion") != cid:
                    continue
                name, status = case.get("name"), case.get("status")
                if not isinstance(name, str) or not name.strip() or not name.isprintable():
                    continue
                if status in ("passed", "failed", "skipped"):
                    recorded = results[cid].setdefault("test_cases", [])
                    if len(recorded) == 100:
                        results[cid]["test_cases_truncated"] = True
                        break
                    recorded.append(
                        {"check": check_name, "name": name[:160], "status": status}
                    )

    return results, any_inconclusive, any_unsatisfied


def compute_spec_results(
    anchor: TrustAnchorResult,
    criteria_results: dict[str, dict[str, Any]],
    *,
    overall_verdict: str,
) -> dict[str, dict[str, Any]]:
    """Aggregate per-spec verdicts strictly from each spec's own criteria (§6.5).

    Run-wide harvest gating (`NEEDS_HUMAN` / `INCONCLUSIVE` / `ABORTED`) is enforced
    separately in `resolve_spec_harvest_decisions` so an already-satisfied spec is
    neither harvested during an inconclusive/aborted run nor falsely withdrawn.
    """
    _ = overall_verdict
    spec_results: dict[str, dict[str, Any]] = {}
    for rec in anchor.specs:
        cids = list(rec.document.all_criteria_ids)
        if not cids:
            s_verdict = "inconclusive"
        else:
            c_verdicts = [
                str((criteria_results.get(cid) or {}).get("verdict") or "not_evaluated")
                for cid in cids
            ]
            if "inconclusive" in c_verdicts:
                s_verdict = "inconclusive"
            elif "unsatisfied" in c_verdicts:
                s_verdict = "unsatisfied"
            elif "not_evaluated" in c_verdicts:
                s_verdict = "not_evaluated"
            else:
                s_verdict = "satisfied"

        spec_results[rec.spec_id] = {
            "spec_version": rec.version,
            "blob_sha": rec.blob_sha,
            "tracking_issue": rec.document.tracking_issue,
            "verdict": s_verdict,
            "criteria": cids,
        }
    return spec_results


def _setup_worktree(
    root: Path,
    run_id: str,
    target_commit: str,
    delegation_mode: str,
    *,
    worktrees_root: Path | None = None,
) -> tuple[Path, str | None]:
    wt_root = worktrees_root if worktrees_root is not None else (root / ".garden" / "worktrees")
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / run_id
    branch_name: str | None = None
    if delegation_mode == "observe_only":
        proc = git_run(root, "worktree", "add", "--detach", str(wt_path), target_commit)
    else:
        branch_name = f"garden/{run_id}"
        proc = git_run(
            root, "worktree", "add", "-b", branch_name, str(wt_path), target_commit
        )
    if proc.returncode != 0:
        raise GitError(
            f"failed to create isolated worktree: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return wt_path, branch_name


def _cleanup_worktree(
    root: Path, wt_path: Path, *, delete_branch: str | None = None
) -> None:
    git_run(root, "worktree", "remove", "--force", str(wt_path))
    if delete_branch:
        git_run(root, "branch", "-D", delete_branch)


def _commit_verified_worktree_changes(
    worktree_path: Path,
    *,
    run_id: str,
    target_commit: str,
    changed_paths: set[str],
) -> str | None:
    """Commit guard-approved agent changes onto the isolated worktree branch.

    Returns the verified commit SHA if the branch tip differs from target_commit
    with a non-empty tree diff; returns None if no changes remain.
    Raises GitError if committing fails unexpectedly.
    """
    if changed_paths:
        stage_paths = [
            p
            for p in sorted(changed_paths)
            if (worktree_path / p).exists()
            or git_run(worktree_path, "ls-files", "--error-unmatch", "--", p).returncode == 0
        ]
        if stage_paths:
            status_proc = git_run(
                worktree_path, "status", "--porcelain", "--", *stage_paths
            )
            if status_proc.returncode != 0:
                raise GitError(
                    f"git status failed in worktree: {status_proc.stderr.strip()}"
                )
            if status_proc.stdout.strip():
                add_proc = git_run(worktree_path, "add", "-A", "--", *stage_paths)
                if add_proc.returncode != 0:
                    raise GitError(
                        f"git add failed in worktree: {add_proc.stderr.strip()}"
                    )
                staged_diff = git_run(worktree_path, "diff", "--cached", "--quiet")
                if staged_diff.returncode == 1:
                    commit_proc = git_run(
                        worktree_path,
                        "-c",
                        "commit.gpgsign=false",
                        "-c",
                        "user.name=Software Garden",
                        "-c",
                        "user.email=garden@local.invalid",
                        "commit",
                        "-m",
                        f"garden({run_id}): apply verified changes",
                    )
                    if commit_proc.returncode != 0:
                        raise GitError(
                            "git commit failed in worktree: "
                            f"{commit_proc.stderr.strip() or commit_proc.stdout.strip()}"
                        )
                elif staged_diff.returncode not in (0, 1):
                    raise GitError(
                        f"git diff --cached failed: {staged_diff.stderr.strip()}"
                    )

    tip_sha = head_commit(worktree_path)
    if tip_sha == target_commit:
        return None
    diff_proc = git_run(worktree_path, "diff", "--quiet", target_commit, tip_sha)
    if diff_proc.returncode == 0:
        return None
    if diff_proc.returncode != 1:
        raise GitError(f"git diff failed in worktree: {diff_proc.stderr.strip()}")
    return tip_sha


def _apply_effective_delegation(
    base: DelegationConfig, anchor: TrustAnchorResult
) -> DelegationConfig:
    eff = base
    if anchor.force_observe_only:
        eff = replace(eff, mode="observe_only", allowed_paths=())
    elif anchor.evaluation_criteria_changed and eff.mode == "auto_merge":
        eff = replace(eff, mode="propose_pr")
    return eff


def resolve_flow_for_trigger(
    definition: GardenDefinition,
    *,
    event: str,
    action: str | None = None,
    label: str | None = None,
) -> tuple[str, str] | None:
    """Resolve (trigger_id, flow_name) from [[triggers]] for an incoming event."""
    for trig in definition.triggers:
        if trig.event != event:
            continue
        cond = trig.conditions
        actions = cond.get("actions")
        if isinstance(actions, list) and actions:
            if action not in actions:
                continue
        single_action = cond.get("action")
        if isinstance(single_action, str) and single_action:
            if action != single_action:
                continue
        req_label = cond.get("label")
        if isinstance(req_label, str) and req_label:
            if label != req_label:
                continue
        return trig.id, trig.flow
    return None


def _resolve_target_base_commit(root: Path, approval_branch: str) -> str | None:
    """Resolve the target repository's integrated base branch commit SHA for External harvest gating."""
    try:
        _, sha = resolve_branch_commit(root, approval_branch)
        return sha
    except GitError:
        pass
    sym = git_run(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if sym.returncode == 0 and sym.stdout.strip():
        chk = git_run(
            root, "rev-parse", "--verify", "--quiet", f"{sym.stdout.strip()}^{{commit}}"
        )
        if chk.returncode == 0 and chk.stdout.strip():
            return chk.stdout.strip()
    return None


def _hash_optional_file(path: Path) -> str | None:
    if path.is_symlink():
        try:
            return "symlink:" + hashlib.sha256(str(path.readlink()).encode("utf-8")).hexdigest()
        except OSError:
            return None
    if path.is_file():
        try:
            return "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None
    return None


def _format_harness_missing_detail(harness_eval: Any) -> str:
    missing_parts: list[str] = []
    if harness_eval.core_enforced and harness_eval.manifest_error:
        missing_parts.append(harness_eval.manifest_error)
    if harness_eval.missing_skills:
        missing_parts.append(
            f"missing required skill(s): {', '.join(harness_eval.missing_skills)}"
        )
    if harness_eval.missing_mcp:
        missing_parts.append(
            f"missing required MCP server(s): {', '.join(harness_eval.missing_mcp)}"
        )
    if harness_eval.remedy_hints:
        missing_parts.append(f"remedy: {'; '.join(harness_eval.remedy_hints)}")
    return "; ".join(missing_parts)


def run_flow(
    target: Path,
    flow_name: str,
    *,
    approval_branch: str = "main",
    trigger_event: str = "manual",
    trigger_id: str = "manual",
    trigger_action: str | None = None,
    trigger_label: str | None = None,
    issue_or_pr: int | None = None,
    force: bool = False,
    keep_worktree: bool = False,
    use_worktree: bool = True,
    include_proposed: bool = False,
    existing_comments: list[str] | None = None,
    check_github_markers: bool = False,
    issue_context: dict[str, Any] | None = None,
    fetch_issue: bool = False,
    garden_dir: Path | None = None,
    before_agent_step: Callable[[dict[str, Any]], bool | tuple[bool, str | None]] | None = None,
    on_agent_usage: Callable[[dict[str, Any]], None] | None = None,
    require_observe_only: bool = False,
    agent_name: str | None = None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    agent_override_strict: bool = True,
    fallback_agents_strict: bool = False,
    issue_fetcher: Callable[[int, Path], dict[str, Any]] | None = None,
    issue_comments_fetcher: Callable[[int, Path], list[str]] | None = None,
    partial_work: PartialWorkStore | None = None,
) -> EngineRunResult:
    started_dt = datetime.now(timezone.utc)
    started_mono = time.monotonic()

    root = repo_root(target)
    remotes = list_remotes(root)
    canonical_remote = _canonical_remote(remotes, root)
    target_commit = head_commit(root)
    dirty_before = is_dirty(root)

    if issue_or_pr is not None and (
        isinstance(issue_or_pr, bool) or issue_or_pr <= 0
    ):
        raise ValueError(f"--issue must be a positive integer, got {issue_or_pr!r}")
    if issue_context is not None and fetch_issue:
        raise ValueError("--fetch-issue cannot be combined with --issue-file / issue_context")

    resolved_issue: dict[str, Any] | None = dict(issue_context) if issue_context is not None else None
    if resolved_issue is None and fetch_issue:
        if issue_or_pr is None:
            raise ValueError("--fetch-issue requires --issue <number>")
        if issue_fetcher is None:
            raise ValueError("issue_fetcher must be supplied when fetch_issue=True")
        resolved_issue = issue_fetcher(issue_or_pr, root)
    if resolved_issue is not None:
        raw_num = resolved_issue.get("number")
        if raw_num is not None and (
            not isinstance(raw_num, int) or isinstance(raw_num, bool) or raw_num <= 0
        ):
            raise ValueError(f"issue context 'number' must be a positive integer, got {raw_num!r}")
        file_num = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else None
        if issue_or_pr is not None and file_num is not None and file_num != issue_or_pr:
            raise ValueError(
                f"conflicting issue numbers: --issue {issue_or_pr} vs issue context #{file_num}"
            )
        if issue_or_pr is None and file_num is not None:
            issue_or_pr = file_num
        elif issue_or_pr is not None and file_num is None:
            resolved_issue["number"] = issue_or_pr

    # Preflight: resolve In-repo vs External Control Plane layout & verify Trust Anchor
    layout = resolve_garden_layout(root, garden_dir=garden_dir)
    target_base_commit: str | None = None
    cp_remote: str | None = None
    if layout.mode == "external":
        anchor = verify_trust_anchor(
            layout.config_repo_root,
            layout.definition_rel_path,
            approval_branch=approval_branch,
            spec_base_rel_dir=layout.spec_base_rel_dir,
        )
        target_base_commit = _resolve_target_base_commit(root, approval_branch)
        cp_remotes = list_remotes(layout.config_repo_root)
        cp_remote = cp_remotes.get("origin") or (
            next(iter(cp_remotes.values())) if cp_remotes else None
        )
    else:
        anchor = verify_trust_anchor(root, approval_branch=approval_branch)
    definition = anchor.active_definition
    if flow_name == "auto":
        resolved = resolve_flow_for_trigger(
            definition,
            event=trigger_event,
            action=trigger_action,
            label=trigger_label,
        )
        if resolved is None:
            raise DefinitionError(
                f"no matching [[triggers]] entry for event='{trigger_event}' action={trigger_action!r}"
            )
        trigger_id, flow_name = resolved
    flow = ensure_flow_available(definition, flow_name)
    eff_delegation = _apply_effective_delegation(flow.delegation, anchor)
    if require_observe_only and eff_delegation.mode != "observe_only":
        raise DefinitionError(
            f"flow '{flow_name}' must run in observe_only mode for this launch, "
            f"but the approval branch now resolves it to '{eff_delegation.mode}'"
        )
    if (agent_name is not None and agent_override_strict) or (
        fallback_agents and fallback_agents_strict
    ):
        resolve_agent_candidates(
            definition,
            primary_ref=agent_name,
            worker_default_agent=worker_default_agent,
            fallback_refs=fallback_agents,
            strict_primary=agent_override_strict,
            strict_fallbacks=fallback_agents_strict,
        )

    issue_key: str | None = None
    if resolved_issue is not None:
        canonical_issue_input = json.dumps(
            {
                "number": resolved_issue.get("number"),
                "url": resolved_issue.get("url") or "",
                "repository": resolved_issue.get("repository"),
                "title": resolved_issue.get("title") or "",
                "body": resolved_issue.get("body") or "",
                "labels": list(resolved_issue.get("labels") or []),
                "comments": [
                    {
                        "author": c.get("author") or "",
                        "author_association": c.get("author_association") or "",
                        "body": c.get("body") or "",
                        "created_at": c.get("created_at") or "",
                    }
                    for c in (resolved_issue.get("comments") or [])
                    if isinstance(c, dict)
                ],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        content_hash = hashlib.sha256(
            canonical_issue_input.encode("utf-8")
        ).hexdigest()[:16]
        num_part = str(issue_or_pr) if issue_or_pr is not None else "unnumbered"
        issue_key = f"issue:{num_part}:{content_hash}"
    elif issue_or_pr is not None:
        issue_key = f"issue:{issue_or_pr}"

    idempotency_key = compute_idempotency_key(
        canonical_remote=canonical_remote,
        target_commit=target_commit,
        trigger_event=trigger_event,
        trigger_id=trigger_id,
        flow_name=flow_name,
        approved_definition_blob_sha=anchor.approved_definition_blob_sha,
        spec_blob_shas=[rec.blob_sha for rec in anchor.specs],
        issue_key=issue_key,
        hub_id=layout.hub_id,
    )

    runs_root = layout.runs_root
    if not force:
        existing = _find_existing_satisfied_run(runs_root, idempotency_key)
        if existing is not None:
            existing_dir, existing_data = existing
            return EngineRunResult(
                exit_code=0,
                verdict="SATISFIED",
                run_id=str(existing_data["run_id"]),
                run_dir=existing_dir,
                run_data=existing_data,
                skipped_duplicate=True,
            )
        comments_to_check = list(existing_comments or [])
        if check_github_markers and issue_or_pr is not None:
            if issue_comments_fetcher is None:
                raise ValueError(
                    "issue_comments_fetcher must be supplied when check_github_markers=True"
                )
            comments_to_check.extend(issue_comments_fetcher(issue_or_pr, root))
        if comments_to_check:
            marker = find_satisfied_marker(
                comments_to_check, idempotency_key, hub_id=layout.hub_id
            )
            if marker is not None:
                return EngineRunResult(
                    exit_code=0,
                    verdict="SATISFIED",
                    run_id=marker.get("run_id", "github-marker"),
                    run_dir=None,
                    run_data={
                        "schema_version": 1,
                        "run_id": marker.get("run_id", "github-marker"),
                        "idempotency_key": idempotency_key,
                        "verdict": "SATISFIED",
                        "skipped_source": "github_comment_marker",
                        "marker": marker,
                    },
                    skipped_duplicate=True,
                )

    stamp = started_dt.strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{stamp}-{idempotency_key[:8]}"
    run_dir = runs_root / run_id
    steps_root = run_dir / "steps"
    steps_root.mkdir(parents=True, exist_ok=True)

    versions_block = {
        "cli": CLI_VERSION,
        "template": {
            "name": definition.template.name,
            "version": definition.template.version,
        },
        "common_harness": {
            "name": definition.common_harness.name,
            "ref": definition.common_harness.ref,
        },
        "common_harnesses": [
            {"name": ch.name, "ref": ch.ref}
            for ch in definition.all_common_harnesses
        ],
        "target_harness": {
            "name": definition.target_harness.name,
            "version": definition.target_harness.version,
        },
        "approved_definition_blob_sha": anchor.approved_definition_blob_sha,
        "head_definition_blob_sha": anchor.head_definition_blob_sha,
        "specs": [
            {
                "spec_id": rec.spec_id,
                "path": rec.path,
                "version": rec.version,
                "approval_branch": rec.approval_branch,
                "approval_commit": rec.approval_commit,
                "blob_sha": rec.blob_sha,
                "modified_in_head": rec.modified_in_head,
                "criteria_lines": dict(rec.document.criteria_lines),
                "tracking_issue": rec.document.tracking_issue,
            }
            for rec in anchor.specs
        ],
    }

    spec_diff_payload: dict[str, Any] | None = None
    spec_diff_error: str | None = None
    if (
        layout.mode == "in_repo"
        and anchor.evaluation_criteria_changed
        and anchor.approval_commit
        and (root / ".git").exists()
    ):
        try:
            analyzed = analyze_spec_diff(
                root,
                base_ref=anchor.approval_commit,
                head_ref=None if dirty_before else target_commit,
            )
            if analyzed.get("has_spec_changes"):
                spec_diff_payload = analyzed
        except (OSError, ValueError, DefinitionError, GitError, SpecError) as error:
            spec_diff_error = str(error)

    def _finalize(
        *,
        verdict: str,
        step_records: list[str],
        criteria_results: dict[str, dict[str, Any]],
        retries_used: int,
        usage_totals: dict[str, Any],
        escalation: dict[str, Any] | None,
        requested_report_kind: str,
        worktree_branch: str | None = None,
        verified_commit: str | None = None,
        agent_changed_files: list[str] | None = None,
        partial_work_result: dict[str, Any] | None = None,
    ) -> EngineRunResult:
        finished_dt = datetime.now(timezone.utc)
        duration_sec = round(time.monotonic() - started_mono, 3)
        run_data: dict[str, Any] = {
            "schema_version": 1,
            "run_id": run_id,
            "idempotency_key": idempotency_key,
            "trigger": {
                "event": trigger_event,
                "id": trigger_id,
                "ref": target_commit,
                "issue_or_pr": issue_or_pr,
            },
            "target": {
                "remote": canonical_remote,
                "commit": target_commit,
                "dirty": dirty_before,
                "evaluation_criteria_changed": anchor.evaluation_criteria_changed,
                "evaluation_change_reasons": list(anchor.evaluation_change_reasons),
            },
            "versions": versions_block,
            "flow": flow_name,
            "flow_scope": flow.scope,
            "effective_delegation": {
                "mode": eff_delegation.mode,
                "max_retries": eff_delegation.max_retries,
                "max_duration_sec": eff_delegation.max_duration_sec,
                "max_cost_usd": eff_delegation.max_cost_usd,
            },
            "worktree_branch": worktree_branch,
            "verified_commit": verified_commit,
            "agent_changed_files": list(agent_changed_files or []),
            "artifacts_url": detect_workflow_run_url(),
            "started_at": started_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished_at": finished_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration_sec": duration_sec,
            "retries_used": retries_used,
            "usage": usage_totals,
            "verdict": verdict,
            "criteria_results": criteria_results,
            "spec_results": compute_spec_results(
                anchor, criteria_results, overall_verdict=verdict
            ),
            "escalation": escalation,
            "steps": step_records,
        }
        if resolved_issue is not None:
            run_data["issue"] = {
                "number": resolved_issue.get("number"),
                "title": resolved_issue.get("title"),
                "url": resolved_issue.get("url") or "",
                "repository": resolved_issue.get("repository"),
            }
            criteria = extract_issue_criteria(str(resolved_issue.get("body") or ""))
            run_data["issue"]["criteria"] = (
                None if criteria is None else match_criteria_reports(criteria, criteria_reports)
            )
        if spec_diff_payload is not None:
            run_data["spec_diff"] = spec_diff_payload
        if spec_diff_error is not None:
            run_data["spec_diff_error"] = spec_diff_error
        if partial_work_result:
            run_data["partial_work"] = partial_work_result
        if validated_plan is not None:
            run_data["plan"] = validated_plan
        if layout.mode == "external":
            run_data["target"]["base_commit"] = target_base_commit
            run_data["control_plane"] = {
                "mode": "external",
                "hub_id": layout.hub_id,
                "remote": cp_remote,
                "config_repo": str(layout.config_repo_root),
                "garden_dir": str(layout.garden_dir),
                "approval_branch": anchor.approval_branch,
                "approval_commit": anchor.approval_commit,
            }
        write_run_artifacts(
            run_dir, run_data, requested_report_kind=requested_report_kind
        )
        return EngineRunResult(
            exit_code=VERDICT_EXIT_CODES[verdict],
            verdict=verdict,
            run_id=run_id,
            run_dir=run_dir,
            run_data=run_data,
        )

    validated_plan: dict[str, Any] | None = None
    criteria_reports: tuple[CriterionReport, ...] = ()
    usage_totals: dict[str, Any] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "cost_known_usd": 0.0,
        "cost_unknown": False,
    }

    # Preflight gate: unapproved spec -> NEEDS_HUMAN
    if not anchor.specs_approved:
        return _finalize(
            verdict="NEEDS_HUMAN",
            step_records=[],
            criteria_results={},
            retries_used=0,
            usage_totals=usage_totals,
            escalation={
                "kind": "escalation",
                "reason": "spec_not_approved",
                "detail": anchor.spec_failure_reason,
            },
            requested_report_kind="escalation",
        )

    # Prepare worktree
    worktree_path = root
    worktree_branch: str | None = None
    created_worktree = False
    baseline_untracked: dict[str, str] = {}
    guard_ignore_prefixes: tuple[str, ...] = ()
    if use_worktree:
        try:
            worktree_path, worktree_branch = _setup_worktree(
                root,
                run_id,
                target_commit,
                eff_delegation.mode,
                worktrees_root=layout.worktrees_root,
            )
            created_worktree = True
        except GitError as error:
            return _finalize(
                verdict="INCONCLUSIVE",
                step_records=[],
                criteria_results={},
                retries_used=0,
                usage_totals=usage_totals,
                escalation={
                    "kind": "escalation",
                    "reason": "worktree_unavailable",
                    "detail": str(error),
                },
                requested_report_kind="escalation",
            )
    else:
        baseline_untracked = snapshot_untracked_files(worktree_path)
        guard_ignore_prefixes = (
            (f".garden/runs/{run_id}/",) if layout.mode == "in_repo" else ()
        )

    step_records: list[str] = []
    step_counter = 0
    check_cache: dict[str, CheckExecutionResult] = {}
    executed_checks: dict[str, CheckExecutionResult] = {}
    steps_by_id = {s.id: s for s in flow.steps}
    agent_changed_paths: set[str] = set()
    verified_commit: str | None = None

    retries_used = 0
    needs_human = False
    inconclusive_occurred = False
    failed_occurred = False
    aborted = False
    escalation: dict[str, Any] | None = None
    requested_report_kind = "auto"

    resumed_work: PartialWork | None = None
    # A stop that says nothing about the changes: the agent was unavailable, out of budget, or asked.
    stopped_without_fault = False
    partial_work_result: dict[str, Any] = {}

    def _resume_partial_work(store: PartialWorkStore) -> None:
        nonlocal resumed_work
        try:
            saved = store.load()
        except (RuntimeError, OSError):
            partial_work_result["resume"] = "load_failed"
            return
        if saved is None:
            return
        files = apply_partial_patch(
            worktree_path,
            target_commit,
            eff_delegation,
            saved.patch,
            patch_file=run_dir / "resume.patch",
        )
        partial_work_result["resume"] = "resumed" if files else "not_applicable"
        if files:
            resumed_work = saved
            agent_changed_paths.update(files)

    def _keep_partial_work(store: PartialWorkStore, stop_reason: str) -> None:
        """Save the unfinished changes; a failure here never changes the run's verdict."""
        failures = 0
        if resumed_work is not None:
            failures = resumed_work.resumed_failures + (0 if stopped_without_fault else 1)
        try:
            if failures >= MAX_RESUMED_FAILURES:
                store.clear()
                partial_work_result["save"] = "discarded"
                return
            try:
                patch = capture_partial_patch(worktree_path, target_commit, eff_delegation)
            except PartialWorkRefused as refusal:
                partial_work_result["save"] = str(refusal)
                if resumed_work is None:
                    return
                # What this run started from is still sound, but this attempt counts.
                patch = resumed_work.patch
            else:
                partial_work_result["save"] = "saved" if patch is not None else "no_changes"
            if patch is not None:
                store.save(PartialWork(patch, stop_reason, failures))
            elif resumed_work is not None:
                store.clear()
        except (GitError, RuntimeError, OSError):
            partial_work_result["save"] = "save_failed"

    def _next_step_dir(label: str) -> tuple[Path, str]:
        nonlocal step_counter
        step_counter += 1
        dirname = f"{step_counter:02d}-{label}"
        sdir = steps_root / dirname
        return sdir, f"steps/{dirname}/step.json"

    def _exec_check(
        check_cfg: CheckConfig, step_label: str
    ) -> CheckExecutionResult:
        nonlocal needs_human, escalation
        sdir, rel_step = _next_step_dir(step_label)
        check_extra = (
            {"garden_dir": layout.garden_dir} if layout.mode == "external" else {}
        )
        res = run_check(
            check_cfg,
            worktree=worktree_path,
            run_id=run_id,
            step_id=step_label,
            step_dir=sdir,
            **check_extra,
        )
        try:
            write_step_json(
                sdir,
                {
                    "step_id": step_label,
                    "type": "check",
                    "check": check_cfg.name,
                    "kind": check_cfg.kind,
                    "status": res.status,
                    "reason": res.reason,
                    "exit_code": res.exit_code,
                    "duration_sec": res.duration_sec,
                    "detail": res.detail,
                    "formal": res.formal,
                },
            )
        except (ValueError, OSError) as error:
            needs_human = True
            escalation = {
                "kind": "escalation",
                "reason": "step_artifact_tamper",
                "detail": str(error),
            }
            return CheckExecutionResult(
                check_name=res.check_name,
                kind=res.kind,
                status="inconclusive",
                reason="step_artifact_tamper",
                exit_code=res.exit_code,
                duration_sec=res.duration_sec,
                stdout_path=res.stdout_path,
                stderr_path=res.stderr_path,
                evidence_dir=res.evidence_dir,
                report=res.report,
                formal=res.formal,
                detail=str(error),
            )
        step_records.append(rel_step)
        check_cache[check_cfg.name] = res
        if check_cfg.status == "active":
            executed_checks[check_cfg.name] = res
        return res

    def _step_agent_candidates(agent_step: StepConfig) -> tuple[AgentConfig, ...]:
        return resolve_agent_candidates(
            definition,
            primary_ref=agent_name,
            step_agent=agent_step.agent,
            worker_default_agent=worker_default_agent,
            fallback_refs=fallback_agents,
            strict_primary=agent_override_strict,
            strict_fallbacks=fallback_agents_strict,
        )

    def _exec_agent(
        agent_step: StepConfig, context: dict[str, Any]
    ) -> tuple[AgentResponse, bool]:
        nonlocal needs_human, inconclusive_occurred, escalation, validated_plan, criteria_reports
        nonlocal stopped_without_fault
        assert agent_step.agent is not None
        candidates = _step_agent_candidates(agent_step)
        assert candidates
        primary_agent_name = candidates[0].name
        sdir, rel_step = _next_step_dir(agent_step.id)

        enriched_context = dict(context)
        if resolved_issue is not None and "issue" not in enriched_context:
            enriched_context["issue"] = resolved_issue
        if resumed_work is not None:
            enriched_context["resumed_work"] = {"stop_reason": resumed_work.stop_reason}
        if agent_step.purpose == "plan":
            enriched_context["plan_output_path"] = str((sdir / "plan.json").resolve())

        flow_skill_repo_root = (
            layout.config_repo_root if layout.mode == "external" else worktree_path
        )
        primary_skill = agent_step.skill or (
            agent_step.skills[0] if agent_step.skills else None
        )
        pre_changed_hashes = {
            rel: _hash_optional_file(worktree_path / rel) for rel in agent_changed_paths
        }
        fallback_attempts: list[dict[str, Any]] = []

        for cand_idx, agent_cfg in enumerate(candidates):
            is_last_candidate = cand_idx == len(candidates) - 1
            attempt_dir = (
                sdir
                if cand_idx == 0
                else (sdir / f"fallback-{cand_idx:02d}-{agent_cfg.name}")
            )

            if len(candidates) > 1 and agent_cfg.adapter != "mock":
                cand_harness = evaluate_harness_requirements(
                    worktree_path,
                    definition,
                    enforce_core=True,
                    adapters=(agent_cfg.adapter,),
                )
                if cand_harness.has_blocking_missing:
                    missing_detail = _format_harness_missing_detail(cand_harness)
                    if not is_last_candidate:
                        fallback_attempts.append(
                            {
                                "agent": agent_cfg.name,
                                "adapter": agent_cfg.adapter,
                                "outcome": "skipped",
                                "exit_code": None,
                                "fallback_reason": "harness_requirements_missing",
                                "summary": missing_detail,
                            }
                        )
                        continue
                    inconclusive_occurred = True
                    escalation = {
                        "kind": "escalation",
                        "reason": "harness_requirements_missing",
                        "detail": missing_detail,
                    }
                    return AgentResponse(outcome="failed", summary=missing_detail), False

            try:
                flow_skill_res = resolve_flow_skill(
                    flow_skill_repo_root,
                    definition,
                    anchor,
                    step_dir=attempt_dir,
                    adapter=agent_cfg.adapter,
                )
            except FlowSkillError as error:
                if not is_last_candidate:
                    fallback_attempts.append(
                        {
                            "agent": agent_cfg.name,
                            "adapter": agent_cfg.adapter,
                            "outcome": "skipped",
                            "exit_code": None,
                            "fallback_reason": "flow_skill_unavailable",
                            "summary": str(error),
                        }
                    )
                    continue
                inconclusive_occurred = True
                escalation = {
                    "kind": "escalation",
                    "reason": "flow_skill_unavailable",
                    "detail": str(error),
                }
                return AgentResponse(outcome="failed", summary=str(error)), False

            remaining_budget = max(
                0.0, eff_delegation.max_cost_usd - usage_totals["cost_known_usd"]
            )
            effective_step_cost_cap = (
                min(agent_cfg.max_cost_usd, remaining_budget)
                if agent_cfg.max_cost_usd is not None
                else remaining_budget
            )

            resolved_step_skills, toolbox_skills = build_step_skill_context(
                worktree_path,
                definition,
                adapter=agent_cfg.adapter,
                step_skills=agent_step.all_skills,
                trusted_flow_skill=flow_skill_res,
            )

            request = AgentRequest(
                run_id=run_id,
                step_id=agent_step.id,
                purpose=agent_step.purpose,
                skill=primary_skill,
                flow_skill=flow_skill_res.to_dict(),
                skills=tuple(entry.to_dict() for entry in resolved_step_skills),
                available_skills=tuple(entry.to_dict() for entry in toolbox_skills),
                worktree_path=str(worktree_path.resolve()),
                specs=versions_block["specs"],
                delegation={
                    "mode": eff_delegation.mode,
                    "allowed_paths": list(eff_delegation.allowed_paths),
                    "forbidden_paths": list(eff_delegation.forbidden_paths),
                    "max_cost_usd": effective_step_cost_cap,
                },
                context=enriched_context,
            )

            if before_agent_step is not None:
                gate = before_agent_step(
                    {
                        "step_id": agent_step.id,
                        "agent": agent_cfg.name,
                        "max_cost_usd": effective_step_cost_cap,
                    }
                )
                if isinstance(gate, tuple):
                    gate_ok, gate_reason = bool(gate[0]), gate[1]
                else:
                    gate_ok, gate_reason = bool(gate), None
                if not gate_ok:
                    needs_human = True
                    stopped_without_fault = True
                    escalation = {
                        "kind": "escalation",
                        "reason": str(gate_reason or "daily_budget_exceeded"),
                        "detail": f"agent step '{agent_step.id}' blocked by budget/reservation gate",
                    }
                    return (
                        AgentResponse(
                            outcome="failed",
                            summary=str(gate_reason or "daily_budget_exceeded"),
                        ),
                        False,
                    )

            def hash_worktree() -> dict[str, str]:
                return hash_changes_since(
                    worktree_path,
                    target_commit,
                    baseline_untracked=baseline_untracked,
                    ignore_prefixes=guard_ignore_prefixes,
                )

            files_before = hash_worktree() if criteria_reports else {}
            if agent_cfg.adapter == "mock":
                response, exit_code = run_mock_adapter(
                    agent_cfg, request, worktree=worktree_path, step_dir=attempt_dir
                )
            else:
                response, exit_code = run_command_adapter(
                    agent_cfg, request, worktree=worktree_path, step_dir=attempt_dir
                )

            if criteria_reports and hash_worktree() != files_before:
                # The earlier claims were made about other file contents.
                criteria_reports = ()

            step_cost_usd = response.usage.cost_usd
            if (
                response.outcome == "timeout"
                and step_cost_usd == 0.0
                and response.usage.input_tokens == 0
                and response.usage.output_tokens == 0
            ):
                step_cost_usd = None

            elapsed = time.monotonic() - started_mono
            projected_cost_known = (
                round(usage_totals["cost_known_usd"] + step_cost_usd, 6)
                if step_cost_usd is not None
                else usage_totals["cost_known_usd"]
            )
            guard_res = verify_post_agent_guard(
                worktree_path,
                target_commit,
                eff_delegation,
                step_cost_usd=step_cost_usd,
                agent_max_cost_usd=agent_cfg.max_cost_usd,
                cumulative_cost_usd=projected_cost_known,
                allow_unknown_cost=agent_cfg.allow_unknown_cost,
                elapsed_sec=elapsed,
                baseline_untracked=baseline_untracked,
                ignore_prefixes=guard_ignore_prefixes,
            )

            newly_changed = set(guard_res.changed_files) - agent_changed_paths
            mutated_existing = any(
                _hash_optional_file(worktree_path / rel) != prev_hash
                for rel, prev_hash in pre_changed_hashes.items()
            )
            attempt_mutated_worktree = bool(newly_changed or mutated_existing)
            only_zero_token_cost_unverifiable = (
                not guard_res.ok
                and bool(guard_res.violations)
                and all("cost_unverifiable" in v for v in guard_res.violations)
                and response.usage.input_tokens == 0
                and response.usage.output_tokens == 0
                and not attempt_mutated_worktree
            )

            fallback_reason: str | None = None
            if (
                response.outcome == "failed"
                and not is_last_candidate
                and not attempt_mutated_worktree
                and (guard_res.ok or only_zero_token_cost_unverifiable)
                and elapsed <= eff_delegation.max_duration_sec
            ):
                fallback_reason = classify_agent_fallback_reason(
                    adapter=agent_cfg.adapter,
                    response=response,
                    exit_code=exit_code,
                    step_dir=attempt_dir,
                )

            recorded_step_cost = step_cost_usd
            if (
                fallback_reason is not None
                and recorded_step_cost is None
                and response.usage.input_tokens == 0
                and response.usage.output_tokens == 0
            ):
                recorded_step_cost = 0.0

            usage_totals["input_tokens"] += response.usage.input_tokens
            usage_totals["output_tokens"] += response.usage.output_tokens
            if recorded_step_cost is None:
                usage_totals["cost_unknown"] = True
                usage_totals["cost_usd"] = None
            else:
                usage_totals["cost_known_usd"] = round(
                    usage_totals["cost_known_usd"] + recorded_step_cost, 6
                )
                if not usage_totals["cost_unknown"]:
                    usage_totals["cost_usd"] = usage_totals["cost_known_usd"]

            if on_agent_usage is not None:
                step_max_cost = (
                    agent_cfg.max_cost_usd
                    if agent_cfg.max_cost_usd is not None
                    else eff_delegation.max_cost_usd
                )
                on_agent_usage(
                    {
                        "step_id": agent_step.id,
                        "agent": agent_cfg.name,
                        "usage": {
                            "input_tokens": response.usage.input_tokens,
                            "output_tokens": response.usage.output_tokens,
                            "cost_usd": recorded_step_cost,
                            "cost_unknown": recorded_step_cost is None,
                        },
                        "max_cost_usd": step_max_cost,
                        "agent_steps_executed": 1,
                        "skipped_duplicate": False,
                    }
                )

            if fallback_reason is not None:
                fallback_attempts.append(
                    {
                        "agent": agent_cfg.name,
                        "adapter": agent_cfg.adapter,
                        "outcome": response.outcome,
                        "exit_code": exit_code,
                        "fallback_reason": fallback_reason,
                        "summary": response.summary,
                    }
                )
                continue

            step_payload: dict[str, Any] = {
                "step_id": agent_step.id,
                "type": "agent",
                "agent": agent_cfg.name,
                "adapter": agent_cfg.adapter,
                "flow_skill": flow_skill_res.to_dict(),
                "outcome": response.outcome,
                "exit_code": exit_code,
                "summary": response.summary,
                "guard_ok": guard_res.ok,
                "guard_violations": list(guard_res.violations),
                "changed_files": list(guard_res.changed_files),
                "usage": response.usage.to_dict(),
            }
            if fallback_attempts:
                step_payload["primary_agent"] = primary_agent_name
                step_payload["fallback_used"] = True
                step_payload["fallback_attempts"] = fallback_attempts

            try:
                write_step_json(sdir, step_payload)
            except (ValueError, OSError) as error:
                if guard_res.changed_files:
                    check_cache.clear()
                needs_human = True
                escalation = {
                    "kind": "escalation",
                    "reason": "step_artifact_tamper",
                    "detail": str(error),
                }
                return response, False
            step_records.append(rel_step)

            if guard_res.changed_files:
                # Invalidate cached check results whenever files changed
                check_cache.clear()

            if not guard_res.ok:
                needs_human = True
                escalation = {
                    "kind": "escalation",
                    "reason": "delegation_violation",
                    "detail": "; ".join(guard_res.violations),
                }
                return response, False

            if response.outcome == "needs_spec_decision":
                needs_human = True
                stopped_without_fault = True
                escalation = {
                    "kind": "spec_question",
                    "reason": "needs_spec_decision",
                    "detail": response.summary,
                    "question": response.question,
                }
                return response, False

            if response.outcome != "completed":
                needs_human = True
                stopped_without_fault = classify_agent_fallback_reason(
                    adapter=agent_cfg.adapter,
                    response=response,
                    exit_code=exit_code,
                    step_dir=attempt_dir,
                ) not in (None, "timeout")
                escalation = {
                    "kind": "escalation",
                    "reason": f"agent_{response.outcome}",
                    "detail": response.summary,
                }
                return response, False

            if agent_step.purpose == "plan":
                plan_path = sdir / "plan.json"
                try:
                    raw_plan = json.loads(
                        read_regular_file_bytes(plan_path).decode("utf-8")
                    )
                    if not isinstance(raw_plan, dict):
                        raise PlanValidationError("plan.json must be a JSON object")
                    if not anchor.specs:
                        raise PlanValidationError(
                            "no approved specs available to validate plan.json"
                        )
                    if len(anchor.specs) == 1:
                        target_spec = anchor.specs[0]
                    else:
                        specs_by_id = {rec.spec_id: rec for rec in anchor.specs}
                        raw_spec_id = raw_plan.get("spec_id")
                        target_spec = (
                            specs_by_id.get(raw_spec_id)
                            if isinstance(raw_spec_id, str)
                            else None
                        )
                        if target_spec is None:
                            raise PlanValidationError(
                                f"plan.spec_id ({raw_spec_id!r}) does not match any approved spec"
                            )
                    validated_plan = validate_work_plan(raw_plan, target_spec).to_dict()
                except (
                    OSError,
                    ValueError,
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    PlanValidationError,
                ) as error:
                    needs_human = True
                    escalation = {
                        "kind": "escalation",
                        "reason": "invalid_plan",
                        "detail": str(error),
                    }
                    return response, False

            if guard_res.changed_files:
                agent_changed_paths.update(guard_res.changed_files)
            if response.issue_criteria:
                criteria_reports = response.issue_criteria
            return response, True

        raise AssertionError("unreachable: candidates must be non-empty")

    try:
        # Preflight gate inside execution worktree: missing required skills / MCP -> INCONCLUSIVE.
        # For agent steps with fallback candidates, require at least one candidate to pass both
        # harness requirements and Flow Skill Trust Anchor resolution.
        preflight_flow_skill_root = (
            layout.config_repo_root if layout.mode == "external" else worktree_path
        )
        runnable_agent_steps = [
            st
            for st in flow.steps
            if st.type == "agent"
            and st.agent
            and st.agent in definition.agents
            and (
                eff_delegation.mode != "observe_only"
                or st.purpose in ("investigate", "plan")
            )
        ]
        if not runnable_agent_steps:
            real_adapters = flow_real_adapters(definition, flow)
            harness_eval = evaluate_harness_requirements(
                worktree_path,
                definition,
                enforce_core=bool(real_adapters),
                adapters=real_adapters,
            )
            if harness_eval.has_blocking_missing:
                return _finalize(
                    verdict="INCONCLUSIVE",
                    step_records=[],
                    criteria_results={},
                    retries_used=0,
                    usage_totals=usage_totals,
                    escalation={
                        "kind": "escalation",
                        "reason": "harness_requirements_missing",
                        "detail": _format_harness_missing_detail(harness_eval),
                    },
                    requested_report_kind="escalation",
                )
        else:
            adapter_preflight_cache: dict[str, tuple[str | None, str | None]] = {}

            def _check_adapter_preflight(adapter_name: str) -> tuple[str | None, str | None]:
                if adapter_name in adapter_preflight_cache:
                    return adapter_preflight_cache[adapter_name]
                if adapter_name == "mock":
                    h_eval = evaluate_harness_requirements(
                        worktree_path,
                        definition,
                        enforce_core=False,
                        adapters=(),
                    )
                else:
                    h_eval = evaluate_harness_requirements(
                        worktree_path,
                        definition,
                        enforce_core=True,
                        adapters=(adapter_name,),
                    )
                if h_eval.has_blocking_missing:
                    res_pair: tuple[str | None, str | None] = (
                        "harness_requirements_missing",
                        _format_harness_missing_detail(h_eval),
                    )
                    adapter_preflight_cache[adapter_name] = res_pair
                    return res_pair
                try:
                    resolve_flow_skill(
                        preflight_flow_skill_root,
                        definition,
                        anchor,
                        step_dir=None,
                        adapter=adapter_name,
                    )
                except FlowSkillError as error:
                    res_pair = ("flow_skill_unavailable", str(error))
                    adapter_preflight_cache[adapter_name] = res_pair
                    return res_pair
                adapter_preflight_cache[adapter_name] = (None, None)
                return None, None

            for st in runnable_agent_steps:
                cands = _step_agent_candidates(st)
                step_ready = False
                first_err_reason: str | None = None
                first_err_detail: str | None = None
                for cand in cands:
                    err_reason, err_detail = _check_adapter_preflight(cand.adapter)
                    if err_reason is None:
                        step_ready = True
                        break
                    if first_err_reason is None:
                        first_err_reason = err_reason
                        first_err_detail = err_detail
                if not step_ready and first_err_reason is not None:
                    return _finalize(
                        verdict="INCONCLUSIVE",
                        step_records=[],
                        criteria_results={},
                        retries_used=0,
                        usage_totals=usage_totals,
                        escalation={
                            "kind": "escalation",
                            "reason": first_err_reason,
                            "detail": first_err_detail or first_err_reason,
                        },
                        requested_report_kind="escalation",
                    )

        keeps_partial_work = (
            partial_work is not None
            and created_worktree
            and eff_delegation.mode != "observe_only"
            and bool(runnable_agent_steps)
        )
        if keeps_partial_work:
            assert partial_work is not None
            _resume_partial_work(partial_work)

        for step in flow.steps:
            if step.run_on_demand:
                continue

            if time.monotonic() - started_mono > eff_delegation.max_duration_sec:
                needs_human = True
                escalation = {
                    "kind": "escalation",
                    "reason": "duration_limit_exceeded",
                    "detail": f"flow exceeded max_duration_sec ({eff_delegation.max_duration_sec}s)",
                }
                break

            if step.type == "check":
                assert step.check is not None
                check_cfg = definition.checks[step.check]
                if check_cfg.status == "proposed" and not include_proposed:
                    continue

                step_retry_cap = (
                    step.max_retries
                    if step.max_retries is not None
                    else eff_delegation.max_retries
                )
                step_retries = 0
                stop_flow = False

                while True:
                    res = _exec_check(check_cfg, step.id)
                    if needs_human:
                        stop_flow = True
                        break
                    if check_cfg.status == "proposed":
                        # Proposed checks never block mandatory flow progression
                        break

                    if res.status == "passed":
                        break

                    if res.status == "inconclusive":
                        if (
                            step.on_inconclusive == "retry"
                            and step_retries < step_retry_cap
                            and retries_used < eff_delegation.max_retries
                        ):
                            step_retries += 1
                            retries_used += 1
                            continue
                        if step.on_inconclusive == "abort":
                            aborted = True
                            escalation = {
                                "kind": "escalation",
                                "reason": f"aborted_on_inconclusive:{step.id}",
                                "detail": res.detail,
                            }
                            stop_flow = True
                            break
                        inconclusive_occurred = True
                        escalation = {
                            "kind": "escalation",
                            "reason": res.reason,
                            "detail": res.detail,
                        }
                        stop_flow = True
                        break

                    # res.status == "failed"
                    if step.on_fail == "abort":
                        aborted = True
                        escalation = {
                            "kind": "escalation",
                            "reason": f"aborted_on_fail:{step.id}",
                            "detail": res.detail,
                        }
                        stop_flow = True
                        break
                    if step.on_fail == "escalate":
                        failed_occurred = True
                        escalation = {
                            "kind": "escalation",
                            "reason": res.reason,
                            "detail": res.detail,
                        }
                        stop_flow = True
                        break
                    if step.on_fail == "retry":
                        if (
                            step_retries < step_retry_cap
                            and retries_used < eff_delegation.max_retries
                        ):
                            step_retries += 1
                            retries_used += 1
                            continue
                        failed_occurred = True
                        escalation = {
                            "kind": "escalation",
                            "reason": "retry_limit_reached",
                            "detail": res.detail,
                        }
                        stop_flow = True
                        break
                    if step.on_fail == "fix_and_retry":
                        if eff_delegation.mode == "observe_only":
                            needs_human = True
                            escalation = {
                                "kind": "escalation",
                                "reason": "observe_only_fix_disallowed",
                                "detail": (
                                    "cannot invoke fix_and_retry agent while effective "
                                    "delegation mode is observe_only"
                                ),
                            }
                            stop_flow = True
                            break
                        if (
                            step_retries < step_retry_cap
                            and retries_used < eff_delegation.max_retries
                        ):
                            assert step.fix_step is not None
                            fix_step_cfg = steps_by_id[step.fix_step]
                            step_retries += 1
                            retries_used += 1
                            _, agent_ok = _exec_agent(
                                fix_step_cfg,
                                {
                                    "failed_step_id": step.id,
                                    "failed_check": check_cfg.name,
                                    "stderr_path": res.stderr_path,
                                    "evidence_dir": res.evidence_dir,
                                },
                            )
                            if not agent_ok:
                                stop_flow = True
                                break
                            continue
                        failed_occurred = True
                        escalation = {
                            "kind": "escalation",
                            "reason": "fix_retry_limit_reached",
                            "detail": res.detail,
                        }
                        stop_flow = True
                        break

                if stop_flow:
                    break

            elif step.type == "agent":
                if (
                    eff_delegation.mode == "observe_only"
                    and step.purpose not in ("investigate", "plan")
                ):
                    needs_human = True
                    escalation = {
                        "kind": "escalation",
                        "reason": "observe_only_agent_disallowed",
                        "detail": (
                            f"cannot invoke agent step '{step.id}' (purpose={step.purpose}) "
                            "while effective delegation mode is observe_only"
                        ),
                    }
                    break
                _, agent_ok = _exec_agent(step, {})
                if not agent_ok:
                    break

            elif step.type == "gate":
                gate_summary: dict[str, dict[str, Any]] = {}
                for cname in step.require_checks:
                    check_cfg = definition.checks[cname]
                    if cname in check_cache:
                        res = check_cache[cname]
                        reused = True
                    else:
                        res = _exec_check(check_cfg, f"{step.id}-{cname}")
                        reused = False
                    if needs_human:
                        break
                    gate_summary[cname] = {
                        "status": res.status,
                        "reason": res.reason,
                        "reused": reused,
                    }
                    if res.status == "inconclusive":
                        inconclusive_occurred = True
                        escalation = escalation or {
                            "kind": "escalation",
                            "reason": res.reason,
                            "detail": res.detail,
                        }
                    elif res.status == "failed":
                        failed_occurred = True
                        escalation = escalation or {
                            "kind": "escalation",
                            "reason": res.reason,
                            "detail": res.detail,
                        }

                sdir, rel_step = _next_step_dir(step.id)
                try:
                    write_step_json(
                        sdir,
                        {
                            "step_id": step.id,
                            "type": "gate",
                            "checks": gate_summary,
                        },
                    )
                except (ValueError, OSError) as error:
                    needs_human = True
                    escalation = {
                        "kind": "escalation",
                        "reason": "step_artifact_tamper",
                        "detail": str(error),
                    }
                    break
                step_records.append(rel_step)
                if needs_human or inconclusive_occurred or failed_occurred:
                    break

            elif step.type == "report":
                requested_report_kind = step.kind

        criteria_results, crit_inconclusive, crit_unsatisfied = _evaluate_criteria(
            definition,
            flow,
            anchor,
            executed_checks,
            stopped_early=(needs_human or inconclusive_occurred or failed_occurred or aborted),
        )

        # Strict verdict precedence: NEEDS_HUMAN > INCONCLUSIVE > UNSATISFIED > ABORTED > SATISFIED
        if needs_human:
            verdict = "NEEDS_HUMAN"
        elif aborted and not inconclusive_occurred and not failed_occurred:
            # Explicit abort takes effect unless superseded by higher-precedence issue
            verdict = "ABORTED"
        elif inconclusive_occurred or crit_inconclusive:
            verdict = "INCONCLUSIVE"
        elif failed_occurred or crit_unsatisfied:
            verdict = "UNSATISFIED"
        elif aborted:
            verdict = "ABORTED"
        else:
            verdict = "SATISFIED"

        recorded_branch: str | None = worktree_branch
        if verdict == "SATISFIED" and created_worktree and worktree_branch is not None:
            if agent_changed_paths:
                try:
                    verified_commit = _commit_verified_worktree_changes(
                        worktree_path,
                        run_id=run_id,
                        target_commit=target_commit,
                        changed_paths=agent_changed_paths,
                    )
                except GitError as error:
                    verdict = "INCONCLUSIVE"
                    verified_commit = None
                    escalation = {
                        "kind": "escalation",
                        "reason": "verified_commit_failed",
                        "detail": str(error),
                    }
            if verified_commit is None:
                recorded_branch = None
        elif not keep_worktree:
            recorded_branch = None

        if keeps_partial_work and verdict != "SATISFIED":
            assert partial_work is not None
            _keep_partial_work(
                partial_work, str((escalation or {}).get("reason") or verdict.lower())
            )

        return _finalize(
            verdict=verdict,
            step_records=step_records,
            criteria_results=criteria_results,
            retries_used=retries_used,
            usage_totals=usage_totals,
            escalation=escalation,
            requested_report_kind=requested_report_kind,
            worktree_branch=recorded_branch,
            verified_commit=verified_commit,
            agent_changed_files=sorted(agent_changed_paths),
            partial_work_result=partial_work_result,
        )
    finally:
        if created_worktree and not keep_worktree:
            _cleanup_worktree(
                root,
                worktree_path,
                delete_branch=worktree_branch if verified_commit is None else None,
            )
