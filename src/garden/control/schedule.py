"""Deterministic worker execution plan (docs/design/worker-schedule.md §5).

Pure functions only: the caller collects candidates, dependency states and
open PRs. The same input, in any order, yields the same plan. A plan never
authorizes work; launch checks stay with the worker.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from garden.core.fs_utils import is_strict_int
from garden.core.guard import match_glob


@dataclass(frozen=True, order=True)
class IssueRef:
    """An Issue. `repo` is the garden ID, or any repository name outside the gardens."""

    repo: str
    number: int


@dataclass(frozen=True)
class ScheduleCandidate:
    ref: IssueRef
    created_at: str
    priority_rank: int  # smaller is higher, as in `worker.PRIORITY_LEVEL_RANKS`
    depends_on: tuple[IssueRef, ...] = ()
    paths: tuple[str, ...] | None = None  # None or empty: scope unknown
    # Open PRs that change the same files, but independent parts of them (§5.6).
    independent_prs: frozenset[int] = frozenset()


@dataclass(frozen=True)
class OpenPullRequest:
    repo: str
    number: int
    files: tuple[str, ...] | None  # None: changed files could not be read
    by_worker: bool
    issues: tuple[IssueRef, ...] = ()  # Issues this PR closes
    head_sha: str = ""
    base_ref: str = ""
    added: frozenset[str] = frozenset()  # Those of `files` that did not exist before this PR


@dataclass(frozen=True)
class ScheduleSettings:
    max_issues_per_run: int = 1
    max_parallel_per_garden: int = 1
    overlap_ignore: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("max_issues_per_run", "max_parallel_per_garden"):
            value = getattr(self, name)
            if not is_strict_int(value) or value < 1:
                raise ValueError(f"{name} must be an integer >= 1")


@dataclass(frozen=True)
class Lane:
    id: str
    repo: str
    issues: tuple[int, ...]  # empty for a lane that only cares for PRs


@dataclass(frozen=True)
class WaitingIssue:
    ref: IssueRef
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class SchedulePlan:
    lanes: tuple[Lane, ...]
    waiting: tuple[WaitingIssue, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lanes": [
                {"id": lane.id, "repo": lane.repo, "issues": list(lane.issues)}
                for lane in self.lanes
            ],
            "waiting": [
                {"repo": w.ref.repo, "issue": w.ref.number, "reasons": list(w.reasons)}
                for w in self.waiting
            ],
            "warnings": list(self.warnings),
        }


def _label(ref: IssueRef, repo: str) -> str:
    """Name `ref` as seen from `repo`: `#12`, or `other#12`."""
    return f"#{ref.number}" if ref.repo == repo else f"{ref.repo}#{ref.number}"


def _contains(outer: str, inner: str) -> bool:
    """True when `inner` is `outer` or lies under the directory `outer`."""
    base = outer.rstrip("/")
    return inner.rstrip("/") == base or inner.startswith(base + "/")


def _scope(
    paths: tuple[str, ...] | None, ignore: tuple[str, ...]
) -> tuple[str, ...] | None:
    if paths is None:
        return None
    return tuple(p for p in paths if not any(_contains(i, p) for i in ignore))


def paths_overlap(left: tuple[str, ...] | None, right: tuple[str, ...] | None) -> bool:
    """None is an unknown scope, which overlaps everything in the same garden."""
    if left is None or right is None:
        return True
    return any(_contains(a, b) or _contains(b, a) for a in left for b in right)


def _pr_scope(
    pr: OpenPullRequest, scope: tuple[str, ...] | None, ignore: tuple[str, ...]
) -> tuple[str, ...] | None:
    """The PR's files to compare with an Issue's scope.

    An estimated directory stands for files in it that the Issue may change. A file that the
    PR adds is not on the base branch, so it counts only when the estimate names it.
    """
    if pr.files is None or scope is None:
        return None
    return _scope(tuple(f for f in pr.files if f not in pr.added or f in scope), ignore)


def _reachable(start: IssueRef, edges: Mapping[IssueRef, set[IssueRef]]) -> set[IssueRef]:
    """Nodes reachable from `start` by one or more edges."""
    seen: set[IssueRef] = set()
    stack = list(edges[start])
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(edges[node])
    return seen


def build_schedule(
    candidates: Sequence[ScheduleCandidate],
    *,
    completed_dependencies: Mapping[IssueRef, bool] | None = None,
    open_prs: Sequence[OpenPullRequest] = (),
    settings: ScheduleSettings = ScheduleSettings(),
    pr_care_repos: Collection[str] = (),
    allowed_paths: Mapping[str, Sequence[str]] | None = None,
    deferred: Collection[IssueRef] = (),
    unreadable_dependencies: Collection[IssueRef] = (),
    running: Mapping[IssueRef, tuple[str, ...] | None] | None = None,
) -> SchedulePlan:
    """Choose this run's Issues, explain the waiting ones, and split them into lanes.

    `completed_dependencies[ref]` is True only when that dependency is closed as
    completed; a missing entry means its state is unreadable, so it is waited for.
    `deferred` are Issues the previous run passed over; they are ordered last.
    `unreadable_dependencies` are candidates whose dependency list could not be read; they wait.
    `running` are the Issues being worked on right now, with the paths expected of each.
    """
    completed = completed_dependencies or {}
    by_ref = {c.ref: c for c in candidates}
    if len(by_ref) != len(candidates):
        raise ValueError("candidates must not contain the same Issue twice")

    # A candidate is still open, so depending on one is always unmet.
    unmet = {
        ref: sorted(d for d in set(c.depends_on) if d in by_ref or completed.get(d) is not True)
        for ref, c in by_ref.items()
    }
    waits_on = {ref: {d for d in deps if d in by_ref} for ref, deps in unmet.items()}
    waited_by: dict[IssueRef, set[IssueRef]] = {ref: set() for ref in by_ref}
    for ref, deps in waits_on.items():
        for dep in deps:
            waited_by[dep].add(ref)

    upstream = {ref: _reachable(ref, waits_on) for ref in by_ref}
    downstream = {ref: _reachable(ref, waited_by) for ref in by_ref}

    # Each cycle once, keyed by its first member; `cycle_of` maps every member to that key.
    cycles: dict[IssueRef, tuple[IssueRef, ...]] = {}
    cycle_of: dict[IssueRef, IssueRef] = {}
    for ref in sorted(by_ref):
        if ref in upstream[ref] and ref not in cycle_of:
            cycles[ref] = tuple(sorted(m for m in upstream[ref] if ref in upstream[m]))
            cycle_of.update(dict.fromkeys(cycles[ref], ref))

    def _order(ref: IssueRef) -> tuple[bool, int, int, str, str, int]:
        inherited = min(by_ref[r].priority_rank for r in downstream[ref] | {ref})
        return (
            ref in deferred,
            inherited,
            -len(downstream[ref] - {ref}),
            by_ref[ref].created_at,
            ref.repo,
            ref.number,
        )

    scopes = {
        ref: _scope(c.paths or None, settings.overlap_ignore) for ref, c in by_ref.items()
    }
    prs = sorted(open_prs, key=lambda pr: (pr.repo, pr.number))
    pr_issues = {issue for pr in prs for issue in pr.issues}

    selected: list[IssueRef] = []
    waiting: list[WaitingIssue] = []
    warnings: set[str] = set()

    for ref in sorted(by_ref, key=_order):
        name = f"{ref.repo}#{ref.number}"
        reasons: list[str] = []

        for key in sorted({cycle_of[n] for n in upstream[ref] | {ref} if n in cycle_of}):
            listed = ",".join(_label(m, ref.repo) for m in cycles[key])
            reasons.append(f"dependency_cycle:{listed}")
        for dep in unmet[ref]:
            if ref not in cycle_of:
                reasons.append(f"waiting_dependency:{_label(dep, ref.repo)}")
            if dep not in by_ref and dep not in pr_issues:
                warnings.add(f"dependency_not_in_candidates:{name}:{_label(dep, ref.repo)}")

        if ref in unreadable_dependencies:
            reasons.append("dependencies_unreadable")

        for pr in prs:
            if pr.repo != ref.repo:
                continue
            if pr.number in by_ref[ref].independent_prs or not paths_overlap(
                scopes[ref], _pr_scope(pr, scopes[ref], settings.overlap_ignore)
            ):
                continue
            if pr.by_worker:
                reasons.append(f"waiting_merge:#{pr.number}")
            else:
                warnings.add(f"overlaps_external_pr:{name}:#{pr.number}")

        reasons.extend(
            f"waiting_running:#{other.number}"
            for other, paths in sorted((running or {}).items())
            if other.repo == ref.repo
            and paths_overlap(scopes[ref], _scope(paths, settings.overlap_ignore))
        )

        reasons.extend(
            f"overlaps_selected:#{other.number}"
            for other in selected
            if other.repo == ref.repo and paths_overlap(scopes[ref], scopes[other])
        )

        patterns = (allowed_paths or {}).get(ref.repo)
        if patterns is not None:
            for path in by_ref[ref].paths or ():
                if not any(match_glob(path, pattern) for pattern in patterns):
                    warnings.add(f"outside_allowed_paths:{name}:{path}")

        if not reasons:
            if len(selected) >= settings.max_issues_per_run:
                reasons.append("run_limit")

        if reasons:
            waiting.append(WaitingIssue(ref, tuple(reasons)))
        else:
            selected.append(ref)

    return SchedulePlan(
        lanes=_build_lanes(selected, pr_care_repos, settings.max_parallel_per_garden),
        waiting=tuple(waiting),
        warnings=tuple(sorted(warnings)),
    )


def _code(text: Any) -> str:
    """Inline code on one line that also survives inside a table cell."""
    return "`" + " ".join(str(text).split()).replace("`", "'").replace("|", "/") + "`"


def render_schedule_markdown(result: Mapping[str, Any]) -> str:
    """Summarize a worker result that has a `schedule` for the CI run page (§6.2)."""
    plan = result["schedule"]
    lines = ["## 実行計画", ""]
    if "error" in plan:
        lines += [f"計画に失敗しました: {_code(plan['error'])}", ""]
    if "lanes" not in plan:
        return "\n".join(lines)

    for merge in plan["after_merge"]:
        issues = "、".join(_label(IssueRef(i["repo"], i["issue"]), merge["repo"]) for i in merge["issues"])
        lines.append(
            f"- **{merge['repo']} の PR #{merge['pr']} をマージすると、"
            f"次の {len(merge['issues'])} 件が動く**: {issues}"
        )
    if plan["after_merge"]:
        lines.append("")

    processed = {(p.get("repo"), p.get("issue_number")): p for p in result.get("processed") or []}
    skipped = {(s.get("repo"), s.get("number")): s for s in result.get("skipped_issues") or []}
    rows = []
    for lane in plan["lanes"]:
        for number in lane["issues"]:
            key = (lane["repo"], number)
            if result.get("status") == "planned":
                outcome = f"レーン {lane['id']} で着手する"
            elif key in processed:
                outcome = f"着手した（{processed[key].get('verdict')}）"
            elif key in skipped:
                outcome = f"見送った: {_code(skipped[key].get('reason'))}"
            else:
                outcome = "着手しなかった"
            rows.append(f"| {lane['repo']} | #{number} | {outcome} |")
    rows += [
        f"| {error['repo']} | — | レーン {error['lane']} が結果を残さずに終わった |"
        for error in result.get("lost_lanes") or []
    ]
    rows += [
        f"| {w['repo']} | #{w['issue']} | 待ち: {_code(', '.join(w['reasons']))} |" for w in plan["waiting"]
    ]
    if rows:
        lines += ["| ガーデン | Issue | 状態 |", "| --- | --- | --- |", *rows, ""]
    else:
        lines += ["着手できる Issue はありません。", ""]
    if plan["mode"] == "shadow":
        lines += ["`shadow` のため、着手はこの計画に従っていません。", ""]
    accuracy = result.get("schedule_accuracy")
    if accuracy:
        rate = f"（{accuracy['rate']:.0%}）" if accuracy["rate"] is not None else ""
        lines += [
            f"変更ファイルの見込み: 直近 {accuracy['prs']} 件の PR で、変わった "
            f"{accuracy['changed']} 件のうち {accuracy['foreseen']} 件を当てた{rate}。"
            f"すべて当てた PR は {accuracy['fully_foreseen_prs']} 件。",
            "",
        ]
    lines += [f"- 注意: {_code(warning)}" for warning in plan["warnings"]]
    return "\n".join(lines) + "\n"


def _build_lanes(
    selected: Sequence[IssueRef], pr_care_repos: Collection[str], per_garden: int
) -> tuple[Lane, ...]:
    """Deal each garden's Issues round-robin into lanes, most urgent garden first."""
    by_repo: dict[str, list[int]] = {}
    for ref in selected:
        by_repo.setdefault(ref.repo, []).append(ref.number)
    for repo in sorted(set(pr_care_repos)):
        by_repo.setdefault(repo, [])

    lanes: list[Lane] = []
    for repo, numbers in by_repo.items():
        for index in range(max(1, min(per_garden, len(numbers)))):
            lanes.append(Lane(f"{repo}-{index + 1}", repo, tuple(numbers[index::per_garden])))
    return tuple(lanes)


def startable_after_run(
    plan: Mapping[str, Any], *, launched: Mapping[IssueRef, bool], passed_over: Collection[IssueRef]
) -> list[IssueRef]:
    """Issues worth planning again now that this plan's lanes have finished (§7.4).

    `launched` maps each started Issue to whether it left a PR open. An Issue that waited for
    the per-run limit can start now, and so can one that only waited for a selected Issue
    that left no PR.
    """
    ready = set(passed_over)
    for item in plan["waiting"]:
        for reason in item["reasons"]:
            if reason == "run_limit":
                continue
            kind, _, number = reason.partition(":#")
            other = IssueRef(item["repo"], int(number)) if number.isdigit() else None
            if kind != "overlaps_selected" or other is None or launched.get(other, False):
                break
        else:
            ready.add(IssueRef(item["repo"], item["issue"]))
    return sorted(ready)


def summarize_lanes(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Concatenate what the lanes of one run report, in the shape of a single worker result."""

    def _joined(source: Sequence[Any], key: str) -> list[dict[str, Any]]:
        return [
            entry
            for part in source
            if isinstance(part, Mapping) and isinstance(part.get(key), list)
            for entry in part[key]
            if isinstance(entry, dict)
        ]

    care = [result.get("pr_care") for result in results]
    return {
        "processed": _joined(results, "processed"),
        "skipped_issues": _joined(results, "skipped_issues"),
        "repo_errors": _joined(results, "repo_errors"),
        "pr_care": {"processed": _joined(care, "processed"), "skipped": _joined(care, "skipped")},
    }
