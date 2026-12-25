"""Operation loops: recurring jobs of a Control Plane (`[loops.<name>]`, operation-loops design).

A loop says what to run and how often. Schedulers and wake-ups only name the loop to start; the
loop picks its work from GitHub's current state. PR care has exactly one owner per garden.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
import re
import tomllib
from typing import Any

from garden.control.catalog import read_catalog
from garden.core.fs_utils import is_strict_int
from garden.core.git_utils import GitError, list_remotes, repo_root
from garden.control.hub import WorkerConfig, _require_string_list, read_worker_config
from garden.control.issues import parse_repo_identity
from garden.control.wake import wake_event_type

LOOP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")
RUN_PR_CARE = "pr_care"
RUN_IMPLEMENT = "implement"
LOOP_RUNS = (RUN_PR_CARE, RUN_IMPLEMENT)
SCHEDULER_GITHUB = "github_actions"
SCHEDULER_LAUNCHD = "launchd"
LOOP_SCHEDULERS = (SCHEDULER_GITHUB, SCHEDULER_LAUNCHD)
LOOP_RUNS_ON = ("github_actions",)
DEFAULT_STALE_INTERVALS = 3
MIN_INTERVAL_MIN = 5  # GitHub's shortest schedule
_LOOP_ALLOWED_KEYS = frozenset(
    {"run", "every", "schedulers", "runs_on", "repos", "daily_max_runs", "stale_after"}
)
_INTERVAL_RE = re.compile(r"^([1-9]\d{0,3})([mh])\Z")


@dataclass(frozen=True)
class LoopConfig:
    name: str
    run: str
    every_min: int
    schedulers: tuple[str, ...]
    stale_after_min: int
    runs_on: str = "github_actions"
    repos: tuple[str, ...] | None = None  # None: every registered garden
    daily_max_runs: int | None = None

    def covers(self, repo_id: str) -> bool:
        return self.repos is None or repo_id in self.repos


def _parse_interval(raw: Any, *, field: str, source: Path) -> int:
    match = _INTERVAL_RE.match(raw) if isinstance(raw, str) else None
    if match is None:
        raise ValueError(f"{source}: {field} must look like '15m' or '1h', got {raw!r}")
    return int(match[1]) * (60 if match[2] == "h" else 1)


def _parse_loop(name: str, raw: Any, *, gardens: Collection[str], source: Path) -> LoopConfig:
    where = f"[loops.{name}]"
    if not LOOP_NAME_RE.match(name):
        raise ValueError(f"{source}: loop name {name!r} must match {LOOP_NAME_RE.pattern}")
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: {where} must be a table")
    unknown = sorted(set(raw) - _LOOP_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"{source}: unknown {where} key(s): {', '.join(unknown)}")
    run = raw.get("run")
    if run not in LOOP_RUNS:
        raise ValueError(f"{source}: {where}.run must be one of {', '.join(LOOP_RUNS)}, got {run!r}")
    runs_on = raw.get("runs_on")
    if runs_on not in LOOP_RUNS_ON:
        raise ValueError(
            f"{source}: {where}.runs_on must be one of {', '.join(LOOP_RUNS_ON)}, got {runs_on!r}"
        )
    schedulers = _require_string_list(
        raw.get("schedulers"), field=f"{where}.schedulers", source=source
    )
    unsupported = sorted(set(schedulers) - set(LOOP_SCHEDULERS))
    if unsupported or not schedulers:
        raise ValueError(
            f"{source}: {where}.schedulers must name at least one of {', '.join(LOOP_SCHEDULERS)}"
            + (f", got {', '.join(unsupported)}" if unsupported else "")
        )
    every = _parse_interval(raw.get("every"), field=f"{where}.every", source=source)
    # A cron line restarts every hour and every day, so other intervals would not be even.
    if every < MIN_INTERVAL_MIN or (60 % every if every < 60 else every % 60 or 24 % (every // 60)):
        raise ValueError(
            f"{source}: {where}.every must be at least {MIN_INTERVAL_MIN}m and divide an hour "
            f"or a day evenly, got {raw.get('every')!r}"
        )
    stale_after = (
        _parse_interval(raw["stale_after"], field=f"{where}.stale_after", source=source)
        if raw.get("stale_after") is not None
        else every * DEFAULT_STALE_INTERVALS
    )
    if stale_after <= every:
        raise ValueError(f"{source}: {where}.stale_after must be longer than every")
    repos: tuple[str, ...] | None = None
    if raw.get("repos") is not None:
        repos = _require_string_list(raw["repos"], field=f"{where}.repos", source=source)
        missing = sorted(set(repos) - set(gardens))
        if missing or not repos:
            raise ValueError(
                f"{source}: {where}.repos must name registered gardens"
                + (f"; unknown: {', '.join(missing)}" if missing else "")
            )
    share = raw.get("daily_max_runs")
    if share is not None and (not is_strict_int(share) or share < 1):
        raise ValueError(f"{source}: {where}.daily_max_runs must be a positive integer, got {share!r}")
    return LoopConfig(name, run, every, schedulers, stale_after, runs_on, repos, share)


def read_loops(
    catalog_path: Path, worker_cfg: WorkerConfig | None = None
) -> dict[str, LoopConfig]:
    """Read and check `[loops]`; an empty dict means the worker runs as one job, as before."""
    source = catalog_path.resolve()
    if not source.is_file():
        return {}
    with source.open("rb") as fh:
        raw = tomllib.load(fh).get("loops")
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{source}: [loops] must hold at least one [loops.<name>] table")
    gardens = set(read_catalog(source))
    loops = {
        name: _parse_loop(name, table, gardens=gardens, source=source) for name, table in raw.items()
    }

    implement = [loop.name for loop in loops.values() if loop.run == RUN_IMPLEMENT]
    if len(implement) != 1:
        # They would share one stored plan, and wake-ups without a loop name need one answer.
        raise ValueError(
            f"{source}: [loops] needs exactly one loop with run = \"implement\" on github_actions, "
            f"got {', '.join(implement) or 'none'}"
        )
    owner: dict[str, str] = {}
    for loop in loops.values():
        if loop.run != RUN_PR_CARE:
            continue
        for repo in sorted(gardens if loop.repos is None else loop.repos):
            if repo in owner:
                raise ValueError(
                    f"{source}: PR care of {repo} belongs to both {owner[repo]} and {loop.name}"
                )
            owner[repo] = loop.name

    worker = worker_cfg if worker_cfg is not None else read_worker_config(source)
    if worker.state is None:
        raise ValueError(f"{source}: [loops] requires [worker.state] to record what ran")
    for loop in loops.values():
        if loop.daily_max_runs is not None and (
            worker.daily_max_runs is None or loop.daily_max_runs > worker.daily_max_runs
        ):
            raise ValueError(
                f"{source}: [loops.{loop.name}].daily_max_runs must not exceed [worker].daily_max_runs"
            )
    loop_crons(loops)
    return loops


def implement_loop(loops: Mapping[str, LoopConfig]) -> LoopConfig | None:
    return next((loop for loop in loops.values() if loop.run == RUN_IMPLEMENT), None)


def pr_care_loop(loops: Mapping[str, LoopConfig], repo_id: str) -> LoopConfig | None:
    """The one loop that cares for this garden's PRs, or None when the implement loop does."""
    return next(
        (loop for loop in loops.values() if loop.run == RUN_PR_CARE and loop.covers(repo_id)), None
    )


def loops_for_target(catalog_path: Path, target_root: Path) -> tuple[str, str] | None:
    """The loops `(implement, PR care)` that this target's wake-ups start; None without `[loops]`."""
    loops = read_loops(catalog_path)
    implement = implement_loop(loops)
    if implement is None:
        return None
    try:
        identity = parse_repo_identity(list_remotes(repo_root(target_root)).get("origin"))
    except GitError:
        identity = None
    for repo_id, entry in read_catalog(catalog_path).items():
        if identity is not None and parse_repo_identity(entry.get("remote")) == identity:
            care = pr_care_loop(loops, repo_id)
            return implement.name, (care or implement).name
    # Not registered yet, as right after `garden init`: a loop without `repos` covers it anyway.
    care_loops = [loop for loop in loops.values() if loop.run == RUN_PR_CARE]
    if all(loop.repos is None for loop in care_loops):
        return implement.name, (care_loops[0] if care_loops else implement).name
    raise ValueError(
        f"{target_root}: its origin remote matches no garden in {catalog_path}, "
        "so the loop that cares for its PRs is unknown"
    )


def loop_crons(loops: Mapping[str, LoopConfig]) -> dict[str, str]:
    """One cron line per loop. They all differ, because the line is how a run knows its loop.

    Minute 0 is avoided: GitHub delays or drops schedules most at the top of the hour.
    """
    crons: dict[str, str] = {}
    for loop in loops.values():
        step = min(loop.every_min, 60)
        hours = "*" if loop.every_min <= 60 else f"*/{loop.every_min // 60}"
        for shift in range(step - 1):
            minute = (6 + 4 * len(crons) + shift) % (step - 1) + 1
            cron = f"{','.join(str(m) for m in range(minute, 60, step))} {hours} * * *"
            if cron not in crons.values():
                crons[loop.name] = cron
                break
        else:
            raise ValueError(f"[loops]: too many loops run every {loop.every_min} minutes")
    return crons


def is_stale(record: dict[str, Any] | None, loop: LoopConfig, *, now: float) -> bool:
    """Whether the loop has not started for `stale_after`; one that never started counts."""
    started = (record or {}).get("started_ts")
    return started is None or now - started > loop.stale_after_min * 60


# --- The parts of worker.yml that depend on [loops] ---

WORKER_WORKFLOW_PATH = ".github/workflows/worker.yml"
_BLOCK_NOTE = "written by `garden loop register`; edits here are lost"


def _marked(name: str, indent: str, lines: list[str]) -> str:
    return "\n".join(
        [
            f"{indent}# garden-loops:{name}:begin ({_BLOCK_NOTE})",
            *(f"{indent}{line}" for line in lines),
            f"{indent}# garden-loops:{name}:end",
            "",
        ]
    )


def worker_workflow_blocks(
    hub_id: str, loops: Mapping[str, LoopConfig], *, scheduled: Collection[str] | None = None
) -> tuple[str, str]:
    """The triggers of worker.yml, and how a run finds its loop and its concurrency group.

    `scheduled` names the loops with a cron line (default: all that list `github_actions`).
    Without loops the worker is one job every 30 minutes.
    """
    crons = loop_crons(loops)
    if scheduled is None:
        scheduled = [loop.name for loop in loops.values() if SCHEDULER_GITHUB in loop.schedulers]
    cron_lines = [f"  - cron: '{crons[name]}'  # {name}" for name in loops if name in scheduled]
    if not loops:
        cron_lines = ["  - cron: '*/30 * * * *'"]
    types = [wake_event_type(), *(wake_event_type(name) for name in loops)]
    triggers = _marked(
        "triggers",
        "  ",
        [
            *(["schedule:", *cron_lines] if cron_lines else []),
            "# Wake-up signal (cloud-worker design §6.2): `garden hub wake` or any sender",
            "# with dispatch rights only wakes the worker. The event payload is never read;",
            "# the worker re-selects work from the targets' current state.",
            "repository_dispatch:",
            f"  types: [{', '.join(types)}]",
        ],
    )

    default = implement_loop(loops)
    if default is None:
        return triggers, _marked(
            "select",
            "",
            [
                "# One run at a time for the whole workflow. Only the lanes of one run work in parallel.",
                "env:",
                "  GARDEN_LOOP: ${{ inputs.loop }}",
                "concurrency:",
                f"  group: garden-worker-{hub_id}",
                "  cancel-in-progress: false",
            ],
        )
    chosen = " || ".join(
        [
            "inputs.loop",
            *(
                f"(github.event.action == '{wake_event_type(name)}'"
                f" || github.event.schedule == '{crons[name]}') && '{name}'"
                for name in loops
                if name != default.name
            ),
            f"'{default.name}'",
        ]
    )
    return triggers, _marked(
        "select",
        "",
        [
            "# The wake-up type, the cron line or the manual input names the operation loop. Loops run",
            "# side by side; one loop runs once at a time, and only its lanes work in parallel.",
            "env:",
            f"  GARDEN_LOOP: ${{{{ {chosen} }}}}",
            "  GARDEN_LOOP_TRIGGER: ${{ github.event_name }}",
            "concurrency:",
            f"  group: garden-worker-{hub_id}-${{{{ {chosen} }}}}",
            "  cancel-in-progress: false",
        ],
    )


def _block_re(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"^[ ]*# garden-loops:{name}:begin.*?\n[ ]*# garden-loops:{name}:end[^\n]*\n",
        re.MULTILINE | re.DOTALL,
    )


def replace_worker_blocks(text: str, triggers: str, select: str) -> str | None:
    """Rewrite only the marked parts; None when they are not there exactly once."""
    for name, block in (("triggers", triggers), ("select", select)):
        text, count = _block_re(name).subn(lambda _match, new=block: new, text)
        if count != 1:
            return None
    return text


def scheduled_loops(text: str, loops: Mapping[str, LoopConfig]) -> set[str]:
    """The loops that have a cron line in the marked part of a worker.yml."""
    match = _block_re("triggers").search(text)
    if match is None:
        return set()
    named = re.findall(r"^\s*- cron: '[^']*'\s+# (\S+)$", match[0], re.MULTILINE)
    return {name for name in named if name in loops}


def render_loop_markdown(result: Mapping[str, Any]) -> str:
    """The loop part of the CI run page: loops that stopped first, then the PRs."""
    lines = [
        f"> **注意**: 運用ループ `{name}` がしばらく動いていません。起床通知を送ります。"
        for name in result.get("stale_loops") or []
    ]
    if lines:
        lines.append("")
    care = result.get("pr_care")
    if care is not None and not result.get("schedule"):
        lines += [f"## 運用ループ {result['loop']}", ""]
        rows = [
            f"| {pr.get('repo')} | #{pr.get('pr_number')} | {pr.get('status') or '世話をする'} |"
            for pr in [*(care.get("processed") or []), *(care.get("selected") or [])]
        ]
        if rows:
            lines += ["| ガーデン | PR | 状態 |", "| --- | --- | --- |", *rows, ""]
        else:
            lines += ["直すものがある PR はありません。エージェントは起動していません。", ""]
    return "\n".join(lines) + "\n" if lines else ""
