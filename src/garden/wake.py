"""Wake-up signal for the cloud worker (MVP-11 Step 4, cloud-worker design §6.2).

A wake only asks the Control Plane's `worker.yml` to run one more cycle now. It
carries no work item: the event type is fixed and no payload is sent, and the
worker never reads one. A forged or duplicated wake therefore costs at most one
extra run; it can never make the worker start an Issue it would not start on a
scheduled run.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

from garden.git_utils import GitError, list_remotes, repo_root
from garden.issues import parse_github_owner_repo

WAKE_EVENT_TYPE = "garden-wake"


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


def send_wake(hub_root: Path, *, repository: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    owner, repo = resolve_wake_repository(hub_root, repository)
    endpoint = f"repos/{owner}/{repo}/dispatches"
    result: dict[str, Any] = {
        "repository": f"{owner}/{repo}",
        "event_type": WAKE_EVENT_TYPE,
        "dry_run": dry_run,
        "sent": False,
    }
    if dry_run:
        return result
    try:
        proc = subprocess.run(
            ["gh", "api", "-X", "POST", endpoint, "-f", f"event_type={WAKE_EVENT_TYPE}"],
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
