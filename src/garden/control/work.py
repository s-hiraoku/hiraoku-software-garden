"""Single-command Issue-to-Mergeable-PR orchestrator (`garden work`) — Phase 2.

Connects:
  1. Validate all watch options upfront BEFORE mutating GitHub or running agents
  2. Fetch GitHub Issue (or load offline --issue-file)
  3. Stop with `garden:needs-human` if an implementation flow gets an Issue without
     readable acceptance criteria; otherwise mark Issue `garden:running`
  4. Run isolated `garden run` (implement + verify + post-agent guard)
  5. On SATISFIED: resume an existing open PR for (head, base) if present,
     otherwise push verified branch and open linked PR via `garden reflect --execute`
     with `allow_auto_merge=False` (NEVER auto-merges)
  6. Unless `--no-watch`: run `garden pr-watch` until PR is mergeable (`garden:pr-ready`)
     or stopped with `garden:needs-human`
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from garden.core.adapters import USAGE_LIMIT_REASON
from garden.core.artifacts import _extract_explicit_hub_id
from garden.core.definition import DefinitionError, GardenDefinition, ensure_flow_available
from garden.core.engine import VERDICT_EXIT_CODES, resolve_flow_for_trigger, run_flow
from garden.core.fs_utils import is_strict_int
from garden.core.git_utils import GitError, repo_root
from garden.core.issue_criteria import (
    criteria_problem,
    flow_implements,
    render_pending_checklist,
)
from garden.control.hub import HUB_ID_RE, resolve_garden_layout
from garden.control.issues import fetch_github_issue, load_issue_context_file
from garden.control.pr_watch import (
    DEFAULT_TRUSTED_REVIEW_BOTS,
    _resolve_origin_repo,
    parse_pr_number_from_url,
    validate_watch_options,
    watch_pr,
)
from garden.core.partial_work import PartialWorkStore
from garden.core.publish import reflect_run
from garden.control.report import (
    apply_needs_human_label,
    build_diagnosis,
    clear_github_running,
    fetch_github_issue_comments,
    mark_github_pr_open,
    mark_github_running,
    parse_garden_markers,
    post_github_report,
    render_diagnosis_markdown,
)
from garden.core.spec import verify_trust_anchor


def _issue_has_work_pr_created_marker(
    issue_number: int,
    *,
    pr_number: int,
    hub_id: str | None,
    cwd: Path,
    gh_repo: str | None = None,
) -> bool:
    comments = fetch_github_issue_comments(issue_number, cwd=cwd, gh_repo=gh_repo)
    want_pr = str(pr_number)
    for body in comments:
        for marker in parse_garden_markers(body):
            if (
                marker.get("kind") == "work_pr_created"
                and marker.get("pr") == want_pr
                and (hub_id is None or marker.get("hub") == hub_id)
            ):
                return True
    return False


def _post_issue_note(
    issue_number: int, body: str, *, cwd: Path, gh_repo: str | None = None
) -> str | None:
    """Post an operational comment to the Issue, returning a warning string on failure (never raising)."""
    args = ["gh", "issue", "comment", str(issue_number), "--body-file"]
    with tempfile.TemporaryDirectory() as tmp_dir:
        body_path = Path(tmp_dir) / "issue-note.md"
        body_path.write_text(body, encoding="utf-8")
        cmd = [*args, str(body_path)]
        if gh_repo:
            cmd.extend(["-R", gh_repo])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            return f"issue comment failed: {error}"
    if proc.returncode != 0:
        return proc.stderr.strip() or proc.stdout.strip() or "gh issue comment failed"
    return None


def _find_existing_open_pr(
    root: Path,
    *,
    head_branch: str,
    base_branch: str,
    gh_repo: str | None = None,
) -> tuple[int, str] | None:
    """Return (pr_number, pr_url) if an open PR already exists for (head, base) on the target repo."""
    if not head_branch or not shutil.which("gh"):
        return None
    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--head",
        head_branch,
        "--base",
        base_branch,
        "--json",
        "number,url,headRefName,baseRefName",
    ]
    if gh_repo:
        cmd.extend(["-R", gh_repo])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    try:
        items = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if (
            item.get("headRefName") == head_branch
            and item.get("baseRefName") == base_branch
            and is_strict_int(item.get("number"))
            and item["number"] > 0
            and isinstance(item.get("url"), str)
            and item["url"].strip()
        ):
            return int(item["number"]), item["url"].strip()
    return None


def _request_issue_criteria(
    issue_number: int, body: str, problem: str, *, cwd: Path, gh_repo: str | None
) -> tuple[dict[str, Any], str | None]:
    """Label the Issue `garden:needs-human` and say how to fix it, once per Issue body."""
    report = apply_needs_human_label(issue_number, cwd=cwd, gh_repo=gh_repo)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    marker = f"<!-- garden:v1 kind=issue_criteria_missing body={digest} -->"
    comments = fetch_github_issue_comments(issue_number, cwd=cwd, gh_repo=gh_repo)
    if any(marker in comment for comment in comments):
        return report, None
    warning = _post_issue_note(
        issue_number,
        f"{marker}\n"
        "### [Garden] 受け入れ条件を読み取れないため、着手していません\n\n"
        f"- 理由: {problem}\n\n"
        "本文に「## 受け入れ条件」または「## 完了条件」の見出しを置き、その下に箇条書きを書いてください。\n\n"
        "```markdown\n## 受け入れ条件\n\n- [ ] `python3 -m unittest` が成功する\n"
        "- [ ] （人が確認）実機で表示を確かめる\n```\n\n"
        "直したら `garden:needs-human` を外してください（`garden:ready` がなければ付けます）。\n\n"
        + "\n".join(
            render_diagnosis_markdown(
                build_diagnosis(
                    source="issue",
                    run_id=None,
                    stage="issue_preflight",
                    reason="issue_criteria_missing",
                ),
                saved=True,
            )
        )
        + "\n",
        cwd=cwd,
        gh_repo=gh_repo,
    )
    return report, warning


def _append_pending_checklist(
    pr_number: int, run_data: dict[str, Any], *, cwd: Path, gh_repo: str | None
) -> str | None:
    """Add the checkboxes a person resolves to the PR body. Returns a warning on failure.

    A failure leaves the gate closed: `pr-watch` then reads the self-report instead.
    """
    issue = run_data.get("issue")
    checklist = render_pending_checklist((issue or {}).get("criteria") or [])
    if not checklist:
        return None
    repo_args = ["-R", gh_repo] if gh_repo else []
    with tempfile.TemporaryDirectory() as tmp_dir:
        body_path = Path(tmp_dir) / "pr-body.md"
        try:
            view = subprocess.run(
                ["gh", "pr", "view", str(pr_number), "--json", "body", *repo_args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if view.returncode != 0:
                return view.stderr.strip() or "gh pr view failed"
            body = str(json.loads(view.stdout).get("body") or "")
            body_path.write_text(f"{body}\n\n{checklist}", encoding="utf-8")
            edit = subprocess.run(
                ["gh", "pr", "edit", str(pr_number), "--body-file", str(body_path), *repo_args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as error:
            return f"PR body update failed: {error}"
    return None if edit.returncode == 0 else edit.stderr.strip() or "gh pr edit failed"


def issue_criteria_problem(
    root: Path,
    flow_name: str,
    body: str,
    *,
    approval_branch: str = "main",
    garden_dir: Path | None = None,
    trigger: tuple[str, str | None, str | None] = ("manual", None, None),
) -> str | None:
    """Why `flow_name` must not start on this Issue body, or None when it may.

    `trigger` is `(event, action, label)` and resolves the flow name `auto`.
    """
    problem = criteria_problem(body)
    if problem is None:
        return None
    definition = _load_work_definition(
        root, approval_branch=approval_branch, garden_dir=garden_dir
    )
    if flow_name == "auto":
        event, action, label = trigger
        resolved = resolve_flow_for_trigger(definition, event=event, action=action, label=label)
        if resolved is None:  # `run_flow` reports the missing trigger
            return None
        flow_name = resolved[1]
    flow = definition.flows.get(flow_name)
    if flow is None or not flow_implements(flow, (flow.delegation or definition.delegation).mode):
        return None
    return problem


def _load_work_definition(
    root: Path, *, approval_branch: str, garden_dir: Path | None
) -> GardenDefinition:
    """The garden definition as approved on the approval branch."""
    if garden_dir is not None:
        layout = resolve_garden_layout(root, garden_dir=garden_dir)
        anchor = verify_trust_anchor(
            layout.config_repo_root,
            layout.definition_rel_path,
            approval_branch=approval_branch,
            spec_base_rel_dir=layout.spec_base_rel_dir,
        )
    else:
        anchor = verify_trust_anchor(root, approval_branch=approval_branch)
    return anchor.active_definition


def _planned_checks(
    root: Path, flow_name: str, *, approval_branch: str, garden_dir: Path | None
) -> list[str] | None:
    """The checks a complete run of `flow_name` executes, or None when they cannot be read."""
    try:
        definition = _load_work_definition(
            root, approval_branch=approval_branch, garden_dir=garden_dir
        )
        names = [
            name
            for step in definition.flows[flow_name].steps
            if not step.run_on_demand
            for name in ((step.check,) if step.type == "check" else step.require_checks)
            if name and definition.checks[name].status == "active"
        ]
    except (DefinitionError, GitError, ValueError, OSError, KeyError):
        return None
    return list(dict.fromkeys(names))


def _resolve_work_flow_name(
    root: Path,
    flow_name: str | None,
    *,
    approval_branch: str,
    garden_dir: Path | None = None,
) -> str:
    definition = _load_work_definition(
        root, approval_branch=approval_branch, garden_dir=garden_dir
    )
    if flow_name:
        ensure_flow_available(definition, flow_name)
        return flow_name
    for preferred in ("implement_issue", "implement", "work"):
        if preferred in definition.flows:
            return preferred
    if definition.flows_synthesized:
        ensure_flow_available(definition, "implement")
    ranked = sorted(
        definition.flows.items(),
        key=lambda kv: (
            0 if kv[1].delegation.mode != "observe_only" else 1,
            0 if kv[1].scope == "all_specs" else 1,
            kv[0],
        ),
    )
    return ranked[0][0]


def _count_executed_agent_steps(run_dir: Path | None, raw_steps: Any) -> int:
    """Count executed `type == "agent"` steps from `run.json`'s step record list.

    `engine.py` records relative JSON paths (e.g. `steps/01-implement/step.json`)
    in `run_data["steps"]`; this inspects each step file safely without mutating `engine.py`.
    """
    if not isinstance(raw_steps, list):
        return 0
    count = 0
    for item in raw_steps:
        if isinstance(item, dict):
            if item.get("type") == "agent":
                count += 1
            continue
        if isinstance(item, str) and run_dir is not None:
            step_path = (run_dir / item).resolve()
            try:
                step_path.relative_to(run_dir.resolve())
                if step_path.is_file():
                    step_data = json.loads(step_path.read_text(encoding="utf-8"))
                    if isinstance(step_data, dict) and step_data.get("type") == "agent":
                        count += 1
            except (OSError, ValueError, json.JSONDecodeError):
                continue
    return count


def work_issue(
    target_path: Path,
    *,
    issue_number: int | None = None,
    issue_file: Path | None = None,
    flow_name: str | None = None,
    agent_name: str | None = None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    agent_override_strict: bool = True,
    fallback_agents_strict: bool = False,
    base_branch: str = "main",
    approval_branch: str = "main",
    watch: bool = True,
    watch_poll_sec: int = 30,
    watch_max_rounds: int = 3,
    watch_max_wait_sec: int = 1800,
    dry_run: bool = False,
    force: bool = False,
    post_issue_updates: bool = True,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    garden_dir: Path | None = None,
    hub_id: str | None = None,
    require_observe_only: bool = False,
    partial_work: PartialWorkStore | None = None,
    overlap_ignore: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Execute the end-to-end Issue -> Verified PR -> PR Watch workflow for a single Issue.

    `require_observe_only` makes the engine refuse the run unless the flow's effective
    delegation mode, read from the approval branch at launch, is `observe_only`.
    """
    if issue_number is None and issue_file is None:
        raise ValueError("either --issue <N> or --issue-file <PATH> is required")
    if issue_number is not None and (
        isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0
    ):
        raise ValueError(f"--issue must be a positive integer, got {issue_number!r}")
    # Validate watch options upfront BEFORE touching GitHub or executing any agent
    if watch:
        validate_watch_options(
            poll_interval_sec=watch_poll_sec,
            max_rounds=watch_max_rounds,
            max_wait_sec=watch_max_wait_sec,
        )

    root = repo_root(target_path)
    origin_repo_id, gh_repo = _resolve_origin_repo(root)

    if issue_file is not None:
        issue_ctx = load_issue_context_file(issue_file)
        effective_issue_num = (
            issue_number if issue_number is not None else issue_ctx.get("number")
        )
        if (
            issue_number is not None
            and issue_ctx.get("number") is not None
            and issue_ctx["number"] != issue_number
        ):
            raise ValueError(
                f"conflicting issue numbers: --issue {issue_number} vs --issue-file #{issue_ctx['number']}"
            )
    else:
        assert issue_number is not None
        issue_ctx = fetch_github_issue(issue_number, cwd=root, gh_repo=gh_repo)
        effective_issue_num = issue_number

    resolved_flow = _resolve_work_flow_name(
        root, flow_name, approval_branch=approval_branch, garden_dir=garden_dir
    )
    issue_repo_id = issue_ctx.get("repository")
    repo_verified_for_issue_updates = (
        issue_file is None
        or (
            origin_repo_id is not None
            and issue_repo_id is not None
            and origin_repo_id == issue_repo_id
        )
    )
    should_touch_github_issue = bool(
        post_issue_updates
        and not dry_run
        and effective_issue_num is not None
        and repo_verified_for_issue_updates
    )

    body = str(issue_ctx.get("body") or "")
    problem = (
        None
        if require_observe_only
        else issue_criteria_problem(
            root, resolved_flow, body, approval_branch=approval_branch, garden_dir=garden_dir
        )
    )
    if problem is not None:
        report: dict[str, Any] | None = None
        warning: str | None = None
        if should_touch_github_issue:
            assert effective_issue_num is not None
            report, warning = _request_issue_criteria(
                effective_issue_num, body, problem, cwd=root, gh_repo=gh_repo
            )
        failed = bool(warning or (report or {}).get("label_warning"))
        return {
            "target": str(root),
            "issue_number": effective_issue_num,
            "flow": resolved_flow,
            "run_id": None,
            "run_dir": None,
            "verdict": "NEEDS_HUMAN",
            "reason": "issue_criteria_missing",
            "detail": problem,
            "dry_run": dry_run,
            "reflect": None,
            "pr_url": None,
            "pr_number": None,
            "issue_note_warning": warning,
            "issue_report": report,
            "agent_steps_executed": 0,
            "watch": None,
            "usage_limited": False,
            # A failed label or comment is retried by the worker.
            "exit_code": 1 if failed else VERDICT_EXIT_CODES["NEEDS_HUMAN"],
        }

    marked_running = False
    if should_touch_github_issue:
        assert effective_issue_num is not None
        mark_github_running(effective_issue_num, cwd=root, gh_repo=gh_repo)
        marked_running = True

    try:
        run_flow_extra: dict[str, Any] = {}
        if partial_work is not None:
            run_flow_extra["partial_work"] = partial_work
        if agent_name is not None:
            run_flow_extra["agent_name"] = agent_name
        if worker_default_agent is not None:
            run_flow_extra["worker_default_agent"] = worker_default_agent
        if fallback_agents:
            run_flow_extra["fallback_agents"] = tuple(fallback_agents)
        if not agent_override_strict:
            run_flow_extra["agent_override_strict"] = False
        if fallback_agents_strict:
            run_flow_extra["fallback_agents_strict"] = True

        run_res = run_flow(
            root,
            resolved_flow,
            approval_branch=approval_branch,
            trigger_event="issues",
            trigger_id=f"work-issue-{effective_issue_num or 'file'}",
            issue_or_pr=effective_issue_num,
            force=force,
            issue_context=issue_ctx,
            fetch_issue=False,
            garden_dir=garden_dir,
            require_observe_only=require_observe_only,
            **run_flow_extra,
        )

        actual_flow = str(run_res.run_data.get("flow") or resolved_flow)
        agent_steps_executed = _count_executed_agent_steps(
            run_res.run_dir, run_res.run_data.get("steps")
        )
        usage_payload = run_res.run_data.get("usage")
        escalation = run_res.run_data.get("escalation") or {}
        usage_limited = escalation.get("reason") == USAGE_LIMIT_REASON
        summary: dict[str, Any] = {
            "target": str(root),
            "issue_number": effective_issue_num,
            "flow": actual_flow,
            "run_id": run_res.run_id,
            "run_dir": str(run_res.run_dir) if run_res.run_dir else None,
            "verdict": run_res.verdict,
            "skipped_duplicate": run_res.skipped_duplicate,
            "resumed_existing_pr": False,
            "dry_run": dry_run,
            "reflect": None,
            "pr_url": None,
            "pr_number": None,
            "issue_note_warning": None,
            "issue_report": None,
            "usage": usage_payload,
            "agent_steps_executed": agent_steps_executed,
            "watch": None,
            "usage_limited": usage_limited,
            "exit_code": run_res.exit_code,
        }

        if run_res.verdict != "SATISFIED" or run_res.run_dir is None:
            # A used-up plan limit asks nothing of a person, so the Issue stays as it was.
            if should_touch_github_issue and run_res.run_dir is not None and not usage_limited:
                assert effective_issue_num is not None
                summary["issue_report"] = post_github_report(
                    run_res.run_dir,
                    effective_issue_num,
                    cwd=root,
                    gh_repo=gh_repo,
                    planned_checks=_planned_checks(
                        root, actual_flow, approval_branch=approval_branch, garden_dir=garden_dir
                    ),
                )
                marked_running = False
            return summary

        # Check if an open PR for this run's branch already exists (retry-safe watch resumption!)
        existing_pr: tuple[int, str] | None = None
        wt_branch = str(run_res.run_data.get("worktree_branch") or "").strip()
        if not dry_run and wt_branch:
            existing_pr = _find_existing_open_pr(
                root,
                head_branch=wt_branch,
                base_branch=base_branch,
                gh_repo=gh_repo,
            )

        if existing_pr is not None:
            pr_num, pr_url = existing_pr
            summary["pr_number"] = pr_num
            summary["pr_url"] = pr_url
            summary["resumed_existing_pr"] = True
            if should_touch_github_issue:
                assert effective_issue_num is not None
                run_hub_id = _extract_explicit_hub_id(run_res.run_data) or (
                    hub_id.strip()
                    if isinstance(hub_id, str) and HUB_ID_RE.match(hub_id.strip())
                    else None
                )
                if not _issue_has_work_pr_created_marker(
                    effective_issue_num,
                    pr_number=pr_num,
                    hub_id=run_hub_id,
                    cwd=root,
                    gh_repo=gh_repo,
                ):
                    hub_attr = f" hub={run_hub_id}" if run_hub_id else ""
                    summary["issue_note_warning"] = _post_issue_note(
                        effective_issue_num,
                        f"<!-- garden:v1 kind=work_pr_created run_id={run_res.run_id} pr={pr_num}{hub_attr} -->\n"
                        f"### [Garden] PR を作成しました\n\n- PR: {pr_url}\n- Run ID: `{run_res.run_id}`\n",
                        cwd=root,
                        gh_repo=gh_repo,
                    )
                summary["issue_label_warning"] = mark_github_pr_open(
                    effective_issue_num, cwd=root, gh_repo=gh_repo
                )["label_warning"]
                # When the swap fails, `running` stays so that a later poll finds the Issue
                # and repeats it (the Issue loses `garden:ready` once its PR exists).
                marked_running = False
        else:
            # Always cap reflect to propose_pr: `garden work` never enables auto-merge!
            ref_res = reflect_run(
                run_res.run_dir,
                base_branch=base_branch,
                execute=not dry_run,
                cwd=root,
                allow_auto_merge=False,
                gh_repo=gh_repo,
            )
            summary["reflect"] = ref_res
            summary["pr_url"] = ref_res.get("pr_url")

            if dry_run:
                summary["exit_code"] = 0 if ref_res["allowed_action"] != "blocked" else 1
                return summary

            if ref_res["allowed_action"] in ("blocked", "none") or not ref_res.get("executed"):
                if should_touch_github_issue:
                    assert effective_issue_num is not None
                    summary["issue_report"] = post_github_report(
                        run_res.run_dir, effective_issue_num, cwd=root, gh_repo=gh_repo
                    )
                    marked_running = False
                summary["exit_code"] = (
                    0 if ref_res["allowed_action"] == "none" else VERDICT_EXIT_CODES["NEEDS_HUMAN"]
                )
                return summary

            pr_url = str(ref_res.get("pr_url") or "")
            pr_num = parse_pr_number_from_url(pr_url)
            summary["pr_number"] = pr_num
            if pr_num is not None:
                warning = _append_pending_checklist(
                    pr_num, run_res.run_data, cwd=root, gh_repo=gh_repo
                )
                if warning:
                    summary["checklist_warning"] = warning

            if should_touch_github_issue:
                assert effective_issue_num is not None
                # Include canonical Garden operational marker so future Issue fetches exclude it!
                run_hub_id = _extract_explicit_hub_id(run_res.run_data) or (
                    hub_id.strip()
                    if isinstance(hub_id, str) and HUB_ID_RE.match(hub_id.strip())
                    else None
                )
                hub_attr = f" hub={run_hub_id}" if run_hub_id else ""
                note_warn = _post_issue_note(
                    effective_issue_num,
                    f"<!-- garden:v1 kind=work_pr_created run_id={run_res.run_id} pr={pr_num or 0}{hub_attr} -->\n"
                    f"### [Garden] PR を作成しました\n\n- PR: {pr_url}\n- Run ID: `{run_res.run_id}`\n",
                    cwd=root,
                    gh_repo=gh_repo,
                )
                summary["issue_note_warning"] = note_warn
                summary["issue_label_warning"] = mark_github_pr_open(
                    effective_issue_num, cwd=root, gh_repo=gh_repo
                )["label_warning"]
                marked_running = False

        if not watch or summary["pr_number"] is None:
            # In cloud/--no-watch mode, PR handoff relies on the `work_pr_created` marker;
            # keep exit_code non-zero when marker publication failed so the worker can retry.
            summary["exit_code"] = (
                1
                if (
                    not watch
                    and should_touch_github_issue
                    and summary["pr_number"] is not None
                    and summary.get("issue_note_warning")
                )
                else 0
            )
            return summary

        watch_extra: dict[str, Any] = {}
        if garden_dir is not None:
            watch_extra["garden_dir"] = garden_dir
        if worker_default_agent is not None:
            watch_extra["worker_default_agent"] = worker_default_agent
        if fallback_agents:
            watch_extra["fallback_agents"] = tuple(fallback_agents)
        if not agent_override_strict:
            watch_extra["agent_override_strict"] = False
        if fallback_agents_strict:
            watch_extra["fallback_agents_strict"] = True
        if overlap_ignore:
            watch_extra["overlap_ignore"] = overlap_ignore
        watch_res = watch_pr(
            root,
            int(summary["pr_number"]),
            flow_name=actual_flow,
            agent_name=agent_name,
            approval_branch=approval_branch,
            poll_interval_sec=watch_poll_sec,
            max_rounds=watch_max_rounds,
            max_wait_sec=watch_max_wait_sec,
            dry_run=False,
            once=False,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
            sandbox_cmd=sandbox_cmd,
            trust_pr_code=trust_pr_code,
            **watch_extra,
        )
        summary["watch"] = watch_res
        summary["exit_code"] = int(watch_res.get("exit_code", 0))
        return summary
    finally:
        if marked_running and effective_issue_num is not None:
            try:
                clear_github_running(effective_issue_num, cwd=root, gh_repo=gh_repo)
            except Exception:
                pass
