"""Collect the inputs of the worker execution plan from GitHub (worker-schedule design §4.1).

Every call is a GET, except the marker comment of a parallel launch. The plan itself is built by
the pure functions in `garden.control.schedule`. A lookup that fails makes the Issue wait; it never means "no dependency"
or "no overlap".
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Protocol
from urllib.parse import quote
import uuid

from garden.core.fs_utils import is_strict_int
from garden.control.planner import parse_work_marker
from garden.control.pr_watch import _run_gh
from garden.control.report import _fetch_github_issue_comments_checked
from garden.control.schedule import (
    IssueRef,
    OpenPullRequest,
    ScheduleCandidate,
    ScheduleSettings,
    build_schedule,
    path_contains,
    paths_overlap,
)
from garden.control.schedule_analysis import (
    FileChange,
    IssueText,
    independence_reasons,
    is_splittable,
)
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
                head_sha=str(head.get("sha") or ""),
                base_sha=str((pr.get("base") or {}).get("sha") or ""),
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
    # Per path, the definitions or sections to be edited, and the names relied on (§5.6).
    regions: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    uses: tuple[str, ...] = ()
    base_sha: str = ""  # the commit the estimate was made from
    peers: bool = False  # the plan works on another Issue of the same repository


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
    region_checks = collect_region_checks(inputs, scopes, settings.overlap_ignore)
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
        settings=settings,
        pr_care_repos=pr_care_repos,
        allowed_paths=allowed_paths,
        deferred=deferred,
        unreadable_dependencies=inputs.unreadable,
        independent=independent_pairs(region_checks),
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
                "regions": {path: list(units) for path, units in scope.regions.items()},
                "uses": list(scope.uses),
                "base_sha": scope.base_sha,
            }
            for lane in plan.lanes
            for number in lane.issues
            for scope in [scopes.get(IssueRef(lane.repo, number), IssueScope())]
        ],
        "after_merge": _startable_after_merge(
            candidates,
            completed,
            inputs.unreadable,
            inputs.open_prs,
            settings,
            independent_pairs(region_checks),
        ),
        # Why each shared file did or did not let an Issue start next to a PR, and at which versions.
        "region_checks": region_checks,
    }


def independent_pairs(checks: Sequence[Mapping[str, Any]]) -> set[tuple[IssueRef, int]]:
    return {
        (IssueRef(check["repo"], check["issue"]), check["pr"])
        for check in checks
        if check["independent"]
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
                {p: tuple(u) for p, u in (entry.get("regions") or {}).items()},
                tuple(entry.get("uses") or ()),
                str(entry.get("base_sha") or ""),
                any(
                    number != ref.number
                    for lane in plan.get("lanes") or ()
                    if lane["repo"] == ref.repo
                    for number in lane["issues"]
                ),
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
    independent: Collection[tuple[IssueRef, int]] = (),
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
            independent=independent,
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
    when a lookup fails. An Issue that may start next to another PR is marked first (§7.7).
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
    prs = fetch_open_worker_prs(target)
    # The PR may have moved since the plan, so its diff is compared again.
    independent = {
        (item_ref(item), pr.number)
        for pr in prs
        if scope.paths
        and shared_files(scope.paths, pr.files or (), settings.overlap_ignore)
        and check_regions(
            target,
            pr,
            paths=scope.paths,
            regions=scope.regions,
            uses=scope.uses,
            planned_sha=scope.base_sha,
            ignore=settings.overlap_ignore,
        )["independent"]
    }
    plan = build_schedule(
        [_schedule_candidate(item, completed.keys(), scope.paths)],
        completed_dependencies=completed,
        open_prs=prs,
        settings=settings,
        independent=independent,
    )
    if plan.waiting:
        return plan.waiting[0].reasons
    # A PR that may run into this one has to be found again after the work (§7.7).
    if scope.peers or prs:
        announce_parallel(target, item.candidate.number, settings.overlap_ignore)
    return ()


# Work on one file in parallel with an open worker PR (§5.6, §7.7). Before a launch,
# `check_regions` compares a PR's actual diff with an Issue's estimate. The worker then leaves
# a marker on the Issue (the one write here), and `hold_parallel_pr` keeps the later PR from
# `garden:pr-ready` until the earlier one is merged and the later one was checked with it.

MAX_COMPARED_FILES = 30
# GitHub's compare answer lists at most this many files.
_MAX_COMPARE_FILES = 300
_MARKER_RE = re.compile(r"<!-- garden:parallel v1 issue=(\d+)(?: ignore=(\S*))? -->")


@dataclass(frozen=True)
class _Repo:
    repo_id: str
    root: Any
    repo_identity: str


def _text_at(target: Any, path: str, sha: str) -> str | None:
    """The file at `sha`; None when it does not exist there."""
    try:
        entry = _get(target, f"contents/{quote(path)}?ref={quote(sha)}")
    except ScheduleInputError as error:
        if "HTTP 404" in str(error):
            return None
        raise
    if not isinstance(entry, dict) or entry.get("encoding") != "base64":
        raise ScheduleInputError(f"contents/{path}: not a readable file")
    try:
        return base64.b64decode(str(entry.get("content") or "")).decode("utf-8")
    except ValueError as error:
        raise ScheduleInputError(f"contents/{path}: {error}") from error


def _merge_base(target: Any, base: str, head: str) -> str:
    compared = _get(target, f"compare/{quote(base)}...{quote(head)}?per_page=1")
    sha = (compared.get("merge_base_commit") or {}).get("sha") if isinstance(compared, dict) else None
    if not isinstance(sha, str) or not sha:
        raise ScheduleInputError("compare: no merge base")
    return sha


def shared_files(
    paths: Collection[str], files: Collection[str], ignore: Collection[str] = ()
) -> list[str]:
    """The `files` that lie under `paths`, without the ignored ones."""
    return sorted(
        name
        for name in set(files)
        if any(path_contains(path, name) for path in paths)
        and not any(path_contains(i, name) for i in ignore)
    )


def check_regions(
    target: Any,
    pr: OpenPullRequest,
    *,
    paths: Sequence[str],
    regions: Mapping[str, Sequence[str]],
    uses: Sequence[str],
    planned_sha: str,
    ignore: Collection[str] = (),
) -> dict[str, Any]:
    """Compare an open PR's diff with what an Issue is expected to edit, and say why.

    Never raises: whatever cannot be read becomes a reason to wait.
    """
    shared = shared_files(paths, pr.files or (), ignore)
    record: dict[str, Any] = {
        "pr": pr.number,
        "head_sha": pr.head_sha,
        "planned_sha": planned_sha,
        "merge_base_sha": None,
        "shared": shared,
        "regions": {path: list(regions.get(path, ())) for path in shared},
        "independent": False,
        "reasons": [],
    }
    unknown = [f"regions_unknown:{path}" for path in shared if not regions.get(path)]
    unknown += [f"unsupported_file:{path}" for path in shared if not is_splittable(path)]
    compared = [name for name in pr.files or () if is_splittable(name)]
    if pr.files is None or not shared:
        record["reasons"] = ["pr_files_unreadable"]
    elif unknown:
        record["reasons"] = sorted(unknown)
    elif not pr.head_sha or not pr.base_sha or not planned_sha:
        record["reasons"] = ["version_unknown"]
    elif len(compared) > MAX_COMPARED_FILES:
        record["reasons"] = ["too_many_files"]
    else:
        try:
            merge_base = _merge_base(target, pr.base_sha, pr.head_sha)
            record["merge_base_sha"] = merge_base
            changes = [
                FileChange(
                    name,
                    _text_at(target, name, merge_base),
                    _text_at(target, name, pr.head_sha),
                )
                for name in compared
            ]
            record["reasons"] = independence_reasons(
                planned_units={path: regions[path] for path in shared},
                planned_texts={path: _text_at(target, path, planned_sha) for path in shared},
                uses=uses,
                changes=changes,
            )
            record["independent"] = not record["reasons"]
        except ScheduleInputError as error:
            record["reasons"] = [f"diff_unreadable:{error}"]
    return record


def collect_region_checks(
    inputs: PlanInputs, scopes: Mapping[IssueRef, IssueScope], ignore: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """`check_regions` for every candidate and open PR that share a file."""
    checks: list[dict[str, Any]] = []
    for item in sorted(inputs.items, key=item_ref):
        ref = item_ref(item)
        scope = scopes.get(ref, IssueScope())
        for pr in inputs.open_prs:
            if pr.repo != ref.repo or not shared_files(scope.paths or (), pr.files or (), ignore):
                continue
            check = check_regions(
                item.target,
                pr,
                paths=scope.paths or (),
                regions=scope.regions,
                uses=scope.uses,
                planned_sha=scope.base_sha,
                ignore=ignore,
            )
            checks.append({"repo": ref.repo, "issue": ref.number, **check})
    return checks


def parallel_marker(issue_number: int, ignore: Sequence[str] = ()) -> str:
    listed = ",".join(quote(path) for path in ignore)
    return f"<!-- garden:parallel v1 issue={issue_number} ignore={listed} -->"


def announce_parallel(target: Any, issue_number: int, ignore: Sequence[str] = ()) -> None:
    """Mark the Issue, before its launch, as worked next to other PRs. Raises on failure."""
    body = (
        f"{parallel_marker(issue_number, ignore)}\n"
        "[Garden] ほかの PR と並行して着手します。同じファイルを変える先行 PR がマージされ、"
        "その変更を取り込んで確認するまで、この Issue の PR に `garden:pr-ready` を付けません。\n"
    )
    host, _, slug = target.repo_identity.partition("/")
    proc = _run_gh(
        ["issue", "comment", str(issue_number), "--repo", f"{host}/{slug}", "--body", body],
        cwd=target.root,
        timeout=60,
    )
    if proc.returncode != 0:
        raise ScheduleInputError(f"could not mark issue #{issue_number}: {proc.stderr.strip()}")


@dataclass(frozen=True)
class Hold:
    behind: bool  # True: take in the base branch and check again; False: wait
    reasons: tuple[str, ...]


def hold_parallel_pr(
    root: Path,
    *,
    repo_identity: str,
    gh_repo: str | None,
    pr_number: int,
    head_ref: str,
    head_sha: str,
    base_ref: str,
    closes: Sequence[int],
    trusted_reviewers: frozenset[str] = frozenset(),
) -> Hold | None:
    """Why a marked PR must not get `garden:pr-ready` yet; None when nothing holds it.

    A lookup that fails holds the PR.
    """
    if not head_ref.startswith(WORKER_BRANCH_PREFIX):
        return None
    ignore: set[str] = set()
    marked = False
    for issue in closes:
        comments = _fetch_github_issue_comments_checked(
            issue, cwd=root, gh_repo=gh_repo, trusted_reviewers=trusted_reviewers
        )
        if comments is None:
            return Hold(False, ("parallel_check_unreadable",))
        for body in comments:
            for number, listed in _MARKER_RE.findall(body):
                if int(number) == issue:
                    marked = True
                    ignore.update(filter(None, (listed or "").split(",")))
    if not marked:
        return None

    target = _Repo(repo_identity.rpartition("/")[2], root, repo_identity)
    try:
        files = fetch_pr_files(target, pr_number)
        if files is None:
            raise ScheduleInputError(f"pulls/{pr_number}/files: unreadable")
        reasons: list[str] = []
        for other in fetch_open_worker_prs(target):
            if other.number >= pr_number:
                continue
            if other.files is None:
                reasons.append(f"awaiting_prior_pr:#{other.number}")
                continue
            shared = shared_files(files, other.files, ignore)
            if shared:
                reasons.append(f"awaiting_prior_pr:#{other.number}")
                reasons.append(f"shared_files:#{other.number}:{','.join(shared)}")
        if reasons:
            return Hold(False, tuple(reasons))
        compared = _get(target, f"compare/{quote(head_sha)}...{quote(base_ref)}")
        listed_files = compared.get("files") if isinstance(compared, dict) else None
        if not isinstance(listed_files, list):
            raise ScheduleInputError("compare: no file list")
        moved = [
            str(entry.get(key))
            for entry in listed_files
            if isinstance(entry, dict)
            for key in ("filename", "previous_filename")
            if entry.get(key)
        ]
        shared = shared_files(files, moved, ignore)
        if shared or len(listed_files) >= _MAX_COMPARE_FILES:
            return Hold(True, (f"base_changed_shared_files:{','.join(shared)}",))
    except ScheduleInputError as error:
        return Hold(False, (f"parallel_check_unreadable:{error}",))
    return None
