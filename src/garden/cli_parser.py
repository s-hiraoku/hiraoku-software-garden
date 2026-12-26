"""Argparse CLI parser definitions for Software Garden (`garden` command)."""

from __future__ import annotations

import argparse
from pathlib import Path

from garden import __version__
from garden.core.definition import MODE_RANK
from garden.core.feedback import VALID_CATEGORIES, VALID_STATUSES
from garden.core.harness_setup import GUIDE_ADAPTERS, PSTACK_SYNC_ADAPTERS
from garden.control.hub import VALID_REPO_MODES
from garden.control.loops import LOOP_SCHEDULERS
from garden.core.lessons import (
    DEFAULT_MIN_OCCURRENCES,
    VALID_LESSON_STATUSES,
    VALID_TARGET_LAYERS,
)
from garden.control.pr_watch import DEFAULT_TRUSTED_REVIEW_BOTS
from garden.control.worker import (
    DEFAULT_LOCK_FILE,
    DEFAULT_PAUSED_LABEL,
    DEFAULT_PRIORITY_LABEL,
    DEFAULT_READY_LABEL,
)


def _default_nursery_home() -> Path:
    return Path(__file__).resolve().parents[2]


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

    lesson_iss = lesson_sub.add_parser(
        "issues", help="draft or create improvement Issues from promotion candidates"
    )
    lesson_iss.add_argument("--repo", required=True, help="destination GitHub owner/repo")
    lesson_iss.add_argument("--target", type=Path, default=Path.cwd())
    lesson_iss.add_argument("--garden-dir", type=Path, default=None)
    lesson_iss.add_argument("--target-layer", choices=VALID_TARGET_LAYERS, default="garden")
    lesson_iss.add_argument("--min-occurrences", type=int, default=DEFAULT_MIN_OCCURRENCES)
    lesson_iss.add_argument(
        "--create", action="store_true", help="create the Issues (default: preview only)"
    )
    lesson_iss.add_argument("--json", action="store_true", dest="as_json")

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


