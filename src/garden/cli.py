"""Unified CLI entry point for Software Garden (catalog, diagnostics, execution, templates)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from garden import __version__
from garden.catalog import check_repository, read_catalog, register_repository
from garden.definition import MODE_RANK, DefinitionError
from garden.doctor import run_cloud_worker_doctor, run_doctor
from garden.engine import run_flow
from garden.feedback import (
    VALID_CATEGORIES,
    VALID_STATUSES,
    add_intervention,
    parse_feedback_comment,
    summarize_interventions,
    update_intervention,
)
from garden.fleet import collect_fleet_status
from garden.fs_utils import is_strict_int
from garden.git_utils import GitError, repo_root
from garden.health import render_health, run_health_check
from garden.harness_setup import (
    GUIDE_ADAPTERS,
    PSTACK_SYNC_ADAPTERS,
    build_harness_guide,
    format_harness_guide_markdown,
    list_registered_harnesses,
    sync_harnesses,
    sync_pstack,
)
from garden.hub import (
    VALID_REPO_MODES,
    add_hub_target,
    init_hub,
    read_hub_config,
    resolve_garden_layout,
    read_intake_config,
    read_worker_config,
    write_worker_workflow,
)
from garden.hub_watch import watch_hub
from garden.wake import (
    WAKE_SENDER_WORKFLOW_PATH,
    resolve_wake_repository,
    send_wake,
    write_wake_sender_workflow,
)
from garden.intake import (
    IntakeConfigError,
    IntakeHandoffError,
    IntakeOperationError,
    adopt_proposal,
    check_proposal_file,
    list_proposals,
    reject_proposal,
    resolve_proposal,
    scan_intake,
    show_proposal,
    sync_intake,
)
from garden.issues import fetch_github_issue, load_issue_context_file
from garden.lessons import (
    DEFAULT_MIN_OCCURRENCES,
    VALID_LESSON_STATUSES,
    VALID_TARGET_LAYERS,
    collect_lessons,
    find_promotion_candidates,
    list_lessons,
    promote_lesson,
    render_lessons_markdown,
)
from garden.loop_schedulers import change_registration, loop_report, open_loop_hub
from garden.hooks import HookSendError, ping_event, read_hooks, render_hook_markdown, send_hook
from garden.loops import LOOP_SCHEDULERS, loops_for_target, read_loops, render_loop_markdown
from garden.metrics import collect_garden_metrics, collect_hub_proposal_metrics
from garden.proposal_store_sync import ProposalStoreSyncError, migrate_local_store
from garden.planner import (
    PlanApplyError,
    PlanValidationError,
    compute_replan_scope,
    materialize_work_plan,
    validate_work_plan,
)
from garden.pr_watch import DEFAULT_TRUSTED_REVIEW_BOTS, watch_pr
from garden.publish import reflect_run
from garden.replay import (
    DEFAULT_INCONCLUSIVE_EXIT_CODES,
    DEFAULT_TIMEOUT_SEC,
    ReplayCase,
    load_replay_spec,
    run_replay,
)
from garden.release_gate import run_template_release_gate
from garden.report import (
    clear_github_running,
    fetch_github_issue_comments,
    format_report,
    mark_github_running,
    notify_tracking_issues,
    post_github_commit_status,
    post_github_report,
)
from garden.schedule import render_schedule_markdown
from garden.schedule_lanes import finish_worker_run
from garden.spec import SpecError, verify_trust_anchor
from garden.spec_diff import analyze_spec_diff, render_spec_diff_markdown
from garden.templates import apply_upgrade, init_garden, plan_upgrade
from garden.work import work_issue
from garden.worker import (
    DEFAULT_LOCK_FILE,
    DEFAULT_PAUSED_LABEL,
    DEFAULT_PRIORITY_LABEL,
    DEFAULT_READY_LABEL,
    resolve_runner_id,
    run_worker,
)


def _default_nursery_home() -> Path:
    return Path(__file__).resolve().parents[2]


def _append_run_summary(result: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path or not (
        result.get("schedule") or result.get("loop") or result.get("hooks")
    ):
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(render_hook_markdown(result.get("hooks") or []))
            if result.get("loop"):
                summary.write(render_loop_markdown(result))
            if result.get("schedule"):
                summary.write(render_schedule_markdown(result))
    except OSError as error:
        print(f"warning: could not write the run summary: {error}", file=sys.stderr)


def _write_lane_outputs(result: dict[str, Any]) -> None:
    """Hand the lanes to the next CI jobs. No lanes means that those jobs do not start."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    lanes = result.get("lanes") or []
    needs_finish = lanes or result.get("usage_unsaved") or result.get("stale_loops")
    with open(output_path, "a", encoding="utf-8") as output:
        output.write(
            f"lanes={json.dumps(lanes)}\n"
            f"has_lanes={'true' if lanes else 'false'}\n"
            f"plan_id={result.get('plan_id') or ''}\n"
            f"max_parallel={result.get('max_parallel') or 1}\n"
            # `--finish` also records what the plan used but could not save, and wakes stopped loops.
            f"needs_finish={'true' if needs_finish else 'false'}\n"
        )


def _finish_worker(args: argparse.Namespace) -> int:
    if args.catalog is None or args.targets or args.dry_run or args.plan_id is None:
        raise ValueError(
            "--finish requires --catalog and --plan-id, and takes neither --target nor --dry-run"
        )
    hub_cfg = read_hub_config(args.catalog)
    worker_cfg = read_worker_config(args.catalog)
    result = finish_worker_run(
        args.catalog,
        worker_cfg,
        hub_id=hub_cfg.hub_id or worker_cfg.hub_id,
        plan_id=args.plan_id,
        results_dir=args.finish,
        runner_id=resolve_runner_id(args.runner_id, worker_cfg),
        loop=args.loop,
    )
    _append_run_summary(result)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        wake = result["wake"]
        print(
            f"status={result['status']} processed={len(result['processed'])} "
            f"lost_lanes={len(result['lost_lanes'])} "
            f"wake={'sent' if wake['sent'] else wake['reason']}"
        )
        for error in result["finish_errors"]:
            print(f"finish_error: {error}", file=sys.stderr)
        _print_hook_failures(result)
    return int(result["exit_code"])


def _print_hook_failures(result: dict[str, Any]) -> None:
    for report in result.get("hooks") or []:
        if not report["sent"]:
            print(
                f"warning: hook {report['hook'] or '*'} {report.get('event') or ''} "
                f"not sent: {report['detail']}",
                file=sys.stderr,
            )
        elif "not_recorded" in report:
            print(
                f"warning: hook {report['hook']} {report['event']} sent but not recorded, "
                f"so it may be sent again: {report['not_recorded']}",
                file=sys.stderr,
            )


def _schedule_lines(result: dict[str, Any]) -> list[str]:
    """Render `garden schedule`: what would start, what waits and why, then what is left out."""
    plan = result.get("schedule") or {}
    if "lanes" not in plan:
        detail = plan.get("error") or result.get("detail") or "no plan was built"
        lines = [f"status={result['status']} error={detail}"]
    else:
        starts = [(lane["repo"], number) for lane in plan["lanes"] for number in lane["issues"]]
        lines = [f"start={len(starts)} waiting={len(plan['waiting'])}"]
        lines += [f"  - start [{repo}] #{number}" for repo, number in starts]
        lines += [
            f"  - wait [{item['repo']}] #{item['issue']} {', '.join(item['reasons'])}"
            for item in plan["waiting"]
        ]
        for merge in plan["after_merge"]:
            issues = ", ".join(f"[{i['repo']}] #{i['issue']}" for i in merge["issues"])
            lines.append(f"  - merge [{merge['repo']}] PR #{merge['pr']} to start {issues}")
        lines += [f"  - warning {warning}" for warning in plan["warnings"]]
        lines += [
            f"  - estimate [{run['repo']}] {run['error']}"
            for run in plan.get("analysis_runs") or []
            if run.get("error")
        ]
    accuracy = result.get("schedule_accuracy")
    if accuracy:
        lines.append(
            f"  - accuracy prs={accuracy['prs']} "
            f"foreseen={accuracy['foreseen']}/{accuracy['changed']} files"
        )
    lines += [
        f"  - excluded [{item.get('repo')}] #{item.get('number')} {item.get('reason')}"
        for item in result.get("skipped_issues") or []
    ]
    lines += [
        f"  - skipped target [{item.get('repo')}] {item.get('reason')}"
        for item in result.get("skipped_targets") or []
    ]
    lines += [
        f"  - error [{item.get('repo')}] {item.get('error')}"
        for item in result.get("repo_errors") or []
    ]
    return lines


def _loop_lines(result: dict[str, Any]) -> list[str]:
    """Render `garden loop`: a report of the loops, or what a registration changes."""
    if "results" in result:
        lines = []
        for item in result["results"]:
            outcome = "failed" if not item["ok"] else "applied" if item["applied"] else "preview"
            lines.append(f"{result['action']} {result['loop']} [{item['scheduler']}] {outcome}")
            lines += [f"  {line}" for line in item["changes"].splitlines()]
            if item["detail"]:
                lines.append(f"  {item['detail']}")
        return lines
    lines = [f"loops={len(result['loops'])} verdict={result['verdict']}"]
    for loop in result["loops"]:
        lines.append(
            f"  - {loop['name']} run={loop['run']} every={loop['every_min']}m "
            f"last_started={loop['last_started'] or '-'}"
        )
        lines += [
            f"      [{item['scheduler']}] {item['state']}"
            + (f" ({item['detail']})" if item["detail"] else "")
            for item in loop["schedulers"]
        ]
    return lines


def build_parser() -> argparse.ArgumentParser:
    home = _default_nursery_home()
    parser = argparse.ArgumentParser(
        prog="garden",
        description="Run Nursery catalog checks and deterministic Garden workflows.",
    )
    parser.add_argument("--version", action="version", version=f"garden {__version__}")
    parser.add_argument("--catalog", type=Path, default=None)
    parser.add_argument("--workspace", type=Path, default=home.parent)
    commands = parser.add_subparsers(dest="action", required=True)

    # Existing catalog subcommands (100% backwards-compatible)
    commands.add_parser("list", help="list registered repositories")
    check = commands.add_parser("check", help="run the checks for selected repositories")
    check.add_argument("repo", nargs="+", help="repository ID from the catalog")

    reg_cmd = commands.add_parser(
        "register", help="register a target repository into the Nursery catalog (garden.toml)"
    )
    reg_cmd.add_argument("target", type=Path, help="path to the target Git repository")
    reg_cmd.add_argument("--id", dest="repo_id", default=None)
    reg_cmd.add_argument("--description", default=None)
    reg_cmd.add_argument("--remote", default=None)
    reg_cmd.add_argument(
        "--check",
        nargs=argparse.REMAINDER,
        dest="check_command",
        default=None,
        help="check command argv (pass last, e.g. --check python3 -m unittest)",
    )
    reg_cmd.add_argument("--force", action="store_true")

    # Target-repository onboarding & diagnostics
    init_cmd = commands.add_parser("init", help="initialize a target repository as a Garden")
    init_cmd.add_argument("--target", type=Path, default=Path.cwd())
    init_cmd.add_argument("--type", dest="template_type", default=None)
    init_cmd.add_argument("--version", type=int, default=None)
    init_cmd.add_argument(
        "--nursery-ref",
        default=f"v{__version__}",
        help="Nursery Git ref (branch, tag, or commit SHA) to pin in generated workflow (defaults to v<__version__>)",
    )
    init_cmd.add_argument(
        "--with-standard-harness",
        action="store_true",
        help="populate template standard required_skills and required_mcp into .garden/garden.toml",
    )
    init_cmd.add_argument(
        "--with-wake-workflow",
        action="store_true",
        help="also write .github/workflows/garden-wake.yml, which wakes the Control Plane's cloud worker (needs --hub)",
    )
    init_cmd.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory whose worker and [loops] --with-wake-workflow wakes",
    )
    init_cmd.add_argument(
        "--repository-from-variable",
        action="store_true",
        help="with --with-wake-workflow: read the Control Plane from the repository variable GARDEN_CONTROL_PLANE instead of writing its name into the file",
    )
    init_cmd.add_argument("--force", action="store_true")

    doc_cmd = commands.add_parser("doctor", help="diagnose a target repository Garden setup")
    doc_cmd.add_argument("--target", type=Path, default=None, help="default: current directory")
    doc_cmd.add_argument("--approval-branch", default="main")
    doc_cmd.add_argument("--json", action="store_true", dest="as_json")
    doc_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (External mode; keeps target repository unpolluted)",
    )
    doc_cmd.add_argument(
        "--skip-network",
        action="store_true",
        help="skip remote GitHub branch protection API check (does not disable --probe-mcp)",
    )
    doc_cmd.add_argument(
        "--strict-harness",
        action="store_true",
        help="require pstack core skills even for observe_only definitions without real agent steps",
    )
    doc_cmd.add_argument(
        "--probe-mcp",
        action="store_true",
        help="perform live connectivity/initialize probes against configured required MCP servers",
    )
    doc_cmd.add_argument(
        "--trust-project-mcp",
        action="store_true",
        help="explicitly approve launching stdio MCP commands defined in project-local config files during --probe-mcp",
    )
    doc_cmd.add_argument(
        "--all",
        action="store_true",
        dest="check_all",
        help="check the whole setup (gardens, secrets, worker runs, waiting Issues, versions) and list what to fix first",
    )
    doc_cmd.add_argument(
        "--cloud-worker",
        action="store_true",
        help="run cloud worker preflight diagnostics against --catalog (Control Plane garden.toml)",
    )
    doc_cmd.add_argument(
        "--repo",
        dest="repo_ids",
        action="append",
        default=[],
        help="with --cloud-worker: only check these repository ID(s) from garden.toml (repeatable)",
    )
    doc_cmd.add_argument(
        "--agent",
        default=None,
        help="with --cloud-worker: primary agent name or adapter override to verify",
    )
    doc_cmd.add_argument(
        "--fallback-agent",
        dest="fallback_agents",
        action="append",
        default=[],
        help="with --cloud-worker: fallback agent name or adapter (repeatable, ordered)",
    )

    har_cmd = commands.add_parser(
        "harness",
        help="list registered common harnesses, inspect setup guidance, or synchronize pinned harnesses",
    )
    har_sub = har_cmd.add_subparsers(dest="harness_action", required=True)

    har_list = har_sub.add_parser(
        "list",
        help="list common harness manifests registered under harnesses/*.toml",
    )
    har_list.add_argument("--json", action="store_true", dest="as_json")

    har_guide = har_sub.add_parser(
        "guide",
        help="show environment-specific setup instructions and template standard harness gaps",
    )
    har_guide.add_argument("--target", type=Path, default=Path.cwd())
    har_guide.add_argument(
        "--adapter",
        choices=("all", *GUIDE_ADAPTERS),
        default="all",
    )
    har_guide.add_argument("--strict-harness", action="store_true")
    har_guide.add_argument("--probe-mcp", action="store_true")
    har_guide.add_argument(
        "--trust-project-mcp",
        action="store_true",
        help="explicitly approve launching stdio MCP commands defined in project-local config files during --probe-mcp",
    )
    har_guide.add_argument("--json", action="store_true", dest="as_json")

    har_sync_generic = har_sub.add_parser(
        "sync",
        help="plan or apply pinned common harness synchronization from harnesses/<name>.toml (dry-run by default)",
    )
    har_sync_generic.add_argument(
        "--name",
        action="append",
        dest="names",
        default=None,
        help="common harness manifest name to sync (repeatable; defaults to target's declared harnesses)",
    )
    har_sync_generic.add_argument(
        "--all",
        action="store_true",
        dest="all_registered",
        help="sync every manifest registered under harnesses/*.toml",
    )
    har_sync_generic.add_argument(
        "--adapter",
        choices=("auto", *sorted(PSTACK_SYNC_ADAPTERS)),
        default="antigravity",
    )
    har_sync_generic.add_argument("--dest", type=Path, default=None)
    har_sync_generic.add_argument("--target", type=Path, default=Path.cwd())
    har_sync_generic.add_argument(
        "--approval-branch",
        default=None,
        help="verify target's approved common harness ref(s) on this branch match nursery pinned_ref",
    )
    har_sync_generic.add_argument(
        "--flow",
        default=None,
        help="flow name (or 'auto') to scope --adapter auto to the executed flow's adapters",
    )
    har_sync_generic.add_argument("--trigger-event", default="manual")
    har_sync_generic.add_argument("--trigger-action", default=None)
    har_sync_generic.add_argument("--trigger-label", default=None)
    har_sync_generic.add_argument("--source", default=None)
    har_sync_generic.add_argument("--apply", action="store_true")
    har_sync_generic.add_argument(
        "--force",
        action="store_true",
        help="allow replacing pre-existing unmanaged skill directories with colliding names",
    )
    har_sync_generic.add_argument("--json", action="store_true", dest="as_json")

    har_sync = har_sub.add_parser(
        "sync-pstack",
        help="plan or apply pinned pstack synchronization from harnesses/pstack.toml (dry-run by default)",
    )
    har_sync.add_argument(
        "--adapter",
        choices=("auto", *sorted(PSTACK_SYNC_ADAPTERS)),
        default="antigravity",
    )
    har_sync.add_argument("--dest", type=Path, default=None)
    har_sync.add_argument("--target", type=Path, default=Path.cwd())
    har_sync.add_argument(
        "--approval-branch",
        default=None,
        help="verify target's approved [common_harness].ref on this branch matches nursery pinned_ref",
    )
    har_sync.add_argument(
        "--flow",
        default=None,
        help="flow name (or 'auto') to scope --adapter auto to the executed flow's adapters",
    )
    har_sync.add_argument("--trigger-event", default="manual")
    har_sync.add_argument("--trigger-action", default=None)
    har_sync.add_argument("--trigger-label", default=None)
    har_sync.add_argument("--source", default=None)
    har_sync.add_argument("--apply", action="store_true")
    har_sync.add_argument(
        "--force",
        action="store_true",
        help="allow replacing pre-existing unmanaged skill directories with colliding names",
    )
    har_sync.add_argument("--json", action="store_true", dest="as_json")

    upg_cmd = commands.add_parser("upgrade", help="plan or apply a template upgrade safely")
    upg_cmd.add_argument("--target", type=Path, default=Path.cwd())
    upg_cmd.add_argument("--to", dest="to_version", type=int, default=None)
    upg_cmd.add_argument("--apply", action="store_true")

    # Deterministic flow execution
    run_cmd = commands.add_parser("run", help="execute a Garden flow deterministically")
    run_cmd.add_argument("flow", help="flow name defined in .garden/garden.toml (or 'auto' via [[triggers]])")
    run_cmd.add_argument("--target", type=Path, default=Path.cwd())
    run_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (External mode; keeps target repository unpolluted)",
    )
    run_cmd.add_argument("--approval-branch", default="main")
    run_cmd.add_argument("--trigger-event", default="manual")
    run_cmd.add_argument("--trigger-id", default="manual")
    run_cmd.add_argument("--trigger-action", default=None)
    run_cmd.add_argument("--trigger-label", default=None)
    run_cmd.add_argument("--issue", type=int, default=None)
    run_cmd.add_argument(
        "--agent",
        default=None,
        help="override agent name or adapter defined in .garden/garden.toml",
    )
    run_cmd.add_argument(
        "--fallback-agent",
        dest="fallback_agents",
        action="append",
        default=[],
        help="ordered fallback agent name or adapter on rate-limit/unavailable errors (repeatable)",
    )
    run_cmd.add_argument(
        "--fetch-issue",
        action="store_true",
        help="fetch GitHub Issue title/body/comments for --issue and pass as task context to agent steps",
    )
    run_cmd.add_argument(
        "--issue-file",
        type=Path,
        default=None,
        help="load pre-fetched Issue JSON context from file (offline/test alternative to --fetch-issue)",
    )
    run_cmd.add_argument("--check-github-markers", action="store_true")
    run_cmd.add_argument("--existing-comments-file", type=Path, default=None)
    run_cmd.add_argument("--force", action="store_true")
    run_cmd.add_argument("--keep-worktree", action="store_true")
    run_cmd.add_argument("--no-worktree", action="store_true")
    run_cmd.add_argument("--include-proposed", action="store_true")
    run_cmd.add_argument("--json", action="store_true", dest="as_json")

    # Reporting & GitHub handoff
    rep_cmd = commands.add_parser("report", help="render or post a run summary report")
    rep_cmd.add_argument("run_dir", nargs="?", type=Path, default=None)
    rep_cmd.add_argument("--format", dest="fmt", choices=("md", "json"), default="md")
    rep_cmd.add_argument("--post-github-issue", type=int, default=None)
    rep_cmd.add_argument(
        "--notify-tracking-issues",
        action="store_true",
        help="post per-spec harvest or harvest-withdrawal notifications to spec tracking_issue(s)",
    )
    rep_cmd.add_argument(
        "--post-commit-status",
        action="store_true",
        help="post a GitHub Commit Status for the run's target commit (uses explicit hub_id in context when present)",
    )
    rep_cmd.add_argument(
        "--repo",
        "-R",
        dest="gh_repo",
        default=None,
        help="target GitHub repository (OWNER/REPO or HOST/OWNER/REPO) for GitHub report/status writes",
    )
    rep_cmd.add_argument(
        "--target-url",
        default=None,
        help="override target_url when posting a GitHub Commit Status (defaults to run artifacts_url)",
    )
    rep_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="preview --notify-tracking-issues or --post-commit-status without calling GitHub",
    )
    rep_cmd.add_argument("--mark-running", type=int, default=None)
    rep_cmd.add_argument("--clear-running", type=int, default=None)

    ref_cmd = commands.add_parser(
        "reflect", help="evaluate Phase-6 reflection gate (dry-run by default)"
    )
    ref_cmd.add_argument("run_dir", type=Path)
    ref_cmd.add_argument("--base", default="main")
    ref_cmd.add_argument("--execute", action="store_true")

    # PR watch & single-Issue orchestrator
    pw_cmd = commands.add_parser(
        "pr-watch",
        help="monitor a PR for CI failures, conflicts, and reviews and apply guarded fixes until mergeable (never auto-merges)",
    )
    pw_cmd.add_argument("pr_number", type=int)
    pw_cmd.add_argument("--target", type=Path, default=Path.cwd())
    pw_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (External mode; keeps target repository unpolluted)",
    )
    pw_cmd.add_argument("--flow", default=None, help="flow used for delegation policy and local verification")
    pw_cmd.add_argument("--agent", default=None, help="agent name or adapter in .garden/garden.toml")
    pw_cmd.add_argument(
        "--fallback-agent",
        dest="fallback_agents",
        action="append",
        default=[],
        help="ordered fallback agent name or adapter on rate-limit/unavailable errors (repeatable)",
    )
    pw_cmd.add_argument("--approval-branch", default="main")
    pw_cmd.add_argument("--poll-interval", type=int, default=30)
    pw_cmd.add_argument("--max-rounds", type=int, default=3)
    pw_cmd.add_argument("--max-wait-sec", type=int, default=1800)
    pw_cmd.add_argument("--dry-run", action="store_true")
    pw_cmd.add_argument("--once", action="store_true")
    pw_cmd.add_argument(
        "--trusted-review-bot",
        action="append",
        default=[],
        help="additional bot login allowed to trigger review fixes (repeatable)",
    )
    pw_cmd.add_argument(
        "--trusted-reviewer",
        action="append",
        default=[],
        help="explicit human login allowed to trigger review fixes regardless of permission lookup (repeatable)",
    )
    pw_cmd.add_argument(
        "--sandbox-cmd",
        action="append",
        default=[],
        help="custom sandbox command prefix tokens (repeatable) wrapping PR-branch checks and agents",
    )
    pw_cmd.add_argument(
        "--trust-pr-code",
        action="store_true",
        help="explicitly allow running PR-branch checks/agents without an OS sandbox (use only inside isolated runners)",
    )
    pw_cmd.add_argument("--json", action="store_true", dest="as_json")

    work_cmd = commands.add_parser(
        "work",
        help="run Issue -> verified PR -> PR watch until mergeable in one command (never auto-merges)",
    )
    work_cmd.add_argument("--target", type=Path, default=Path.cwd())
    work_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (External mode)",
    )
    work_cmd.add_argument("--issue", type=int, default=None)
    work_cmd.add_argument("--issue-file", type=Path, default=None)
    work_cmd.add_argument("--flow", default=None)
    work_cmd.add_argument("--agent", default=None)
    work_cmd.add_argument(
        "--fallback-agent",
        dest="fallback_agents",
        action="append",
        default=[],
        help="ordered fallback agent name or adapter on rate-limit/unavailable errors (repeatable)",
    )
    work_cmd.add_argument("--base", default="main")
    work_cmd.add_argument("--approval-branch", default="main")
    work_cmd.add_argument("--no-watch", action="store_true")
    work_cmd.add_argument("--watch-poll-sec", type=int, default=30)
    work_cmd.add_argument("--watch-max-rounds", type=int, default=3)
    work_cmd.add_argument("--watch-max-wait-sec", type=int, default=1800)
    work_cmd.add_argument("--dry-run", action="store_true")
    work_cmd.add_argument("--force", action="store_true")
    work_cmd.add_argument(
        "--no-issue-updates",
        action="store_true",
        help="skip posting comments/labels to the GitHub Issue",
    )
    work_cmd.add_argument(
        "--trusted-review-bot",
        action="append",
        default=[],
        help="additional bot login allowed to trigger PR review fixes (repeatable)",
    )
    work_cmd.add_argument(
        "--trusted-reviewer",
        action="append",
        default=[],
        help="explicit human login allowed to trigger PR review fixes (repeatable)",
    )
    work_cmd.add_argument(
        "--sandbox-cmd",
        action="append",
        default=[],
        help="custom sandbox command prefix tokens (repeatable) for pr-watch execution",
    )
    work_cmd.add_argument(
        "--trust-pr-code",
        action="store_true",
        help="explicitly allow running PR-branch code without an OS sandbox during pr-watch",
    )
    work_cmd.add_argument("--json", action="store_true", dest="as_json")

    worker_cmd = commands.add_parser(
        "worker",
        help="poll garden:ready Issues across target repos and run `garden work` (supports --once for launchd/cron)",
    )
    worker_cmd.add_argument(
        "--target",
        dest="targets",
        action="append",
        type=Path,
        default=[],
        help="target repository path (repeatable; defaults to repositories registered in garden.toml)",
    )
    worker_cmd.add_argument(
        "--repo",
        dest="repo_ids",
        action="append",
        default=[],
        help="limit polling to specific repository ID(s) from garden.toml (repeatable)",
    )
    worker_cmd.add_argument("--ready-label", default=DEFAULT_READY_LABEL)
    worker_cmd.add_argument("--priority-label", default=DEFAULT_PRIORITY_LABEL)
    worker_cmd.add_argument("--paused-label", default=DEFAULT_PAUSED_LABEL)
    worker_cmd.add_argument("--flow", default=None)
    worker_cmd.add_argument("--agent", default=None)
    worker_cmd.add_argument(
        "--fallback-agent",
        dest="fallback_agents",
        action="append",
        default=[],
        help="ordered fallback agent name or adapter on rate-limit/unavailable errors (repeatable)",
    )
    worker_cmd.add_argument("--base", default="main")
    worker_cmd.add_argument("--approval-branch", default="main")
    worker_cmd.add_argument("--interval", type=int, default=60)
    worker_cmd.add_argument("--once", action="store_true")
    worker_cmd.add_argument("--max-issues", type=int, default=None)
    worker_cmd.add_argument(
        "--runner-id",
        default=None,
        help="runner identifier for cloud/multi-runner claim isolation (overrides GARDEN_RUNNER_ID and [worker].runner_id)",
    )
    worker_cmd.add_argument("--no-watch", action="store_true")
    worker_cmd.add_argument("--watch-poll-sec", type=int, default=30)
    worker_cmd.add_argument("--watch-max-rounds", type=int, default=3)
    worker_cmd.add_argument("--watch-max-wait-sec", type=int, default=1800)
    worker_cmd.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help=(
            "explicit lock file path (catalog mode defaults to per-Control-Plane "
            "~/.cache/hiraoku-software-garden/<hub-ns>/worker.lock; explicit --target "
            "mode defaults to the shared ~/.cache/hiraoku-software-garden/worker.lock)"
        ),
    )
    worker_cmd.add_argument(
        "--clean-clone-cache",
        type=Path,
        default=None,
        help="directory for clean isolated target clones used by External Control Plane entries",
    )
    worker_cmd.add_argument("--dry-run", action="store_true")
    worker_cmd.add_argument(
        "--trusted-review-bot",
        action="append",
        default=[],
        help="additional bot login allowed to trigger PR review fixes (repeatable)",
    )
    worker_cmd.add_argument(
        "--trusted-reviewer",
        action="append",
        default=[],
        help="explicit human login allowed to attach ready label / trigger PR review fixes (repeatable)",
    )
    worker_cmd.add_argument(
        "--sandbox-cmd",
        action="append",
        default=[],
        help="custom sandbox command prefix tokens (repeatable) for pr-watch execution",
    )
    worker_cmd.add_argument(
        "--trust-pr-code",
        action="store_true",
        help="explicitly allow running PR-branch code without an OS sandbox during pr-watch",
    )
    worker_cmd.add_argument(
        "--intake",
        action="store_true",
        help="run `garden proposal scan` and `garden proposal sync` before each worker cycle (MVP-10)",
    )
    phase = worker_cmd.add_mutually_exclusive_group()
    phase.add_argument(
        "--plan",
        action="store_true",
        dest="plan_only",
        help="with --once: save the plan, start nothing, and write the lanes to $GITHUB_OUTPUT",
    )
    phase.add_argument(
        "--lane",
        default=None,
        help="with --once: work only this lane of the plan --plan-id",
    )
    phase.add_argument(
        "--finish",
        type=Path,
        default=None,
        metavar="DIR",
        help="record the lane results in DIR, and wake the worker when another Issue can start",
    )
    worker_cmd.add_argument(
        "--plan-id", default=None, help="the plan that --lane and --finish belong to"
    )
    worker_cmd.add_argument(
        "--result-file",
        type=Path,
        default=None,
        help="with --plan or --lane: leave the outcome and the usage here for --finish",
    )
    worker_cmd.add_argument(
        "--loop",
        default=None,
        metavar="NAME",
        help="operation loop to run, from [loops.NAME] (default: the implement loop, if any are defined)",
    )
    worker_cmd.add_argument("--json", action="store_true", dest="as_json")

    schedule_cmd = commands.add_parser(
        "schedule",
        help="show which garden:ready Issues the worker would start, and why the others wait (read-only)",
    )
    schedule_cmd.add_argument(
        "--repo",
        action="append",
        default=[],
        dest="repo_ids",
        help="only plan these repository ID(s) from garden.toml (repeatable)",
    )
    schedule_cmd.add_argument(
        "--clean-clone-cache",
        type=Path,
        default=None,
        help="directory for clean isolated target clones used by External Control Plane entries",
    )
    schedule_cmd.add_argument("--approval-branch", default="main")
    schedule_cmd.add_argument("--max-issues", type=int, default=None)
    schedule_cmd.add_argument("--json", action="store_true", dest="as_json")

    # Self-improvement Lesson Records (MVP-13 Phase 3)
    lesson_cmd = commands.add_parser(
        "lesson", help="collect, list, inspect candidates, and promote lesson records"
    )
    lesson_sub = lesson_cmd.add_subparsers(dest="lesson_action", required=True)

    lesson_col = lesson_sub.add_parser(
        "collect", help="collect garden-lesson/1 records from runs and interventions"
    )
    lesson_col.add_argument("--target", type=Path, default=Path.cwd())
    lesson_col.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory",
    )
    lesson_col.add_argument("--repo-id", default=None)
    lesson_col.add_argument("--json", action="store_true", dest="as_json")

    lesson_list = lesson_sub.add_parser("list", help="list recorded lessons")
    lesson_list.add_argument("--target", type=Path, default=Path.cwd())
    lesson_list.add_argument("--garden-dir", type=Path, default=None)
    lesson_list.add_argument("--status", choices=VALID_LESSON_STATUSES, default=None)
    lesson_list.add_argument("--format", choices=("md", "json"), default="md", dest="fmt")
    lesson_list.add_argument("--json", action="store_true", dest="as_json")

    lesson_cand = lesson_sub.add_parser(
        "candidates", help="list lessons meeting promotion threshold (occurrences>=2, high, or promoted)"
    )
    lesson_cand.add_argument("--target", type=Path, default=Path.cwd())
    lesson_cand.add_argument("--garden-dir", type=Path, default=None)
    lesson_cand.add_argument("--min-occurrences", type=int, default=DEFAULT_MIN_OCCURRENCES)
    lesson_cand.add_argument("--format", choices=("md", "json"), default="md", dest="fmt")
    lesson_cand.add_argument("--json", action="store_true", dest="as_json")

    lesson_prom = lesson_sub.add_parser("promote", help="mark a lesson as a promotion candidate")
    lesson_prom.add_argument("lesson_id")
    lesson_prom.add_argument("--target", type=Path, default=Path.cwd())
    lesson_prom.add_argument("--garden-dir", type=Path, default=None)
    lesson_prom.add_argument("--target-layer", choices=VALID_TARGET_LAYERS, default="garden")
    lesson_prom.add_argument("--target-ladder", type=int, choices=(1, 2, 3, 4), default=None)
    lesson_prom.add_argument("--json", action="store_true", dest="as_json")

    # Retrospective replay verification gate (MVP-13 Phase 4)
    replay_cmd = commands.add_parser(
        "replay",
        help="verify a proposed check against past failure and normal cases in isolation",
    )
    replay_cmd.add_argument("--target", type=Path, default=Path.cwd())
    replay_cmd.add_argument("--spec", type=Path, default=None, help="replay spec JSON file")
    replay_cmd.add_argument("--fail-ref", action="append", default=[], help="git ref that must fail")
    replay_cmd.add_argument("--pass-ref", action="append", default=[], help="git ref that must pass")
    replay_cmd.add_argument("--fail-dir", action="append", default=[], help="fixture dir that must fail")
    replay_cmd.add_argument("--pass-dir", action="append", default=[], help="fixture dir that must pass")
    replay_cmd.add_argument(
        "--overlay",
        action="append",
        default=[],
        help="relative file/dir from --target copied into each isolated case",
    )
    replay_cmd.add_argument("--timeout", type=int, default=None)
    replay_cmd.add_argument("--inconclusive-exit-code", type=int, action="append", default=None)
    replay_cmd.add_argument("--env-allow", action="append", default=[])
    replay_cmd.add_argument("--evidence-out", type=Path, default=None)
    replay_cmd.add_argument("--json", action="store_true", dest="as_json")
    replay_cmd.add_argument("check_command", nargs=argparse.REMAINDER)

    # Phase-7 intervention feedback
    fb_cmd = commands.add_parser("feedback", help="record or summarize human interventions")
    fb_sub = fb_cmd.add_subparsers(dest="fb_action", required=True)
    fb_add = fb_sub.add_parser("add", help="record a human intervention")
    fb_add.add_argument("--target", type=Path, default=Path.cwd())
    fb_add.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (stores interventions under <garden-dir>/interventions/)",
    )
    fb_add.add_argument("--run-id", required=True)
    fb_add.add_argument("--category", choices=VALID_CATEGORIES, required=True)
    fb_add.add_argument("--summary", required=True)
    fb_add.add_argument("--triage-step", action="append", default=[])
    fb_add.add_argument("--preventive-action", default="")
    fb_add.add_argument("--preventive-check-ref", default="")
    fb_add.add_argument("--status", choices=VALID_STATUSES, default="open")

    fb_sum = fb_sub.add_parser("summary", help="summarize recorded interventions")
    fb_sum.add_argument("--target", type=Path, default=Path.cwd())
    fb_sum.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (reads interventions from <garden-dir>/interventions/)",
    )

    fb_cmt = fb_sub.add_parser(
        "from-comment",
        help="parse a '/garden feedback ...' comment and record the intervention",
    )
    fb_cmt.add_argument("--target", type=Path, default=Path.cwd())
    fb_cmt.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (stores interventions under <garden-dir>/interventions/)",
    )
    fb_cmt_src = fb_cmt.add_mutually_exclusive_group(required=True)
    fb_cmt_src.add_argument("--body", default=None)
    fb_cmt_src.add_argument("--body-file", type=Path, default=None)
    fb_cmt.add_argument("--run-id", default=None, help="fallback run_id if omitted in comment")

    fb_upd = fb_sub.add_parser("update", help="update status or preventive details of an intervention")
    fb_upd.add_argument("--target", type=Path, default=Path.cwd())
    fb_upd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (updates interventions under <garden-dir>/interventions/)",
    )
    fb_upd.add_argument("--id", dest="intervention_id", required=True)
    fb_upd.add_argument("--status", choices=VALID_STATUSES, default=None)
    fb_upd.add_argument("--preventive-action", default=None)
    fb_upd.add_argument("--preventive-check-ref", default=None)
    fb_upd.add_argument("--triage-step", action="append", default=[])

    # Operational metrics & template release gate
    met_cmd = commands.add_parser(
        "metrics", help="aggregate operational health metrics from runs and interventions"
    )
    met_cmd.add_argument("--target", type=Path, default=Path.cwd())
    met_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (reads runs & interventions from <garden-dir>/)",
    )
    met_cmd.add_argument("--limit", type=int, default=None)
    met_cmd.add_argument(
        "--work-items", type=Path, help="join approved work items from a JSON snapshot to all runs"
    )
    met_cmd.add_argument(
        "--proposals",
        action="store_true",
        help="aggregate intake metrics per sender from the Proposal Store instead of runs",
    )
    met_cmd.add_argument(
        "--sender", default=None, help="with --proposals: only this sender ID"
    )
    met_cmd.add_argument(
        "--catalog",
        dest="proposal_catalog",
        type=Path,
        default=None,
        help="with --proposals: Control Plane garden.toml (defaults to --catalog or ./garden.toml)",
    )
    met_cmd.add_argument(
        "--approval-branch",
        default="main",
        help="with --proposals: approval branch to read [intake] from (default: main)",
    )

    gate_cmd = commands.add_parser(
        "template-gate",
        help="run template release gate (fresh init pass/fail + upgrade) and emit release-evidence.json",
    )
    gate_cmd.add_argument("--type", dest="template_type", default=None)
    gate_cmd.add_argument("--version", type=int, default=None)
    gate_cmd.add_argument("--all", dest="all_templates", action="store_true")
    gate_cmd.add_argument("--output", type=Path, default=None)

    status_cmd = commands.add_parser(
        "status",
        help="show aggregated health, doctor, template version, and metrics across all Gardens",
    )
    status_cmd.add_argument("--approval-branch", default="main")
    status_cmd.add_argument("--no-self", action="store_true", help="exclude Nursery self-dogfood garden")
    status_cmd.add_argument("--skip-network", action="store_true")
    status_cmd.add_argument("--json", action="store_true", dest="as_json")

    sdiff_cmd = commands.add_parser(
        "spec-diff",
        help="compare approved base spec against head/working tree and map impacted checks and flows",
    )
    sdiff_cmd.add_argument("--target", type=Path, default=Path.cwd())
    sdiff_cmd.add_argument(
        "--garden-dir",
        type=Path,
        default=None,
        help="external Control Plane garden directory (diffs specs inside Control Plane repo)",
    )
    sdiff_cmd.add_argument("--base", default="main")
    sdiff_cmd.add_argument("--head", default=None)
    sdiff_cmd.add_argument("--format", dest="fmt", choices=("json", "md"), default="json")

    plan_cmd = commands.add_parser(
        "plan",
        help="validate, apply, or selectively replan work items for an approved spec (§4.5)",
    )
    plan_sub = plan_cmd.add_subparsers(dest="plan_action", required=True)

    plan_val = plan_sub.add_parser(
        "validate",
        help="deterministically validate a plan.json against the approved spec on approval-branch",
    )
    plan_val.add_argument("--target", type=Path, default=Path.cwd())
    plan_val.add_argument("--garden-dir", type=Path, default=None)
    plan_val.add_argument("--plan-file", type=Path, required=True)
    plan_val.add_argument("--approval-branch", default="main")
    plan_val.add_argument("--spec-id", default=None)

    plan_apply = plan_sub.add_parser(
        "apply",
        help="preview (default) or create garden:work Issues and post plan summary to tracking_issue",
    )
    plan_apply.add_argument("--target", type=Path, default=Path.cwd())
    plan_apply.add_argument("--garden-dir", type=Path, default=None)
    plan_apply.add_argument("--plan-file", type=Path, required=True)
    plan_apply.add_argument("--approval-branch", default="main")
    plan_apply.add_argument("--flow", default=None, help="planning flow name whose effective delegation mode governs apply")
    plan_apply.add_argument("--spec-id", default=None)
    plan_apply.add_argument("--tracking-issue", type=int, default=None)
    plan_apply.add_argument("--previous-plan-file", type=Path, default=None)
    plan_apply.add_argument("--gh-repo", default=None)
    plan_apply.add_argument(
        "--execute",
        action="store_true",
        help="actually create garden:work Issues and post tracking comment (respects delegation mode)",
    )

    plan_replan = plan_sub.add_parser(
        "replan",
        help="compute selective replanning scope from spec-diff and existing garden:work Issues",
    )
    plan_replan.add_argument("--target", type=Path, default=Path.cwd())
    plan_replan.add_argument("--garden-dir", type=Path, default=None)
    plan_replan.add_argument("--base", default="main")
    plan_replan.add_argument("--head", default=None)
    plan_replan.add_argument("--spec-id", default=None)
    plan_replan.add_argument(
        "--work-issues-file",
        type=Path,
        required=True,
        help="JSON file containing existing garden:work Issues (list of {number,title,body})",
    )

    hub_cmd = commands.add_parser(
        "hub",
        help="initialize a user-created Control Plane repository or register External targets (MVP-9)",
    )
    hub_sub = hub_cmd.add_subparsers(dest="hub_action", required=True)

    hub_init = hub_sub.add_parser(
        "init",
        help="initialize a Control Plane repository (garden.toml, gardens/, .gitignore, hub-watch.yml)",
    )
    hub_init.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Control Plane root directory (defaults to top-level --catalog parent, or current directory; the catalog is always <hub>/garden.toml)",
    )
    hub_init.add_argument("--hub-id", default=None)
    hub_init.add_argument(
        "--nursery-ref",
        default=f"v{__version__}",
        help="Nursery Git ref (tag, branch, or SHA) pinned in hub-watch.yml (defaults to v<__version__>)",
    )
    hub_init.add_argument(
        "--with-worker-workflow",
        action="store_true",
        help="also generate CI cloud worker workflow (.github/workflows/worker.yml) and [worker] defaults",
    )
    hub_init.add_argument(
        "--state-repository",
        default=None,
        metavar="OWNER/REPO",
        help="private state store repository; with --with-worker-workflow, also writes [worker.state] and [loops], so PR care runs apart from implementation",
    )
    hub_init.add_argument("--force", action="store_true")

    hub_add = hub_sub.add_parser(
        "add",
        help="register a target repository into the Control Plane (External mode by default)",
    )
    hub_add.add_argument("remote", help="target repository Git remote URL")
    hub_add.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory (defaults to top-level --catalog parent, or current directory; the catalog is always <hub>/garden.toml)",
    )
    hub_add.add_argument("--id", dest="repo_id", default=None)
    hub_add.add_argument("--type", dest="template_type", default="cli")
    hub_add.add_argument("--version", type=int, default=None)
    hub_add.add_argument("--mode", choices=VALID_REPO_MODES, default="external")
    hub_add.add_argument("--path", default=None, help="local checkout path (required for --mode in_repo)")
    hub_add.add_argument("--description", default=None)
    hub_add.add_argument("--check", dest="check_command", nargs=argparse.REMAINDER, default=None)
    hub_add.add_argument("--force", action="store_true")

    hub_watch = hub_sub.add_parser(
        "watch",
        help="sync clean clones and run verification across Control Plane targets (with optional Commit Status write-back)",
    )
    hub_watch.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory (defaults to top-level --catalog parent, or current directory; the catalog is always <hub>/garden.toml)",
    )
    hub_watch.add_argument(
        "--repo",
        dest="repo_ids",
        action="append",
        default=[],
        help="limit watch to specific repository ID(s) (repeatable)",
    )
    hub_watch.add_argument("--flow", default="verify", help="flow name to execute (default: verify)")
    hub_watch.add_argument("--approval-branch", default="main")
    hub_watch.add_argument("--base", default=None, help="optional target branch to sync in clean clones")
    hub_watch.add_argument("--clean-clone-cache", type=Path, default=None)
    hub_watch.add_argument("--lock-file", type=Path, default=None)
    hub_watch.add_argument(
        "--post-commit-status",
        action="store_true",
        help="post GitHub Commit Status (garden/<hub_id>/<flow>) after each run",
    )
    hub_watch.add_argument("--dry-run", action="store_true")
    hub_watch.add_argument("--force", action="store_true")
    hub_watch.add_argument("--json", action="store_true", dest="as_json")

    hub_wwf = hub_sub.add_parser(
        "worker-workflow",
        help="add the CI cloud worker workflow (.github/workflows/worker.yml) to an existing Control Plane",
    )
    hub_wwf.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory (defaults to top-level --catalog parent, or current directory; the catalog is always <hub>/garden.toml)",
    )
    hub_wwf.add_argument(
        "--nursery-ref",
        default=None,
        help="Nursery Git ref pinned in worker.yml (defaults to [hub].nursery_ref, then v<__version__>)",
    )
    hub_wwf.add_argument("--force", action="store_true")

    hub_wake = hub_sub.add_parser(
        "wake",
        help="send a wake-up signal (repository_dispatch 'garden-wake') to the Control Plane's cloud worker",
    )
    hub_wake.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory (defaults to top-level --catalog parent, or current directory; the catalog is always <hub>/garden.toml)",
    )
    hub_wake.add_argument(
        "--repository",
        default=None,
        help="Control Plane GitHub owner/repo (defaults to the Control Plane's origin remote)",
    )
    hub_wake.add_argument(
        "--loop", default=None, metavar="NAME", help="wake only this operation loop ([loops.NAME])"
    )
    hub_wake.add_argument("--dry-run", action="store_true")

    hub_wwk = hub_sub.add_parser(
        "wake-workflow",
        help="add a sender workflow (.github/workflows/garden-wake.yml) to a target repository that wakes the cloud worker when an Issue gets garden:ready or a worker PR changes",
    )
    hub_wwk.add_argument(
        "--target",
        type=Path,
        default=Path("."),
        help="target repository root to write the workflow into (default: current directory)",
    )
    hub_wwk.add_argument(
        "--hub",
        type=Path,
        default=None,
        help="Control Plane root directory, used to read its origin remote when --repository is omitted",
    )
    hub_wwk.add_argument(
        "--repository",
        default=None,
        help="Control Plane GitHub owner/repo to wake (defaults to the Control Plane's origin remote)",
    )
    hub_wwk.add_argument(
        "--repository-from-variable",
        action="store_true",
        help="read the Control Plane from the target's repository variable GARDEN_CONTROL_PLANE instead of writing it into the file",
    )
    hub_wwk.add_argument(
        "--ci-workflow",
        action="append",
        default=None,
        metavar="NAME",
        help="CI workflow name whose completion wakes the worker (repeatable; default: every workflow under the target's .github/workflows)",
    )
    hub_wwk.add_argument("--force", action="store_true")

    loop_cmd = commands.add_parser(
        "loop", help="operation loops: register [loops] with a scheduler and check that they run"
    )
    loop_sub = loop_cmd.add_subparsers(dest="loop_action", required=True)
    for loop_action, loop_help in (
        ("list", "show every loop, its schedulers and its last run"),
        ("check", "compare definition, registration and runs; exits 1 when one is missing, 3 when nothing could be verified here"),
        ("register", "show how a loop would be registered; --apply does it and reads it back"),
        ("unregister", "show how a loop would be taken out; --apply does it"),
    ):
        loop_parser = loop_sub.add_parser(loop_action, help=loop_help)
        if loop_action != "list":
            loop_parser.add_argument("name", nargs="?" if loop_action == "check" else None)
        if loop_action in ("register", "unregister"):
            loop_parser.add_argument("--apply", action="store_true")
            loop_parser.add_argument(
                "--scheduler",
                choices=LOOP_SCHEDULERS,
                default=None,
                help="only this scheduler (default: all that the loop lists)",
            )
        loop_parser.add_argument(
            "--hub", type=Path, default=None, help="Control Plane root directory"
        )
        loop_parser.add_argument("--approval-branch", default="main")
        loop_parser.add_argument("--json", action="store_true", dest="as_json")

    hook_cmd = commands.add_parser(
        "hook", help="outbound hooks: tell personal agents what happened ([hooks])"
    )
    hook_sub = hook_cmd.add_subparsers(dest="hook_action", required=True)
    hook_test = hook_sub.add_parser(
        "test", help="send a ping to one hook; exits 1 when it was not accepted"
    )
    hook_test.add_argument("name")
    hook_test.add_argument("--hub", type=Path, default=None, help="Control Plane root directory")
    hook_test.add_argument("--json", action="store_true", dest="as_json")

    # External agent proposal intake (MVP-10)
    prop_cmd = commands.add_parser(
        "proposal",
        help="scan, inspect, adopt, reject, and resolve external-agent proposals (MVP-10)",
    )
    prop_sub = prop_cmd.add_subparsers(dest="proposal_action", required=True)

    def _add_proposal_common_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--catalog",
            dest="proposal_catalog",
            type=Path,
            default=None,
            help="Control Plane garden.toml path (top-level --catalog, this flag, or ./garden.toml)",
        )
        subparser.add_argument(
            "--approval-branch",
            default="main",
            help="approval branch to read [intake] and specs from (default: main)",
        )
        subparser.add_argument("--json", action="store_true", dest="as_json")

    prop_scan = prop_sub.add_parser(
        "scan",
        help="validate inbox proposal files, record into Proposal Store, and write status/context files",
    )
    _add_proposal_common_args(prop_scan)
    prop_scan.add_argument("--dry-run", action="store_true")

    prop_sync = prop_sub.add_parser(
        "sync",
        help="poll handed-off work items for completion and recover missing handed_off records (MVP-10)",
    )
    _add_proposal_common_args(prop_sync)
    prop_sync.add_argument("--dry-run", action="store_true")

    prop_list = prop_sub.add_parser("list", help="list proposals from the Proposal Store")
    _add_proposal_common_args(prop_list)
    prop_list.add_argument("--state", default=None)
    prop_list.add_argument("--sender", default=None)
    prop_list.add_argument(
        "--rejected-inputs",
        action="store_true",
        dest="rejected_inputs",
        help="also include rejected_inputs records",
    )

    prop_show = prop_sub.add_parser(
        "show", help="show transcribed proposal body and summary_sha (records previewed)"
    )
    prop_show.add_argument("proposal_id", help="proposal ID (e.g. P-20261207-0001)")
    _add_proposal_common_args(prop_show)
    prop_show.add_argument(
        "--private",
        action="store_true",
        dest="include_private",
        help="also display private sections kept inside the Proposal Store",
    )

    prop_check = prop_sub.add_parser(
        "check",
        help="dry-validate a single proposal file against §5.2 checks 1..8 without writing anything",
    )
    prop_check.add_argument("file", type=Path, help="proposal Markdown file to check")
    _add_proposal_common_args(prop_check)
    prop_check.add_argument("--sender", default=None, help="override sender ID (defaults to parent directory name)")

    prop_adopt = prop_sub.add_parser(
        "adopt",
        help="interactively adopt a proposal (requires TTY and matching --summary-sha)",
    )
    prop_adopt.add_argument("proposal_id", help="proposal ID")
    prop_adopt.add_argument("verb", choices=("fix", "spec", "investigate"))
    prop_adopt.add_argument("--summary-sha", required=True, dest="summary_sha")
    _add_proposal_common_args(prop_adopt)

    prop_reject = prop_sub.add_parser("reject", help="reject a proposal with a classification reason")
    prop_reject.add_argument("proposal_id", help="proposal ID")
    prop_reject.add_argument("reason", choices=("noise", "duplicate", "out_of_scope", "wont_fix"))
    _add_proposal_common_args(prop_reject)

    prop_resolve = prop_sub.add_parser(
        "resolve", help="record completion or drop of an adopted proposal (e.g. spec)"
    )
    prop_resolve.add_argument("proposal_id", help="proposal ID")
    prop_resolve.add_argument("--dropped", action="store_true")
    prop_resolve.add_argument("--link", dest="links", action="append", default=[])
    _add_proposal_common_args(prop_resolve)

    prop_migrate = prop_sub.add_parser(
        "migrate-store",
        help=(
            "upload the local Proposal Store into the private state store once "
            "([intake].store_backend = \"state_store\", MVP-11 Step 3)"
        ),
    )
    _add_proposal_common_args(prop_migrate)
    prop_migrate.add_argument("--dry-run", action="store_true")

    return parser


def _plan_init_wake(args: argparse.Namespace, hub: tuple[Path, Path] | None) -> dict[str, Any] | None:
    """What `garden init --with-wake-workflow` will write, checked before init writes anything."""
    if not args.with_wake_workflow:
        if args.hub is not None or args.repository_from_variable:
            raise ValueError("--hub and --repository-from-variable need --with-wake-workflow")
        return None
    if hub is None:
        raise ValueError("--with-wake-workflow needs --hub <Control Plane directory>")
    hub_root, hub_catalog = hub
    if not hub_catalog.is_file():
        raise ValueError(f"Control Plane catalog not found: {hub_catalog}")
    if (args.target / WAKE_SENDER_WORKFLOW_PATH).exists() and not args.force:
        raise ValueError(f"{WAKE_SENDER_WORKFLOW_PATH} already exists; pass --force to overwrite")
    return {
        "control_plane": None
        if args.repository_from_variable
        else "/".join(resolve_wake_repository(hub_root, None)),
        "loops": loops_for_target(hub_catalog, args.target),
    }


def _resolve_hub_target(
    hub_arg: Path | None,
    explicit_catalog: Path | None,
    subcommand_catalog: Path | None,
) -> tuple[Path, Path]:
    """Resolve the Control Plane root and its garden.toml.

    Callers pass the raw ``--hub`` / ``--target`` value, the top-level ``--catalog``,
    and a subcommand ``--catalog`` (or None). Filename, conflict, and cwd fallback
    policy lives only here.
    """
    catalogs = [path for path in (explicit_catalog, subcommand_catalog) if path is not None]
    for catalog in catalogs:
        if catalog.name != "garden.toml":
            raise ValueError(
                "Control Plane commands require --catalog to point to a garden.toml file "
                "(Control Plane catalogs are always named 'garden.toml' at the hub root), "
                f"got {catalog}; pass --hub <dir> or --target <dir> or --catalog <hub>/garden.toml"
            )
    if hub_arg is not None:
        hub_root = hub_arg.resolve()
        expected = (hub_root / "garden.toml").resolve()
        for catalog in catalogs:
            if hub_root != catalog.parent.resolve() or expected != catalog.resolve():
                raise ValueError(
                    f"conflicting --hub ({hub_arg}) and --catalog ({catalog}); "
                    f"conflicting --target ({hub_arg}) and --catalog ({catalog}); "
                    "pass only one or point both to the same Control Plane"
                )
        return hub_root, hub_root / "garden.toml"
    if catalogs:
        resolved = [catalog.parent.resolve() / catalog.name for catalog in catalogs]
        first = resolved[0].resolve()
        for catalog, path in zip(catalogs, resolved):
            if path.resolve() != first:
                raise ValueError(
                    f"conflicting --catalog paths ({catalogs[0]} vs {catalog}); "
                    "pass only one or point both to the same Control Plane"
                )
        return resolved[0].parent, resolved[0]
    cwd = Path.cwd().resolve()
    return cwd, cwd / "garden.toml"


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    explicit_catalog: Path | None = args.catalog
    if args.catalog is None:
        args.catalog = _default_nursery_home() / "garden.toml"

    if args.action in ("list", "check"):
        try:
            repositories = read_catalog(args.catalog)
        except (OSError, ValueError) as error:
            parser.error(f"{args.catalog}: {error}")

        if args.action == "list":
            print(json.dumps(repositories, ensure_ascii=False, indent=2))
            return 0

        if not repositories:
            parser.error(
                f"{args.catalog}: no repositories registered; add a [repositories.<id>] entry"
            )
        unknown = [repo_id for repo_id in args.repo if repo_id not in repositories]
        if unknown:
            parser.error("unknown repositories: " + ", ".join(unknown))

        results = [
            check_repository(repo_id, repositories[repo_id], args.workspace)
            for repo_id in dict.fromkeys(args.repo)
        ]
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return int(any(result["status"] != "passed" for result in results))

    if args.action == "register":
        check_cmd = args.check_command
        if check_cmd and check_cmd[0] == "--":
            check_cmd = check_cmd[1:]
        try:
            registered = register_repository(
                args.catalog,
                args.workspace,
                args.target,
                repo_id=args.repo_id,
                description=args.description,
                remote=args.remote,
                check_command=check_cmd or None,
                force=args.force,
            )
        except (OSError, ValueError, GitError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(registered, ensure_ascii=False, indent=2))
        return 0

    if args.action == "init":
        try:
            # No fallback to the current directory: that is usually the target itself.
            hub = (
                _resolve_hub_target(args.hub, explicit_catalog, None)
                if args.with_wake_workflow and (args.hub or explicit_catalog)
                else None
            )
            wake_plan = _plan_init_wake(args, hub)
            result = init_garden(
                args.target,
                template_type=args.template_type,
                version=args.version,
                nursery_ref=args.nursery_ref,
                with_standard_harness=args.with_standard_harness,
                force=args.force,
            )
            if wake_plan is not None:
                # After init: the workflow lists the CI workflows that are there, garden.yml included.
                wake = write_wake_sender_workflow(args.target, force=args.force, **wake_plan)
                result["created_files"] += wake["created_files"]
                result["wake"] = {k: v for k, v in wake.items() if k != "created_files"}
        except (OSError, ValueError, GitError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.action == "doctor" and args.check_all:
        if args.cloud_worker or args.garden_dir or args.repo_ids:
            print("error: --all takes neither --cloud-worker, --garden-dir nor --repo", file=sys.stderr)
            return 2
        try:
            root, catalog = _resolve_hub_target(args.target, explicit_catalog, None)
            health = run_health_check(
                root,
                catalog,
                args.workspace,
                approval_branch=args.approval_branch,
                skip_network=args.skip_network,
            )
        except (OSError, ValueError, GitError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(health, ensure_ascii=False, indent=2) if args.as_json else render_health(health))
        return int(health["exit_code"])

    if args.action == "doctor":
        args.target = args.target or Path.cwd()
        if args.cloud_worker:
            code, items = run_cloud_worker_doctor(
                args.catalog,
                skip_network=args.skip_network,
                workspace=args.workspace,
                repo_ids=tuple(args.repo_ids or ()),
                approval_branch=args.approval_branch,
                agent_name=args.agent,
                fallback_agents=tuple(args.fallback_agents or ()),
            )
        else:
            code, items = run_doctor(
                args.target,
                skip_network=args.skip_network,
                approval_branch=args.approval_branch,
                strict_harness=args.strict_harness,
                probe_mcp=args.probe_mcp,
                trust_project_mcp=args.trust_project_mcp,
                garden_dir=args.garden_dir,
            )
        if args.as_json:
            print(
                json.dumps(
                    {"exit_code": code, "items": [i.to_dict() for i in items]},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            for item in items:
                print(f"[{item.status.upper():5}] {item.id}: {item.detail}")
        return code

    if args.action == "harness":
        try:
            if args.harness_action == "list":
                registered = list_registered_harnesses()
                if args.as_json:
                    print(json.dumps({"harnesses": registered}, ensure_ascii=False, indent=2))
                else:
                    for item in registered:
                        core_desc = ", ".join(item["core_skills"]) or "(none)"
                        print(
                            f"{item['name']}@{item['pinned_ref'][:12]}  {item['upstream']}  core=[{core_desc}]"
                        )
                return 0
            if args.harness_action == "guide":
                guide = build_harness_guide(
                    args.target,
                    adapter=args.adapter,
                    strict_harness=args.strict_harness,
                    probe_mcp=args.probe_mcp,
                    trust_project_mcp=args.trust_project_mcp,
                )
                if args.as_json:
                    print(json.dumps(guide, ensure_ascii=False, indent=2))
                else:
                    print(format_harness_guide_markdown(guide))
                return 0 if guide["status"]["ok"] else 1
            if args.harness_action == "sync":
                synced = sync_harnesses(
                    names=args.names,
                    all_registered=args.all_registered,
                    adapter=args.adapter,
                    dest=args.dest,
                    target_root=args.target,
                    approval_branch=args.approval_branch,
                    flow=args.flow,
                    trigger_event=args.trigger_event,
                    trigger_action=args.trigger_action,
                    trigger_label=args.trigger_label,
                    source=args.source,
                    apply=args.apply,
                    force=args.force,
                )
                if args.as_json:
                    print(json.dumps(synced, ensure_ascii=False, indent=2))
                else:
                    mode = "APPLIED" if synced["applied"] else "DRY-RUN"
                    for res in synced["results"]:
                        dests = ", ".join(
                            f"{d['adapter']}->{d['dest']}" for d in res["destinations"]
                        )
                        print(
                            f"[{mode}] {res['harness']}@{res['pinned_ref'][:12]} ({dests})"
                        )
                    if not synced["applied"]:
                        print("Pass --apply to fetch and install the pinned harness revision(s).")
                return 0
            if args.harness_action == "sync-pstack":
                synced = sync_pstack(
                    adapter=args.adapter,
                    dest=args.dest,
                    target_root=args.target,
                    approval_branch=args.approval_branch,
                    flow=args.flow,
                    trigger_event=args.trigger_event,
                    trigger_action=args.trigger_action,
                    trigger_label=args.trigger_label,
                    source=args.source,
                    apply=args.apply,
                    force=args.force,
                )
                if args.as_json:
                    print(json.dumps(synced, ensure_ascii=False, indent=2))
                else:
                    mode = "APPLIED" if synced["applied"] else "DRY-RUN"
                    dests = ", ".join(
                        f"{d['adapter']}->{d['dest']}" for d in synced["destinations"]
                    )
                    print(
                        f"[{mode}] pstack@{synced['pinned_ref'][:12]} ({dests})"
                    )
                    if not synced["applied"]:
                        print("Pass --apply to fetch and install the pinned pstack revision.")
                return 0
        except (OSError, ValueError, DefinitionError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    if args.action == "upgrade":
        try:
            if args.apply:
                plan = apply_upgrade(args.target, to_version=args.to_version)
            else:
                plan = plan_upgrade(args.target, to_version=args.to_version)
        except (OSError, ValueError, DefinitionError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        output = plan.to_dict() | {"applied": bool(args.apply)}
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.action == "run":
        existing_comments: list[str] | None = None
        if args.existing_comments_file is not None:
            try:
                raw_comments = json.loads(
                    args.existing_comments_file.read_text(encoding="utf-8")
                )
                if not isinstance(raw_comments, list):
                    raise ValueError("existing-comments-file must contain a JSON array of strings")
                existing_comments = [str(c) for c in raw_comments]
            except (OSError, ValueError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
        issue_context = None
        if args.issue_file is not None:
            try:
                issue_context = load_issue_context_file(args.issue_file)
            except (OSError, ValueError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
        try:
            result = run_flow(
                args.target,
                args.flow,
                approval_branch=args.approval_branch,
                trigger_event=args.trigger_event,
                trigger_id=args.trigger_id,
                trigger_action=args.trigger_action,
                trigger_label=args.trigger_label,
                issue_or_pr=args.issue,
                force=args.force,
                keep_worktree=args.keep_worktree,
                use_worktree=not args.no_worktree,
                include_proposed=args.include_proposed,
                existing_comments=existing_comments,
                check_github_markers=args.check_github_markers,
                issue_context=issue_context,
                fetch_issue=args.fetch_issue,
                garden_dir=args.garden_dir,
                agent_name=args.agent,
                fallback_agents=tuple(args.fallback_agents or ()),
                fallback_agents_strict=bool(args.fallback_agents),
                issue_fetcher=lambda num, cwd: fetch_github_issue(num, cwd=cwd),
                issue_comments_fetcher=lambda num, cwd: fetch_github_issue_comments(num, cwd=cwd),
            )
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

        payload = {
            "run_id": result.run_id,
            "verdict": result.verdict,
            "exit_code": result.exit_code,
            "skipped_duplicate": result.skipped_duplicate,
            "run_dir": str(result.run_dir) if result.run_dir else None,
            "run": result.run_data,
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(
                json.dumps(
                    {
                        "run_id": result.run_id,
                        "verdict": result.verdict,
                        "skipped_duplicate": result.skipped_duplicate,
                        "run_dir": str(result.run_dir) if result.run_dir else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return result.exit_code

    if args.action == "report":
        try:
            if args.mark_running is not None and args.clear_running is not None:
                raise ValueError("--mark-running and --clear-running cannot be combined")
            if args.mark_running is not None:
                marked = mark_github_running(
                    args.mark_running, cwd=Path.cwd(), gh_repo=args.gh_repo
                )
                print(json.dumps(marked, ensure_ascii=False, indent=2))
                return 0
            if args.clear_running is not None:
                cleared = clear_github_running(
                    args.clear_running, cwd=Path.cwd(), gh_repo=args.gh_repo
                )
                print(json.dumps(cleared, ensure_ascii=False, indent=2))
                return 0
            if args.run_dir is None:
                raise ValueError("run_dir is required unless --mark-running or --clear-running is set")
            if args.post_commit_status:
                posted_status = post_github_commit_status(
                    args.run_dir,
                    gh_repo=args.gh_repo,
                    target_url=args.target_url,
                    dry_run=args.dry_run,
                )
                print(json.dumps(posted_status, ensure_ascii=False, indent=2))
                return 0
            if args.notify_tracking_issues:
                notified = notify_tracking_issues(
                    args.run_dir,
                    cwd=Path.cwd(),
                    dry_run=args.dry_run,
                    gh_repo=args.gh_repo,
                )
                print(json.dumps(notified, ensure_ascii=False, indent=2))
                return 0
            if args.post_github_issue is not None:
                posted = post_github_report(
                    args.run_dir,
                    args.post_github_issue,
                    cwd=Path.cwd(),
                    gh_repo=args.gh_repo,
                )
                print(json.dumps(posted, ensure_ascii=False, indent=2))
                return 0
            print(format_report(args.run_dir, fmt=args.fmt))
            return 0
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    if args.action == "reflect":
        try:
            reflected = reflect_run(
                args.run_dir, base_branch=args.base, execute=args.execute
            )
            print(json.dumps(reflected, ensure_ascii=False, indent=2))
            return 1 if reflected["allowed_action"] == "blocked" else 0
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    if args.action == "replay":
        try:
            spec_data = load_replay_spec(args.spec) if args.spec is not None else {}
            cli_cmd = list(args.check_command or [])
            if cli_cmd and cli_cmd[0] == "--":
                cli_cmd = cli_cmd[1:]
            check_cmd = cli_cmd or list(spec_data.get("check_command") or [])
            fail_cases = list(spec_data.get("fail_cases") or [])
            fail_cases.extend(ReplayCase(kind="git_ref", ref=r) for r in args.fail_ref)
            fail_cases.extend(ReplayCase(kind="directory", ref=d) for d in args.fail_dir)
            pass_cases = list(spec_data.get("pass_cases") or [])
            pass_cases.extend(ReplayCase(kind="git_ref", ref=r) for r in args.pass_ref)
            pass_cases.extend(ReplayCase(kind="directory", ref=d) for d in args.pass_dir)
            overlays = list(spec_data.get("overlay_paths") or []) + list(args.overlay or [])
            env_allow = list(spec_data.get("env_allow") or []) + list(args.env_allow or [])
            inc_codes = (
                list(args.inconclusive_exit_code)
                if args.inconclusive_exit_code is not None
                else list(
                    spec_data.get("inconclusive_exit_codes", DEFAULT_INCONCLUSIVE_EXIT_CODES)
                )
            )
            timeout_sec = (
                args.timeout
                if args.timeout is not None
                else int(spec_data.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
            )
            res = run_replay(
                args.target,
                check_command=check_cmd,
                fail_cases=fail_cases,
                pass_cases=pass_cases,
                overlay_paths=overlays,
                inconclusive_exit_codes=inc_codes,
                timeout_sec=timeout_sec,
                env_allow=env_allow,
                evidence_out=args.evidence_out,
            )
        except (ValueError, OSError, json.JSONDecodeError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            s = res["summary"]
            print(
                f"verdict={res['verdict']} reason={res['reason']} "
                f"fail_detected={s['fail_detected']}/{s['fail_total']} "
                f"pass_passed={s['pass_passed']}/{s['pass_total']} "
                f"inconclusive={s['inconclusive_total']}"
            )
        return int(res["exit_code"])

    if args.action == "lesson":
        try:
            if args.lesson_action == "collect":
                res = collect_lessons(
                    args.target, garden_dir=args.garden_dir, repo_id=args.repo_id
                )
                if args.as_json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    print(
                        f"repo={res['repo_id']} scanned={res['signals_scanned']} "
                        f"created={res['created']} updated={res['updated']} "
                        f"skipped_seen={res['skipped_seen']} total={res['total_lessons']}"
                    )
                return 0
            if args.lesson_action == "list":
                records = list_lessons(
                    args.target, garden_dir=args.garden_dir, status=args.status
                )
                if args.as_json or args.fmt == "json":
                    print(json.dumps(records, ensure_ascii=False, indent=2))
                else:
                    print(render_lessons_markdown(records, title="Lesson Records"), end="")
                return 0
            if args.lesson_action == "candidates":
                records = find_promotion_candidates(
                    args.target,
                    garden_dir=args.garden_dir,
                    min_occurrences=args.min_occurrences,
                )
                if args.as_json or args.fmt == "json":
                    print(json.dumps(records, ensure_ascii=False, indent=2))
                else:
                    print(render_lessons_markdown(records, title="Promotion Candidates"), end="")
                return 0
            if args.lesson_action == "promote":
                out_path, rec = promote_lesson(
                    args.target,
                    args.lesson_id,
                    target_layer=args.target_layer,
                    target_ladder_level=args.target_ladder,
                    garden_dir=args.garden_dir,
                )
                if args.as_json:
                    print(
                        json.dumps(
                            {"path": str(out_path), "record": rec},
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(
                        f"promoted {rec['lesson_id']} -> layer={rec['promotion']['target_layer']} "
                        f"ladder=L{rec['target_ladder_level']}"
                    )
                return 0
        except (ValueError, FileNotFoundError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2

    if args.action == "feedback":
        try:
            if args.fb_action == "add":
                out_path, record = add_intervention(
                    args.target,
                    run_id=args.run_id,
                    category=args.category,
                    summary=args.summary,
                    manual_triage_steps=args.triage_step,
                    preventive_action=args.preventive_action,
                    preventive_check_ref=args.preventive_check_ref,
                    status=args.status,
                    garden_dir=args.garden_dir,
                )
                print(
                    json.dumps(
                        {"path": str(out_path), "record": record},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            if args.fb_action == "from-comment":
                body_text = (
                    args.body
                    if args.body is not None
                    else args.body_file.read_text(encoding="utf-8")
                )
                parsed = parse_feedback_comment(body_text, default_run_id=args.run_id)
                out_path, record = add_intervention(
                    args.target, garden_dir=args.garden_dir, **parsed
                )
                print(
                    json.dumps(
                        {"path": str(out_path), "record": record},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            if args.fb_action == "update":
                out_path, record = update_intervention(
                    args.target,
                    args.intervention_id,
                    status=args.status,
                    preventive_action=args.preventive_action,
                    preventive_check_ref=args.preventive_check_ref,
                    add_triage_steps=args.triage_step or None,
                    garden_dir=args.garden_dir,
                )
                print(
                    json.dumps(
                        {"path": str(out_path), "record": record},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            summary = summarize_interventions(args.target, garden_dir=args.garden_dir)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2

    if args.action == "metrics":
        if args.work_items is not None and (args.proposals or args.limit is not None):
            print("error: --work-items cannot be combined with --limit or --proposals", file=sys.stderr)
            return 2
        if not args.proposals and (
            args.sender is not None or args.proposal_catalog is not None
        ):
            print("error: --sender and --catalog require --proposals", file=sys.stderr)
            return 2
        if args.proposals:
            try:
                _, eff_catalog = _resolve_hub_target(
                    None, explicit_catalog, args.proposal_catalog
                )
                metrics = collect_hub_proposal_metrics(
                    eff_catalog,
                    approval_branch=args.approval_branch,
                    sender=args.sender,
                )
            except (GitError, OSError, ValueError, ProposalStoreSyncError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
            print(json.dumps(metrics, ensure_ascii=False, indent=2))
            return 0
        try:
            metrics = collect_garden_metrics(
                args.target, limit=args.limit, garden_dir=args.garden_dir, work_items=args.work_items
            )
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
        return 0

    if args.action == "template-gate":
        try:
            evidence = run_template_release_gate(
                template_type=args.template_type,
                version=args.version,
                all_templates=args.all_templates,
                output_path=args.output,
            )
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 0 if evidence["overall_passed"] else 1

    if args.action == "status":
        try:
            fleet = collect_fleet_status(
                args.catalog,
                args.workspace,
                include_self=not args.no_self,
                approval_branch=args.approval_branch,
                skip_network=args.skip_network,
            )
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(fleet, ensure_ascii=False, indent=2))
        else:
            for g in fleet["gardens"]:
                latest = g.get("latest_run") or {}
                verdict = latest.get("verdict") or "-"
                tpl = g.get("template")
                tpl_str = f"{tpl['name']}@v{tpl['version']}" if tpl else "-"
                print(
                    f"[{g['health'].upper():12}] {g['repo']} ({tpl_str}) latest={verdict}"
                )
            worker_info = fleet.get("worker")
            if isinstance(worker_info, dict):
                last_run = (
                    worker_info.get("last_run")
                    if isinstance(worker_info.get("last_run"), dict)
                    else {}
                )
                runner = last_run.get("runner_id") or worker_info.get("runner_id") or "-"
                finished = last_run.get("finished_at") or "-"
                if worker_info.get("state_error"):
                    w_result = f"state_error({worker_info['state_error']})"
                elif worker_info.get("state_skipped"):
                    w_result = "skipped(--skip-network)"
                elif last_run:
                    lr_status = str(last_run.get("status") or "unknown")
                    lr_exit = last_run.get("exit_code")
                    w_result = (
                        f"{lr_status}(exit={lr_exit})"
                        if is_strict_int(lr_exit) and lr_exit != 0
                        else lr_status
                    )
                else:
                    w_result = "never"
                print(
                    f"[{'WORKER':12}] hub={worker_info.get('hub_id') or '-'} "
                    f"last_runner={runner} at={finished} result={w_result}"
                )
        return 1 if fleet["has_errors"] else 0

    if args.action == "spec-diff":
        try:
            diff_report = analyze_spec_diff(
                args.target,
                base_ref=args.base,
                head_ref=args.head,
                garden_dir=args.garden_dir,
            )
        except (OSError, ValueError, DefinitionError, GitError, SpecError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if args.fmt == "md":
            print(render_spec_diff_markdown(diff_report))
        else:
            print(json.dumps(diff_report, ensure_ascii=False, indent=2))
        return 1 if diff_report["impact"]["requires_garden_update"] else 0

    if args.action == "plan":
        if args.plan_action in ("validate", "apply"):
            try:
                if args.garden_dir is not None:
                    layout = resolve_garden_layout(args.target, garden_dir=args.garden_dir)
                    config_root = layout.config_repo_root
                    anchor = verify_trust_anchor(
                        layout.config_repo_root,
                        layout.definition_rel_path,
                        approval_branch=args.approval_branch,
                        spec_base_rel_dir=layout.spec_base_rel_dir,
                    )
                    target_cwd: Path | None = None
                    try:
                        resolved_target_root = repo_root(args.target).resolve()
                        if resolved_target_root != config_root.resolve():
                            target_cwd = resolved_target_root
                    except GitError:
                        target_cwd = None
                else:
                    config_root = repo_root(args.target)
                    target_cwd = config_root
                    anchor = verify_trust_anchor(config_root, approval_branch=args.approval_branch)
                if not anchor.specs_approved or not anchor.specs:
                    raise SpecError(
                        anchor.spec_failure_reason or "approved spec not available"
                    )
                raw_plan = json.loads(args.plan_file.read_text(encoding="utf-8"))
                specs_by_id = {rec.spec_id: rec for rec in anchor.specs}
                wanted_id = args.spec_id or (
                    raw_plan.get("spec_id") if isinstance(raw_plan, dict) else None
                )
                if len(anchor.specs) == 1 and wanted_id is None:
                    target_spec = anchor.specs[0]
                elif isinstance(wanted_id, str) and wanted_id in specs_by_id:
                    target_spec = specs_by_id[wanted_id]
                elif len(anchor.specs) == 1 and args.spec_id is None:
                    target_spec = anchor.specs[0]
                else:
                    raise PlanValidationError(
                        f"spec_id ({wanted_id!r}) does not match any approved spec"
                    )
                validated = validate_work_plan(raw_plan, target_spec)
            except PlanValidationError as error:
                print(
                    json.dumps(
                        {"valid": False, "error": str(error)},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 4
            except (
                OSError,
                json.JSONDecodeError,
                ValueError,
                DefinitionError,
                GitError,
                SpecError,
            ) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2

            if args.plan_action == "validate":
                print(
                    json.dumps(
                        {"valid": True, "plan": validated.to_dict()},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

            previous_order: list[str] | None = None
            if args.previous_plan_file is not None:
                try:
                    raw_prev = json.loads(
                        args.previous_plan_file.read_text(encoding="utf-8")
                    )
                    if (
                        not isinstance(raw_prev, dict)
                        or not isinstance(raw_prev.get("order"), list)
                        or not all(
                            isinstance(k, str) and k.strip()
                            for k in raw_prev["order"]
                        )
                    ):
                        raise PlanValidationError(
                            "previous plan must be a JSON object with a non-empty string list 'order'"
                        )
                    previous_order = list(raw_prev["order"])
                except (OSError, json.JSONDecodeError, PlanValidationError) as error:
                    print(f"error: previous plan invalid: {error}", file=sys.stderr)
                    return 2

            tracking_issue = (
                args.tracking_issue
                if args.tracking_issue is not None
                else target_spec.document.tracking_issue
            )
            active_def = anchor.active_definition
            if args.flow is not None:
                flow_cfg = active_def.flows.get(args.flow)
                if flow_cfg is None:
                    print(f"error: unknown flow '{args.flow}'", file=sys.stderr)
                    return 2
                effective_mode = flow_cfg.delegation.mode
            else:
                plan_flows = [
                    fl
                    for fl in active_def.flows.values()
                    if any(st.type == "agent" and st.purpose == "plan" for st in fl.steps)
                ]
                if plan_flows:
                    effective_mode = min(
                        (fl.delegation.mode for fl in plan_flows),
                        key=lambda m: MODE_RANK.get(m, 0),
                    )
                else:
                    effective_mode = active_def.delegation.mode
            if args.garden_dir is not None and not args.gh_repo and target_cwd is None:
                print(
                    "error: External mode `garden plan apply` requires --target <target-checkout> "
                    "(distinct from the Control Plane repo) or --gh-repo OWNER/REPO so Issues are "
                    "never written to the Control Plane repository",
                    file=sys.stderr,
                )
                return 2
            try:
                apply_result = materialize_work_plan(
                    validated,
                    tracking_issue=tracking_issue,
                    delegation_mode=effective_mode,
                    dry_run=not args.execute,
                    previous_order=previous_order,
                    cwd=target_cwd or config_root,
                    gh_repo=args.gh_repo,
                )
            except PlanApplyError as error:
                print(
                    json.dumps(
                        {
                            "executed": False,
                            "error": str(error),
                            "created_issues": error.created_issues,
                            "reused_issues": error.reused_issues,
                            "updated_issues": error.updated_issues,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 1
            except RuntimeError as error:
                print(f"error: {error}", file=sys.stderr)
                return 1
            print(json.dumps(apply_result, ensure_ascii=False, indent=2))
            return 0

        if args.plan_action == "replan":
            try:
                diff_report = analyze_spec_diff(
                    args.target,
                    base_ref=args.base,
                    head_ref=args.head,
                    garden_dir=args.garden_dir,
                )
                raw_issues = json.loads(
                    args.work_issues_file.read_text(encoding="utf-8")
                )
                if not isinstance(raw_issues, list):
                    raise ValueError("work-issues-file must contain a JSON list")

                spec_entries = [
                    e
                    for e in diff_report.get("specs", [])
                    if isinstance(e, dict)
                    and (args.spec_id is None or e.get("spec_id") == args.spec_id)
                ]
                def _extract_diff_criteria(
                    entry: dict[str, object],
                ) -> tuple[set[str], set[str]]:
                    changed: set[str] = set()
                    added: set[str] = set()
                    for item in entry.get("added") or []:  # type: ignore[union-attr]
                        if isinstance(item, dict) and isinstance(item.get("id"), str):
                            added.add(item["id"])
                    for key in ("removed", "modified"):
                        for item in entry.get(key) or []:  # type: ignore[union-attr]
                            if isinstance(item, dict) and isinstance(item.get("id"), str):
                                changed.add(item["id"])
                    return changed, added

                if args.spec_id is not None:
                    changed_cids: set[str] = set()
                    added_cids: set[str] = set()
                    for entry in spec_entries:
                        c_set, a_set = _extract_diff_criteria(entry)
                        changed_cids.update(c_set)
                        added_cids.update(a_set)
                    scope = compute_replan_scope(
                        raw_issues,
                        changed_criteria=changed_cids,
                        added_criteria=added_cids,
                        spec_id=args.spec_id,
                    )
                else:
                    preserved_all: list[dict[str, object]] = []
                    replan_all: list[dict[str, object]] = []
                    uncovered_all: list[str] = []
                    per_spec: dict[str, dict[str, object]] = {}
                    for entry in spec_entries:
                        sid = entry.get("spec_id")
                        if not isinstance(sid, str) or not sid:
                            continue
                        changed_cids, added_cids = _extract_diff_criteria(entry)
                        s_scope = compute_replan_scope(
                            raw_issues,
                            changed_criteria=changed_cids,
                            added_criteria=added_cids,
                            spec_id=sid,
                        )
                        per_spec[sid] = s_scope
                        preserved_all.extend(s_scope["preserved_work_issues"])
                        replan_all.extend(s_scope["replan_work_issues"])
                        uncovered_all.extend(s_scope["uncovered_added_criteria"])
                    scope = {
                        "spec_id": None,
                        "preserved_work_issues": preserved_all,
                        "replan_work_issues": replan_all,
                        "uncovered_added_criteria": sorted(set(uncovered_all)),
                        "needs_replan": bool(replan_all or uncovered_all),
                        "by_spec": per_spec,
                    }
            except (
                OSError,
                json.JSONDecodeError,
                ValueError,
                DefinitionError,
                GitError,
                SpecError,
            ) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
            print(json.dumps(scope, ensure_ascii=False, indent=2))
            return 1 if scope["needs_replan"] else 0

    if args.action == "hub":
        try:
            hub_arg = args.target if args.hub_action == "init" else args.hub
            hub_root, hub_catalog = _resolve_hub_target(hub_arg, explicit_catalog, None)
            if args.hub_action == "init":
                res = init_hub(
                    hub_root,
                    hub_id=args.hub_id,
                    nursery_ref=args.nursery_ref,
                    force=args.force,
                    with_worker_workflow=args.with_worker_workflow,
                    state_repository=args.state_repository,
                )
            elif args.hub_action == "add":
                check_cmd = args.check_command
                if check_cmd and check_cmd[0] == "--":
                    check_cmd = check_cmd[1:]
                res = add_hub_target(
                    hub_root,
                    args.remote,
                    repo_id=args.repo_id,
                    template_type=args.template_type,
                    template_version=args.version,
                    mode=args.mode,
                    path=args.path,
                    description=args.description,
                    check_command=check_cmd or None,
                    force=args.force,
                )
            elif args.hub_action == "watch":
                watch_res = watch_hub(
                    hub_catalog,
                    workspace=args.workspace,
                    repo_ids=args.repo_ids or None,
                    flow_name=args.flow,
                    approval_branch=args.approval_branch,
                    base_branch=args.base,
                    clean_clone_cache=args.clean_clone_cache,
                    lock_file=args.lock_file,
                    post_commit_status=args.post_commit_status,
                    dry_run=args.dry_run,
                    force=args.force,
                )
                if args.as_json:
                    print(json.dumps(watch_res, ensure_ascii=False, indent=2))
                else:
                    for item in watch_res.get("results", []):
                        label = item.get("verdict") or item.get("status") or "-"
                        cs = item.get("commit_status")
                        cs_err = item.get("commit_status_error")
                        suffix = ""
                        if isinstance(cs, dict) and cs.get("context"):
                            suffix = f" status={cs['state']}({cs['context']})"
                        elif cs_err:
                            suffix = f" status_error={cs_err}"
                        print(f"[{label:12}] {item['repo']} ({item.get('mode', '-')}) flow={item.get('flow', '-')}{suffix}")
                    if watch_res.get("status") in ("locked", "no_targets"):
                        print(f"hub watch: {watch_res['status']}")
                return int(watch_res.get("exit_code", 0))
            elif args.hub_action == "worker-workflow":
                res = write_worker_workflow(
                    hub_root, nursery_ref=args.nursery_ref, force=args.force
                )
            elif args.hub_action == "wake":
                if args.loop is not None and args.loop not in read_loops(hub_catalog):
                    raise ValueError(f"no loop named {args.loop!r} in {hub_catalog}")
                res = send_wake(
                    hub_root, repository=args.repository, dry_run=args.dry_run, loop=args.loop
                )
            elif args.hub_action == "wake-workflow":
                if args.repository_from_variable and args.repository:
                    raise ValueError("--repository and --repository-from-variable are exclusive")
                control_plane = (
                    None
                    if args.repository_from_variable
                    else "/".join(resolve_wake_repository(hub_root, args.repository))
                )
                res = write_wake_sender_workflow(
                    args.target,
                    control_plane=control_plane,
                    ci_workflows=args.ci_workflow,
                    force=args.force,
                    loops=loops_for_target(hub_catalog, args.target),
                )
            else:
                parser.error(f"unknown hub action: {args.hub_action}")
                return 2
        except (OSError, ValueError, DefinitionError, GitError, RuntimeError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.action == "loop":
        try:
            hub_root, hub_catalog = _resolve_hub_target(args.hub, explicit_catalog, None)
            loop_hub = open_loop_hub(hub_root, hub_catalog, approval_branch=args.approval_branch)
            if args.loop_action in ("list", "check"):
                res = loop_report(loop_hub, getattr(args, "name", None))
            else:
                res = change_registration(
                    loop_hub,
                    args.name,
                    register=args.loop_action == "register",
                    apply=args.apply,
                    scheduler=args.scheduler,
                )
        except (OSError, ValueError, DefinitionError, GitError, RuntimeError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for line in _loop_lines(res):
                print(line)
        return 0 if args.loop_action == "list" else int(res["exit_code"])

    if args.action == "hook":
        try:
            hub_root, hub_catalog = _resolve_hub_target(args.hub, explicit_catalog, None)
            hooks = read_hooks(hub_catalog)
            if args.name not in hooks:
                raise ValueError(
                    f"no such hook: {args.name} (in {hub_catalog}: {', '.join(hooks) or 'none'})"
                )
            ping = ping_event(hub_id=read_hub_config(hub_catalog).hub_id, hub_root=hub_root)
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        res = {"hook": args.name, "event": ping.name, "id": ping.body["id"]}
        try:
            res |= {"sent": True, "detail": send_hook(hooks[args.name], ping)}
        except HookSendError as error:
            res |= {"sent": False, "detail": str(error)}
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"{res['hook']}: {'accepted' if res['sent'] else 'not sent'} ({res['detail']})")
        return 0 if res["sent"] else 1

    if args.action == "pr-watch":
        trusted_bots = DEFAULT_TRUSTED_REVIEW_BOTS | frozenset(
            b.strip().lower() for b in (args.trusted_review_bot or []) if b.strip()
        )
        trusted_reviewers = frozenset(
            u.strip().lower() for u in (args.trusted_reviewer or []) if u.strip()
        )
        sandbox_cmd = tuple(tok for tok in (args.sandbox_cmd or []) if tok)
        try:
            watch_res = watch_pr(
                args.target,
                args.pr_number,
                flow_name=args.flow,
                agent_name=args.agent,
                fallback_agents=tuple(args.fallback_agents or ()),
                fallback_agents_strict=bool(args.fallback_agents),
                approval_branch=args.approval_branch,
                poll_interval_sec=args.poll_interval,
                max_rounds=args.max_rounds,
                max_wait_sec=args.max_wait_sec,
                dry_run=args.dry_run,
                once=args.once,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=args.trust_pr_code,
                garden_dir=args.garden_dir,
            )
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(watch_res, ensure_ascii=False, indent=2))
        else:
            reasons = ", ".join(watch_res.get("reasons") or []) or "none"
            print(
                f"pr=#{watch_res['pr_number']} status={watch_res['status']} "
                f"rounds={watch_res.get('rounds_used', 0)} reasons={reasons}"
            )
        return int(watch_res.get("exit_code", 0))

    if args.action == "work":
        trusted_bots = DEFAULT_TRUSTED_REVIEW_BOTS | frozenset(
            b.strip().lower() for b in (args.trusted_review_bot or []) if b.strip()
        )
        trusted_reviewers = frozenset(
            u.strip().lower() for u in (args.trusted_reviewer or []) if u.strip()
        )
        sandbox_cmd = tuple(tok for tok in (args.sandbox_cmd or []) if tok)
        post_updates = (not args.no_issue_updates) and (args.issue_file is None)
        try:
            work_res = work_issue(
                args.target,
                issue_number=args.issue,
                issue_file=args.issue_file,
                flow_name=args.flow,
                agent_name=args.agent,
                fallback_agents=tuple(args.fallback_agents or ()),
                fallback_agents_strict=bool(args.fallback_agents),
                base_branch=args.base,
                approval_branch=args.approval_branch,
                watch=not args.no_watch,
                watch_poll_sec=args.watch_poll_sec,
                watch_max_rounds=args.watch_max_rounds,
                watch_max_wait_sec=args.watch_max_wait_sec,
                dry_run=args.dry_run,
                force=args.force,
                post_issue_updates=post_updates,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=args.trust_pr_code,
                garden_dir=args.garden_dir,
            )
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(work_res, ensure_ascii=False, indent=2))
        else:
            watch_status = (work_res.get("watch") or {}).get("status") or "-"
            print(
                f"issue=#{work_res.get('issue_number')} verdict={work_res['verdict']} "
                f"pr={work_res.get('pr_url') or '-'} watch={watch_status}"
            )
        return int(work_res.get("exit_code", 0))

    if args.action == "schedule":
        try:
            schedule_res = run_worker(
                catalog_path=args.catalog,
                workspace=args.workspace,
                repo_ids=args.repo_ids or None,
                approval_branch=args.approval_branch,
                once=True,
                max_issues=args.max_issues,
                dry_run=True,
                clean_clone_cache=args.clean_clone_cache,
                schedule_preview=True,
            )
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        plan = schedule_res.get("schedule") or {}
        plan_failed = "lanes" not in plan
        # Issues the plan already explains are not repeated as excluded ones.
        planned = {
            (lane["repo"], number) for lane in plan.get("lanes", []) for number in lane["issues"]
        } | {(item["repo"], item["issue"]) for item in plan.get("waiting", [])}
        schedule_res["skipped_issues"] = [
            item
            for item in schedule_res.get("skipped_issues") or []
            if (item.get("repo"), item.get("number")) not in planned
        ]
        if args.as_json:
            print(
                json.dumps(
                    {
                        "status": schedule_res["status"],
                        "schedule": plan or None,
                        "accuracy": schedule_res.get("schedule_accuracy"),
                        "excluded": schedule_res.get("skipped_issues") or [],
                        "skipped_targets": schedule_res.get("skipped_targets") or [],
                        "repo_errors": schedule_res.get("repo_errors") or [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            for line in _schedule_lines(schedule_res):
                print(line)
        return 1 if plan_failed else int(schedule_res.get("exit_code", 0))

    if args.action == "worker":
        trusted_bots = DEFAULT_TRUSTED_REVIEW_BOTS | frozenset(
            b.strip().lower() for b in (args.trusted_review_bot or []) if b.strip()
        )
        trusted_reviewers = frozenset(
            u.strip().lower() for u in (args.trusted_reviewer or []) if u.strip()
        )
        sandbox_cmd = tuple(tok for tok in (args.sandbox_cmd or []) if tok)
        try:
            if args.finish is not None:
                return _finish_worker(args)
            worker_res = run_worker(
                targets=args.targets or None,
                catalog_path=explicit_catalog if args.targets else args.catalog,
                workspace=args.workspace,
                repo_ids=args.repo_ids or None,
                ready_label=args.ready_label,
                priority_label=args.priority_label,
                paused_label=args.paused_label,
                flow_name=args.flow,
                agent_name=args.agent,
                fallback_agents=tuple(args.fallback_agents or ()),
                base_branch=args.base,
                approval_branch=args.approval_branch,
                interval_sec=args.interval,
                once=args.once,
                max_issues=args.max_issues,
                watch=not args.no_watch,
                watch_poll_sec=args.watch_poll_sec,
                watch_max_rounds=args.watch_max_rounds,
                watch_max_wait_sec=args.watch_max_wait_sec,
                dry_run=args.dry_run,
                lock_file=args.lock_file,
                clean_clone_cache=args.clean_clone_cache,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=args.trust_pr_code,
                runner_id=args.runner_id,
                intake_enabled=args.intake,
                plan_only=args.plan_only,
                lane=args.lane,
                plan_id=args.plan_id,
                result_file=args.result_file,
                loop=args.loop,
            )
            if args.plan_only:
                _write_lane_outputs(worker_res)
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        _append_run_summary(worker_res)
        if args.as_json:
            print(json.dumps(worker_res, ensure_ascii=False, indent=2))
        else:
            _print_hook_failures(worker_res)
            processed = worker_res.get("processed") or []
            pr_care = worker_res.get("pr_care") or {}
            pr_care_processed = pr_care.get("processed") or []
            pr_care_selected = pr_care.get("selected") or []
            pr_suffix = f" pr_care={len(pr_care_processed)}" if pr_care else ""
            print(
                f"status={worker_res['status']} targets={len(worker_res.get('targets_checked') or [])} "
                f"processed={len(processed)}{pr_suffix}"
            )
            for item in pr_care_processed:
                print(
                    f"  - pr-care [{item.get('repo')}] #{item.get('pr_number')} "
                    f"status={item.get('status')} pr={item.get('pr_url') or '-'}"
                )
            for item in pr_care_selected:
                print(
                    f"  - pr-care selected [{item.get('repo')}] #{item.get('pr_number')} "
                    f"pr={item.get('pr_url') or '-'}"
                )
            for item in processed:
                print(
                    f"  - [{item.get('repo')}] #{item.get('issue_number')} "
                    f"verdict={item.get('verdict')} pr={item.get('pr_url') or '-'} "
                    f"watch={item.get('watch_status') or '-'}"
                )
            for item in worker_res.get("selected") or []:
                prio_disp = item.get("priority_level") or ("high" if item.get("priority") else "none")
                print(
                    f"  - selected [{item.get('repo')}] #{item.get('number')} "
                    f"priority={prio_disp} {item.get('title') or ''}"
                )
            for err in worker_res.get("repo_errors") or []:
                print(
                    f"repo_error [{err.get('repo')}]: {err.get('error')}",
                    file=sys.stderr,
                )
            for item in pr_care_processed:
                if item.get("error"):
                    print(
                        f"pr_care_error [{item.get('repo')}] #{item.get('pr_number')}: {item['error']}",
                        file=sys.stderr,
                    )
            for item in processed:
                if item.get("error"):
                    print(
                        f"issue_error [{item.get('repo')}] #{item.get('issue_number')}: {item['error']}",
                        file=sys.stderr,
                    )
        return int(worker_res.get("exit_code", 0))

    if args.action == "proposal":
        try:
            _, eff_catalog = _resolve_hub_target(
                None, explicit_catalog, getattr(args, "proposal_catalog", None)
            )
            if args.proposal_action == "scan":
                res = scan_intake(
                    eff_catalog,
                    approval_branch=args.approval_branch,
                    workspace=args.workspace,
                    dry_run=args.dry_run,
                )
            elif args.proposal_action == "sync":
                res = sync_intake(
                    eff_catalog,
                    approval_branch=args.approval_branch,
                    workspace=args.workspace,
                    dry_run=args.dry_run,
                )
            elif args.proposal_action == "list":
                res = list_proposals(
                    eff_catalog,
                    approval_branch=args.approval_branch,
                    state=args.state,
                    sender=args.sender,
                    include_rejected_inputs=args.rejected_inputs,
                )
            elif args.proposal_action == "show":
                res = show_proposal(
                    eff_catalog,
                    args.proposal_id,
                    approval_branch=args.approval_branch,
                    include_private=args.include_private,
                )
            elif args.proposal_action == "check":
                res = check_proposal_file(
                    args.file,
                    catalog_path=eff_catalog,
                    sender_id=args.sender,
                    approval_branch=args.approval_branch,
                    workspace=args.workspace,
                )
            elif args.proposal_action == "adopt":
                res = adopt_proposal(
                    eff_catalog,
                    args.proposal_id,
                    args.verb,
                    summary_sha=args.summary_sha,
                    approval_branch=args.approval_branch,
                    workspace=args.workspace,
                )
            elif args.proposal_action == "reject":
                res = reject_proposal(
                    eff_catalog,
                    args.proposal_id,
                    args.reason,
                    approval_branch=args.approval_branch,
                )
            elif args.proposal_action == "resolve":
                res = resolve_proposal(
                    eff_catalog,
                    args.proposal_id,
                    dropped=args.dropped,
                    links=tuple(args.links or ()),
                    approval_branch=args.approval_branch,
                )
            elif args.proposal_action == "migrate-store":
                migrate_cfg = read_intake_config(
                    eff_catalog, approval_branch=args.approval_branch
                )
                res = migrate_local_store(migrate_cfg, dry_run=args.dry_run)
                res["hub_id"] = migrate_cfg.effective_hub_id
            else:
                parser.error(f"unknown proposal action: {args.proposal_action}")
                return 2
        except ProposalStoreSyncError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except IntakeConfigError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except IntakeHandoffError as error:
            print(f"error: {error}", file=sys.stderr)
            return 3
        except IntakeOperationError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2

        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            act = args.proposal_action
            if act == "scan":
                print(
                    f"hub={res['hub_id']} processed={len(res['processed'])} "
                    f"skipped={len(res['skipped'])} errors={len(res['errors'])}"
                )
                for item in res["processed"]:
                    print(
                        f"  - [{item['sender']}] {item['file']}: "
                        f"{item['action']} state={item['state']} "
                        f"proposal={item.get('proposal_id') or '-'} reason={item.get('reason') or '-'}"
                    )
                for err in res.get("errors") or ():
                    print(
                        f"error [{err.get('sender')}] {err.get('file')}: {err.get('error')}",
                        file=sys.stderr,
                    )
            elif act == "list":
                for item in res["proposals"]:
                    pending = " (引き渡し待ち)" if item.get("pending_handoff") else ""
                    print(
                        f"{item['proposal_id']} [{item['state']}{pending}] "
                        f"sender={item['sender']} repo={item['repo']} kind={item['kind']} "
                        f"sha={item['summary_sha']} {item['title']}"
                    )
                for rej in res.get("rejected_inputs") or ():
                    print(
                        f"rejected_input [{rej.get('sender')}] {rej.get('file')}: "
                        f"reason={rej.get('reason')} at={rej.get('at')}"
                    )
            elif act == "show":
                print(f"proposal_id: {res['proposal_id']}  state: {res['state']}  summary_sha: {res['summary_sha']}")
                print(f"sender: {res['sender']}  repo: {res['repo']}  kind: {res['kind']}")
                print()
                print(res["transcribed_body"])
                if res.get("related_proposals"):
                    print("\n関連する提案（別送り手）:")
                    for rel in res["related_proposals"]:
                        print(f"  - {rel['proposal_id']} [{rel['state']}] sender={rel['sender']} {rel['title']}")
                if res.get("private_sections"):
                    print("\n--- 私的な節（ストア内のみ） ---")
                    for sec in res["private_sections"]:
                        print(f"\n## {sec['heading']}\n{sec['body']}")
            elif act == "check":
                if res["ok"]:
                    print(f"OK: {res['file']} (repo={res['repo']} kind={res['kind']} summary_sha={res['summary_sha']})")
                else:
                    print(f"REJECTED: {res['file']} reason={res['reason']}")
            elif act == "adopt":
                print(
                    f"adopted {res['proposal_id']} decision={res['decision_id']} "
                    f"verb={res['verb']} handoff={res['handoff']} work_ref={res.get('work_ref') or '-'}"
                )
            elif act == "reject":
                print(f"rejected {res['proposal_id']} reason={res['reason']}")
            elif act == "resolve":
                print(f"resolved {res['proposal_id']} outcome={res['outcome']} result={res['public_result']}")
            elif act == "migrate-store":
                verb = "would upload" if res.get("dry_run") else ("uploaded" if res["pushed"] else "nothing to upload")
                print(
                    f"hub={res['hub_id']} {verb}: local_files={res['local_files']} "
                    f"remote_files={res['remote_files']}"
                )
            elif act == "sync":
                preview = "(dry-run, nothing recorded) " if res.get("dry_run") else ""
                recovered_word = "would recover" if res.get("dry_run") else "recovered"
                resolved_word = "would resolve" if res.get("dry_run") else "resolved"
                print(
                    f"{preview}hub={res['hub_id']} recovered={len(res['recovered_handoffs'])} "
                    f"resolved={len(res['resolved'])} open={len(res['still_open'])} "
                    f"pending={len(res['pending_handoff'])} errors={len(res['errors'])}"
                )
                for item in res.get("recovered_handoffs") or ():
                    print(
                        f"  - {recovered_word} {item['proposal_id']} decision={item['decision_id']} "
                        f"work_ref={item['work_ref']}"
                    )
                for item in res.get("resolved") or ():
                    print(
                        f"  - {resolved_word} {item['proposal_id']} outcome={item['outcome']} "
                        f"work_ref={item['work_ref']} result={item['public_result']}"
                    )
                for err in res.get("errors") or ():
                    print(
                        f"error [{err.get('proposal_id')}] {err.get('stage')}: {err.get('error')}",
                        file=sys.stderr,
                    )
        return int(res.get("exit_code", 0))

    parser.error(f"unknown action: {args.action}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
