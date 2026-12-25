"""Collect the inputs of the worker execution plan from GitHub (worker-schedule design §4.1).

Read-only: every call is a GET. The plan itself is built by the pure functions in
`garden.control.schedule`. A lookup that fails makes the Issue wait; it never means "no dependency"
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

from garden.core.fs_utils import is_strict_int
from garden.control.planner import parse_work_marker
from garden.control.pr_watch import _run_gh
from garden.control.schedule import (
    IssueRef,
    OpenPullRequest,
    ScheduleCandidate,
    ScheduleSettings,
    build_schedule,
)
from garden.control.schedule_analysis import IssueText
from garden.control.wake import WORKER_BRANCH_PREFIX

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
                files=fetch_pr_files(target, number),
                by_worker=True,
                issues=tuple(
                    IssueRef(target.repo_id, int(closed))
                    for closed in _CLOSES_RE.findall(str(pr.get("body") or ""))
                ),
            )
        )
    return tuple(prs)


def fetch_pr_files(target: _Target, pr_number: int) -> tuple[str, ...] | None:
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


@dataclass(frozen=True)
class PlanInputs:
    """What the plan is built from, as read from GitHub for one run."""

    items: tuple[ScheduleItem, ...]
    dependencies: Mapping[IssueRef, frozenset[IssueRef]]
    completed: Mapping[IssueRef, bool]
    unreadable: frozenset[IssueRef]
    open_prs: tuple[OpenPullRequest, ...]


@dataclass(frozen=True)
class IssueScope:
    """What an agent expects of one Issue (§4.2). `paths` is None when the scope is unknown."""

    paths: tuple[str, ...] | None = None
    depends_on: tuple[int, ...] = ()  # Issues of the same repository
    digest: str | None = None  # `IssueText.digest` of the text it was estimated from


def item_ref(item: ScheduleItem) -> IssueRef:
    return IssueRef(item.target.repo_id, item.candidate.number)


def collect_plan_inputs(
    items: Sequence[ScheduleItem],
    *,
    garden_ids: Mapping[str, str],
    unresolved_work_dependencies: Mapping[str, set[int]],
) -> PlanInputs:
    """Read the candidates' dependencies and the open worker PRs of their gardens.

    `unresolved_work_dependencies` holds, per garden, the `garden:work` dependencies the
    worker already found unmet. Raises `ScheduleInputError` when open PRs cannot be listed.
    """
    dependencies: dict[IssueRef, frozenset[IssueRef]] = {}
    completed: dict[IssueRef, bool] = {}
    unreadable: set[IssueRef] = set()
    for item in items:
        repo = item.target.repo_id
        unresolved = unresolved_work_dependencies.get(repo, set())
        found = {
            IssueRef(repo, number): number not in unresolved for number in work_dependencies(item)
        }
        try:
            linked = fetch_issue_dependencies(
                item.target, item.candidate.number, garden_ids=garden_ids
            )
        except ScheduleInputError:
            unreadable.add(item_ref(item))
            linked = {}
        for dep, done in [*found.items(), *linked.items()]:
            completed[dep] = completed.get(dep, True) and done
        dependencies[item_ref(item)] = frozenset(found.keys() | linked.keys())

    targets = {item.target.repo_id: item.target for item in items}
    open_prs = [pr for _, target in sorted(targets.items()) for pr in fetch_open_worker_prs(target)]
    return PlanInputs(
        tuple(items), dependencies, completed, frozenset(unreadable), tuple(open_prs)
    )


def existing_issues(target: _Target, numbers: Collection[int]) -> set[int]:
    """The `numbers` that are Issues of `target`; one that cannot be read counts as existing."""
    found: set[int] = set()
    for number in numbers:
        try:
            if "pull_request" not in _get_issue(target, number):
                found.add(number)
        except ScheduleInputError as error:
            if "HTTP 404" not in str(error) and "HTTP 410" not in str(error):
                found.add(number)
    return found


def _reaches(start: IssueRef, goal: IssueRef, edges: Mapping[IssueRef, set[IssueRef]]) -> bool:
    seen: set[IssueRef] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(edges.get(node, ()))
    return False


def _add_estimated_dependencies(
    inputs: PlanInputs, scopes: Mapping[IssueRef, IssueScope]
) -> tuple[dict[IssueRef, tuple[int, ...]], dict[IssueRef, set[IssueRef]], dict[IssueRef, bool], list[str]]:
    """Add the agent's dependencies to the ones people set, which always stay.

    An estimate that would close a cycle is left out: it may delay an Issue, not block it for good.
    Returns the estimates used, all edges, the completion states and the warnings.
    """
    edges = {ref: set(deps) for ref, deps in inputs.dependencies.items()}
    completed = dict(inputs.completed)
    used: dict[IssueRef, tuple[int, ...]] = {}
    warnings: list[str] = []
    for item in sorted(inputs.items, key=item_ref):
        ref = item_ref(item)
        kept: list[int] = []
        for number in scopes.get(ref, IssueScope()).depends_on:
            dep = IssueRef(ref.repo, number)
            if dep not in edges[ref] and _reaches(dep, ref, edges):
                warnings.append(f"estimated_dependency_ignored:{ref.repo}#{ref.number}:#{number}")
                continue
            kept.append(number)
            edges[ref].add(dep)
            if dep not in completed and dep not in inputs.dependencies:
                try:
                    completed[dep] = _is_completed(_get_issue(item.target, number))
                except ScheduleInputError:
                    completed[dep] = False
        used[ref] = tuple(kept)
    return used, edges, completed, warnings


def new_plan_id(now: float) -> str:
    created = datetime.fromtimestamp(now, tz=timezone.utc)
    return f"{created:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def plan_worker_run(
    inputs: PlanInputs,
    *,
    remaining_runs: int | None,
    settings: ScheduleSettings,
    mode: str,
    now: float,
    scopes: Mapping[IssueRef, IssueScope] | None = None,
    pr_care_repos: Collection[str] = (),
    allowed_paths: Mapping[str, Sequence[str]] | None = None,
    deferred: Collection[IssueRef] = (),
) -> dict[str, Any]:
    """Return the plan as stored in `schedule.plan`."""
    scopes = scopes or {}
    estimated, edges, completed, warnings = _add_estimated_dependencies(inputs, scopes)
    candidates = [
        _schedule_candidate(
            item, edges[item_ref(item)], scopes.get(item_ref(item), IssueScope()).paths
        )
        for item in inputs.items
    ]
    plan = build_schedule(
        candidates,
        completed_dependencies=completed,
        open_prs=inputs.open_prs,
        remaining_runs=remaining_runs,
        settings=settings,
        pr_care_repos=pr_care_repos,
        allowed_paths=allowed_paths,
        deferred=deferred,
        unreadable_dependencies=inputs.unreadable,
    )
    planned = plan.to_dict()
    planned["warnings"] = sorted({*planned["warnings"], *warnings})
    created = datetime.fromtimestamp(now, tz=timezone.utc)
    return {
        "plan_id": new_plan_id(now),
        "created_at": f"{created:%Y-%m-%dT%H:%M:%SZ}",
        "mode": mode,
        **planned,
        # What each lane checks again right before a launch (§7.3).
        "scopes": [
            {
                "repo": lane.repo,
                "issue": number,
                "paths": list(scope.paths) if scope.paths else None,
                "depends_on": list(estimated[IssueRef(lane.repo, number)]),
                "digest": scope.digest,
            }
            for lane in plan.lanes
            for number in lane.issues
            for scope in [scopes.get(IssueRef(lane.repo, number), IssueScope())]
        ],
        "after_merge": _startable_after_merge(
            candidates, completed, inputs.unreadable, inputs.open_prs, settings
        ),
    }


def planned_scope(plan: Mapping[str, Any], ref: IssueRef) -> IssueScope:
    """The scope a stored plan assumed for `ref`; unknown when the plan does not say."""
    for entry in plan.get("scopes") or ():
        if entry.get("repo") == ref.repo and entry.get("issue") == ref.number:
            paths = entry.get("paths")
            return IssueScope(
                tuple(paths) if paths else None,
                tuple(entry.get("depends_on") or ()),
                entry.get("digest"),
            )
    return IssueScope()


def work_dependencies(item: ScheduleItem) -> tuple[int, ...]:
    return tuple((item.candidate.work_marker or {}).get("depends_on", ()))


def _schedule_candidate(
    item: ScheduleItem, depends_on: Collection[IssueRef], paths: tuple[str, ...] | None
) -> ScheduleCandidate:
    return ScheduleCandidate(
        ref=item_ref(item),
        created_at=item.candidate.created_at,
        priority_rank=item.candidate.priority_rank,
        depends_on=tuple(sorted(depends_on)),
        paths=paths,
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
    item: ScheduleItem,
    *,
    garden_ids: Mapping[str, str],
    settings: ScheduleSettings,
    scope: IssueScope = IssueScope(),
) -> tuple[str, ...]:
    """Read one planned Issue's dependencies and the garden's worker PRs again (§7.3).

    Returns why it must wait after all; empty when it may start. Raises `ScheduleInputError`
    when a lookup fails.
    """
    target = item.target
    completed = fetch_issue_dependencies(target, item.candidate.number, garden_ids=garden_ids)
    issue = _get_issue(target, item.candidate.number)
    body = str(issue.get("body") or "")
    text = IssueText(item.candidate.number, str(issue.get("title") or ""), body)
    if scope.digest is not None and scope.digest != text.digest:
        # The estimate describes the old text, so it cannot rule out an overlap any more.
        return ("issue_changed",)
    # The marker may have gained dependencies since the candidates were collected.
    marker = parse_work_marker(body)
    for number in {*(marker or {}).get("depends_on", ()), *scope.depends_on}:
        dep = IssueRef(target.repo_id, number)
        completed[dep] = completed.get(dep, True) and _is_completed(_get_issue(target, number))
    plan = build_schedule(
        [_schedule_candidate(item, completed.keys(), scope.paths)],
        completed_dependencies=completed,
        open_prs=fetch_open_worker_prs(target),
        settings=settings,
    )
    return plan.waiting[0].reasons if plan.waiting else ()
