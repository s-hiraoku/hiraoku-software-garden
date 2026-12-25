"""Keep the agent's scope estimates up to date for one plan (worker-schedule design §4.2, §4.3).

Decides which gardens to ask about, within the daily limits, and turns stored and new answers
into the scopes the plan uses. Every failure leaves an unknown scope, which runs serially.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from garden.core.adapters.base import AgentUsage
from garden.core.definition import AgentConfig, DefinitionError, GardenDefinition
from garden.core.git_utils import GitError
from garden.control.schedule import IssueRef
from garden.control.schedule_analysis import (
    IssueText,
    analysis_key,
    is_current,
    make_entry,
    next_retry,
    resolve_base_sha,
    run_analysis,
)
from garden.control.schedule_inputs import (
    IssueScope,
    PlanInputs,
    ScheduleItem,
    existing_issues,
    item_ref,
    work_dependencies,
)


@dataclass
class Estimates:
    scopes: dict[IssueRef, IssueScope] = field(default_factory=dict)
    # The `analysis` and `analysis_retry` parts of the stored `schedule` section.
    analysis: dict[str, dict[str, Any]] = field(default_factory=dict)
    retry: dict[str, dict[str, Any]] = field(default_factory=dict)
    allowed_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    runs: list[dict[str, Any]] = field(default_factory=list)  # one entry per agent run or refusal

    @property
    def runs_used(self) -> int:
        return sum(bool(run["ran"]) for run in self.runs)


def select_analysis_agent(definition: GardenDefinition, agent_name: str | None) -> AgentConfig:
    name = agent_name or definition.workflow.default_agent
    if name is None and definition.agents:
        name = sorted(definition.agents)[0]
    if name is None or name not in definition.agents:
        raise DefinitionError(f"no agent to estimate scopes with: {name!r}")
    return definition.agents[name]


def _text(item: ScheduleItem) -> IssueText:
    return IssueText(item.candidate.number, item.candidate.title, item.candidate.body)


def estimate_scopes(
    inputs: PlanInputs,
    section: Mapping[str, Any],
    *,
    load_definition: Callable[[Any], GardenDefinition],
    base_branch: str,
    agent_name: str | None,
    max_issues: int,
    remaining_runs: int | None,
    now: float,
    reserve: Callable[[float], tuple[bool, str | None]] | None,
    record: Callable[[AgentUsage, float], None],
) -> Estimates:
    """Return scopes for the candidates, asking an agent about new or outdated ones.

    `reserve` takes a run and its cost limit from today's budget right before the agent starts.
    None means stored answers only (`garden schedule`).
    """
    result = Estimates(analysis=dict(section["analysis"]), retry=dict(section["analysis_retry"]))
    gardens: dict[str, list[ScheduleItem]] = {}
    for item in inputs.items:
        gardens.setdefault(item.target.repo_id, []).append(item)

    for repo, items in sorted(gardens.items()):
        target = items[0].target
        prs = [pr for pr in inputs.open_prs if pr.repo == repo]
        keep = {analysis_key(repo, item.candidate.number) for item in items} | {
            analysis_key(repo, issue.number) for pr in prs for issue in pr.issues
        }
        for key in [k for k in result.analysis if k.rpartition("#")[0] == repo and k not in keep]:
            del result.analysis[key]

        try:
            base_sha = resolve_base_sha(target.root, base_branch)
            definition = load_definition(target)
            result.allowed_paths[repo] = tuple(definition.delegation.allowed_paths)
        except (DefinitionError, GitError, ValueError, OSError) as error:
            result.runs.append({"repo": repo, "ran": False, "error": str(error)})
            continue

        def _current(item: ScheduleItem) -> bool:
            entry = result.analysis.get(analysis_key(repo, item.candidate.number))
            return entry is not None and is_current(entry, _text(item), target.root, base_sha)

        # An Issue waiting for a `garden:work` dependency has not passed the label check yet.
        outdated = [
            item
            for item in items
            if not _current(item)
            and all(
                inputs.completed.get(IssueRef(repo, dep)) is True for dep in work_dependencies(item)
            )
        ]
        outdated.sort(key=lambda i: (i.candidate.priority_rank, i.candidate.created_at, item_ref(i)))
        asked = outdated[:max_issues]
        if asked and reserve is not None and (len(items) > 1 or prs):
            left = None if remaining_runs is None else remaining_runs - result.runs_used
            retry_at = (result.retry.get(repo) or {}).get("retry_at", 0.0)
            if retry_at > now:
                result.runs.append({"repo": repo, "ran": False, "error": "retry_later"})
            elif left is not None and left < 2:
                # The last run of the day goes to an implementation, not to an estimate.
                result.runs.append({"repo": repo, "ran": False, "error": "daily_limit"})
            else:
                _ask(result, target, definition, agent_name, base_sha, asked, now, reserve, record)

        for item in items:
            entry = result.analysis.get(analysis_key(repo, item.candidate.number))
            if entry is None:
                continue
            current = _current(item)
            result.scopes[item_ref(item)] = IssueScope(
                (tuple(entry["paths"]) or None) if current else None,
                tuple(entry["depends_on"]),
                entry["digest"] if current else None,
            )
    return result


def _ask(
    result: Estimates,
    target: Any,
    definition: GardenDefinition,
    agent_name: str | None,
    base_sha: str,
    asked: list[ScheduleItem],
    now: float,
    reserve: Callable[[float], tuple[bool, str | None]],
    record: Callable[[AgentUsage, float], None],
) -> None:
    repo = target.repo_id
    report: dict[str, Any] = {
        "repo": repo,
        "ran": False,
        "issues": [item.candidate.number for item in asked],
    }
    result.runs.append(report)
    try:
        agent = select_analysis_agent(definition, agent_name)
    except DefinitionError as error:
        report["error"] = str(error)
        return
    max_cost = definition.delegation.max_cost_usd
    if agent.max_cost_usd is not None:
        max_cost = min(max_cost, agent.max_cost_usd)
    reserved, reason = reserve(max_cost)
    if not reserved:
        report["error"] = reason or "not_reserved"
        return
    report["ran"] = True
    texts = [_text(item) for item in asked]
    run = run_analysis(target.root, base_sha, agent, texts)
    record(run.usage, max_cost)
    report["cost_usd"] = run.usage.cost_usd
    if run.found is None:
        report["error"] = run.error
        result.retry[repo] = next_retry(result.retry.get(repo), now)
        return
    result.retry.pop(repo, None)
    named = {dep for entry in run.found.values() for dep in entry["depends_on"]}
    real = existing_issues(target, named - {text.number for text in texts}) | (
        named & {text.number for text in texts}
    )
    for text in texts:
        found = run.found.get(text.number)
        if found is not None:
            found = found | {"depends_on": [d for d in found["depends_on"] if d in real]}
        result.analysis[analysis_key(repo, text.number)] = make_entry(
            text, found, base_sha=base_sha, now=now
        )
