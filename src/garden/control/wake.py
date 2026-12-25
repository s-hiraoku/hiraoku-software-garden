"""Wake-up signal for the cloud worker (MVP-11 Step 4, cloud-worker design §6.2).

A wake only asks the Control Plane's `worker.yml` to run one more cycle now. It
carries no work item: the event type is fixed and no payload is sent, and the
worker never reads one. A forged or duplicated wake therefore costs at most one
extra run; it can never make the worker start an Issue it would not start on a
scheduled run.
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
from typing import Any

from garden.core.git_utils import GitError, list_remotes, repo_root
from garden.control.issues import parse_github_owner_repo

WAKE_EVENT_TYPE = "garden-wake"


def wake_event_type(loop: str | None = None) -> str:
    """The event that starts one operation loop; without a name, the ordinary worker run."""
    return WAKE_EVENT_TYPE if loop is None else f"{WAKE_EVENT_TYPE}-{loop}"


def resolve_wake_repository(hub_root: Path, repository: str | None) -> tuple[str, str]:
    """Return `(owner, repo)` of the Control Plane to wake (explicit slug or its `origin` remote)."""
    if repository:
        parsed = parse_github_owner_repo(repository)
        if parsed is None:
            raise ValueError(f"--repository must be a GitHub owner/repo or URL, got {repository!r}")
        return parsed
    try:
        remotes = list_remotes(repo_root(hub_root))
    except GitError as error:
        raise ValueError(f"cannot read Control Plane remotes in {hub_root}: {error}") from error
    origin = remotes.get("origin")
    parsed = parse_github_owner_repo(origin)
    if parsed is None:
        raise ValueError(
            "Control Plane has no GitHub 'origin' remote; pass --repository owner/repo"
        )
    return parsed


def send_wake(
    hub_root: Path,
    *,
    repository: str | None = None,
    dry_run: bool = False,
    loop: str | None = None,
) -> dict[str, Any]:
    event_type = wake_event_type(loop)
    owner, repo = resolve_wake_repository(hub_root, repository)
    endpoint = f"repos/{owner}/{repo}/dispatches"
    result: dict[str, Any] = {
        "repository": f"{owner}/{repo}",
        "event_type": event_type,
        "dry_run": dry_run,
        "sent": False,
    }
    if dry_run:
        return result
    try:
        proc = subprocess.run(
            ["gh", "api", "-X", "POST", endpoint, "-f", f"event_type={event_type}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"gh api {endpoint} failed: {error}") from error
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh api {endpoint} exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    result["sent"] = True
    return result


# --- Sender side: a target repository wakes the worker on Issue and PR changes ---

WAKE_SENDER_WORKFLOW_PATH = ".github/workflows/garden-wake.yml"
WAKE_TOKEN_SECRET = "GARDEN_WAKE_TOKEN"
# `pr_watch` matches both names to leave the sender's own check out of the PR verdict.
WAKE_SENDER_WORKFLOW_NAME = "Garden Wake"
WAKE_SENDER_JOB_NAME = "wake"
CONTROL_PLANE_VARIABLE = "GARDEN_CONTROL_PLANE"
WORKER_BRANCH_PREFIX = "garden/"
WAKE_READY_LABEL = "garden:ready"
_WORKFLOW_NAME_RE = re.compile(r"^name:\s*(?P<value>.+?)\s*$")


def _plain_workflow_name(raw: str) -> str | None:
    value = raw.split(" #", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    value = value.strip()
    return value or None


def discover_ci_workflow_names(target_root: Path) -> list[str]:
    """Top-level `name:` of each workflow under `.github/workflows/`, sorted (the sender itself excluded)."""
    wf_dir = target_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    names: set[str] = set()
    for path in sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))):
        if path.relative_to(target_root).as_posix() == WAKE_SENDER_WORKFLOW_PATH:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _WORKFLOW_NAME_RE.match(line)
            if match:
                name = _plain_workflow_name(match.group("value"))
                if name:
                    names.add(name)
                break
    return sorted(names)


def _validate_workflow_name(name: str) -> str:
    clean = name.strip()
    if not clean or any(ch in clean for ch in "\r\n\0"):
        raise ValueError(f"invalid CI workflow name: {name!r}")
    if clean.startswith("$") or "${{" in clean:
        raise ValueError(f"CI workflow name must not contain expressions: {name!r}")
    return clean


def _yaml_single_quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_wake_sender_workflow(
    *,
    control_plane: str | None,
    ci_workflows: list[str],
    loops: tuple[str, str] | None = None,
) -> str:
    """Render the deterministic sender workflow for a target repository.

    The decision to wake is made only from GitHub event fields: `garden:ready` was put on
    an open Issue, or a PR whose head branch is the worker's (`garden/…`, same repository)
    was opened, reopened, merged or closed, got a review, or finished one of the listed CI
    workflows. A merge or close can free Issues that were waiting for that PR. It sends the
    fixed `garden-wake` event with no payload; the worker decides what to do from GitHub's
    current state.

    `control_plane=None` reads the Control Plane from the repository variable
    `GARDEN_CONTROL_PLANE` instead of writing it into the file (for public targets
    that should not name a private Control Plane); the value is checked as owner/repo.

    `loops` names the operation loops `(implement, PR care)` of this target. A ready Issue then
    wakes the first, a PR event the second, and a merged or closed PR both: it can free waiting
    Issues and put other PRs in conflict.
    """
    if control_plane is None:
        cp_env = f"${{{{ vars.{CONTROL_PLANE_VARIABLE} }}}}"
        cp_label = f"the Control Plane (vars.{CONTROL_PLANE_VARIABLE})"
    else:
        parsed = parse_github_owner_repo(control_plane)
        if parsed is None:
            raise ValueError(f"control plane must be a GitHub owner/repo, got {control_plane!r}")
        cp_env = f"{parsed[0]}/{parsed[1]}"
        cp_label = cp_env
    names = sorted({_validate_workflow_name(n) for n in ci_workflows})
    if loops is None:
        group = "garden-wake"
        event_env: list[str] = []
        send = [f'          gh api -X POST "repos/$CONTROL_PLANE/dispatches" -f event_type={WAKE_EVENT_TYPE}']
    else:
        implement, pr_care = (wake_event_type(name) for name in loops)
        both = implement if implement == pr_care else f"{implement} {pr_care}"
        event_types = (
            f"${{{{ github.event_name == 'issues' && '{implement}'"
            f" || github.event.action == 'closed' && '{both}' || '{pr_care}' }}}}"
        )
        # A wake for one loop must not cancel a wake for the other.
        group = f"garden-wake-{event_types}"
        event_env = [f"          EVENT_TYPES: {event_types}"]
        send = [
            "          failed=0",
            "          for event_type in $EVENT_TYPES; do",
            '            gh api -X POST "repos/$CONTROL_PLANE/dispatches" -f "event_type=$event_type" || failed=1',
            "          done",
            '          exit "$failed"',
        ]
    lines = [
        f"name: {WAKE_SENDER_WORKFLOW_NAME}",
        "",
        "# Generated by `garden hub wake-workflow`. Wakes the Control Plane's cloud worker",
        f"# when an Issue gets {WAKE_READY_LABEL} or one of the worker's own PRs changes, so new work",
        "# and PR care start without waiting for the schedule.",
        "# Only event fields decide whether to wake; the fixed 'garden-wake' event carries",
        "# no payload, and the worker re-reads GitHub's current state (cloud-worker design §6.2).",
        "on:",
        "  issues:",
        "    types: [labeled]",
        "  pull_request:",
        "    types: [opened, reopened, closed]",
        "  pull_request_review:",
        "    types: [submitted]",
    ]
    if names:
        lines += [
            "  workflow_run:",
            "    workflows:",
            *[f"      - {_yaml_single_quoted(n)}" for n in names],
            "    types: [completed]",
        ]
    lines += [
        "",
        "permissions: {}",
        "",
        "jobs:",
        f"  {WAKE_SENDER_JOB_NAME}:",
        f"    # Open Issues that just got {WAKE_READY_LABEL}, and worker PRs only: head branch",
        "    # garden/... in this repository (never a fork).",
        "    if: >-",
        "      (github.event_name == 'issues'",
        f"      && github.event.label.name == '{WAKE_READY_LABEL}'",
        "      && github.event.issue.state == 'open')",
        "      || (github.event_name == 'workflow_run'",
        f"      && startsWith(github.event.workflow_run.head_branch, '{WORKER_BRANCH_PREFIX}')",
        "      && github.event.workflow_run.head_repository.full_name == github.repository)",
        "      || (startsWith(github.event_name, 'pull_request')",
        f"      && startsWith(github.event.pull_request.head.ref, '{WORKER_BRANCH_PREFIX}')",
        "      && github.event.pull_request.head.repo.full_name == github.repository)",
        "    # Job level: a skipped run (other PRs or labels) must not cancel a wake in progress.",
        "    concurrency:",
        f"      group: {group}",
        "      cancel-in-progress: true",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 5",
        "    steps:",
        f"      - name: Send {WAKE_EVENT_TYPE} to {cp_label}",
        "        env:",
        f"          GH_TOKEN: ${{{{ secrets.{WAKE_TOKEN_SECRET} }}}}",
        f"          CONTROL_PLANE: {cp_env}",
        *event_env,
        "        run: |",
        '          if [ -z "$GH_TOKEN" ] || [ -z "$CONTROL_PLANE" ]; then',
        f'            echo "::warning::{WAKE_TOKEN_SECRET} or the Control Plane is not set; the worker will pick this up on its schedule"',
        "            exit 0",
        "          fi",
        "          if ! [[ \"$CONTROL_PLANE\" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]]; then",
        '            echo "::error::Control Plane must be owner/repo"',
        "            exit 1",
        "          fi",
        *send,
        "",
    ]
    return "\n".join(lines)


def write_wake_sender_workflow(
    target_root: Path,
    *,
    control_plane: str | None,
    ci_workflows: list[str] | None = None,
    force: bool = False,
    loops: tuple[str, str] | None = None,
) -> dict[str, Any]:
    target_root = target_root.resolve()
    if not target_root.is_dir():
        raise ValueError(f"target directory not found: {target_root}")
    names = list(ci_workflows) if ci_workflows else discover_ci_workflow_names(target_root)
    content = render_wake_sender_workflow(
        control_plane=control_plane, ci_workflows=names, loops=loops
    )
    wakes = {} if loops is None else {"loops": list(loops)}
    path = target_root / WAKE_SENDER_WORKFLOW_PATH
    if path.exists() and not force:
        if path.read_text(encoding="utf-8") == content:
            return {
                "control_plane": control_plane,
                "ci_workflows": sorted(set(names)),
                "created_files": [],
                "unchanged_files": [WAKE_SENDER_WORKFLOW_PATH],
                "secret": WAKE_TOKEN_SECRET,
                **wakes,
            }
        raise ValueError(f"{WAKE_SENDER_WORKFLOW_PATH} already exists; pass --force to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {
        "control_plane": control_plane,
        "ci_workflows": sorted({_validate_workflow_name(n) for n in names}),
        "created_files": [WAKE_SENDER_WORKFLOW_PATH],
        "secret": WAKE_TOKEN_SECRET,
        **wakes,
    }
