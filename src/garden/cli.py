"""Unified CLI entry point for Software Garden (catalog, diagnostics, execution, templates)."""

from __future__ import annotations

import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
from typing import Any

from garden import __version__
from garden.control.catalog import check_repository, read_catalog, register_repository
from garden.core.definition import MODE_RANK, DefinitionError
from garden.control.doctor import run_cloud_worker_doctor, run_doctor
from garden.core.engine import run_flow
from garden.core.feedback import (
    VALID_CATEGORIES,
    VALID_STATUSES,
    add_intervention,
    parse_feedback_comment,
    summarize_interventions,
    update_intervention,
)
from garden.control.fleet import collect_fleet_status
from garden.core.fs_utils import is_strict_int
from garden.core.git_utils import GitError, repo_root
from garden.control.health import render_health, run_health_check
from garden.core.harness_setup import (
    GUIDE_ADAPTERS,
    PSTACK_SYNC_ADAPTERS,
    build_harness_guide,
    format_harness_guide_markdown,
    list_registered_harnesses,
    sync_harnesses,
    sync_pstack,
)
from garden.control.hub import (
    VALID_REPO_MODES,
    add_hub_target,
    init_hub,
    read_hub_config,
    resolve_garden_layout,
    read_intake_config,
    read_worker_config,
    write_worker_workflow,
)
from garden.control.hub_watch import watch_hub
from garden.control.wake import (
    WAKE_SENDER_WORKFLOW_PATH,
    resolve_wake_repository,
    send_wake,
    write_wake_sender_workflow,
)
from garden.control.intake import (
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
from garden.control.issues import (
    fetch_github_issue,
    load_issue_context_file,
    sync_lesson_issues,
)
from garden.core.lessons import (
    DEFAULT_MIN_OCCURRENCES,
    VALID_LESSON_STATUSES,
    VALID_TARGET_LAYERS,
    collect_lessons,
    find_promotion_candidates,
    list_lessons,
    promote_lesson,
    render_lessons_markdown,
)
from garden.control.loop_schedulers import change_registration, loop_report, open_loop_hub
from garden.control.hooks import HookSendError, ping_event, read_hooks, render_hook_markdown, send_hook
from garden.control.loops import LOOP_SCHEDULERS, loops_for_target, read_loops, render_loop_markdown
from garden.control.metrics import collect_garden_metrics, collect_hub_proposal_metrics
from garden.control.proposal_store_sync import ProposalStoreSyncError, migrate_local_store
from garden.control.planner import (
    PlanApplyError,
    PlanValidationError,
    compute_replan_scope,
    materialize_work_plan,
    validate_work_plan,
)
from garden.control.pr_watch import (
    DEFAULT_TRUSTED_REVIEW_BOTS,
    _show_pr_progress,
    watch_pr,
)
from garden.core.publish import reflect_run
from garden.core.replay import (
    DEFAULT_INCONCLUSIVE_EXIT_CODES,
    DEFAULT_TIMEOUT_SEC,
    ReplayCase,
    load_replay_spec,
    run_replay,
)
from garden.control.release_gate import run_template_release_gate
from garden.control.report import (
    ISSUE_WAIT_LABELS,
    MANAGED_LABEL_SPECS,
    NEEDS_HUMAN_LABEL,
    PR_OPEN_LABEL,
    RUNNING_LABEL,
    WAITING_LABEL,
    clear_github_running,
    fetch_github_issue_comments,
    find_foreign_active_claim,
    format_report,
    issue_label_change,
    label_edit_args,
    mark_github_running,
    notify_tracking_issues,
    post_github_commit_status,
    post_github_report,
    pr_wait_label,
    running_left_by_own_launch,
    schedule_wait_reasons,
)
from garden.control.schedule import render_schedule_markdown
from garden.control.schedule_lanes import UNPLANNED_LANE, finish_worker_run
from garden.core.spec import SpecError, verify_trust_anchor
from garden.core.spec_diff import analyze_spec_diff, render_spec_diff_markdown
from garden.core.templates import apply_upgrade, init_garden, plan_upgrade
from garden.control.work import issue_criteria_problem, work_issue
from garden.control import worker
from garden.control.hub import WorkerConfig, default_plane_lock_file
from garden.control.worker import (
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
    needs_finish = lanes or result.get("stale_loops")
    with open(output_path, "a", encoding="utf-8") as output:
        output.write(
            f"lanes={json.dumps(lanes)}\n"
            f"has_lanes={'true' if lanes else 'false'}\n"
            f"plan_id={result.get('plan_id') or ''}\n"
            f"max_parallel={result.get('max_parallel') or 1}\n"
            # `--finish` also wakes stopped loops.
            f"needs_finish={'true' if needs_finish else 'false'}\n"
        )


def _recover_stale_running(
    target: worker.WorkerTarget,
    item: dict[str, Any],
    *,
    trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
) -> None:
    """Take `garden:running` off an Issue whose own launch ended without doing so.

    Needs proof: no claim is active, and the label went on while a claim of this Control Plane
    was open. Anything unreadable leaves the label, and with it the stop, as it is.
    """
    number = item.get("number")
    names = worker._extract_label_names(item.get("labels"))
    if not target.hub_id or not is_strict_int(number) or RUNNING_LABEL not in names:
        return
    comments = worker._fetch_issue_claim_comments(
        target, number, trusted_bots=trusted_bots, trusted_reviewers=trusted_reviewers
    )
    if comments is None or find_foreign_active_claim(comments, own_hub_id=None):
        return
    labeled_at = worker._fetch_ready_label_timestamp(target, number, ready_label=RUNNING_LABEL)
    if labeled_at is None or not running_left_by_own_launch(
        comments, hub_id=target.hub_id, labeled_at=labeled_at
    ):
        return
    proc = worker._run_gh(
        label_edit_args(number, [], [RUNNING_LABEL]), cwd=target.root, gh_repo=target.gh_repo
    )
    if proc.returncode == 0:
        item["labels"] = [name for name in names if name != RUNNING_LABEL]


def _publish_issue_label(
    target: worker.WorkerTarget,
    number: int,
    labels: set[str],
    desired: str | None,
    waits: list[str],
    *,
    trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
) -> str | None:
    """Show `desired` on one Issue and say what it waits for. Returns a warning."""
    add, remove = issue_label_change(labels, desired)
    waiting = desired == WAITING_LABEL and not labels & {NEEDS_HUMAN_LABEL, RUNNING_LABEL}
    if not add and not remove and not waiting:
        return None
    comments = worker._fetch_issue_claim_comments(
        target, number, trusted_bots=trusted_bots, trusted_reviewers=trusted_reviewers
    )
    if comments is None:
        return "comments unreadable"
    if find_foreign_active_claim(comments, own_hub_id=None):
        return None  # a worker is on this Issue: its labels are that worker's
    if add or remove:
        for label in add:
            color, desc = MANAGED_LABEL_SPECS[label]
            worker._run_gh(
                ["label", "create", label, "--color", color, "--description", desc],
                cwd=target.root,
                gh_repo=target.gh_repo,
            )
        proc = worker._run_gh(
            label_edit_args(number, add, remove), cwd=target.root, gh_repo=target.gh_repo
        )
        if proc.returncode != 0:
            return proc.stderr.strip() or "label edit failed"
    if not waiting:
        return None
    marker = f"<!-- garden:v1 kind=issue_waiting on={','.join(waits)} -->"
    posted = [body for body in comments if "kind=issue_waiting " in body]
    if posted and marker in posted[-1]:
        return None
    lines = "\n".join(f"- `{reason}`" for reason in waits)
    body = f"{marker}\n### [Garden] 依存先・先行 PR を待っています\n\n{lines}\n"
    proc = worker._run_gh(
        ["issue", "comment", str(number), "--body", body],
        cwd=target.root,
        gh_repo=target.gh_repo,
    )
    return None if proc.returncode == 0 else proc.stderr.strip() or "comment failed"


def _publish_target_progress(
    target: worker.WorkerTarget,
    args: argparse.Namespace,
    result: dict[str, Any],
    *,
    schedule_on: bool,
    trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
) -> list[str]:
    """Bring the progress labels of one target up to date from what GitHub shows now."""
    # Listed before the PR scan: an Issue seen with `pr-open` then has its PR in the scan.
    listed: dict[int, dict[str, Any]] = {}
    for label in (RUNNING_LABEL, *ISSUE_WAIT_LABELS):
        items, ok, _ = worker._fetch_ready_issues(target, ready_label=label)
        for item in items if ok else ():
            if label in worker._extract_label_names(item.get("labels")):
                listed[item.get("number")] = item
    linked, ok, error = worker._fetch_open_linked_issue_numbers(target)
    if not ok:
        return [f"{target.repo_id}: {error}"]
    ready, ok, error = worker._fetch_ready_issues(target, ready_label=args.ready_label)
    if not ok:
        return [f"{target.repo_id}: {error}"]
    listed.update({item.get("number"): item for item in ready})
    for item in listed.values():
        _recover_stale_running(
            target, item, trusted_bots=trusted_bots, trusted_reviewers=trusted_reviewers
        )

    paused_tracking, unresolved, gate_errors = worker._inspect_work_issue_gates(
        target, ready, paused_label=args.paused_label
    )
    _, skipped = worker.select_candidate_issues(
        ready,
        open_pr_issue_numbers=linked,
        ready_label=args.ready_label,
        priority_label=args.priority_label,
        paused_label=args.paused_label,
        paused_tracking_issues=paused_tracking,
        unresolved_dependency_issues=unresolved,
    )
    reasons = {entry["number"]: entry["reason"] for entry in skipped}
    schedule = result.get("schedule") or {}
    schedule_known = not schedule_on or ("schedule" in result and "error" not in schedule)
    scheduled = {
        entry["issue"]: schedule_wait_reasons(entry["reasons"])
        for entry in schedule.get("waiting") or ()
        if schedule_on and entry["repo"] == target.repo_id
    }

    warnings: list[str] = []
    for number, item in listed.items():
        if not is_strict_int(number):
            continue
        labels = set(worker._extract_label_names(item.get("labels")))
        reason = reasons.get(number, "")
        desired: str | None = None
        waits: list[str] = []
        if number in linked:
            desired = PR_OPEN_LABEL
        elif reason.startswith("waiting_on_dependencies:"):
            if gate_errors:
                continue  # a dependency could not be read: keep what is shown
            desired = WAITING_LABEL
            waits = [f"waiting_dependency:{d}" for d in reason.partition(":")[2].split(",")]
        elif scheduled.get(number):
            desired, waits = WAITING_LABEL, scheduled[number]
        elif not schedule_known and WAITING_LABEL in labels:
            continue  # without a plan it is unknown whether the Issue still waits
        warning = _publish_issue_label(
            target,
            number,
            labels,
            desired,
            waits,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )
        if warning:
            warnings.append(f"{target.repo_id}#{number}: {warning}")

    # No lane starts for a PR that only waits, so planning is what updates its label.
    for entry in (result.get("pr_care") or {}).get("skipped") or ():
        reason = str(entry.get("reason") or "")
        if entry.get("repo") == target.repo_id and reason.startswith("pr_waiting:"):
            warning = _show_pr_progress(
                entry["pr_number"],
                pr_wait_label(reason.partition(":")[2].split(",")),
                cwd=target.root,
                gh_repo=target.gh_repo,
            )
            if warning:
                warnings.append(f"{target.repo_id}#{entry['pr_number']}: {warning}")
    return warnings


def _publish_targets_progress(
    args: argparse.Namespace,
    config: WorkerConfig,
    targets: list[worker.WorkerTarget],
    result: dict[str, Any],
) -> None:
    """Update the labels of targets that are already resolved under the worker lock."""
    if args.dry_run:
        return
    reviewers = frozenset(config.trusted_reviewers) | frozenset(
        u.strip().lower() for u in (args.trusted_reviewer or []) if u.strip()
    )
    bots = DEFAULT_TRUSTED_REVIEW_BOTS | frozenset(config.trusted_bots)
    for target in targets:
        try:
            login = worker._fetch_authenticated_gh_login(
                target.root, hostname=target.repo_identity.partition("/")[0]
            )
            warnings = _publish_target_progress(
                target,
                args,
                result,
                schedule_on=config.schedule.mode == "on",
                trusted_bots=bots | ({login} if login else set()),
                trusted_reviewers=reviewers,
            )
        except Exception as error:  # a label is only a view: the next run repeats the update
            warnings = [f"{target.repo_id}: {error}"]
        for warning in warnings:
            print(f"warning: progress label: {warning}", file=sys.stderr)


def _publish_progress_labels(
    args: argparse.Namespace, catalog_path: Path | None, result: dict[str, Any]
) -> None:
    """Keep GitHub's lists showing where Issues and PRs stand. It never fails the worker run.

    Lanes are left out: their own launches and PR care label what they touch.
    """
    if args.dry_run or args.lane not in (None, UNPLANNED_LANE):
        return
    try:
        config = (
            read_worker_config(catalog_path) if catalog_path is not None else WorkerConfig()
        )
        lock_file = args.lock_file or (
            default_plane_lock_file(catalog_path)
            if catalog_path is not None and not args.targets
            else DEFAULT_LOCK_FILE
        )
        # Resolving targets resets clean clones, which a running worker may be reading.
        with worker._acquire_worker_lock(lock_file) as acquired:
            if not acquired:
                return
            targets, _ = worker.resolve_worker_targets(
                targets=args.targets or None,
                catalog_path=catalog_path,
                workspace=args.workspace,
                repo_ids=result.get("targets_checked") or args.repo_ids or None,
                clean_clone_cache=args.clean_clone_cache,
                base_branch=args.base,
            )
            _publish_targets_progress(args, config, targets, result)
    except Exception as error:  # a label is only a view: the next run repeats the update
        print(f"warning: progress labels not updated: {error}", file=sys.stderr)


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


from garden.cli_parser import build_parser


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

        class _UnreadableCriteria(Exception):
            pass

        def _require_criteria(issue: dict) -> dict:
            problem = issue_criteria_problem(
                repo_root(args.target),
                args.flow,
                str(issue.get("body") or ""),
                approval_branch=args.approval_branch,
                garden_dir=args.garden_dir,
                trigger=(args.trigger_event, args.trigger_action, args.trigger_label),
            )
            if problem is not None:
                raise _UnreadableCriteria(problem)
            return issue

        try:
            if issue_context is not None:
                _require_criteria(issue_context)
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
                issue_fetcher=lambda num, cwd: _require_criteria(
                    fetch_github_issue(num, cwd=cwd)
                ),
                issue_comments_fetcher=lambda num, cwd: fetch_github_issue_comments(num, cwd=cwd),
            )
        except _UnreadableCriteria as error:
            print(f"error: Issue の受け入れ条件を読み取れないため着手しません: {error}", file=sys.stderr)
            return 4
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
            if args.lesson_action == "issues":
                res = sync_lesson_issues(
                    args.target,
                    repo=args.repo,
                    garden_dir=args.garden_dir,
                    target_layer=args.target_layer,
                    min_occurrences=args.min_occurrences,
                    create=args.create,
                )
                if args.as_json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0
                for item in res["existing"]:
                    print(
                        f"existing {item['lesson_id']} state={item['state']} "
                        f"occurrences={item['occurrences']} {item['url']}"
                    )
                for item in res["issues"]:
                    ids = ",".join(item["lesson_ids"])
                    if item["url"]:
                        print(f"created {ids} {item['url']}")
                    else:
                        print(f"preview {ids}\n# {item['title']}\n{item['body']}")
                if not res["issues"]:
                    print("no new improvement Issues")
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
        except (ValueError, FileNotFoundError, RuntimeError) as error:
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
            worker_catalog = explicit_catalog if args.targets else args.catalog
            worker_cfg = read_worker_config(worker_catalog) if worker_catalog else WorkerConfig()
            worker_res = run_worker(
                targets=args.targets or None,
                catalog_path=worker_catalog,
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
                # A resident worker returns only when stopped, so it updates labels as it runs.
                refresh_labels=partial(_publish_targets_progress, args, worker_cfg),
            )
            if args.plan_only:
                _write_lane_outputs(worker_res)
        except (DefinitionError, GitError, ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        _publish_progress_labels(args, worker_catalog, worker_res)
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
