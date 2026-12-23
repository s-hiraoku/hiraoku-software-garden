"""Collect the inputs of the worker execution plan from GitHub (worker-schedule design §4.1).

Read-only: every call is a GET. The plan itself is built by the pure functions in
`garden.schedule`. A lookup that fails makes the Issue wait; it never means "no dependency"
or "no overlap".
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import re
from typing import Any, Protocol
import uuid

from garden.fs_utils import is_strict_int
from garden.planner import parse_work_marker
from garden.pr_watch import _run_gh
from garden.schedule import (
    IssueRef,
    OpenPullRequest,
    ScheduleCandidate,
    ScheduleSettings,
    build_schedule,
)
from garden.wake import WORKER_BRANCH_PREFIX

NEEDS_HUMAN_LABEL = "garden:needs-human"
# The worker's own PR bodies start with this line (`publish.reflect_run`).
_CLOSES_RE = re.compile(r"\ACloses #(\d+)\b")
# GitHub lists at most this many files of one PR; beyond it the list is incomplete.
_MAX_LISTED_PR_FILES = 3000


class ScheduleInputError(RuntimeError):
    """A GitHub lookup needed for the plan failed."""


class _Target(Protocol):
    repo_id: str
    root: Any
    repo_identity: str


class _Candidate(Protocol):
    number: int
    created_at: str
    priority_rank: int
    work_marker: dict[str, Any] | None


@dataclass(frozen=True)
class ScheduleItem:
    target: _Target
    candidate: _Candidate


def _get(target: _Target, path: str, *flags: str) -> Any:
    """GET `repos/{owner}/{repo}/{path}` and return the parsed JSON."""
    parts = target.repo_identity.split("/")
    if len(parts) != 3 or not all(parts):
        raise ScheduleInputError(f"unparseable repo identity: {target.repo_identity}")
    host, owner, repo = parts
    endpoint = f"repos/{owner}/{repo}/{path}"
    try:
        proc = _run_gh(["api", endpoint, "--hostname", host, *flags], cwd=target.root, timeout=60)
    except RuntimeError as error:
        raise ScheduleInputError(str(error)) from error
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "gh api failed"
        raise ScheduleInputError(f"{endpoint}: {detail}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise ScheduleInputError(f"{endpoint}: invalid JSON: {error}") from error


def _get_list(target: _Target, path: str) -> list[dict[str, Any]]:
    """GET every page of a REST list endpoint."""
    pages = _get(target, path, "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ScheduleInputError(f"{path}: expected pages of lists")
    entries = [entry for page in pages for entry in page]
    if not all(isinstance(entry, dict) for entry in entries):
        raise ScheduleInputError(f"{path}: expected a list of objects")
    return entries


def _get_issue(target: _Target, number: int) -> dict[str, Any]:
    issue = _get(target, f"issues/{number}")
    if not isinstance(issue, dict):
        raise ScheduleInputError(f"issues/{number}: expected an object")
    return issue


def _is_completed(issue: Mapping[str, Any]) -> bool:
    labels = {
        str(label.get("name") if isinstance(label, dict) else label)
        for label in issue.get("labels") or []
    }
    return (
        str(issue.get("state") or "").lower() == "closed"
        and str(issue.get("state_reason") or "").lower() == "completed"
        and NEEDS_HUMAN_LABEL not in labels
    )


def fetch_issue_dependencies(
    target: _Target, issue_number: int, *, garden_ids: Mapping[str, str]
) -> dict[IssueRef, bool]:
    """Return the Issue's "blocked by" Issues and whether each is closed as completed.

    `garden_ids` maps `host/owner/repo` to the garden ID.
    """
    host = target.repo_identity.split("/")[0]
    found: dict[IssueRef, bool] = {}
    for issue in _get_list(target, f"issues/{issue_number}/dependencies/blocked_by?per_page=100"):
        number = issue.get("number")
        _, sep, slug = str(issue.get("repository_url") or "").partition("/repos/")
        if not is_strict_int(number) or not sep or slug.count("/") != 1:
            raise ScheduleInputError(f"issue #{issue_number}: unreadable dependency entry")
        slug = slug.lower()
        repo = garden_ids.get(f"{host.lower()}/{slug}", slug)
        found[IssueRef(repo, number)] = _is_completed(issue)
    return found


def fetch_open_worker_prs(target: _Target) -> tuple[OpenPullRequest, ...]:
    """Return the worker's own open PRs (branch `garden/...` in this repository) with their files.

    PRs from people and other bots never hold an Issue back (§5.1), so they are left out.
    """
    slug = target.repo_identity.partition("/")[2].lower()
    prs: list[OpenPullRequest] = []
    for pr in _get_list(target, "pulls?state=open&per_page=100"):
        number = pr.get("number")
        head = pr.get("head")
        if not is_strict_int(number) or not isinstance(head, dict):
            raise ScheduleInputError("unreadable open PR entry")
        head_repo = head.get("repo")  # null when the fork was deleted
        head_slug = head_repo.get("full_name") if isinstance(head_repo, dict) else None
        if (
            not str(head.get("ref") or "").startswith(WORKER_BRANCH_PREFIX)
            or str(head_slug or "").lower() != slug
        ):
            continue
        prs.append(
            OpenPullRequest(
                repo=target.repo_id,
                number=number,
                files=_fetch_pr_files(target, number),
                by_worker=True,
                issues=tuple(
                    IssueRef(target.repo_id, int(closed))
                    for closed in _CLOSES_RE.findall(str(pr.get("body") or ""))
                ),
            )
        )
    return tuple(prs)


def _fetch_pr_files(target: _Target, pr_number: int) -> tuple[str, ...] | None:
    """Changed files, both names of a rename; None (overlaps everything) when unreadable."""
    try:
        entries = _get_list(target, f"pulls/{pr_number}/files?per_page=100")
    except ScheduleInputError:
        return None
    if len(entries) >= _MAX_LISTED_PR_FILES:
        return None
    names = {
        name
        for entry in entries
        for name in (entry.get("filename"), entry.get("previous_filename"))
        if isinstance(name, str) and name
    }
    return tuple(sorted(names))


def plan_worker_run(
    items: Sequence[ScheduleItem],
    *,
    garden_ids: Mapping[str, str],
    unresolved_work_dependencies: Mapping[str, set[int]],
    remaining_runs: int | None,
    settings: ScheduleSettings,
    mode: str,
    now: float,
) -> dict[str, Any]:
    """Collect dependencies and open worker PRs, and return the plan as stored in `schedule.plan`.

    `unresolved_work_dependencies` holds, per garden, the `garden:work` dependencies the
    worker already found unmet. Raises `ScheduleInputError` when open PRs cannot be listed.
    """
    candidates: list[ScheduleCandidate] = []
    completed: dict[IssueRef, bool] = {}
    unreadable: set[IssueRef] = set()
    for item in items:
        repo = item.target.repo_id
        unresolved = unresolved_work_dependencies.get(repo, set())
        found = {
            IssueRef(repo, number): number not in unresolved for number in _work_dependencies(item)
        }
        try:
            linked = fetch_issue_dependencies(
                item.target, item.candidate.number, garden_ids=garden_ids
            )
        except ScheduleInputError:
            unreadable.add(IssueRef(repo, item.candidate.number))
            linked = {}
        for dep, done in [*found.items(), *linked.items()]:
            completed[dep] = completed.get(dep, True) and done
        candidates.append(_schedule_candidate(item, found.keys() | linked.keys()))

    targets = {item.target.repo_id: item.target for item in items}
    open_prs = [pr for _, target in sorted(targets.items()) for pr in fetch_open_worker_prs(target)]
    plan = build_schedule(
        candidates,
        completed_dependencies=completed,
        open_prs=open_prs,
        remaining_runs=remaining_runs,
        settings=settings,
        unreadable_dependencies=unreadable,
    )
    created = datetime.fromtimestamp(now, tz=timezone.utc)
    return {
        "plan_id": f"{created:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}",
        "created_at": f"{created:%Y-%m-%dT%H:%M:%SZ}",
        "mode": mode,
        **plan.to_dict(),
        "after_merge": _startable_after_merge(
            candidates, completed, unreadable, open_prs, settings
        ),
    }


def _work_dependencies(item: ScheduleItem) -> tuple[int, ...]:
    return tuple((item.candidate.work_marker or {}).get("depends_on", ()))


def _schedule_candidate(item: ScheduleItem, depends_on: Collection[IssueRef]) -> ScheduleCandidate:
    return ScheduleCandidate(
        ref=IssueRef(item.target.repo_id, item.candidate.number),
        created_at=item.candidate.created_at,
        priority_rank=item.candidate.priority_rank,
        depends_on=tuple(sorted(depends_on)),
    )


def _startable_after_merge(
    candidates: Sequence[ScheduleCandidate],
    completed: Mapping[IssueRef, bool],
    unreadable: Collection[IssueRef],
    open_prs: Sequence[OpenPullRequest],
    settings: ScheduleSettings,
) -> list[dict[str, Any]]:
    """For each worker PR, the waiting Issues that merging it alone would let start.

    The per-run and per-day limits are left out: they pass by themselves, a merge does not.
    """
    unlimited = replace(settings, max_issues_per_run=max(len(candidates), 1))

    def _startable(prs: Sequence[OpenPullRequest], done: Mapping[IssueRef, bool]) -> set[IssueRef]:
        plan = build_schedule(
            candidates,
            completed_dependencies=done,
            open_prs=prs,
            settings=unlimited,
            unreadable_dependencies=unreadable,
        )
        return {IssueRef(lane.repo, number) for lane in plan.lanes for number in lane.issues}

    now_startable = _startable(open_prs, completed)
    result: list[dict[str, Any]] = []
    for pr in open_prs:
        others = [other for other in open_prs if other is not pr]
        done = {**completed, **dict.fromkeys(pr.issues, True)}
        gained = sorted(_startable(others, done) - now_startable)
        if gained:
            result.append(
                {
                    "repo": pr.repo,
                    "pr": pr.number,
                    "issues": [{"repo": ref.repo, "issue": ref.number} for ref in gained],
                }
            )
    return result


def recheck_before_launch(
    item: ScheduleItem, *, garden_ids: Mapping[str, str], settings: ScheduleSettings
) -> tuple[str, ...]:
    """Read one planned Issue's dependencies and the garden's worker PRs again (§7.3).

    Returns why it must wait after all; empty when it may start. Raises `ScheduleInputError`
    when a lookup fails.
    """
    target = item.target
    completed = fetch_issue_dependencies(target, item.candidate.number, garden_ids=garden_ids)
    # The marker may have gained dependencies since the candidates were collected.
    marker = parse_work_marker(str(_get_issue(target, item.candidate.number).get("body") or ""))
    for number in (marker or {}).get("depends_on", ()):
        issue = _get_issue(target, number)
        dep = IssueRef(target.repo_id, number)
        completed[dep] = completed.get(dep, True) and _is_completed(issue)
    plan = build_schedule(
        [_schedule_candidate(item, completed.keys())],
        completed_dependencies=completed,
        open_prs=fetch_open_worker_prs(target),
        settings=settings,
    )
    return plan.waiting[0].reasons if plan.waiting else ()
