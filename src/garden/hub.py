"""External Control Plane (hub) scaffolding, layout resolution, and hub_id management (MVP-9)."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import subprocess
import tomllib
from typing import Any
from urllib.parse import urlsplit

from garden import __version__
from garden.catalog import _REPO_ID_RE, _slugify_repo_id, read_catalog
from garden.definition import GARDEN_DEF_REL_PATH, DefinitionError
from garden.fs_utils import is_strict_int
from garden.git_utils import (
    GitError,
    git_output,
    git_run,
    is_valid_git_ref_name,
    read_file_at,
    repo_root,
    resolve_branch_commit,
)
from garden.resources import nursery_root as _resolve_nursery_root
from garden.templates import (
    _validate_nursery_ref,
    available_template_versions,
    load_template_meta,
)


HUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}\Z")
RUNNER_ID_RE = HUB_ID_RE
INTAKE_SENDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
VALID_REPO_MODES = ("external", "in_repo")
VALID_WORKER_STATE_BACKENDS = ("git_branch", "directory", "command")
VALID_INTAKE_HANDOFF_ADAPTERS = ("none", "github_issue")
VALID_INTAKE_STORE_BACKENDS = ("local", "state_store")
PROPOSAL_STORE_PATH_OVERRIDE: ContextVar[Path | None] = ContextVar(
    "garden_proposal_store_path_override", default=None
)
DEFAULT_INTAKE_BOX = ".garden/intake"
DEFAULT_INTAKE_STORE = ".garden/proposals"
DEFAULT_MAX_PROPOSALS_PER_DAY = 20
MAX_PROPOSALS_PER_DAY_CAP = 500
DEFAULT_WORKER_CLAIM_TTL_SEC = 7200
DEFAULT_CLAIM_TTL_MARGIN_SEC = 900

_INTAKE_ALLOWED_KEYS = frozenset(
    {"box", "box_tracked", "store", "store_backend", "senders", "handoff"}
)
_INTAKE_SENDER_ALLOWED_KEYS = frozenset(
    {"id", "repos", "max_proposals_per_day", "public_sources_only"}
)
_INTAKE_HANDOFF_ALLOWED_KEYS = frozenset({"adapter", "bot_logins"})

_WORKER_ALLOWED_KEYS = frozenset(
    {
        "hub_id",
        "runner_id",
        "default_agent",
        "fallback_agents",
        "max_runtime_sec",
        "claim_ttl_sec",
        "max_issues_per_run",
        "max_prs_per_run",
        "daily_cost_usd",
        "daily_max_runs",
        "trusted_reviewers",
        "trusted_bots",
        "care_pr_authors",
        "state",
        "schedule",
        "runners",
    }
)
_WORKER_RUNNER_ALLOWED_KEYS = frozenset({"repos", "default_agent", "fallback_agents"})
_WORKER_SCHEDULE_ALLOWED_KEYS = frozenset(
    {
        "mode",
        "analysis",
        "analysis_max_issues",
        "max_parallel",
        "max_parallel_per_garden",
        "overlap_ignore",
    }
)
SCHEDULE_MODES: tuple[str, ...] = ("off", "shadow", "on")
SCHEDULE_ANALYSES: tuple[str, ...] = ("none", "agent")
MAX_PARALLEL_LANES = 25
MAX_PARALLEL_PER_GARDEN = 5
_WORKER_STATE_ALLOWED_KEYS = frozenset(
    {
        "backend",
        "repository",
        "branch",
        "path",
        "read_command",
        "write_command",
    }
)


@dataclass(frozen=True)
class HubConfig:
    hub_id: str | None
    local_namespace: str
    catalog_path: Path


@dataclass(frozen=True)
class WorkerStateConfig:
    backend: str
    repository: str | None = None
    branch: str | None = None
    path: str | None = None
    read_command: tuple[str, ...] = ()
    write_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerScheduleConfig:
    """`[worker.schedule]` (worker-schedule design §10). Off unless the operator opts in."""

    mode: str = "off"
    analysis: str = "none"
    analysis_max_issues: int = 10
    max_parallel: int = 2
    max_parallel_per_garden: int = 1
    overlap_ignore: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerRunnerConfig:
    """`[worker.runners.<name>]`: a runner that implements the Issues of `repos` and nothing else."""

    repos: tuple[str, ...]
    default_agent: str
    fallback_agents: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerConfig:
    hub_id: str | None = None
    runner_id: str | None = None
    default_agent: str | None = None
    fallback_agents: tuple[str, ...] = ()
    max_runtime_sec: int | None = None
    claim_ttl_sec: int | None = None
    max_issues_per_run: int | None = None
    max_prs_per_run: int | None = None
    daily_cost_usd: float | None = None
    daily_max_runs: int | None = None
    trusted_reviewers: tuple[str, ...] = ()
    trusted_bots: tuple[str, ...] = ()
    # Logins besides the worker's own whose garden PRs PR care also takes (§6.6).
    care_pr_authors: tuple[str, ...] = ()
    state: WorkerStateConfig | None = None
    schedule: WorkerScheduleConfig = WorkerScheduleConfig()
    runners: dict[str, WorkerRunnerConfig] = field(default_factory=dict)
    declared: bool = False

    @property
    def effective_claim_ttl_sec(self) -> int:
        if self.claim_ttl_sec is not None:
            return self.claim_ttl_sec
        if self.max_runtime_sec is not None:
            return self.max_runtime_sec + DEFAULT_CLAIM_TTL_MARGIN_SEC
        return DEFAULT_WORKER_CLAIM_TTL_SEC


@dataclass(frozen=True)
class GardenLayout:
    mode: str  # "in_repo" | "external"
    target_root: Path
    config_repo_root: Path
    garden_dir: Path
    definition_rel_path: str
    spec_base_rel_dir: str
    runs_root: Path
    worktrees_root: Path
    interventions_root: Path
    hub_id: str | None = None


@dataclass(frozen=True)
class IntakeSenderConfig:
    id: str
    repos: tuple[str, ...]
    max_proposals_per_day: int = DEFAULT_MAX_PROPOSALS_PER_DAY
    public_sources_only: bool = False


@dataclass(frozen=True)
class IntakeHandoffConfig:
    adapter: str = "none"
    bot_logins: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntakeConfig:
    hub_id: str | None
    local_namespace: str
    control_plane_root: Path
    catalog_rel_path: str
    approval_branch: str
    approval_commit: str
    box: str = DEFAULT_INTAKE_BOX
    box_tracked: bool = False
    store: str = DEFAULT_INTAKE_STORE
    senders: tuple[IntakeSenderConfig, ...] = ()
    handoff: IntakeHandoffConfig = IntakeHandoffConfig()
    repositories: dict[str, dict[str, Any]] = None  # type: ignore[assignment]
    # MVP-11 Step 3: "state_store" mirrors the Proposal Store into the private
    # `[worker.state]` store so disposable cloud workers can verify adoptions.
    store_backend: str = "local"
    store_state: WorkerStateConfig | None = None

    def __post_init__(self) -> None:
        if self.repositories is None:
            object.__setattr__(self, "repositories", {})

    @property
    def box_path(self) -> Path:
        return self.control_plane_root / self.box

    @property
    def store_path(self) -> Path:
        # A mirrored Proposal Store (store_backend = "state_store") is worked on in a
        # per-operation scratch directory; see garden.proposal_store_sync.
        override = PROPOSAL_STORE_PATH_OVERRIDE.get()
        if override is not None:
            return override
        return self.control_plane_root / self.store

    @property
    def effective_hub_id(self) -> str:
        return self.hub_id or self.local_namespace

    def sender(self, sender_id: str) -> IntakeSenderConfig | None:
        for item in self.senders:
            if item.id == sender_id:
                return item
        return None


def _derive_local_namespace(catalog_path: Path) -> str:
    canonical = str(catalog_path.resolve())
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"local-{digest}"


def read_hub_config(catalog_path: Path) -> HubConfig:
    """Read optional `[hub]` metadata from a Control Plane `garden.toml`.

    `hub_id` is ONLY populated when explicitly declared in `garden.toml` and is safe
    for GitHub-side identifiers. `local_namespace` falls back to a local path hash
    for local locks/caches/state directories only and must NEVER be written to GitHub.
    """
    resolved = catalog_path.resolve()
    explicit_id: str | None = None
    if resolved.is_file():
        with resolved.open("rb") as fh:
            data = tomllib.load(fh)
        hub_tbl = data.get("hub")
        if hub_tbl is not None:
            if not isinstance(hub_tbl, dict):
                raise ValueError(f"{resolved}: [hub] must be a table")
            raw_id = hub_tbl.get("id")
            if raw_id is not None:
                if not isinstance(raw_id, str) or not HUB_ID_RE.match(raw_id.strip()):
                    raise ValueError(
                        f"{resolved}: [hub].id ({raw_id!r}) must match {HUB_ID_RE.pattern}"
                    )
                explicit_id = raw_id.strip()
        elif "hub_id" in data:
            raw_id = data.get("hub_id")
            if not isinstance(raw_id, str) or not HUB_ID_RE.match(raw_id.strip()):
                raise ValueError(
                    f"{resolved}: hub_id ({raw_id!r}) must match {HUB_ID_RE.pattern}"
                )
            explicit_id = raw_id.strip()

    local_ns = explicit_id if explicit_id is not None else _derive_local_namespace(resolved)
    return HubConfig(
        hub_id=explicit_id,
        local_namespace=local_ns,
        catalog_path=resolved,
    )


def _require_positive_int(raw: Any, *, field: str, source: Path) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError(f"{source}: {field} must be a positive integer, got {raw!r}")
    return raw


def _require_string_list(raw: Any, *, field: str, source: Path, normalize_lower: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{source}: {field} must be a list of non-empty strings")
    items: list[str] = []
    for elem in raw:
        if not isinstance(elem, str) or not elem.strip():
            raise ValueError(f"{source}: {field} entries must be non-empty strings, got {elem!r}")
        cleaned = elem.strip().lower() if normalize_lower else elem.strip()
        if cleaned not in items:
            items.append(cleaned)
    return tuple(items)


def _is_valid_git_branch_name(name: str) -> bool:
    """Validate a branch name using the canonical `is_valid_git_ref_name` helper."""
    return is_valid_git_ref_name(name)


def _parse_worker_state_config(raw_state: Any, *, source: Path) -> WorkerStateConfig:
    if not isinstance(raw_state, dict):
        raise ValueError(f"{source}: [worker.state] must be a table")
    unknown = sorted(set(raw_state.keys()) - _WORKER_STATE_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"{source}: unknown [worker.state] key(s): {', '.join(unknown)}")
    backend = raw_state.get("backend")
    if not isinstance(backend, str) or backend.strip() not in VALID_WORKER_STATE_BACKENDS:
        raise ValueError(
            f"{source}: [worker.state].backend must be one of "
            f"{', '.join(VALID_WORKER_STATE_BACKENDS)}, got {backend!r}"
        )
    backend_name = backend.strip()

    repository: str | None = None
    branch: str | None = None
    path_str: str | None = None
    read_cmd: tuple[str, ...] = ()
    write_cmd: tuple[str, ...] = ()

    if backend_name == "git_branch":
        raw_repo = raw_state.get("repository")
        raw_branch = raw_state.get("branch")
        if not isinstance(raw_repo, str) or not raw_repo.strip() or raw_repo.strip().startswith("-"):
            raise ValueError(f"{source}: [worker.state].repository is required for backend='git_branch'")
        cleaned_repo = raw_repo.strip()
        if "://" in cleaned_repo:
            parsed_url = urlsplit(cleaned_repo)
            if parsed_url.username is not None or parsed_url.password is not None:
                raise ValueError(
                    f"{source}: [worker.state].repository must not embed credentials; use GARDEN_STATE_TOKEN"
                )
        if not isinstance(raw_branch, str) or not _is_valid_git_branch_name(raw_branch.strip()):
            raise ValueError(f"{source}: [worker.state].branch must be a valid branch name for backend='git_branch'")
        repository = cleaned_repo
        branch = raw_branch.strip()
    elif backend_name == "directory":
        raw_path = raw_state.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"{source}: [worker.state].path is required for backend='directory'")
        path_str = raw_path.strip()
    elif backend_name == "command":
        read_cmd = _require_string_list(
            raw_state.get("read_command"),
            field="[worker.state].read_command",
            source=source,
        )
        write_cmd = _require_string_list(
            raw_state.get("write_command"),
            field="[worker.state].write_command",
            source=source,
        )
        if not read_cmd:
            raise ValueError(f"{source}: [worker.state].read_command must be non-empty for backend='command'")
        if not write_cmd:
            raise ValueError(f"{source}: [worker.state].write_command must be non-empty for backend='command'")

    return WorkerStateConfig(
        backend=backend_name,
        repository=repository,
        branch=branch,
        path=path_str,
        read_command=read_cmd,
        write_command=write_cmd,
    )


def _parse_worker_schedule_config(raw: Any, *, source: Path) -> WorkerScheduleConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: [worker.schedule] must be a table")
    unknown = sorted(set(raw) - _WORKER_SCHEDULE_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"{source}: unknown [worker.schedule] key(s): {', '.join(unknown)}")
    mode = raw.get("mode", "off")
    if mode not in SCHEDULE_MODES:
        raise ValueError(
            f"{source}: [worker.schedule].mode must be one of {', '.join(SCHEDULE_MODES)}, got {mode!r}"
        )
    analysis = raw.get("analysis", "none")
    if analysis not in SCHEDULE_ANALYSES:
        raise ValueError(
            f"{source}: [worker.schedule].analysis must be one of "
            f"{', '.join(SCHEDULE_ANALYSES)}, got {analysis!r}"
        )
    defaults = WorkerScheduleConfig()
    limits: dict[str, int] = {}
    for key, highest in (
        ("analysis_max_issues", 50),
        ("max_parallel", MAX_PARALLEL_LANES),
        ("max_parallel_per_garden", MAX_PARALLEL_PER_GARDEN),
    ):
        value = raw.get(key, getattr(defaults, key))
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= highest:
            raise ValueError(
                f"{source}: [worker.schedule].{key} must be an integer from 1 to {highest}, got {value!r}"
            )
        limits[key] = value
    raw_ignore = raw.get("overlap_ignore", [])
    if not isinstance(raw_ignore, list):
        raise ValueError(f"{source}: [worker.schedule].overlap_ignore must be a list of paths")
    overlap_ignore: list[str] = []
    for item in raw_ignore:
        field = "[worker.schedule].overlap_ignore"
        if isinstance(item, str) and any(ch in item for ch in "*?["):
            raise ValueError(f"{source}: {field} does not support wildcards, got {item!r}")
        cleaned = _validate_rel_subpath(item, field=field, source=str(source))
        overlap_ignore.append(cleaned + "/" if str(item).strip().endswith("/") else cleaned)
    return WorkerScheduleConfig(
        mode=mode, analysis=analysis, overlap_ignore=tuple(overlap_ignore), **limits
    )


def _parse_worker_runners(
    raw: Any, *, base_runner_id: str | None, gardens: set[str], source: Path
) -> dict[str, WorkerRunnerConfig]:
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: [worker.runners] must be a table")
    runners: dict[str, WorkerRunnerConfig] = {}
    owner: dict[str, str] = {}
    for name, table in raw.items():
        label = f"[worker.runners.{name}]"
        if not RUNNER_ID_RE.match(name):
            raise ValueError(f"{source}: {label} name must match {RUNNER_ID_RE.pattern}")
        if name == base_runner_id:
            raise ValueError(f"{source}: {label} must differ from [worker].runner_id")
        if not isinstance(table, dict):
            raise ValueError(f"{source}: {label} must be a table")
        unknown = sorted(set(table) - _WORKER_RUNNER_ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"{source}: unknown {label} key(s): {', '.join(unknown)}")
        repos = _require_string_list(
            table.get("repos", []), field=f"{label}.repos", source=source, normalize_lower=False
        )
        if not repos:
            raise ValueError(f"{source}: {label}.repos must name at least one garden")
        for repo in repos:
            if repo not in gardens:
                raise ValueError(f"{source}: {label}.repos names an unknown garden: {repo}")
            if owner.setdefault(repo, name) != name:
                raise ValueError(
                    f"{source}: {repo} is assigned to both runner {owner[repo]} and runner {name}"
                )
        agent = table.get("default_agent")
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError(f"{source}: {label}.default_agent must be a non-empty string")
        runners[name] = WorkerRunnerConfig(
            repos=repos,
            default_agent=agent.strip(),
            fallback_agents=_require_string_list(
                table.get("fallback_agents", []),
                field=f"{label}.fallback_agents",
                source=source,
                normalize_lower=False,
            ),
        )
    return runners


def read_worker_config(catalog_path: Path) -> WorkerConfig:
    """Read optional `[worker]` and its sub-tables from a catalog `garden.toml`."""
    resolved = catalog_path.resolve()
    if not resolved.is_file():
        return WorkerConfig()
    with resolved.open("rb") as fh:
        data = tomllib.load(fh)
    worker_tbl = data.get("worker")
    if worker_tbl is None:
        return WorkerConfig()
    if not isinstance(worker_tbl, dict):
        raise ValueError(f"{resolved}: [worker] must be a table")
    unknown = sorted(set(worker_tbl.keys()) - _WORKER_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"{resolved}: unknown [worker] key(s): {', '.join(unknown)}")

    hub_id: str | None = None
    if worker_tbl.get("hub_id") is not None:
        raw_hub = worker_tbl["hub_id"]
        if not isinstance(raw_hub, str) or not HUB_ID_RE.match(raw_hub.strip()):
            raise ValueError(
                f"{resolved}: [worker].hub_id ({raw_hub!r}) must match {HUB_ID_RE.pattern}"
            )
        hub_id = raw_hub.strip()

    runner_id: str | None = None
    if worker_tbl.get("runner_id") is not None:
        raw_runner = worker_tbl["runner_id"]
        if not isinstance(raw_runner, str) or not RUNNER_ID_RE.match(raw_runner.strip()):
            raise ValueError(
                f"{resolved}: [worker].runner_id ({raw_runner!r}) must match {RUNNER_ID_RE.pattern}"
            )
        runner_id = raw_runner.strip()

    default_agent: str | None = None
    if worker_tbl.get("default_agent") is not None:
        raw_default_agent = worker_tbl["default_agent"]
        if not isinstance(raw_default_agent, str) or not raw_default_agent.strip():
            raise ValueError(
                f"{resolved}: [worker].default_agent must be a non-empty string, got {raw_default_agent!r}"
            )
        default_agent = raw_default_agent.strip()

    fallback_agents = (
        _require_string_list(
            worker_tbl["fallback_agents"],
            field="[worker].fallback_agents",
            source=resolved,
            normalize_lower=False,
        )
        if worker_tbl.get("fallback_agents") is not None
        else ()
    )

    max_runtime_sec = (
        _require_positive_int(worker_tbl["max_runtime_sec"], field="[worker].max_runtime_sec", source=resolved)
        if worker_tbl.get("max_runtime_sec") is not None
        else None
    )
    claim_ttl_sec = (
        _require_positive_int(worker_tbl["claim_ttl_sec"], field="[worker].claim_ttl_sec", source=resolved)
        if worker_tbl.get("claim_ttl_sec") is not None
        else None
    )
    if (
        max_runtime_sec is not None
        and claim_ttl_sec is not None
        and claim_ttl_sec < max_runtime_sec
    ):
        raise ValueError(
            f"{resolved}: [worker].claim_ttl_sec ({claim_ttl_sec}) must be >= [worker].max_runtime_sec ({max_runtime_sec})"
        )

    max_issues_per_run = (
        _require_positive_int(worker_tbl["max_issues_per_run"], field="[worker].max_issues_per_run", source=resolved)
        if worker_tbl.get("max_issues_per_run") is not None
        else None
    )
    max_prs_per_run = (
        _require_positive_int(worker_tbl["max_prs_per_run"], field="[worker].max_prs_per_run", source=resolved)
        if worker_tbl.get("max_prs_per_run") is not None
        else None
    )
    daily_max_runs = (
        _require_positive_int(worker_tbl["daily_max_runs"], field="[worker].daily_max_runs", source=resolved)
        if worker_tbl.get("daily_max_runs") is not None
        else None
    )

    daily_cost_usd: float | None = None
    if worker_tbl.get("daily_cost_usd") is not None:
        raw_cost = worker_tbl["daily_cost_usd"]
        if (
            isinstance(raw_cost, bool)
            or not isinstance(raw_cost, (int, float))
            or not math.isfinite(float(raw_cost))
            or float(raw_cost) <= 0
        ):
            raise ValueError(
                f"{resolved}: [worker].daily_cost_usd must be a positive finite number, got {raw_cost!r}"
            )
        daily_cost_usd = float(raw_cost)

    trusted_reviewers = (
        _require_string_list(
            worker_tbl["trusted_reviewers"],
            field="[worker].trusted_reviewers",
            source=resolved,
            normalize_lower=True,
        )
        if worker_tbl.get("trusted_reviewers") is not None
        else ()
    )
    trusted_bots = (
        _require_string_list(
            worker_tbl["trusted_bots"],
            field="[worker].trusted_bots",
            source=resolved,
            normalize_lower=True,
        )
        if worker_tbl.get("trusted_bots") is not None
        else ()
    )
    care_pr_authors = (
        _require_string_list(
            worker_tbl["care_pr_authors"],
            field="[worker].care_pr_authors",
            source=resolved,
            normalize_lower=True,
        )
        if worker_tbl.get("care_pr_authors") is not None
        else ()
    )

    state_cfg: WorkerStateConfig | None = None
    if worker_tbl.get("state") is not None:
        state_cfg = _parse_worker_state_config(worker_tbl["state"], source=resolved)

    schedule_cfg = WorkerScheduleConfig()
    if worker_tbl.get("schedule") is not None:
        schedule_cfg = _parse_worker_schedule_config(worker_tbl["schedule"], source=resolved)
        if schedule_cfg.mode != "off" and state_cfg is None:
            raise ValueError(
                f"{resolved}: [worker.schedule].mode = {schedule_cfg.mode!r} requires [worker.state]"
            )

    return WorkerConfig(
        hub_id=hub_id,
        runner_id=runner_id,
        default_agent=default_agent,
        fallback_agents=fallback_agents,
        max_runtime_sec=max_runtime_sec,
        claim_ttl_sec=claim_ttl_sec,
        max_issues_per_run=max_issues_per_run,
        max_prs_per_run=max_prs_per_run,
        daily_cost_usd=daily_cost_usd,
        daily_max_runs=daily_max_runs,
        trusted_reviewers=trusted_reviewers,
        trusted_bots=trusted_bots,
        care_pr_authors=care_pr_authors,
        state=state_cfg,
        schedule=schedule_cfg,
        runners=(
            _parse_worker_runners(
                worker_tbl["runners"],
                base_runner_id=runner_id,
                gardens=set(data.get("repositories") or {}),
                source=resolved,
            )
            if worker_tbl.get("runners") is not None
            else {}
        ),
        declared=True,
    )


def _validate_rel_subpath(raw: Any, *, field: str, source: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{source}: {field} must be a non-empty relative path")
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"{source}: {field} must be a relative path inside the Control Plane, got {raw!r}")
    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    if not parts or any(p in ("..", ".git") for p in parts):
        raise ValueError(f"{source}: {field} must not contain '..', '.git', or be empty, got {raw!r}")
    return "/".join(parts)


def ensure_path_git_ignored(
    cp_root: Path,
    rel_path: str,
    *,
    label: str,
    approval_commit: str | None = None,
    probe_children: tuple[str, ...] = ("probe/probe.md",),
) -> None:
    """Verify `rel_path` has no Git-tracked files (index or approval branch) and ignores realistic non-dotfile children."""
    tracked = git_run(cp_root, "ls-files", "--", rel_path)
    if tracked.returncode != 0:
        raise ValueError(f"git ls-files failed for {label} ({rel_path}): {tracked.stderr.strip()}")
    if tracked.stdout.strip():
        raise ValueError(
            f"{label} ({rel_path}) contains Git-tracked files; move or untrack it so private data cannot enter Git"
        )
    if approval_commit:
        committed = git_run(cp_root, "ls-tree", "-r", "--name-only", approval_commit, "--", rel_path)
        if committed.returncode != 0:
            raise ValueError(
                f"git ls-tree failed for {label} ({rel_path}) at {approval_commit[:12]}: {committed.stderr.strip()}"
            )
        if committed.stdout.strip():
            raise ValueError(
                f"{label} ({rel_path}) contains committed files on approval commit {approval_commit[:12]}; "
                "move or untrack it so private data cannot enter Git"
            )
    # Require directory-level ignore so arbitrary files (e.g. events.jsonl, signals/*) cannot leak into Git.
    dir_probe = f"{rel_path.rstrip('/')}/"
    dir_res = git_run(cp_root, "check-ignore", "-q", "--", dir_probe)
    if dir_res.returncode != 0:
        raise ValueError(
            f"{label} ({rel_path}) does not have a directory-level .gitignore rule "
            f"(`git check-ignore {dir_probe}` failed); add '{dir_probe}' to .gitignore before running intake"
        )
    for child in probe_children:
        probe_rel = f"{rel_path.rstrip('/')}/{child.lstrip('/')}"
        probe_res = git_run(cp_root, "check-ignore", "-q", "--", probe_rel)
        if probe_res.returncode != 0:
            raise ValueError(
                f"{label} ({rel_path}) is not fully ignored by .gitignore (`git check-ignore {probe_rel}` failed); "
                f"add '{rel_path}/' to .gitignore before running intake"
            )


def read_intake_config(
    catalog_path: Path,
    approval_branch: str = "main",
    *,
    prefer_remote: bool = False,
) -> IntakeConfig:
    """Read and strictly validate `[intake]` ONLY from the approval branch (`git show`, MVP-10 §3)."""
    resolved = catalog_path.resolve()
    cp_root = repo_root(resolved.parent)
    try:
        catalog_rel = resolved.relative_to(cp_root).as_posix()
    except ValueError as exc:
        raise ValueError(
            f"catalog {resolved} must live inside a Git Control Plane repository ({cp_root})"
        ) from exc

    _, approval_commit = resolve_branch_commit(
        cp_root, approval_branch, prefer_remote=prefer_remote
    )
    raw_bytes = read_file_at(cp_root, approval_commit, catalog_rel)
    if raw_bytes is None:
        raise ValueError(
            f"{catalog_rel} does not exist on approval branch '{approval_branch}' ({approval_commit[:12]})"
        )
    source_desc = f"{approval_branch}:{catalog_rel}"
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{source_desc}: invalid TOML: {exc}") from exc

    explicit_hub_id: str | None = None
    hub_tbl = data.get("hub")
    if hub_tbl is not None:
        if not isinstance(hub_tbl, dict):
            raise ValueError(f"{source_desc}: [hub] must be a table")
        raw_id = hub_tbl.get("id")
        if raw_id is not None:
            if not isinstance(raw_id, str) or not HUB_ID_RE.match(raw_id.strip()):
                raise ValueError(
                    f"{source_desc}: [hub].id ({raw_id!r}) must match {HUB_ID_RE.pattern}"
                )
            explicit_hub_id = raw_id.strip()

    repos_tbl = data.get("repositories")
    repositories: dict[str, dict[str, Any]] = {}
    if isinstance(repos_tbl, dict):
        for rid, entry in repos_tbl.items():
            if isinstance(rid, str) and isinstance(entry, dict):
                repositories[rid] = dict(entry)

    intake_tbl = data.get("intake")
    if intake_tbl is None:
        raise ValueError(f"{source_desc}: missing [intake] configuration")
    if not isinstance(intake_tbl, dict):
        raise ValueError(f"{source_desc}: [intake] must be a table")

    unknown = sorted(set(intake_tbl.keys()) - _INTAKE_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"{source_desc}: unknown [intake] key(s): {', '.join(unknown)}")

    box = (
        _validate_rel_subpath(intake_tbl["box"], field="[intake].box", source=source_desc)
        if intake_tbl.get("box") is not None
        else DEFAULT_INTAKE_BOX
    )
    raw_tracked = intake_tbl.get("box_tracked", False)
    if not isinstance(raw_tracked, bool):
        raise ValueError(
            f"{source_desc}: [intake].box_tracked must be a boolean, got {raw_tracked!r}"
        )
    store = (
        _validate_rel_subpath(intake_tbl["store"], field="[intake].store", source=source_desc)
        if intake_tbl.get("store") is not None
        else DEFAULT_INTAKE_STORE
    )
    box_parts = PurePosixPath(box).parts
    store_parts = PurePosixPath(store).parts
    if (
        box_parts == store_parts
        or store_parts[: len(box_parts)] == box_parts
        or box_parts[: len(store_parts)] == store_parts
    ):
        raise ValueError(
            f"{source_desc}: [intake].box ({box!r}) and [intake].store ({store!r}) must be disjoint directories"
        )

    raw_backend = intake_tbl.get("store_backend", "local")
    if not isinstance(raw_backend, str) or raw_backend.strip() not in VALID_INTAKE_STORE_BACKENDS:
        raise ValueError(
            f"{source_desc}: [intake].store_backend must be one of "
            f"{', '.join(VALID_INTAKE_STORE_BACKENDS)}, got {raw_backend!r}"
        )
    store_backend = raw_backend.strip()
    store_state: WorkerStateConfig | None = None
    if store_backend == "state_store":
        if explicit_hub_id is None:
            raise ValueError(
                f"{source_desc}: [intake].store_backend='state_store' requires an explicit [hub].id"
            )
        worker_tbl = data.get("worker")
        raw_state = worker_tbl.get("state") if isinstance(worker_tbl, dict) else None
        if raw_state is None:
            raise ValueError(
                f"{source_desc}: [intake].store_backend='state_store' requires [worker.state]"
            )
        store_state = _parse_worker_state_config(raw_state, source=Path(source_desc))

    raw_senders = intake_tbl.get("senders")
    senders: list[IntakeSenderConfig] = []
    seen_sender_ids: set[str] = set()
    if raw_senders is not None:
        if not isinstance(raw_senders, list):
            raise ValueError(f"{source_desc}: [[intake.senders]] must be a list of tables")
        for idx, entry in enumerate(raw_senders):
            if not isinstance(entry, dict):
                raise ValueError(f"{source_desc}: [[intake.senders]][{idx}] must be a table")
            unk_s = sorted(set(entry.keys()) - _INTAKE_SENDER_ALLOWED_KEYS)
            if unk_s:
                raise ValueError(
                    f"{source_desc}: unknown [[intake.senders]][{idx}] key(s): {', '.join(unk_s)}"
                )
            raw_sid = entry.get("id")
            if not isinstance(raw_sid, str) or not INTAKE_SENDER_ID_RE.match(raw_sid.strip()):
                raise ValueError(
                    f"{source_desc}: [[intake.senders]][{idx}].id ({raw_sid!r}) "
                    f"must match {INTAKE_SENDER_ID_RE.pattern}"
                )
            sid = raw_sid.strip()
            if sid in seen_sender_ids:
                raise ValueError(f"{source_desc}: duplicate [[intake.senders]] id '{sid}'")
            seen_sender_ids.add(sid)

            raw_repos = entry.get("repos")
            if not isinstance(raw_repos, list) or not raw_repos:
                raise ValueError(
                    f"{source_desc}: [[intake.senders]] '{sid}'.repos must be a non-empty list"
                )
            sender_repos: list[str] = []
            for r_entry in raw_repos:
                if not isinstance(r_entry, str) or not r_entry.strip():
                    raise ValueError(
                        f"{source_desc}: [[intake.senders]] '{sid}'.repos entries must be non-empty strings"
                    )
                rid = r_entry.strip()
                if rid not in repositories:
                    raise ValueError(
                        f"{source_desc}: [[intake.senders]] '{sid}'.repos references unregistered repo '{rid}'"
                    )
                if rid not in sender_repos:
                    sender_repos.append(rid)

            raw_max = entry.get("max_proposals_per_day", DEFAULT_MAX_PROPOSALS_PER_DAY)
            if not is_strict_int(raw_max) or not (1 <= raw_max <= MAX_PROPOSALS_PER_DAY_CAP):
                raise ValueError(
                    f"{source_desc}: [[intake.senders]] '{sid}'.max_proposals_per_day "
                    f"must be an integer in 1..{MAX_PROPOSALS_PER_DAY_CAP}, got {raw_max!r}"
                )

            raw_pub = entry.get("public_sources_only", False)
            if not isinstance(raw_pub, bool):
                raise ValueError(
                    f"{source_desc}: [[intake.senders]] '{sid}'.public_sources_only must be a boolean"
                )

            senders.append(
                IntakeSenderConfig(
                    id=sid,
                    repos=tuple(sender_repos),
                    max_proposals_per_day=raw_max,
                    public_sources_only=raw_pub,
                )
            )

    handoff_tbl = intake_tbl.get("handoff")
    handoff_cfg = IntakeHandoffConfig()
    if handoff_tbl is not None:
        if not isinstance(handoff_tbl, dict):
            raise ValueError(f"{source_desc}: [intake.handoff] must be a table")
        unk_h = sorted(set(handoff_tbl.keys()) - _INTAKE_HANDOFF_ALLOWED_KEYS)
        if unk_h:
            raise ValueError(
                f"{source_desc}: unknown [intake.handoff] key(s): {', '.join(unk_h)}"
            )
        raw_adapter = handoff_tbl.get("adapter", "none")
        if not isinstance(raw_adapter, str) or raw_adapter.strip() not in VALID_INTAKE_HANDOFF_ADAPTERS:
            raise ValueError(
                f"{source_desc}: [intake.handoff].adapter must be one of "
                f"{', '.join(VALID_INTAKE_HANDOFF_ADAPTERS)}, got {raw_adapter!r}"
            )
        adapter = raw_adapter.strip()
        raw_bots = handoff_tbl.get("bot_logins")
        bot_logins: tuple[str, ...] = ()
        if raw_bots is not None:
            bot_logins = _require_string_list(
                raw_bots,
                field="[intake.handoff].bot_logins",
                source=resolved,
                normalize_lower=True,
            )
        if adapter == "github_issue" and not bot_logins:
            raise ValueError(
                f"{source_desc}: [intake.handoff].bot_logins requires at least 1 login when adapter='github_issue'"
            )
        if adapter == "github_issue" and explicit_hub_id is None:
            raise ValueError(
                f"{source_desc}: [intake.handoff] adapter='github_issue' requires an explicit [hub].id"
            )
        handoff_cfg = IntakeHandoffConfig(adapter=adapter, bot_logins=bot_logins)

    return IntakeConfig(
        hub_id=explicit_hub_id,
        local_namespace=_derive_local_namespace(resolved),
        control_plane_root=cp_root,
        catalog_rel_path=catalog_rel,
        approval_branch=approval_branch,
        approval_commit=approval_commit,
        box=box,
        box_tracked=raw_tracked,
        store=store,
        senders=tuple(senders),
        handoff=handoff_cfg,
        repositories=repositories,
        store_backend=store_backend,
        store_state=store_state,
    )


def read_optional_intake_config(
    catalog_path: Path,
    approval_branch: str = "main",
    *,
    prefer_remote: bool = False,
) -> IntakeConfig | None:
    """Read `[intake]` from `approval_branch` if present; fail closed if declared but invalid.

    Returns `None` ONLY when `[intake]` is absent from `approval_branch` (or when
    `catalog_path` is not inside a committed Git Control Plane AND does not declare
    `[intake]` in the working-tree file). Any malformed `[intake]` table or unreadable
    approval branch when `[intake]` is declared raises `ValueError` / `GitError`.
    """
    resolved = catalog_path.resolve()
    try:
        cp_root = repo_root(resolved.parent)
        catalog_rel = resolved.relative_to(cp_root).as_posix()
        _, approval_commit = resolve_branch_commit(
            cp_root, approval_branch, prefer_remote=prefer_remote
        )
        raw_bytes = read_file_at(cp_root, approval_commit, catalog_rel)
    except (GitError, ValueError):
        # Not in a Git repo or approval branch not initialized yet: only return None if
        # working-tree catalog does NOT declare [intake]; otherwise fail closed.
        if resolved.is_file():
            try:
                wt_data = tomllib.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ValueError(f"{resolved}: invalid TOML: {exc}") from exc
            if wt_data.get("intake") is not None:
                raise ValueError(
                    f"{resolved}: [intake] is declared but approval branch '{approval_branch}' could not be read"
                )
        return None

    if raw_bytes is None:
        if resolved.is_file():
            try:
                wt_data = tomllib.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ValueError(f"{resolved}: invalid TOML: {exc}") from exc
            if wt_data.get("intake") is not None:
                raise ValueError(
                    f"{catalog_rel} declares [intake] but does not exist on approval branch '{approval_branch}'"
                )
        return None

    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{approval_branch}:{catalog_rel}: invalid TOML: {exc}") from exc

    if data.get("intake") is None:
        return None
    return read_intake_config(
        catalog_path, approval_branch=approval_branch, prefer_remote=prefer_remote
    )


def _find_hub_id_for_config_repo(config_repo_root: Path) -> str | None:
    catalog_file = config_repo_root / "garden.toml"
    if not catalog_file.is_file():
        return None
    try:
        return read_hub_config(catalog_file).hub_id
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None


def resolve_garden_layout(
    target_root: Path,
    *,
    garden_dir: Path | None = None,
) -> GardenLayout:
    """Resolve In-repo vs External Control Plane paths for a target repository.

    - In-repo mode (`garden_dir is None`): preserves 100% existing `.garden/` layout inside `target_root`.
    - External mode (`garden_dir is not None`): reads `garden.toml` and specs from the Control Plane
      Git repository containing `garden_dir`, storing runs and worktrees inside the Control Plane
      so `target_root` remains completely unpolluted.
    """
    resolved_target = target_root.resolve()
    if garden_dir is None:
        gdir = resolved_target / ".garden"
        return GardenLayout(
            mode="in_repo",
            target_root=resolved_target,
            config_repo_root=resolved_target,
            garden_dir=gdir,
            definition_rel_path=GARDEN_DEF_REL_PATH,
            spec_base_rel_dir="",
            runs_root=gdir / "runs",
            worktrees_root=gdir / "worktrees",
            interventions_root=gdir / "interventions",
            hub_id=None,
        )

    resolved_gdir = garden_dir.resolve()
    if not resolved_gdir.is_dir():
        raise DefinitionError(f"external garden_dir does not exist: {resolved_gdir}")
    def_file = resolved_gdir / "garden.toml"
    if not def_file.is_file():
        raise DefinitionError(f"external garden definition not found: {def_file}")

    try:
        config_root = repo_root(resolved_gdir).resolve()
    except GitError as error:
        raise DefinitionError(
            f"external garden_dir must reside inside a Git Control Plane repository: {error}"
        ) from error

    try:
        rel_gdir = resolved_gdir.relative_to(config_root).as_posix()
    except ValueError as error:
        raise DefinitionError(
            f"external garden_dir {resolved_gdir} is outside Control Plane repo {config_root}"
        ) from error

    if rel_gdir in ("", "."):
        def_rel = "garden.toml"
        spec_base = ""
    else:
        def_rel = f"{rel_gdir}/garden.toml"
        spec_base = rel_gdir

    return GardenLayout(
        mode="external",
        target_root=resolved_target,
        config_repo_root=config_root,
        garden_dir=resolved_gdir,
        definition_rel_path=def_rel,
        spec_base_rel_dir=spec_base,
        runs_root=resolved_gdir / "runs",
        worktrees_root=config_root / ".garden" / "worktrees",
        interventions_root=resolved_gdir / "interventions",
        hub_id=_find_hub_id_for_config_repo(config_root),
    )


def _derive_repo_id_from_remote(remote_url: str) -> str:
    cleaned = remote_url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    tail = cleaned.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return _slugify_repo_id(tail)


def _render_hub_watch_workflow(nursery_ref: str) -> str:
    return (
        "name: Garden Control Plane Watch\n\n"
        "on:\n"
        "  schedule:\n"
        "    - cron: '0 * * * *'\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      repo:\n"
        "        description: 'Optional repository ID to watch (empty = all registered targets)'\n"
        "        required: false\n"
        "        default: ''\n"
        "      flow:\n"
        "        description: 'Flow name to execute (default: verify)'\n"
        "        required: false\n"
        "        default: 'verify'\n"
        "      post_commit_status:\n"
        "        description: 'Post GitHub Commit Status back to target repositories'\n"
        "        required: false\n"
        "        type: boolean\n"
        "        default: false\n\n"
        "permissions:\n"
        "  contents: read\n\n"
        "concurrency:\n"
        "  group: garden-hub-watch\n"
        "  cancel-in-progress: false\n\n"
        "jobs:\n"
        "  watch:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Checkout control plane\n"
        "        uses: actions/checkout@v4\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        "          persist-credentials: false\n\n"
        "      - name: Checkout Nursery CLI\n"
        "        uses: actions/checkout@v4\n"
        "        with:\n"
        "          repository: s-hiraoku/hiraoku-software-garden\n"
        f"          ref: {nursery_ref}\n"
        "          path: .garden/nursery-cli\n"
        "          persist-credentials: false\n\n"
        "      - name: Set up Python\n"
        "        uses: actions/setup-python@v5\n"
        "        with:\n"
        "          python-version: '3.12'\n\n"
        "      - name: Fleet status snapshot\n"
        "        run: |\n"
        "          python3 .garden/nursery-cli/garden.py --catalog garden.toml status --no-self --skip-network --json || true\n\n"
        "      - name: Run External verification across Control Plane targets\n"
        "        env:\n"
        "          WATCH_REPO: ${{ inputs.repo }}\n"
        "          WATCH_FLOW: ${{ inputs.flow || 'verify' }}\n"
        "          POST_COMMIT_STATUS: ${{ inputs.post_commit_status || vars.GARDEN_POST_COMMIT_STATUS || 'false' }}\n"
        "          GH_TOKEN: ${{ secrets.GARDEN_TARGET_TOKEN || github.token }}\n"
        "        run: |\n"
        "          if [ -n \"$GH_TOKEN\" ]; then\n"
        "            gh auth setup-git || true\n"
        "          fi\n"
        "          ARGS=(--catalog garden.toml hub watch \"--flow=$WATCH_FLOW\" --json)\n"
        "          if [ -n \"$WATCH_REPO\" ]; then\n"
        "            ARGS+=(\"--repo=$WATCH_REPO\")\n"
        "          fi\n"
        "          if [ \"$POST_COMMIT_STATUS\" = \"true\" ]; then\n"
        "            ARGS+=(--post-commit-status)\n"
        "          fi\n"
        "          python3 .garden/nursery-cli/garden.py \"${ARGS[@]}\"\n\n"
        "      - name: Upload External run artifacts\n"
        "        if: always()\n"
        "        uses: actions/upload-artifact@v4\n"
        "        with:\n"
        "          name: garden-hub-watch-runs\n"
        "          # Keep only the outcome; agent and check output (steps/) stays on the runner.\n"
        "          path: |\n"
        "            gardens/*/runs/*/run.json\n"
        "            gardens/*/runs/*/summary.md\n"
        "          if-no-files-found: ignore\n"
        "          retention-days: 30\n"
    )


_WORKER_WORKFLOW = """\
name: Garden Cloud Worker

on:
@LOOP_TRIGGERS@
  workflow_dispatch:
    inputs:
      loop:
        description: 'Optional operation loop to run (a name under [loops]; empty = the implement loop)'
        required: false
        default: ''
      repo:
        description: 'Optional repository ID(s) to process, space-separated (empty = GARDEN_WORKER_REPOS or all targets)'
        required: false
        default: ''
      flow:
        description: 'Optional flow name override'
        required: false
        default: ''
      agent:
        description: 'Optional primary agent override (e.g. claude or codex; empty = GARDEN_WORKER_AGENT or [worker].default_agent)'
        required: false
        default: ''
      dry_run:
        description: 'Preview PR care and Issue selection without writing'
        required: false
        type: boolean
        default: false

permissions:
  contents: read

@LOOP_SELECT@

jobs:
  # Decides which Issues start and splits them into lanes (worker-schedule design §7).
  # Without [worker.schedule] mode = "on" there is one lane, "all": an ordinary worker run.
  plan:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
      has_lanes: ${{ steps.plan.outputs.has_lanes }}
      plan_id: ${{ steps.plan.outputs.plan_id }}
      max_parallel: ${{ steps.plan.outputs.max_parallel }}
      needs_finish: ${{ steps.plan.outputs.needs_finish }}
    steps:
@CHECKOUT@
@AGENT_CLIS@
@PSTACK@
@PREFLIGHT@
      - name: Plan the lanes
        id: plan
        env:
@RUN_ENV@
          WORKER_REPOS: ${{ inputs.repo || vars.GARDEN_WORKER_REPOS }}
          WORKER_FLOW: ${{ inputs.flow }}
          WORKER_AGENT: ${{ inputs.agent || vars.GARDEN_WORKER_AGENT }}
          WORKER_FALLBACK_AGENTS: ${{ vars.GARDEN_WORKER_FALLBACK_AGENTS }}
          WORKER_DRY_RUN: ${{ inputs.dry_run || 'false' }}
        run: |
          if [ -n "$GH_TOKEN" ]; then
            gh auth setup-git || true
          fi
          ARGS=(--catalog garden.toml worker --once --plan --runner-id cloud-ci --clean-clone-cache .garden/clones --json)
          read -r -a REPOS <<< "$WORKER_REPOS"
          for r in "${REPOS[@]}"; do ARGS+=("--repo=$r"); done
          if [ -n "$WORKER_FLOW" ]; then
            ARGS+=("--flow=$WORKER_FLOW")
          fi
          if [ -n "$WORKER_AGENT" ]; then
            ARGS+=("--agent=$WORKER_AGENT")
          fi
          read -r -a FALLBACKS <<< "$WORKER_FALLBACK_AGENTS"
          for fb in "${FALLBACKS[@]}"; do ARGS+=("--fallback-agent=$fb"); done
          if [ -n "$GARDEN_LOOP" ]; then
            ARGS+=("--loop=$GARDEN_LOOP")
          fi
          if [ "$WORKER_DRY_RUN" = "true" ]; then
            ARGS+=(--dry-run)
          else
            ARGS+=("--result-file=$RUNNER_TEMP/lane-result/plan.json")
          fi
          python3 .garden/nursery-cli/garden.py "${ARGS[@]}"

      - name: Upload plan result
        if: always()
        uses: actions/upload-artifact@v6
        with:
          name: garden-lane-result-plan
          path: ${{ runner.temp }}/lane-result/
          if-no-files-found: ignore
          retention-days: 7

  # Each lane is its own machine with its own runner ID. `plan` can end in an error because of
  # one target and still name lanes for the others.
  lane:
    needs: plan
    if: ${{ !cancelled() && needs.plan.outputs.has_lanes == 'true' }}
    name: lane (${{ matrix.lane.id }})
    runs-on: ubuntu-latest
    timeout-minutes: 60
    strategy:
      fail-fast: false
      max-parallel: ${{ fromJSON(needs.plan.outputs.max_parallel) }}
      matrix:
        lane: ${{ fromJSON(needs.plan.outputs.lanes) }}
    steps:
@CHECKOUT@
@AGENT_CLIS@
@PSTACK@
@LANE_PREFLIGHT@
      - name: Run Garden cloud worker (--once)
        env:
@RUN_ENV@
          LANE_ID: ${{ matrix.lane.id }}
          PLAN_ID: ${{ needs.plan.outputs.plan_id }}
          WORKER_REPOS: ${{ matrix.lane.repo || inputs.repo || vars.GARDEN_WORKER_REPOS }}
          WORKER_FLOW: ${{ inputs.flow }}
          WORKER_AGENT: ${{ inputs.agent || vars.GARDEN_WORKER_AGENT }}
          WORKER_FALLBACK_AGENTS: ${{ vars.GARDEN_WORKER_FALLBACK_AGENTS }}
          # Disposable VM opt-in (§9.4): set repository variable GARDEN_TRUST_PR_CODE=true
          # only on ephemeral CI runners when OS bwrap is restricted, or pass --sandbox-cmd.
          GARDEN_TRUST_PR_CODE: ${{ vars.GARDEN_TRUST_PR_CODE || 'false' }}
        run: |
          if [ -n "$GH_TOKEN" ]; then
            gh auth setup-git || true
          fi
          # External targets are cloned fresh on this disposable runner.
          ARGS=(--catalog garden.toml worker --once --runner-id cloud-ci --clean-clone-cache .garden/clones --json)
          ARGS+=("--lane=$LANE_ID" "--plan-id=$PLAN_ID" "--result-file=$RUNNER_TEMP/lane-result/lane.json")
          read -r -a REPOS <<< "$WORKER_REPOS"
          for r in "${REPOS[@]}"; do ARGS+=("--repo=$r"); done
          if [ -n "$WORKER_FLOW" ]; then
            ARGS+=("--flow=$WORKER_FLOW")
          fi
          if [ -n "$WORKER_AGENT" ]; then
            ARGS+=("--agent=$WORKER_AGENT")
          fi
          read -r -a FALLBACKS <<< "$WORKER_FALLBACK_AGENTS"
          for fb in "${FALLBACKS[@]}"; do ARGS+=("--fallback-agent=$fb"); done
          if [ -n "$GARDEN_LOOP" ]; then
            ARGS+=("--loop=$GARDEN_LOOP")
          fi
          if [ "$GARDEN_TRUST_PR_CODE" = "true" ]; then
            ARGS+=(--trust-pr-code)
          fi
          python3 .garden/nursery-cli/garden.py "${ARGS[@]}"

      - name: Upload lane result
        if: always()
        uses: actions/upload-artifact@v6
        with:
          name: garden-lane-result-${{ matrix.lane.id }}
          path: ${{ runner.temp }}/lane-result/
          if-no-files-found: ignore
          retention-days: 7

      - name: Upload worker run artifacts
        if: always()
        uses: actions/upload-artifact@v6
        with:
          name: garden-cloud-worker-runs-${{ matrix.lane.id }}
          # Keep only the outcome; agent and check output (steps/) stays on the runner.
          path: |
            gardens/*/runs/*/run.json
            gardens/*/runs/*/summary.md
          if-no-files-found: ignore
          retention-days: 30

  # Records what the plan and the lanes used, also when one was lost, and wakes the worker once more when
  # another Issue can start. The only job that may write to this repository (to send that wake);
  # it runs no agent and gets no token for the targets.
  finish:
    needs: [plan, lane]
    if: ${{ always() && needs.plan.outputs.needs_finish == 'true' }}
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: write
    steps:
@CHECKOUT@
      - name: Download lane results
        uses: actions/download-artifact@v7
        with:
          pattern: garden-lane-result-*
          path: ${{ runner.temp }}/lane-results

      - name: Record the run
        env:
          GH_TOKEN: ${{ github.token }}
          GARDEN_STATE_TOKEN: ${{ secrets.GARDEN_STATE_TOKEN }}
          PLAN_ID: ${{ needs.plan.outputs.plan_id }}
        run: |
          ARGS=(--catalog garden.toml worker "--finish=$RUNNER_TEMP/lane-results" "--plan-id=$PLAN_ID" --runner-id cloud-ci --json)
          if [ -n "$GARDEN_LOOP" ]; then
            ARGS+=("--loop=$GARDEN_LOOP")
          fi
          python3 .garden/nursery-cli/garden.py "${ARGS[@]}"
"""

_WORKER_WORKFLOW_PARTS = {
    "CHECKOUT": """\
      - name: Checkout control plane
        uses: actions/checkout@v5
        with:
          fetch-depth: 0
          persist-credentials: false

      - name: Checkout Nursery CLI
        uses: actions/checkout@v5
        with:
          repository: s-hiraoku/hiraoku-software-garden
          ref: @NURSERY_REF@
          path: .garden/nursery-cli
          persist-credentials: false

      - name: Set up Python
        uses: actions/setup-python@v6
        with:
          python-version: '3.12'
""",
    "AGENT_CLIS": """\
      # Agent CLIs: set repository variable GARDEN_AGENT_NPM_PACKAGES
      # (e.g. '@anthropic-ai/claude-code', space-separated) to install them on the runner.
      - name: Set up Node.js for agent CLIs
        if: ${{ vars.GARDEN_AGENT_NPM_PACKAGES != '' }}
        uses: actions/setup-node@v5
        with:
          node-version: '22'
          package-manager-cache: false

      - name: Install agent CLIs
        if: ${{ vars.GARDEN_AGENT_NPM_PACKAGES != '' }}
        env:
          AGENT_NPM_PACKAGES: ${{ vars.GARDEN_AGENT_NPM_PACKAGES }}
        run: |
          read -r -a PKGS <<< "$AGENT_NPM_PACKAGES"
          npm install --global --no-fund --no-audit -- "${PKGS[@]}"
""",
    "PSTACK": """\
      # Common harness skills: set repository variable GARDEN_PSTACK_ADAPTER
      # (e.g. 'claude' or 'claude codex', space-separated) to install the pinned pstack skills for each agent.
      - name: Sync pinned pstack skills
        if: ${{ vars.GARDEN_PSTACK_ADAPTER != '' }}
        env:
          PSTACK_ADAPTER: ${{ vars.GARDEN_PSTACK_ADAPTER }}
        run: |
          read -r -a ADAPTERS <<< "$PSTACK_ADAPTER"
          for ad in "${ADAPTERS[@]}"; do
            python3 .garden/nursery-cli/garden.py harness sync-pstack --adapter "$ad" --apply
          done
""",
    "PREFLIGHT": """\
      - name: Preflight cloud worker diagnostics
        env:
@COMMON_ENV@
          # Targets for this run: the dispatch input, else repository variable
          # GARDEN_WORKER_REPOS (space-separated IDs), else every registered target.
          WORKER_REPOS: ${{ inputs.repo || vars.GARDEN_WORKER_REPOS }}
          WORKER_AGENT: ${{ inputs.agent || vars.GARDEN_WORKER_AGENT }}
          WORKER_FALLBACK_AGENTS: ${{ vars.GARDEN_WORKER_FALLBACK_AGENTS }}
        run: |
          ARGS=(--catalog garden.toml doctor --cloud-worker --json)
          read -r -a REPOS <<< "$WORKER_REPOS"
          for r in "${REPOS[@]}"; do ARGS+=("--repo=$r"); done
          if [ -n "$WORKER_AGENT" ]; then
            ARGS+=("--agent=$WORKER_AGENT")
          fi
          read -r -a FALLBACKS <<< "$WORKER_FALLBACK_AGENTS"
          for fb in "${FALLBACKS[@]}"; do ARGS+=("--fallback-agent=$fb"); done
          python3 .garden/nursery-cli/garden.py "${ARGS[@]}"
""",
    "RUN_ENV": """\
@COMMON_ENV@
          # Read-only fetch of this Control Plane's approval branch during PR care
          # (the machine identity is not a Control Plane collaborator).
          GARDEN_CONTROL_PLANE_TOKEN: ${{ github.token }}
""",
    "COMMON_ENV": """\
          GH_TOKEN: ${{ secrets.GARDEN_TARGET_TOKEN }}
          GARDEN_STATE_TOKEN: ${{ secrets.GARDEN_STATE_TOKEN }}
          GARDEN_RUNNER_ID: cloud-ci
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          GOOGLE_API_KEY: ${{ secrets.GOOGLE_API_KEY }}
          GOOGLE_CLOUD_PROJECT: ${{ vars.GOOGLE_CLOUD_PROJECT }}
""",
}


def _render_hub_worker_workflow(
    *, hub_id: str, nursery_ref: str, loops: Mapping[str, Any] | None = None
) -> str:
    # `garden.loops` reads this module's worker settings.
    from garden.loops import worker_workflow_blocks

    triggers, select = worker_workflow_blocks(hub_id, loops or {})
    text = _WORKER_WORKFLOW.replace("@LOOP_TRIGGERS@\n", triggers).replace(
        "@LOOP_SELECT@\n", select
    )
    parts = _WORKER_WORKFLOW_PARTS
    # A lane checks only its own target; the lane "all" checks the targets of the run.
    lane_preflight = parts["PREFLIGHT"].replace(
        "${{ inputs.repo ||", "${{ matrix.lane.repo || inputs.repo ||"
    )
    # COMMON_ENV is last: other parts contain it.
    for name, part in [("LANE_PREFLIGHT", lane_preflight), *parts.items()]:
        # Steps are separated by a blank line, entries of an `env` are not.
        text = text.replace(f"@{name}@\n", part if name.endswith("_ENV") else part + "\n")
    return text.replace("@HUB_ID@", hub_id).replace("@NURSERY_REF@", nursery_ref)


# Two loops, so that a long implementation never holds up PR care. `launchd` is left out:
# it needs a Mac, and the file must be true for every new Control Plane.
_DEFAULT_LOOPS_TOML = """
# Operation loops: PR care and Issue implementation run side by side. The targets' wake-ups
# start them; `every` is the safety net for wake-ups that never arrived.
[loops.pr-care]
run = "pr_care"
every = "15m"
schedulers = ["github_actions"]
runs_on = "github_actions"

[loops.implement]
run = "implement"
every = "30m"
schedulers = ["github_actions"]
runs_on = "github_actions"
"""


def init_hub(
    target: Path,
    *,
    hub_id: str | None = None,
    nursery_ref: str = f"v{__version__}",
    force: bool = False,
    with_worker_workflow: bool = False,
    state_repository: str | None = None,
) -> dict[str, Any]:
    """Initialize a user-created Control Plane repository (MVP-9 §3.2).

    `[loops]` is written only together with `state_repository`: loops record their runs there.
    """
    root = target.resolve()
    if not root.is_dir():
        raise ValueError(f"target directory does not exist: {root}")

    if hub_id is not None:
        resolved_hub_id = hub_id.strip().lower()
    else:
        resolved_hub_id = re.sub(r"[^a-z0-9_-]+", "-", root.name.lower()).strip("-_") or "garden-hub"
    if not HUB_ID_RE.match(resolved_hub_id):
        raise ValueError(
            f"invalid hub_id {resolved_hub_id!r}: must match {HUB_ID_RE.pattern}"
        )

    safe_ref = nursery_ref.strip()
    _validate_nursery_ref(safe_ref)
    if with_worker_workflow:
        _require_worker_capable_ref(safe_ref)
    elif state_repository is not None:
        raise ValueError("--state-repository needs --with-worker-workflow")

    if state_repository is None:
        state_toml_block = (
            "# Configure a private state store before enabling daily_cost_usd / daily_max_runs in cloud mode:\n"
            "# [worker.state]\n"
            '# backend = "git_branch"\n'
            '# repository = "owner/private-garden-state"\n'
            '# branch = "garden-state"\n'
            "# Then add [loops] to run PR care on its own (docs/guides/worker-cloud.md §3.4).\n"
        )
    else:
        state = _parse_worker_state_config(
            {"backend": "git_branch", "repository": state_repository, "branch": "garden-state"},
            source=root / "garden.toml",
        )
        state_toml_block = (
            "[worker.state]\n"
            f"backend = {json.dumps(state.backend)}\n"
            f"repository = {json.dumps(state.repository)}\n"
            f"branch = {json.dumps(state.branch)}\n"
            f"{_DEFAULT_LOOPS_TOML}"
        )

    worker_toml_block = (
        "\n[worker]\n"
        'runner_id = "cloud-ci"\n'
        'default_agent = "claude"\n'
        "max_runtime_sec = 3600\n"
        "claim_ttl_sec = 4500\n"
        "max_issues_per_run = 1\n"
        "max_prs_per_run = 5\n"
        "daily_cost_usd = 10.0\n"
        "daily_max_runs = 20\n"
        "trusted_reviewers = []\n"
        "trusted_bots = []\n\n"
        f"{state_toml_block}"
        if with_worker_workflow
        else ""
    )

    files_to_create: dict[Path, str] = {
        root / "garden.toml": (
            f"# Software Garden Control Plane catalog\n"
            f"[hub]\n"
            f"id = {json.dumps(resolved_hub_id)}\n"
            f"nursery_ref = {json.dumps(safe_ref)}\n"
            f"{worker_toml_block}\n"
            f"[repositories]\n"
        ),
        root / "gardens" / ".gitkeep": "",
        root / ".gitignore": (
            ".garden/runs/\n"
            ".garden/worktrees/\n"
            ".garden/clones/\n"
            ".garden/nursery-cli/\n"
            "gardens/*/runs/\n"
        ),
        root / ".github" / "workflows" / "hub-watch.yml": _render_hub_watch_workflow(
            safe_ref
        ),
    }
    worker_path = root / ".github" / "workflows" / "worker.yml"
    planned = [*files_to_create, *([worker_path] if with_worker_workflow else [])]
    existing = [p for p in planned if p.exists()]
    if existing and not force:
        rels = ", ".join(p.relative_to(root).as_posix() for p in existing)
        raise ValueError(
            f"control plane files already exist ({rels}); pass --force to overwrite"
        )

    written: list[str] = []
    for path, content in files_to_create.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(path.relative_to(root).as_posix())
    if with_worker_workflow:
        # Rendered from the garden.toml just written, so that both name the same loops.
        written += write_worker_workflow(root, nursery_ref=safe_ref, force=force)["created_files"]

    return {
        "hub_root": str(root),
        "hub_id": resolved_hub_id,
        "nursery_ref": safe_ref,
        "created_files": written,
    }


# Release-tag floor for generated worker.yml. It is the running Nursery
# (garden.__version__), not a second literal: PR #89 shipped 0.6.1 while this
# floor and docs/guides/worker-cloud.md still said v0.6.0, and PR #91 had to
# catch up. scripts/check_repo_invariants.py rejects a hand-written tuple and
# stale operative pins in that guide. Why each bump was required is recorded
# there (v0.6.1 approval-branch fetch, v0.6.2 identity-less commits, v0.6.3
# review-thread resolve, v0.6.4 git ceiling in the PR-care sandbox, v0.7.0 [pr_watch] require_review,
# which older versions silently ignore, v0.8.0 [worker.schedule],
# v0.8.1 PR care of garden:pr-ready PRs, v0.9.0 worker --plan / --lane / --finish,
# v0.10.0 worker --loop, v0.10.1 [worker.runners]).
_SEMVER_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _version_tuple(version: str) -> tuple[int, int, int]:
    """Parse MAJOR.MINOR.PATCH. The worker.yml floor is this package version."""
    match = _SEMVER_TAG_RE.match(f"v{version}")
    if not match:
        raise RuntimeError(
            f"garden.__version__ {version!r} must be MAJOR.MINOR.PATCH "
            "so the cloud worker workflow floor can track it"
        )
    major, minor, patch = (int(part) for part in match.groups())
    return (major, minor, patch)


MIN_WORKER_WORKFLOW_VERSION = _version_tuple(__version__)


def _require_worker_capable_ref(ref: str) -> None:
    """Reject a release tag older than the CLI the generated worker.yml needs.

    Branches and commit SHAs are accepted as given (the operator vouches for them).
    """
    match = _SEMVER_TAG_RE.match(ref)
    if match and tuple(int(x) for x in match.groups()) < MIN_WORKER_WORKFLOW_VERSION:
        need = "v" + ".".join(str(x) for x in MIN_WORKER_WORKFLOW_VERSION)
        raise ValueError(
            f"nursery_ref {ref} is older than {need}, which the cloud worker workflow needs; "
            f"pass --nursery-ref {need} (or later) and update [hub].nursery_ref"
        )


def write_worker_workflow(
    root: Path,
    *,
    nursery_ref: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Add the CI cloud worker workflow to an existing Control Plane (MVP-11).

    `hub init --with-worker-workflow` only covers new Control Planes; this writes just
    `.github/workflows/worker.yml` and leaves `garden.toml` untouched.
    """
    root = root.resolve()
    catalog = root / "garden.toml"
    if not catalog.is_file():
        raise ValueError(f"Control Plane catalog not found: {catalog}")
    hub_cfg = read_hub_config(catalog)
    if hub_cfg.hub_id is None:
        raise ValueError(f"{catalog}: the cloud worker requires an explicit [hub].id")
    ref = nursery_ref
    if ref is None:
        with catalog.open("rb") as fh:
            raw_ref = (tomllib.load(fh).get("hub") or {}).get("nursery_ref")
        ref = raw_ref if isinstance(raw_ref, str) and raw_ref.strip() else f"v{__version__}"
    safe_ref = ref.strip()
    _validate_nursery_ref(safe_ref)
    _require_worker_capable_ref(safe_ref)
    path = root / ".github" / "workflows" / "worker.yml"
    if path.exists() and not force:
        raise ValueError(f"{path.relative_to(root).as_posix()} already exists; pass --force to overwrite")
    from garden.loops import read_loops

    loops = read_loops(catalog)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        _render_hub_worker_workflow(hub_id=hub_cfg.hub_id, nursery_ref=safe_ref, loops=loops),
        encoding="utf-8",
    )
    return {
        "hub_id": hub_cfg.hub_id,
        "nursery_ref": safe_ref,
        "created_files": [path.relative_to(root).as_posix()],
    }


def _render_external_garden_toml(
    *,
    template_type: str,
    template_version: int,
    pstack_ref: str,
    repo_id: str,
    spec_rel_path: str,
    default_check_cmd: list[str],
) -> str:
    cmd_json = ", ".join(json.dumps(c) for c in default_check_cmd)
    return (
        "schema_version = 1\n\n"
        "[template]\n"
        f"name = {json.dumps(template_type)}\n"
        f"version = {template_version}\n\n"
        "[common_harness]\n"
        'name = "pstack"\n'
        f"ref = {json.dumps(pstack_ref)}\n\n"
        "[target_harness]\n"
        f"name = {json.dumps(f'{repo_id}-external-harness')}\n"
        "version = 1\n\n"
        "[spec]\n"
        f"paths = [{json.dumps(spec_rel_path)}]\n"
        'approval_branch = "main"\n\n'
        "[delegation]\n"
        'mode = "observe_only"\n'
        "allowed_paths = []\n"
        'forbidden_paths = [".garden/**", ".github/workflows/**"]\n'
        "max_retries = 0\n"
        "max_duration_sec = 600\n"
        "max_cost_usd = 0.0\n\n"
        "[checks.smoke]\n"
        'kind = "check"\n'
        f"command = [{cmd_json}]\n"
        'covers = ["AC-001"]\n'
        'status = "active"\n'
    )


def _render_external_spec_md(repo_id: str) -> str:
    return (
        "---\n"
        f"spec_id: {repo_id}-initial\n"
        "version: 1\n"
        "status: draft\n"
        f"title: Initial external specification for {repo_id}\n"
        "---\n\n"
        f"# {repo_id} 外部検証仕様（初期ドラフト）\n\n"
        "## Acceptance Criteria\n\n"
        "- **AC-001**: 対象リポジトリの外向き契約（スモークチェック）が正常に通過すること。\n"
    )


def add_hub_target(
    hub_root: Path,
    remote_url: str,
    *,
    repo_id: str | None = None,
    template_type: str = "cli",
    template_version: int | None = None,
    mode: str = "external",
    path: str | None = None,
    description: str | None = None,
    check_command: list[str] | None = None,
    force: bool = False,
    nursery_root: Path | None = None,
) -> dict[str, Any]:
    """Register a target repository into a Control Plane (External or In-repo mode)."""
    root = hub_root.resolve()
    catalog_path = root / "garden.toml"
    if not catalog_path.is_file():
        raise ValueError(
            f"control plane catalog not found: {catalog_path} (run 'garden hub init' first)"
        )
    if mode not in VALID_REPO_MODES:
        raise ValueError(f"mode must be one of {', '.join(VALID_REPO_MODES)}, got {mode!r}")

    resolved_remote = remote_url.strip()
    if not resolved_remote:
        raise ValueError("remote URL must be non-empty")

    resolved_id = repo_id.strip() if repo_id else _derive_repo_id_from_remote(resolved_remote)
    if not _REPO_ID_RE.match(resolved_id):
        raise ValueError(
            f"invalid repo id {resolved_id!r}: must match {_REPO_ID_RE.pattern}"
        )

    existing = read_catalog(catalog_path)
    if resolved_id in existing and not force:
        raise ValueError(
            f"repository '{resolved_id}' is already registered in {catalog_path} (use --force to overwrite)"
        )

    n_root = nursery_root or _resolve_nursery_root()
    if template_version is not None:
        resolved_ver = template_version
    else:
        versions = available_template_versions(template_type, n_root)
        if not versions:
            raise ValueError(f"unknown template type: {template_type!r}")
        resolved_ver = versions[-1]
    _, tpl_meta = load_template_meta(template_type, resolved_ver, n_root)
    pstack_ref = str((tpl_meta.get("common_harness") or {}).get("ref") or ("0" * 40))

    resolved_desc = (description or f"External target repository {resolved_id}").strip()
    created_files: list[str] = []
    garden_dir_rel: str | None = None

    if mode == "external":
        garden_dir_rel = f"gardens/{resolved_id}"
        gdir = root / garden_dir_rel
        spec_rel = f"specs/{resolved_id}.md"
        smoke_cmd = list(check_command) if check_command else ["python3", "-c", "import sys; print('replace-with-external-smoke-check'); sys.exit(75)"]
        scaffold_files = {
            gdir / "garden.toml": _render_external_garden_toml(
                template_type=template_type,
                template_version=resolved_ver,
                pstack_ref=pstack_ref,
                repo_id=resolved_id,
                spec_rel_path=spec_rel,
                default_check_cmd=smoke_cmd,
            ),
            gdir / spec_rel: _render_external_spec_md(resolved_id),
            gdir / "harness" / ".gitkeep": "",
            gdir / "interventions" / ".gitkeep": "",
        }
        conflicts = [p for p in scaffold_files if p.exists()]
        if conflicts and not force:
            rels = ", ".join(p.relative_to(root).as_posix() for p in conflicts)
            raise ValueError(
                f"external garden files already exist ({rels}); pass --force to overwrite"
            )
        for fpath, content in scaffold_files.items():
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(content, encoding="utf-8")
            created_files.append(fpath.relative_to(root).as_posix())
    else:
        if not path or not path.strip():
            raise ValueError("--path is required when --mode in_repo")
        if not check_command:
            check_command = ["garden", "doctor", "--target", ".", "--skip-network"]

    entry_lines = [
        f"[repositories.{resolved_id}]",
        f"mode = {json.dumps(mode)}",
        f"remote = {json.dumps(resolved_remote)}",
        f"description = {json.dumps(resolved_desc, ensure_ascii=False)}",
    ]
    if garden_dir_rel is not None:
        entry_lines.append(f"garden_dir = {json.dumps(garden_dir_rel)}")
    if path and path.strip():
        entry_lines.append(f"path = {json.dumps(path.strip())}")
    if check_command:
        cmd_toml = ", ".join(json.dumps(a, ensure_ascii=False) for a in check_command)
        entry_lines.append(f"check = [{cmd_toml}]")
    block = "\n".join(entry_lines) + "\n"

    original = catalog_path.read_text(encoding="utf-8")
    if resolved_id in existing:
        pattern = re.compile(
            rf"(?ms)^\[repositories\.{re.escape(resolved_id)}\]\r?\n.*?(?=^\[|\Z)"
        )
        updated = pattern.sub(block + "\n", original, count=1)
    else:
        sep = "\n" if original.endswith("\n") else "\n\n"
        if original.rstrip() and not original.endswith("\n\n"):
            sep = "\n\n" if original.endswith("\n") else "\n\n"
        updated = original + sep + block

    # Validate before writing back
    tomllib.loads(updated)
    catalog_path.write_text(updated, encoding="utf-8")

    return {
        "hub_root": str(root),
        "repo_id": resolved_id,
        "mode": mode,
        "remote": resolved_remote,
        "garden_dir": garden_dir_rel,
        "template": {"name": template_type, "version": resolved_ver},
        "created_files": created_files,
    }


def resolve_spec_rel_path(spec_base_rel_dir: str, spec_path: str) -> str:
    """Resolve a spec path inside `config_repo_root`, rejecting `..` escape outside repo root."""
    raw = PurePosixPath(spec_path)
    if raw.is_absolute() or ".." in raw.parts:
        raise DefinitionError(f"spec path must be a relative path without '..': {spec_path!r}")
    if not spec_base_rel_dir:
        return raw.as_posix()
    base = PurePosixPath(spec_base_rel_dir)
    if base.is_absolute() or ".." in base.parts:
        raise DefinitionError(f"invalid spec_base_rel_dir: {spec_base_rel_dir!r}")
    return (base / raw).as_posix()


def default_plane_lock_file(catalog_path: Path) -> Path:
    """Return the per-Control-Plane worker lock path under ~/.cache/hiraoku-software-garden/<ns>/."""
    cfg = read_hub_config(catalog_path)
    return (
        Path.home()
        / ".cache"
        / "hiraoku-software-garden"
        / cfg.local_namespace
        / "worker.lock"
    )


def default_plane_hub_watch_lock_file(catalog_path: Path) -> Path:
    """Return the per-Control-Plane hub watch lock path under ~/.cache/hiraoku-software-garden/<ns>/."""
    cfg = read_hub_config(catalog_path)
    return (
        Path.home()
        / ".cache"
        / "hiraoku-software-garden"
        / cfg.local_namespace
        / "hub-watch.lock"
    )


def default_plane_clean_clone_cache(catalog_path: Path) -> Path:
    """Return the per-Control-Plane clean clone cache dir under ~/.cache/hiraoku-software-garden/<ns>/clones."""
    cfg = read_hub_config(catalog_path)
    return (
        Path.home()
        / ".cache"
        / "hiraoku-software-garden"
        / cfg.local_namespace
        / "clones"
    )


def default_plane_hub_watch_clone_cache(catalog_path: Path) -> Path:
    """Return the dedicated per-plane clone cache dir for `garden hub watch` (separate from `worker`)."""
    cfg = read_hub_config(catalog_path)
    return (
        Path.home()
        / ".cache"
        / "hiraoku-software-garden"
        / cfg.local_namespace
        / "watch-clones"
    )


def sync_clean_clone(
    remote_url: str,
    cache_dir: Path,
    repo_id: str,
    *,
    branch: str | None = None,
) -> Path:
    """Maintain a clean, isolated target repository clone inside `cache_dir / repo_id` (MVP-9 §3.2/§4.1).

    Clones on first use and performs `fetch --prune` + detached `reset --hard` + `clean -fdx`
    on subsequent calls so dirty developer checkouts never interfere with Control Plane monitoring.
    """
    if not isinstance(repo_id, str) or not _REPO_ID_RE.match(repo_id):
        raise ValueError(f"invalid repo_id for clean clone cache: {repo_id!r}")
    remote = remote_url.strip()
    if not remote or remote.startswith("-"):
        raise ValueError(f"invalid remote URL for clean clone: {remote_url!r}")
    if branch is not None and (not branch.strip() or branch.strip().startswith("-")):
        raise ValueError(f"invalid branch for clean clone: {branch!r}")

    cache_root = cache_dir.expanduser().resolve()
    clone_path = cache_root / repo_id
    if (clone_path / ".git").exists():
        existing_remote = git_output(clone_path, "remote", "get-url", "--", "origin")
        if existing_remote.strip() != remote:
            raise GitError(
                f"clean clone cache mismatch at {clone_path}: "
                f"origin is {existing_remote!r}, expected {remote!r}"
            )
        fetch_proc = git_run(clone_path, "fetch", "--prune", "--no-tags", "origin")
        if fetch_proc.returncode != 0:
            raise GitError(
                f"git fetch failed for {clone_path}: "
                f"{fetch_proc.stderr.strip() or fetch_proc.stdout.strip()}"
            )
    else:
        cache_root.mkdir(parents=True, exist_ok=True)
        clone_proc = subprocess.run(
            ["git", "clone", "--no-tags", "--", remote, str(clone_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if clone_proc.returncode != 0:
            raise GitError(
                f"git clone failed for {remote}: "
                f"{clone_proc.stderr.strip() or clone_proc.stdout.strip()}"
            )

    candidates: list[tuple[str, str | None]] = []
    if branch and branch.strip():
        bname = branch.strip()
        candidates.append((f"refs/remotes/origin/{bname}", bname))
    else:
        sym = git_run(clone_path, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if sym.returncode == 0 and sym.stdout.strip():
            sym_ref = sym.stdout.strip()
            sym_branch = (
                sym_ref[len("refs/remotes/origin/"):]
                if sym_ref.startswith("refs/remotes/origin/")
                else None
            )
            candidates.append((sym_ref, sym_branch))
        candidates.extend(
            [
                ("refs/remotes/origin/main", "main"),
                ("refs/remotes/origin/master", "master"),
                ("HEAD", None),
            ]
        )

    target_ref: str | None = None
    resolved_local_branch: str | None = None
    for cand, local_branch in candidates:
        chk = git_run(clone_path, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if chk.returncode == 0 and chk.stdout.strip():
            target_ref = chk.stdout.strip()
            resolved_local_branch = local_branch
            break
    if target_ref is None:
        raise GitError(f"could not resolve default commit in clean clone {clone_path}")

    for git_args in (
        ("checkout", "--force", "--detach", target_ref),
        ("reset", "--hard", target_ref),
        ("clean", "-fdx"),
    ):
        proc = git_run(clone_path, *git_args)
        if proc.returncode != 0:
            raise GitError(
                f"git {' '.join(git_args)} failed in clean clone {clone_path}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
    # Keep the dedicated clone's local base branch ref synchronized with origin so
    # downstream ancestry checks (e.g. reflect_run against local `main`) see the refreshed commit.
    if resolved_local_branch is not None:
        upd = git_run(
            clone_path,
            "update-ref",
            f"refs/heads/{resolved_local_branch}",
            target_ref,
        )
        if upd.returncode != 0:
            raise GitError(
                f"git update-ref refs/heads/{resolved_local_branch} failed in clean clone {clone_path}: "
                f"{upd.stderr.strip() or upd.stdout.strip()}"
            )
    return clone_path
