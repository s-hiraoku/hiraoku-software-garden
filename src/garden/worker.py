"""Label-polling local worker (`garden worker`) — Phase 3.

Polls registered target repositories (from `garden.toml` or explicit `--target`)
for open GitHub Issues carrying `garden:ready`, verifies that the labeler holds
effective write/maintain/admin repository permission, skips paused/running/
needs-human/already-has-PR issues, prioritizes `garden:priority`, prevents
overlapping runs via an exclusive POSIX file lock, and executes `work_issue`
(which never auto-merges).

Duplicate-work guard: an Issue is treated as "already has a PR" when any open
PR in the same repository links it through GitHub's `closingIssuesReferences`
*or* names it with a closing keyword in the PR body (`Fixes #N`,
`Closes owner/repo#N`, or an Issue URL in the same repository). The body-text
rule applies even to PRs targeting a non-default branch, where GitHub records no
link; this is intentional so the worker never starts parallel work on an Issue
someone is already handling.

Every launch re-checks, immediately before `work_issue`, the Issue's live state
and labels, the open-PR links, and the authorization of the latest
`garden:ready` labeler (with a fresh permission lookup).
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import threading
import time
from typing import Any, Callable, Collection, Iterator, Mapping
from urllib.parse import urlencode
import uuid

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from garden.adapters.base import AgentUsage
from garden.catalog import read_catalog
from garden.definition import DefinitionError, GardenDefinition, ensure_flow_available
from garden.fs_utils import atomic_write_private_bytes, is_finite_number, is_strict_int
from garden.git_utils import GitError, repo_root
from garden.handoff import parse_proposal_origin_marker
from garden.hub import (
    HUB_ID_RE,
    RUNNER_ID_RE,
    WorkerConfig,
    WorkerScheduleConfig,
    default_plane_lock_file,
    read_hub_config,
    read_intake_config,
    read_optional_intake_config,
    read_worker_config,
    resolve_garden_layout,
    sync_clean_clone,
)
from garden.intake import (
    IntakeConfigError,
    scan_intake,
    sync_intake,
    validate_intake_git_safety,
    verify_adoption,
)
from garden.issues import (
    _is_bot_author,
    fetch_authenticated_gh_login,
    parse_repo_identity,
)
from garden.loops import (
    RUN_PR_CARE,
    implement_loop,
    is_stale,
    pr_care_loop,
    read_loops,
)
from garden.planner import parse_work_marker
from garden.pr_watch import (
    DEFAULT_TRUSTED_REVIEW_BOTS,
    _WRITE_PERMISSIONS,
    _fetch_user_repo_permission,
    _resolve_origin_repo,
    _run_gh,
    validate_watch_options,
    watch_pr,
)
from garden.report import (
    DEFAULT_CLAIM_TTL_SEC,
    _fetch_issue_comments_graphql,
    _resolve_github_target,
    comments_need_author_type_enrichment,
    filter_trusted_claim_comments,
    find_earlier_foreign_active_claim,
    find_foreign_active_claim,
    find_latest_claim_failure_backoff,
    parse_garden_markers,
    post_github_claim_marker,
)
from garden.schedule import IssueRef, ScheduleSettings
from garden.schedule_analysis import analysis_key, measure_accuracy, summarize_accuracy
from garden.schedule_estimates import Estimates, estimate_scopes
from garden.schedule_inputs import (
    ScheduleInputError,
    ScheduleItem,
    collect_plan_inputs,
    fetch_pr_files,
    item_ref,
    new_plan_id,
    plan_worker_run,
    planned_scope,
    recheck_before_launch,
)
from garden.schedule_lanes import (
    PLAN_RESULT,
    UNPLANNED_LANE,
    lane_matrix,
    lane_runner_id,
    split_lane_id,
    write_lane_result,
)
from garden.spec import verify_trust_anchor
from garden.state_store import (
    LOOPS_STATE_KEY,
    SCHEDULE_STATE_KEY,
    StateSnapshot,
    StateStoreError,
    check_daily_budget,
    get_daily_ledger_entry,
    get_loop_runs,
    normalize_loops_section,
    open_state_store,
    normalize_schedule_section,
    reconcile_state_store_usage,
    record_ledger_usage,
    reserve_state_store_run,
    save_schedule_plan,
    update_loop_record,
    update_schedule_section,
)
from garden.work import work_issue


DEFAULT_READY_LABEL = "garden:ready"
DEFAULT_PRIORITY_LABEL = "garden:priority"
PRIORITY_LEVEL_RANKS: dict[str | None, int] = {
    "high": 0,
    "middle": 1,
    None: 2,
    "low": 3,
}
DEFAULT_PAUSED_LABEL = "garden:paused"
# `garden:harvest-ready` is intentionally NOT blocking: a successful run removes
# `garden:ready`, so an Issue carrying both means publication was blocked (the
# worker keeps `garden:ready` for retry) or a human re-requested work. Either way
# the Issue must stay retryable; the open-PR check still prevents duplicate PRs.
DEFAULT_BLOCKING_LABELS: frozenset[str] = frozenset(
    {
        "garden:running",
        "garden:needs-human",
        "garden:pr-ready",
    }
)
DEFAULT_LOCK_FILE = Path.home() / ".cache" / "hiraoku-software-garden" / "worker.lock"
# Base retry delay for an Issue whose launch failed; doubles per consecutive failure.
DEFAULT_FAILURE_RETRY_SEC = 900
MAX_FAILURE_RETRY_SEC = 6 * 3600
DEFAULT_MAX_PRS_PER_RUN = 5
PR_READY_LABEL = "garden:pr-ready"
_PR_CARE_BLOCKING_LABELS: frozenset[str] = frozenset(
    {
        PR_READY_LABEL,
        "garden:needs-human",
        "garden:running",
    }
)

_CLOSING_KEYWORD_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
    r"(?:"
    r"(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<num>\d+)\b"
    r"|https?://(?P<host>[^/\s]+)/(?P<url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?P<url_num>\d+)\b"
    r")"
)

_OPEN_PRS_QUERY = """
query($owner: String!, $repo: String!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        body
        closingIssuesReferences(first: 100) {
          nodes { number repository { nameWithOwner } }
        }
      }
    }
  }
}
"""

_OPEN_PRS_FOR_CARE_QUERY = """
query($owner: String!, $repo: String!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        url
        createdAt
        body
        author { login __typename }
        labels(first: 50) {
          nodes { name }
        }
        closingIssuesReferences(first: 100) {
          nodes { number repository { nameWithOwner } }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class WorkerTarget:
    repo_id: str
    root: Path
    repo_identity: str
    gh_repo: str
    garden_dir: Path | None = None
    hub_id: str | None = None


@dataclass(frozen=True)
class CandidateIssue:
    number: int
    title: str
    url: str
    labels: tuple[str, ...]
    created_at: str
    priority: bool
    priority_level: str | None = None
    priority_rank: int = PRIORITY_LEVEL_RANKS[None]
    work_marker: dict[str, Any] | None = None
    body: str = field(default="", repr=False)

    def sort_key(self) -> tuple[int, str, int]:
        return self.priority_rank, self.created_at, self.number

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "labels": list(self.labels),
            "created_at": self.created_at,
            "priority": self.priority,
            "priority_level": self.priority_level,
            "priority_rank": self.priority_rank,
        }
        if self.work_marker is not None:
            payload["work_marker"] = {
                **self.work_marker,
                "criteria": list(self.work_marker["criteria"]),
                "depends_on": list(self.work_marker["depends_on"]),
            }
        return payload


def resolve_issue_priority(
    label_set: set[str], *, priority_label: str = DEFAULT_PRIORITY_LABEL
) -> tuple[str | None, int]:
    """Resolve `(priority_level, priority_rank)` from an Issue's labels.

    Supports 3 levels (`<priority_label>:high`, `<priority_label>:middle`,
    `<priority_label>:low`) plus legacy bare `<priority_label>` as an alias
    for `high`. When multiple priority labels are attached, the highest
    priority (lowest rank) wins deterministically.
    """
    prefix = priority_label.strip()
    matched: list[tuple[int, str]] = []
    if f"{prefix}:high" in label_set or prefix in label_set:
        matched.append((PRIORITY_LEVEL_RANKS["high"], "high"))
    if f"{prefix}:middle" in label_set:
        matched.append((PRIORITY_LEVEL_RANKS["middle"], "middle"))
    if f"{prefix}:low" in label_set:
        matched.append((PRIORITY_LEVEL_RANKS["low"], "low"))
    if not matched:
        return None, PRIORITY_LEVEL_RANKS[None]
    matched.sort(key=lambda item: item[0])
    rank, level = matched[0]
    return level, rank


def validate_worker_options(
    *,
    ready_label: str,
    priority_label: str,
    paused_label: str,
    interval_sec: int,
    max_issues: int,
    watch: bool,
    watch_poll_sec: int,
    watch_max_rounds: int,
    watch_max_wait_sec: int,
) -> None:
    if not ready_label or not ready_label.strip():
        raise ValueError("--ready-label must be a non-empty string")
    if not priority_label or not priority_label.strip():
        raise ValueError("--priority-label must be a non-empty string")
    if not paused_label or not paused_label.strip():
        raise ValueError("--paused-label must be a non-empty string")
    if isinstance(interval_sec, bool) or interval_sec < 1:
        raise ValueError("--interval must be >= 1")
    if isinstance(max_issues, bool) or max_issues < 1:
        raise ValueError("--max-issues must be >= 1")
    if watch:
        validate_watch_options(
            poll_interval_sec=watch_poll_sec,
            max_rounds=watch_max_rounds,
            max_wait_sec=watch_max_wait_sec,
        )


@contextmanager
def _acquire_worker_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire a non-blocking exclusive local file lock. Yields True if acquired, False if busy.

    Raises RuntimeError when POSIX `fcntl` locking is unavailable: running without
    mutual exclusion would let two workers process the same queue.
    """
    if fcntl is None:
        raise RuntimeError(
            "garden worker requires POSIX fcntl file locking, which is unavailable on this platform"
        )
    resolved = lock_path.expanduser()
    if resolved.is_symlink():
        raise ValueError(f"refusing to use symlink worker lock file: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(resolved), flags, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        acquired = True
        os.ftruncate(fd, 0)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (payload + "\n").encode("utf-8"))
        yield True
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _resolve_effective_hub_id(
    hub_id: str | None, worker_cfg: WorkerConfig
) -> str | None:
    if hub_id is not None and worker_cfg.hub_id is not None and hub_id != worker_cfg.hub_id:
        raise ValueError(
            f"conflicting hub_id between [hub].id ({hub_id!r}) and [worker].hub_id ({worker_cfg.hub_id!r})"
        )
    resolved = hub_id if hub_id is not None else worker_cfg.hub_id
    if resolved is not None and not HUB_ID_RE.match(resolved):
        raise ValueError(f"invalid hub_id {resolved!r}: must match {HUB_ID_RE.pattern}")
    return resolved


def resolve_runner_id(
    cli_runner_id: str | None, worker_cfg: WorkerConfig
) -> str | None:
    candidate: str | None = None
    if cli_runner_id is not None:
        candidate = cli_runner_id.strip()
        if not candidate:
            raise ValueError("--runner-id must be a non-empty string")
    else:
        env_val = os.environ.get("GARDEN_RUNNER_ID")
        if env_val is not None and env_val.strip():
            candidate = env_val.strip()
        elif worker_cfg.runner_id is not None:
            candidate = worker_cfg.runner_id
    if candidate is not None and not RUNNER_ID_RE.match(candidate):
        raise ValueError(
            f"invalid runner_id {candidate!r}: must match {RUNNER_ID_RE.pattern}"
        )
    return candidate


def _fetch_authenticated_gh_login(
    cwd: Path, *, hostname: str = "github.com"
) -> str | None:
    """Query the currently authenticated `gh` identity login (supports both GitHub Apps and user accounts)."""
    login, _ = fetch_authenticated_gh_login(cwd, hostname=hostname, gh_runner=_run_gh)
    return login


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def resolve_worker_targets(
    *,
    targets: list[Path] | None = None,
    catalog_path: Path | None = None,
    workspace: Path | None = None,
    repo_ids: list[str] | None = None,
    clean_clone_cache: Path | None = None,
    base_branch: str | None = None,
    default_hub_id: str | None = None,
) -> tuple[list[WorkerTarget], list[dict[str, str]]]:
    """Resolve target Git repositories and their verified GitHub repo identities.

    Returns `(valid_targets, skipped_diagnostics)`.
    """
    valid: list[WorkerTarget] = []
    skipped: list[dict[str, str]] = []
    seen_roots: set[Path] = set()

    if targets:
        for raw_path in targets:
            try:
                root = repo_root(raw_path)
            except GitError as error:
                skipped.append({"target": str(raw_path), "reason": f"git_error: {error}"})
                continue
            if root in seen_roots:
                continue
            repo_id_str, gh_repo = _resolve_origin_repo(root)
            if not repo_id_str or not gh_repo:
                skipped.append(
                    {
                        "target": str(root),
                        "reason": "origin remote is not a recognized GitHub/GHE repository URL",
                    }
                )
                continue
            seen_roots.add(root)
            valid.append(
                WorkerTarget(
                    repo_id=root.name,
                    root=root,
                    repo_identity=repo_id_str,
                    gh_repo=gh_repo,
                    hub_id=default_hub_id,
                )
            )
        return valid, skipped

    if catalog_path is None:
        raise ValueError("either --target or a valid catalog_path is required")

    catalog = read_catalog(catalog_path)
    hub_cfg = read_hub_config(catalog_path)
    worker_cfg = read_worker_config(catalog_path)
    effective_hub_id = (
        default_hub_id
        if default_hub_id is not None
        else _resolve_effective_hub_id(hub_cfg.hub_id, worker_cfg)
    )
    selected_ids = list(repo_ids) if repo_ids else sorted(catalog.keys())
    unknown = [rid for rid in selected_ids if rid not in catalog]
    if unknown:
        raise ValueError(f"unknown catalog repo(s): {', '.join(unknown)}")

    for rid in selected_ids:
        entry = catalog[rid]
        entry_mode = entry.get("mode", "in_repo")
        ext_garden_dir: Path | None = None

        if entry_mode == "external":
            ext_garden_dir = (catalog_path.resolve().parent / entry["garden_dir"]).resolve()
            if not (ext_garden_dir / "garden.toml").is_file():
                skipped.append(
                    {
                        "repo": rid,
                        "reason": f"external garden_dir missing garden.toml: {ext_garden_dir}",
                    }
                )
                continue
            if clean_clone_cache is not None:
                try:
                    candidate_dir = sync_clean_clone(
                        entry["remote"],
                        clean_clone_cache / hub_cfg.local_namespace,
                        rid,
                        branch=base_branch,
                    )
                except (GitError, ValueError) as error:
                    skipped.append(
                        {"repo": rid, "reason": f"clean_clone_failed: {error}"}
                    )
                    continue
            elif entry.get("path") and workspace is not None:
                candidate_dir = (workspace / entry["path"]).resolve()
            else:
                skipped.append(
                    {
                        "repo": rid,
                        "reason": "external_requires_clean_clone_cache_or_path",
                    }
                )
                continue
        else:
            if workspace is None:
                raise ValueError("either --target or a valid catalog_path/workspace is required")
            candidate_dir = (workspace / entry["path"]).resolve()

        if not candidate_dir.is_dir():
            skipped.append({"repo": rid, "reason": f"directory not found: {candidate_dir}"})
            continue
        try:
            root = repo_root(candidate_dir)
        except GitError as error:
            skipped.append({"repo": rid, "reason": f"git_error: {error}"})
            continue
        if root in seen_roots:
            continue
        origin_id, gh_repo = _resolve_origin_repo(root)
        expected_id = parse_repo_identity(entry["remote"])
        if not origin_id or not gh_repo:
            skipped.append({"repo": rid, "reason": "origin remote not recognized as GitHub/GHE"})
            continue
        if expected_id is None:
            skipped.append(
                {
                    "repo": rid,
                    "reason": f"catalog remote not recognized as GitHub/GHE: {entry['remote']}",
                }
            )
            continue
        if origin_id != expected_id:
            skipped.append(
                {
                    "repo": rid,
                    "reason": f"origin mismatch: checkout is {origin_id}, catalog expects {expected_id}",
                }
            )
            continue
        seen_roots.add(root)
        valid.append(
            WorkerTarget(
                repo_id=rid,
                root=root,
                repo_identity=origin_id,
                gh_repo=gh_repo,
                garden_dir=ext_garden_dir,
                hub_id=effective_hub_id,
            )
        )

    return valid, skipped


def _extract_label_names(raw_labels: Any) -> tuple[str, ...]:
    names: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
            elif (
                isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and item["name"].strip()
            ):
                names.append(item["name"].strip())
    return tuple(dict.fromkeys(names))


def select_candidate_issues(
    raw_issues: list[dict[str, Any]],
    *,
    open_pr_issue_numbers: set[int] = frozenset(),  # type: ignore[assignment]
    ready_label: str = DEFAULT_READY_LABEL,
    priority_label: str = DEFAULT_PRIORITY_LABEL,
    paused_label: str = DEFAULT_PAUSED_LABEL,
    paused_tracking_issues: set[int] = frozenset(),  # type: ignore[assignment]
    unresolved_dependency_issues: set[int] = frozenset(),  # type: ignore[assignment]
) -> tuple[list[CandidateIssue], list[dict[str, Any]]]:
    """Filter and prioritize open Issues deterministically.

    Returns `(eligible_sorted, skipped_items)`.
    Priority order: `priority_label` first, then oldest `createdAt`, then lowest `number`.
    Work Issues carrying `<!-- garden:work v1 ... -->` also respect their tracking Issue's
    `garden:paused` state and unresolved `depends_on` Issue numbers (§4.5).
    """
    blocking = DEFAULT_BLOCKING_LABELS | {paused_label}
    eligible: list[CandidateIssue] = []
    skipped: list[dict[str, Any]] = []

    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        num = item.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        state = str(item.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            skipped.append({"number": num, "reason": f"state_{state.lower()}"})
            continue
        labels = _extract_label_names(item.get("labels"))
        label_set = set(labels)
        if ready_label not in label_set:
            skipped.append({"number": num, "reason": "missing_ready_label"})
            continue
        blocked_by = sorted(label_set & blocking)
        if blocked_by:
            skipped.append({"number": num, "reason": f"blocked_by_labels:{','.join(blocked_by)}"})
            continue
        if num in open_pr_issue_numbers:
            skipped.append({"number": num, "reason": "open_pr_exists"})
            continue

        work_marker = parse_work_marker(str(item.get("body") or ""))
        if work_marker is not None:
            ti = work_marker.get("tracking_issue")
            if is_strict_int(ti) and ti in paused_tracking_issues:
                skipped.append({"number": num, "reason": f"tracking_issue_paused:#{ti}"})
                continue
            blocking_deps = [
                dep for dep in work_marker.get("depends_on", ()) if dep in unresolved_dependency_issues
            ]
            if blocking_deps:
                dep_desc = ",".join(f"#{d}" for d in blocking_deps)
                skipped.append({"number": num, "reason": f"waiting_on_dependencies:{dep_desc}"})
                continue

        prio_level, prio_rank = resolve_issue_priority(
            label_set, priority_label=priority_label
        )
        eligible.append(
            CandidateIssue(
                number=num,
                title=" ".join(str(item.get("title") or "").split()),
                url=str(item.get("url") or "").strip(),
                labels=labels,
                created_at=str(item.get("createdAt") or item.get("created_at") or "").strip(),
                priority=prio_rank < PRIORITY_LEVEL_RANKS[None],
                priority_level=prio_level,
                priority_rank=prio_rank,
                work_marker=work_marker,
                body=str(item.get("body") or ""),
            )
        )

    eligible.sort(key=CandidateIssue.sort_key)
    return eligible, skipped


def _split_repo_identity(target: WorkerTarget) -> tuple[str, str, str] | None:
    parts = target.repo_identity.split("/")
    if len(parts) != 3 or not all(parts):
        return None
    host, owner, repo = parts
    return host, owner, repo


def _linked_issue_numbers_from_pr(
    pr: dict[str, Any], *, host: str, owner: str, repo: str
) -> set[int]:
    """Issue numbers in `host/owner/repo` that one open PR links or names with a closing keyword."""
    same_repo = f"{owner}/{repo}".lower()
    linked: set[int] = set()
    refs = pr.get("closingIssuesReferences")
    if isinstance(refs, dict):
        refs = refs.get("nodes")
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        num = ref.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        ref_repo = ref.get("repository")
        name = ref_repo.get("nameWithOwner") if isinstance(ref_repo, dict) else None
        if isinstance(name, str) and name.strip().lower() == same_repo:
            linked.add(num)
    body = str(pr.get("body") or "")
    for match in _CLOSING_KEYWORD_RE.finditer(body):
        if match.group("num") is not None:
            named_repo = match.group("repo")
            if named_repo is None or named_repo.lower() == same_repo:
                linked.add(int(match.group("num")))
        elif (
            str(match.group("host")).lower() == host.lower()
            and str(match.group("url_repo")).lower() == same_repo
        ):
            linked.add(int(match.group("url_num")))
    return linked


def _fetch_open_linked_issue_numbers(
    target: WorkerTarget,
) -> tuple[set[int], bool, str | None]:
    """Return `(linked_issue_numbers, ok, error)` across ALL open PRs in the target repo.

    Uses paginated GraphQL so repositories with 100+ open PRs are scanned fully.
    A failed lookup returns `ok=False`; callers must never treat it as "no links".
    """
    ident = _split_repo_identity(target)
    if ident is None:
        return set(), False, f"unparseable repo identity: {target.repo_identity}"
    host, owner, repo = ident
    try:
        proc = _run_gh(
            [
                "api",
                "graphql",
                "--hostname",
                host,
                "--paginate",
                "--slurp",
                "-f",
                f"query={_OPEN_PRS_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
            ],
            cwd=target.root,
            timeout=60,
        )
    except RuntimeError as error:
        return set(), False, str(error)
    if proc.returncode != 0:
        return (
            set(),
            False,
            proc.stderr.strip() or proc.stdout.strip() or "gh api graphql (open PRs) failed",
        )
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return set(), False, f"invalid open PR JSON: {error}"
    if isinstance(pages, dict):
        pages = [pages]
    if not isinstance(pages, list):
        return set(), False, "open PR query returned non-list JSON"

    linked: set[int] = set()
    for page in pages:
        if not isinstance(page, dict):
            return set(), False, "open PR query returned a non-object page"
        if page.get("errors"):
            return set(), False, f"open PR query errors: {page['errors']}"
        repository = (page.get("data") or {}).get("repository")
        if not isinstance(repository, dict):
            return set(), False, "open PR query returned no repository"
        nodes = (repository.get("pullRequests") or {}).get("nodes")
        if not isinstance(nodes, list):
            return set(), False, "open PR query returned no pullRequests.nodes"
        for pr in nodes:
            if isinstance(pr, dict):
                linked |= _linked_issue_numbers_from_pr(pr, host=host, owner=owner, repo=repo)
    return linked, True, None


def _fetch_ready_issues(
    target: WorkerTarget, *, ready_label: str
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch ALL open Issues carrying `ready_label` via paginated GitHub REST API.

    Paginates across all pages so global priority sorting never misses older or
    higher-priority Issues beyond the first 100 items. Pull Requests returned by
    GitHub's `/issues` endpoint are excluded.
    """
    ident = _split_repo_identity(target)
    if ident is None:
        return [], False, f"unparseable repo identity: {target.repo_identity}"
    host, owner, repo = ident
    query = urlencode(
        {
            "state": "open",
            "labels": ready_label,
            "per_page": "100",
        }
    )
    api_args = [
        "api",
        f"repos/{owner}/{repo}/issues?{query}",
        "--hostname",
        host,
        "--paginate",
        "--slurp",
    ]
    try:
        proc = _run_gh(
            api_args,
            cwd=target.root,
            timeout=60,
        )
    except RuntimeError as error:
        return [], False, str(error)
    if proc.returncode != 0:
        return (
            [],
            False,
            proc.stderr.strip() or proc.stdout.strip() or "gh api issues failed",
        )
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return [], False, f"invalid gh api issues JSON: {error}"
    if not isinstance(pages, list):
        return [], False, "gh api issues returned non-list JSON"

    issues: list[dict[str, Any]] = []
    for page in pages:
        entries = page if isinstance(page, list) else [page]
        for item in entries:
            if not isinstance(item, dict):
                continue
            # GitHub REST /issues includes PRs; skip any item carrying pull_request metadata.
            if item.get("pull_request") is not None:
                continue
            normalized = dict(item)
            if "html_url" in item and item["html_url"]:
                normalized["url"] = item["html_url"]
            if "created_at" in item and not item.get("createdAt"):
                normalized["createdAt"] = item["created_at"]
            if "state" in item and isinstance(item["state"], str):
                normalized["state"] = item["state"].upper()
            if "user" in item and not item.get("author"):
                normalized["author"] = item["user"]
            issues.append(normalized)
    return issues, True, None


def _enrich_typed_issue_comments_if_needed(
    target: WorkerTarget,
    issue_number: int,
    raw_comments: list[Any],
    *,
    trusted_bots: frozenset[str],
) -> list[Any] | None:
    """Fetch GraphQL comments with exact `author.__typename` when `gh issue view` omits author types."""
    if not comments_need_author_type_enrichment(raw_comments, trusted_bots=trusted_bots):
        return raw_comments
    resolved = _split_repo_identity(target) or _resolve_github_target(
        target.root, target.gh_repo
    )
    if resolved is None:
        return None
    host, owner, repo = resolved
    return _fetch_issue_comments_graphql(
        owner,
        repo,
        issue_number,
        cwd=target.root,
        hostname=host,
        gh_runner=_run_gh,
    )


def _fetch_issue_claim_comments(
    target: WorkerTarget,
    issue_number: int,
    *,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
) -> list[str] | None:
    """Fetch trusted comment bodies from an Issue for claim/backoff inspection; None on lookup failure."""
    try:
        proc = _run_gh(
            ["issue", "view", str(issue_number), "--json", "comments"],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    raw_comments = data.get("comments") if isinstance(data, dict) else None
    if not isinstance(raw_comments, list):
        return None
    enriched = _enrich_typed_issue_comments_if_needed(
        target, issue_number, raw_comments, trusted_bots=trusted_bots
    )
    if enriched is None:
        return None
    return filter_trusted_claim_comments(
        enriched,
        trusted_bots=trusted_bots,
        trusted_reviewers=trusted_reviewers,
    )


def _verify_issue_still_eligible(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    paused_label: str,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    runner_id: str | None = None,
    claim_ttl_sec: int = DEFAULT_CLAIM_TTL_SEC,
    now: float | None = None,
) -> tuple[bool, str, bool]:
    """Re-fetch live Issue state, labels, and claim comments immediately before launching `work_issue`.

    Returns `(eligible, reason, is_error)`.
    """
    try:
        proc = _run_gh(
            ["issue", "view", str(issue_number), "--json", "state,labels,comments"],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return False, f"pre_exec_fetch_failed: {error}", True
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "gh issue view failed"
        return False, f"pre_exec_fetch_failed: {detail}", True
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return False, f"pre_exec_invalid_json: {error}", True
    if not isinstance(data, dict):
        return False, "pre_exec_invalid_json: non-dict payload", True

    state = str(data.get("state") or "").strip().upper()
    if state != "OPEN":
        return False, f"pre_exec_state_{state.lower() or 'unknown'}", False

    labels = set(_extract_label_names(data.get("labels")))
    if ready_label not in labels:
        return False, "pre_exec_missing_ready_label", False

    blocking = DEFAULT_BLOCKING_LABELS | {paused_label}
    blocked_by = sorted(labels & blocking)
    if blocked_by:
        return False, f"pre_exec_blocked_by_labels:{','.join(blocked_by)}", False

    raw_comments = data.get("comments")
    if isinstance(raw_comments, list):
        enriched = _enrich_typed_issue_comments_if_needed(
            target, issue_number, raw_comments, trusted_bots=trusted_bots
        )
        if enriched is None:
            return False, "pre_exec_typed_comments_fetch_failed", True
        trusted_bodies = filter_trusted_claim_comments(
            enriched,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )
        foreign_hub = find_foreign_active_claim(
            trusted_bodies,
            own_hub_id=target.hub_id,
            own_runner_id=runner_id,
            now=now,
            ttl_sec=claim_ttl_sec,
        )
        if foreign_hub is not None:
            return False, f"claimed_by_other_hub:{foreign_hub}", False

    return True, "eligible", False


def _fetch_ready_label_event(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
) -> tuple[dict[str, Any] | None, float | None, str | None]:
    """Fetch the latest `labeled` event for `ready_label`.

    Returns `(actor_dict, created_at_epoch, lookup_error_reason)`.
    """
    ident = _split_repo_identity(target)
    if ident is None:
        return None, None, "unparseable_repo_identity"
    host, owner, repo = ident
    api_args = [
        "api",
        f"repos/{owner}/{repo}/issues/{issue_number}/events",
        "--hostname",
        host,
        "--paginate",
        "--slurp",
    ]
    try:
        proc = _run_gh(
            api_args,
            cwd=target.root,
            timeout=20,
        )
    except RuntimeError as error:
        return None, None, f"label_events_fetch_failed: {error}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        return None, None, f"label_events_fetch_failed{': ' + detail if detail else ''}"
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, None, "label_events_invalid_json"

    events: list[dict[str, Any]] = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, list):
                events.extend(e for e in page if isinstance(e, dict))
            elif isinstance(page, dict):
                events.append(page)

    for ev in reversed(events):
        if ev.get("event") != "labeled":
            continue
        lbl = ev.get("label")
        if isinstance(lbl, dict) and str(lbl.get("name") or "").strip() == ready_label:
            actor = ev.get("actor")
            if isinstance(actor, dict):
                labeled_at = _parse_iso_timestamp(ev.get("created_at") or ev.get("createdAt"))
                return actor, labeled_at, None
    return None, None, None


def _fetch_ready_label_timestamp(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
) -> float | None:
    """Return the unix epoch timestamp of the most recent `ready_label` event, or None."""
    _, labeled_at, lookup_err = _fetch_ready_label_event(
        target, issue_number, ready_label=ready_label
    )
    if lookup_err is not None:
        return None
    return labeled_at


def _fetch_live_issue_for_proposal(
    target: WorkerTarget,
    issue_number: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch the live GitHub Issue payload used for proposal-origin verification (§8 step 2).

    Deliberately omits `comments` so content outside `summary_sha` can never enter
    `issue_file` or agent prompts.
    """
    try:
        proc = _run_gh(
            [
                "issue",
                "view",
                str(issue_number),
                "--json",
                "number,title,body,labels,url,state,updatedAt",
            ],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return None, f"proposal_issue_fetch_failed:{error}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "gh issue view failed"
        return None, f"proposal_issue_fetch_failed:{detail}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return None, f"proposal_issue_fetch_invalid_json:{error}"
    if not isinstance(data, dict):
        return None, "proposal_issue_fetch_non_object"
    payload = dict(data)
    payload.setdefault("number", issue_number)
    payload["comments"] = []
    if not payload.get("repository"):
        payload["repository"] = target.repo_identity
    return payload, None


def _verify_ready_label_authorized(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    trusted_reviewers: frozenset[str],
    permission_cache: dict[str, str | None],
    disallowed_labelers: frozenset[str] = frozenset(),
    intake_catalog_path: Path | None = None,
    intake_bot_logins: frozenset[str] = frozenset(),
    approval_branch: str = "main",
    workspace: Path | None = None,
    verified_proposal_out: dict[str, Any] | None = None,
) -> tuple[bool, str, bool]:
    """Verify the most recent actor who attached `ready_label` may authorize work.

    When the latest labeler's login is listed in `[intake.handoff].bot_logins`
    (regardless of GitHub account type), authorization MUST pass full
    proposal-origin + Proposal Store verification (§8) and never falls through
    to human write-permission checks. Otherwise, non-bot labelers are authorized
    via `trusted_reviewers` or write/maintain/admin permission, and bots (or
    `disallowed_labelers`) are rejected. Returns `(authorized, reason, is_lookup_error)`.
    """
    ident = _split_repo_identity(target)
    if ident is None:
        return False, "unparseable_repo_identity", True
    host, owner, repo = ident
    latest_actor, _, lookup_err = _fetch_ready_label_event(
        target, issue_number, ready_label=ready_label
    )
    if lookup_err is not None:
        return False, lookup_err, True
    if latest_actor is None:
        return False, "ready_label_event_not_found", False

    raw_login = str(latest_actor.get("login") or "").strip().lower()
    normalized_intake_bots = {
        u.strip().lower() for u in intake_bot_logins if isinstance(u, str) and u.strip()
    }

    def _verify_proposal_issue(
        *, require_marker: bool
    ) -> tuple[bool, str, bool] | None:
        """Run §8 verification. Returns None when the Issue has no proposal-origin marker
        for this hub and `require_marker` is False."""
        if intake_catalog_path is None:
            return False, "proposal_store_unconfigured", True
        live_issue, fetch_err = _fetch_live_issue_for_proposal(target, issue_number)
        if fetch_err is not None or live_issue is None:
            return False, fetch_err or "proposal_issue_fetch_failed", True
        issue_title = str(live_issue.get("title") or "")
        issue_body = str(live_issue.get("body") or "")
        origin, body_after_marker = parse_proposal_origin_marker(issue_body)
        if origin is None:
            return (False, "proposal_origin_missing", False) if require_marker else None
        if not target.hub_id or origin.hub != target.hub_id:
            return (False, "proposal_origin_hub_mismatch", False) if require_marker else None
        work_ref = f"{owner}/{repo}#{issue_number}"
        try:
            ok, reason, meta = verify_adoption(
                intake_catalog_path,
                expected_hub_id=target.hub_id,
                origin=origin,
                issue_title=issue_title,
                issue_body_after_marker=body_after_marker,
                work_ref=work_ref,
                expected_repo_identity=target.repo_identity,
                approval_branch=approval_branch,
                workspace=workspace,
                target_root=target.root,
            )
        except (IntakeConfigError, GitError, ValueError, OSError) as exc:
            return False, f"proposal_store_error:{exc}", True
        if not ok:
            if not require_marker and origin.flow != "investigate":
                # A human may still authorize writable work on an Issue whose marker no
                # longer verifies; only an investigation must stay on its observe_only path.
                return None
            return False, reason, False
        if verified_proposal_out is not None:
            sanitized_issue = dict(live_issue)
            sanitized_issue["comments"] = []
            verified_proposal_out.clear()
            verified_proposal_out["issue"] = sanitized_issue
            verified_proposal_out["origin"] = origin
            verified_proposal_out["flow"] = origin.flow
            if meta is not None:
                verified_proposal_out["meta"] = meta
        return True, reason, False

    if raw_login and normalized_intake_bots and raw_login in normalized_intake_bots:
        verified = _verify_proposal_issue(require_marker=True)
        assert verified is not None
        return verified

    if _is_bot_author(latest_actor):
        return False, "bot_ready_labeler_disallowed", False

    login = raw_login
    if not login:
        return False, "ready_labeler_unknown", False
    if disallowed_labelers:
        normalized_disallowed = {u.strip().lower() for u in disallowed_labelers if u.strip()}
        if (
            login in normalized_disallowed
            or f"{login}[bot]" in normalized_disallowed
        ):
            return False, "machine_identity_ready_labeler_disallowed", False
    if login in trusted_reviewers:
        human_reason = f"authorized:{login}(explicit)"
    else:
        perm = _fetch_user_repo_permission(
            owner, repo, login, cwd=target.root, cache=permission_cache, hostname=host
        )
        if perm is None:
            return False, f"ready_labeler_permission_lookup_failed:{login}", True
        if perm not in _WRITE_PERMISSIONS:
            return False, f"untrusted_ready_labeler:{login}({perm})", False
        human_reason = f"authorized:{login}({perm})"
    if normalized_intake_bots:
        # A human may label a proposal Issue, for example after the handoff could not attach
        # the label. Verify it like a bot-labeled one so the adopted flow (and `observe_only`
        # for investigations) still applies.
        verified = _verify_proposal_issue(require_marker=False)
        if verified is not None:
            ok, reason, is_err = verified
            if ok:
                return True, f"{human_reason};{reason}", False
            return False, reason, is_err
    return True, human_reason, False


def _admit_issue_for_launch(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    paused_label: str,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str],
    require_authorized_labeler: bool,
    runner_id: str | None = None,
    claim_ttl_sec: int = DEFAULT_CLAIM_TTL_SEC,
    disallowed_labelers: frozenset[str] = frozenset(),
    now: float | None = None,
    intake_catalog_path: Path | None = None,
    intake_bot_logins: frozenset[str] = frozenset(),
    approval_branch: str = "main",
    workspace: Path | None = None,
    verified_proposal_out: dict[str, Any] | None = None,
) -> tuple[bool, str, bool]:
    """Live admission check run immediately before each `work_issue` launch.

    Re-checks the open-PR links (a failed lookup is an error, never "no links"), the
    latest ready-label actor with a fresh, uncached permission lookup, and finally
    the Issue's live state and labels. Returns `(admitted, reason, is_error)`.
    """
    linked, links_ok, links_err = _fetch_open_linked_issue_numbers(target)
    if not links_ok:
        return False, f"pre_exec_open_pr_scan_failed: {links_err}", True
    if issue_number in linked:
        return False, "pre_exec_open_pr_exists", False

    if require_authorized_labeler:
        auth_kwargs: dict[str, Any] = {
            "ready_label": ready_label,
            "trusted_reviewers": trusted_reviewers,
            "permission_cache": {},
        }
        if disallowed_labelers:
            auth_kwargs["disallowed_labelers"] = disallowed_labelers
        if intake_bot_logins:
            auth_kwargs["intake_catalog_path"] = intake_catalog_path
            auth_kwargs["intake_bot_logins"] = intake_bot_logins
            auth_kwargs["approval_branch"] = approval_branch
            if workspace is not None:
                auth_kwargs["workspace"] = workspace
            if verified_proposal_out is not None:
                auth_kwargs["verified_proposal_out"] = verified_proposal_out
        auth_ok, auth_reason, auth_is_error = _verify_ready_label_authorized(
            target,
            issue_number,
            **auth_kwargs,
        )
        if not auth_ok:
            return False, f"pre_exec_{auth_reason}", auth_is_error

    # Issue state and labels are checked LAST: the slower lookups above (open-PR
    # scan, permission) can take up to a minute, and a `garden:paused` label or a
    # close applied meanwhile must still stop this launch.
    still_kwargs: dict[str, Any] = {
        "ready_label": ready_label,
        "paused_label": paused_label,
        "trusted_bots": trusted_bots,
        "trusted_reviewers": trusted_reviewers,
    }
    if runner_id is not None:
        still_kwargs["runner_id"] = runner_id
    if claim_ttl_sec != DEFAULT_CLAIM_TTL_SEC:
        still_kwargs["claim_ttl_sec"] = claim_ttl_sec
    if now is not None:
        still_kwargs["now"] = now
    still_ok, reason, is_error = _verify_issue_still_eligible(
        target,
        issue_number,
        **still_kwargs,
    )
    if not still_ok:
        return False, reason, is_error

    return True, "admitted", False


def _remove_ready_label(
    target: WorkerTarget, issue_number: int, *, ready_label: str
) -> str | None:
    try:
        proc = _run_gh(
            ["issue", "edit", str(issue_number), "--remove-label", ready_label],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return str(error)
    if proc.returncode != 0:
        return proc.stderr.strip() or proc.stdout.strip() or "remove-label failed"
    return None


def _close_completed_investigation(target: WorkerTarget, issue_number: int) -> str | None:
    """Close an Issue whose investigation report was posted. Returns an error string on failure."""
    try:
        proc = _run_gh(
            ["issue", "close", str(issue_number), "--reason", "completed"],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return str(error)
    if proc.returncode != 0:
        return proc.stderr.strip() or proc.stdout.strip() or "issue close failed"
    return None


def _failure_state_path(lock_path: Path) -> Path:
    """Failure backoff state lives next to the lock file so `--once` runs share it."""
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".failures.json")


def _load_failure_state(path: Path, *, now: float) -> dict[str, dict[str, float]]:
    """Load persisted backoff state; missing or unreadable state starts empty.

    Entries whose retry deadline passed long ago are dropped so the file stays small.
    """
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("failures") if isinstance(raw, dict) else None
    state: dict[str, dict[str, float]] = {}
    if not isinstance(entries, dict):
        return state
    for key, entry in entries.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        failures = entry.get("failures")
        retry_at = entry.get("retry_at")
        if (
            isinstance(failures, bool)
            or not isinstance(failures, (int, float))
            or isinstance(retry_at, bool)
            or not isinstance(retry_at, (int, float))
            or failures < 1
        ):
            continue
        if retry_at < now - 2 * MAX_FAILURE_RETRY_SEC:
            continue
        parsed_entry: dict[str, float] = {
            "failures": float(int(failures)),
            "retry_at": float(retry_at),
        }
        raw_ts = entry.get("ts")
        if not isinstance(raw_ts, bool) and isinstance(raw_ts, (int, float)):
            parsed_entry["ts"] = float(raw_ts)
        state[key] = parsed_entry
    return state


def _save_failure_state(path: Path, state: dict[str, dict[str, float]]) -> None:
    """Atomically persist backoff state (0600) for the next worker process."""
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized: dict[str, dict[str, Any]] = {}
    for key, entry in sorted(state.items()):
        rec: dict[str, Any] = {
            "failures": int(entry["failures"]),
            "retry_at": entry["retry_at"],
        }
        if "ts" in entry:
            rec["ts"] = entry["ts"]
        serialized[key] = rec
    payload = json.dumps(
        {
            "schema_version": 1,
            "failures": serialized,
        },
        indent=2,
    )
    atomic_write_private_bytes(path, (payload + "\n").encode("utf-8"))


def _failure_key(target: WorkerTarget, issue_number: int) -> str:
    return f"{target.repo_identity}#{issue_number}"


def _record_launch_outcome(
    failure_state: dict[str, dict[str, float]],
    key: str,
    *,
    failed: bool,
    now: float,
    retry_base_sec: int,
    prior_failures: int = 0,
) -> float | None:
    """Update per-Issue failure backoff. Returns the retry deadline when deferred."""
    if not failed:
        failure_state.pop(key, None)
        return None
    entry = failure_state.setdefault(key, {"failures": 0.0, "retry_at": 0.0, "ts": float(now)})
    base_failures = max(int(entry.get("failures", 0)), int(prior_failures))
    next_failures = base_failures + 1
    delay = min(retry_base_sec * (2 ** (next_failures - 1)), MAX_FAILURE_RETRY_SEC)
    entry["failures"] = float(next_failures)
    entry["retry_at"] = float(now + delay)
    entry["ts"] = float(now)
    return entry["retry_at"]


def _reflect_blocked(work_res: dict[str, Any]) -> bool:
    reflect = work_res.get("reflect")
    return isinstance(reflect, dict) and reflect.get("allowed_action") == "blocked"


def _check_worker_target_flow_ready(
    target: WorkerTarget,
    *,
    flow_name: str | None,
    approval_branch: str,
    allow_investigate_fallback: bool = False,
) -> tuple[str, str] | None:
    """Return `("skip", reason)` or `("error", detail)` if target cannot run a worker flow, else `None`.

    With `allow_investigate_fallback`, a target whose default flow is unavailable but whose
    `investigate` flow is `observe_only` returns `("investigate_only", reason)`: only Issues
    verified as investigate-origin proposals may launch there.

    Synthetic test targets without `.garden/garden.toml` are not pre-filtered so existing
    unit tests that mock `work_issue` directly continue to exercise polling logic.
    """
    if target.garden_dir is not None:
        try:
            layout = resolve_garden_layout(target.root, garden_dir=target.garden_dir)
            anchor = verify_trust_anchor(
                layout.config_repo_root,
                layout.definition_rel_path,
                approval_branch=approval_branch,
                spec_base_rel_dir=layout.spec_base_rel_dir,
            )
        except (DefinitionError, GitError) as error:
            return ("error", f"trust_anchor_failed: {error}")
    else:
        if not (target.root / ".garden" / "garden.toml").is_file():
            return None
        try:
            anchor = verify_trust_anchor(target.root, approval_branch=approval_branch)
        except (DefinitionError, GitError) as error:
            return ("error", f"trust_anchor_failed: {error}")
    definition = anchor.active_definition
    try:
        if flow_name:
            ensure_flow_available(definition, flow_name)
        elif definition.flows_synthesized and "implement" not in definition.flows:
            ensure_flow_available(definition, "implement")
    except DefinitionError as error:
        if allow_investigate_fallback and "investigate" in definition.flows:
            inv_flow = definition.flows["investigate"]
            inv_mode = (
                inv_flow.delegation.mode
                if inv_flow.delegation is not None
                else definition.delegation.mode
            )
            if inv_mode == "observe_only":
                return ("investigate_only", str(error))
        return ("skip", str(error))
    return None


def _inspect_work_issue_gates(
    target: WorkerTarget,
    raw_issues: list[dict[str, Any]],
    *,
    paused_label: str,
) -> tuple[set[int], set[int], list[str]]:
    """Inspect tracking Issues (`garden:paused`) and `depends_on` Issues for work-marker candidates.

    Performs zero GitHub API calls when no Issue carries a `<!-- garden:work v1 ... -->` marker.
    Fails closed: if a lookup errors, treats a tracking Issue as paused and a dependency as
    unresolved so blocked/paused work is never launched on API error.
    """
    tracking_nums: set[int] = set()
    dep_nums: set[int] = set()
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        marker = parse_work_marker(str(item.get("body") or ""))
        if marker is None:
            continue
        ti = marker.get("tracking_issue")
        if is_strict_int(ti):
            tracking_nums.add(ti)
        dep_nums.update(marker.get("depends_on", ()))

    if not tracking_nums and not dep_nums:
        return set(), set(), []

    paused_tracking: set[int] = set()
    unresolved_deps: set[int] = set()
    errors: list[str] = []
    cache: dict[int, tuple[str, str, set[str]] | None] = {}

    for num in sorted(tracking_nums | dep_nums):
        try:
            proc = _run_gh(
                ["issue", "view", str(num), "--json", "state,stateReason,labels"],
                cwd=target.root,
                gh_repo=target.gh_repo,
                timeout=20,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "gh issue view failed")
            parsed = json.loads(proc.stdout)
            if not isinstance(parsed, dict):
                raise ValueError("gh issue view returned non-dict JSON")
            state = str(parsed.get("state") or "OPEN").strip().upper()
            state_reason = str(parsed.get("stateReason") or "").strip().upper()
            lbls = set(_extract_label_names(parsed.get("labels")))
            cache[num] = (state, state_reason, lbls)
        except (RuntimeError, json.JSONDecodeError, ValueError) as error:
            cache[num] = None
            errors.append(f"work_gate_lookup_failed:#{num}: {error}")

    for ti in tracking_nums:
        info = cache.get(ti)
        if info is None or paused_label in info[2]:
            paused_tracking.add(ti)

    for dep in dep_nums:
        info = cache.get(dep)
        if (
            info is None
            or info[0] != "CLOSED"
            or info[1] != "COMPLETED"
            or "garden:needs-human" in info[2]
        ):
            unresolved_deps.add(dep)

    return paused_tracking, unresolved_deps, errors


def _pr_author_matches_self(author_raw: Any, own_logins: frozenset[str]) -> bool:
    """Return True if PR author matches one of the worker's own authenticated logins with Bot/User parity."""
    normalized_own = {u.strip().lower() for u in own_logins if u.strip()}
    if not normalized_own:
        return False
    login = ""
    if isinstance(author_raw, dict):
        login = str(author_raw.get("login") or "").strip().lower()
    elif isinstance(author_raw, str):
        login = author_raw.strip().lower()
    if not login:
        return False
    own_bot_apps = {u for u in normalized_own if u.endswith("[bot]") and len(u) > 5}
    own_bot_slugs = {u[:-5] for u in own_bot_apps}
    own_users = normalized_own - own_bot_apps
    if _is_bot_author(author_raw):
        return (
            login in own_bot_apps
            or f"{login}[bot]" in own_bot_apps
            or login in own_bot_slugs
        )
    return login in own_users


def _fetch_open_prs_for_care(
    target: WorkerTarget,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch open PR metadata (author, labels, linked issues) for cloud PR-care passes (§6.6)."""
    ident = _split_repo_identity(target)
    if ident is None:
        return [], False, f"unparseable repo identity: {target.repo_identity}"
    host, owner, repo = ident
    try:
        proc = _run_gh(
            [
                "api",
                "graphql",
                "--hostname",
                host,
                "--paginate",
                "--slurp",
                "-f",
                f"query={_OPEN_PRS_FOR_CARE_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
            ],
            cwd=target.root,
            timeout=60,
        )
    except RuntimeError as error:
        return [], False, str(error)
    if proc.returncode != 0:
        return (
            [],
            False,
            proc.stderr.strip() or proc.stdout.strip() or "gh api graphql (open PR care) failed",
        )
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return [], False, f"invalid open PR care JSON: {error}"
    if isinstance(pages, dict):
        pages = [pages]
    if not isinstance(pages, list):
        return [], False, "open PR care query returned non-list JSON"

    prs: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, dict):
            return [], False, "open PR care query returned a non-object page"
        if page.get("errors"):
            return [], False, f"open PR care query errors: {page['errors']}"
        repository = (page.get("data") or {}).get("repository")
        if not isinstance(repository, dict):
            return [], False, "open PR care query returned no repository"
        nodes = (repository.get("pullRequests") or {}).get("nodes")
        if not isinstance(nodes, list):
            return [], False, "open PR care query returned no pullRequests.nodes"
        for pr in nodes:
            if not isinstance(pr, dict):
                continue
            num = pr.get("number")
            if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
                continue
            raw_lbls = pr.get("labels")
            lbl_nodes = raw_lbls.get("nodes") if isinstance(raw_lbls, dict) else raw_lbls
            prs.append(
                {
                    "number": num,
                    "url": str(pr.get("url") or "").strip(),
                    "created_at": str(pr.get("createdAt") or pr.get("created_at") or "").strip(),
                    "author": pr.get("author"),
                    "labels": _extract_label_names(lbl_nodes),
                    "linked_issues": sorted(
                        _linked_issue_numbers_from_pr(pr, host=host, owner=owner, repo=repo)
                    ),
                }
            )
    return prs, True, None


def _issue_has_trusted_work_pr_marker(
    target: WorkerTarget,
    issue_number: int,
    *,
    pr_number: int,
    hub_id: str,
    trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
    comments_cache: dict[tuple[str, int], list[str] | None],
) -> bool:
    """Verify a trusted `work_pr_created` marker on `issue_number` links `pr_number` to `hub_id`."""
    cache_key = (target.repo_identity, issue_number)
    if cache_key not in comments_cache:
        comments_cache[cache_key] = _fetch_issue_claim_comments(
            target,
            issue_number,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )
    bodies = comments_cache[cache_key]
    if not bodies:
        return False
    want_pr = str(pr_number)
    for body in bodies:
        for marker in parse_garden_markers(body):
            if (
                marker.get("kind") == "work_pr_created"
                and marker.get("hub") == hub_id
                and marker.get("pr") == want_pr
            ):
                return True
    return False


def _pr_care_state_path(lock_path: Path) -> Path:
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".pr_care.json")


def _load_pr_care_state(path: Path, *, now: float) -> dict[str, float]:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("pr_care") if isinstance(raw, dict) else None
    state: dict[str, float] = {}
    if not isinstance(entries, dict):
        return state
    cutoff = now - 7 * 24 * 3600
    for key, ts_val in entries.items():
        if (
            isinstance(key, str)
            and not isinstance(ts_val, bool)
            and isinstance(ts_val, (int, float))
            and float(ts_val) >= cutoff
        ):
            state[key] = float(ts_val)
    return state


def _save_pr_care_state(path: Path, state: dict[str, float]) -> None:
    payload = json.dumps(
        {"schema_version": 1, "pr_care": dict(sorted(state.items()))},
        indent=2,
    )
    atomic_write_private_bytes(path, (payload + "\n").encode("utf-8"))


def _pr_care_key(target: WorkerTarget, pr_number: int) -> str:
    return f"{target.repo_identity}#pr{pr_number}"


def _verify_pr_still_care_eligible(
    target: WorkerTarget,
    pr_number: int,
    *,
    paused_label: str,
    allow_pr_ready: bool = False,
) -> tuple[bool, str, bool]:
    """Re-fetch live PR state and blocking labels immediately before changing the PR.

    `allow_pr_ready` is for the check just before `garden:pr-ready` itself comes off.
    """
    try:
        proc = _run_gh(
            ["pr", "view", str(pr_number), "--json", "state,labels"],
            cwd=target.root,
            gh_repo=target.gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return False, f"pr_pre_exec_fetch_failed: {error}", True
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "gh pr view failed"
        return False, f"pr_pre_exec_fetch_failed: {detail}", True
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return False, f"pr_pre_exec_invalid_json: {error}", True
    if not isinstance(data, dict):
        return False, "pr_pre_exec_invalid_json: non-dict payload", True
    state = str(data.get("state") or "").strip().upper()
    if state != "OPEN":
        return False, f"pr_pre_exec_state_{state.lower() or 'unknown'}", False
    labels = set(_extract_label_names(data.get("labels")))
    blocking = _PR_CARE_BLOCKING_LABELS | {paused_label}
    if allow_pr_ready:
        blocking -= {PR_READY_LABEL}
    blocked_by = sorted(labels & blocking)
    if blocked_by:
        return False, f"pr_pre_exec_blocked_by_labels:{','.join(blocked_by)}", False
    return True, "eligible", False


def _remove_pr_ready_label(target: WorkerTarget, pr_number: int) -> None:
    proc = _run_gh(
        ["issue", "edit", str(pr_number), "--remove-label", PR_READY_LABEL],
        cwd=target.root,
        gh_repo=target.gh_repo,
        timeout=20,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "remove-label failed"
        raise RuntimeError(f"could not remove {PR_READY_LABEL}: {detail}")


def _pr_ready_removed(pr: dict[str, Any]) -> dict[str, list[str]]:
    """The result field that tells why `garden:pr-ready` came off (in a dry run, would)."""
    reasons = pr.get("pr_ready_removed")
    return {"pr_ready_removed": reasons} if reasons else {}


def _pending_usage_path(lock_path: Path) -> Path:
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".pending_usage.json")


def _load_pending_usage(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise ValueError(f"corrupt pending usage file: {path}")
    return [e for e in raw["entries"] if isinstance(e, dict) and isinstance(e.get("exec_id"), str)]


def _save_pending_usage(path: Path, entries: list[dict[str, Any]]) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    if not entries:
        path.unlink(missing_ok=True)
        return
    payload = (json.dumps({"schema_version": 1, "entries": entries}, indent=2) + "\n").encode("utf-8")
    atomic_write_private_bytes(path, payload)


def _record_and_spool_usage(
    state_data: dict[str, Any],
    *,
    cost_usd: float | None,
    cost_unknown: bool,
    fallback_max_cost_usd: float | None,
    runs_delta: int,
    date_str: str,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
    settle_reservation_id: str | None = None,
) -> dict[str, Any]:
    exec_id = f"usage-{uuid.uuid4().hex}"
    if settle_reservation_id:
        in_flight = state_data.get("in_flight_reservations")
        if isinstance(in_flight, dict):
            in_flight.pop(settle_reservation_id, None)
    res = record_ledger_usage(
        state_data,
        cost_usd=cost_usd,
        cost_unknown=cost_unknown,
        fallback_max_cost_usd=fallback_max_cost_usd,
        runs_delta=runs_delta,
        date_str=date_str,
        exec_id=exec_id,
    )
    if cycle_usage_entries is not None:
        entry: dict[str, Any] = {
            "exec_id": exec_id,
            "date": date_str,
            "cost_usd": cost_usd,
            "cost_unknown": cost_unknown,
            "fallback_max_cost_usd": fallback_max_cost_usd,
            "runs_delta": runs_delta,
        }
        if settle_reservation_id:
            entry["settle_reservation_id"] = settle_reservation_id
        cycle_usage_entries.append(entry)
    return res


def _record_watch_round_usage(
    state_data: dict[str, Any],
    round_res: dict[str, Any],
    *,
    date_str: str,
    reserved_credit: list[int] | None = None,
    reserved_ids: list[str] | None = None,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
) -> bool:
    """Record a single PR-watch fix round into the daily ledger if an agent was invoked."""
    if round_res.get("usage_reported"):
        return False
    invoked = round_res.get("agent_invoked")
    if invoked is False:
        return False
    step_cost = round_res.get("cost_usd")
    if invoked is None and not (
        round_res.get("pushed")
        or step_cost is None
        or (isinstance(step_cost, (int, float)) and not isinstance(step_cost, bool) and float(step_cost) > 0.0)
    ):
        return False
    runs_delta = 1
    if reserved_credit is not None and reserved_credit[0] > 0:
        consume = min(runs_delta, reserved_credit[0])
        runs_delta -= consume
        reserved_credit[0] -= consume
    settle_id = reserved_ids.pop(0) if reserved_ids else None
    _record_and_spool_usage(
        state_data,
        cost_usd=step_cost,
        cost_unknown=(step_cost is None),
        fallback_max_cost_usd=round_res.get("max_cost_usd"),
        runs_delta=runs_delta,
        date_str=date_str,
        cycle_usage_entries=cycle_usage_entries,
        settle_reservation_id=settle_id,
    )
    return True


def _record_watch_result_usage(
    state_data: dict[str, Any],
    wres: dict[str, Any],
    *,
    date_str: str,
    reserved_credit: list[int] | None = None,
    reserved_ids: list[str] | None = None,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
) -> None:
    """Fallback ledger recording from a `watch_pr` return dict when callbacks did not fire."""
    executed_rounds = wres.get("rounds")
    if isinstance(executed_rounds, list):
        for r in executed_rounds:
            if isinstance(r, dict):
                _record_watch_round_usage(
                    state_data,
                    r,
                    date_str=date_str,
                    reserved_credit=reserved_credit,
                    reserved_ids=reserved_ids,
                    cycle_usage_entries=cycle_usage_entries,
                )
        return
    if (
        int(wres.get("rounds_used", 0)) > 0
        or bool(wres.get("cost_unknown"))
        or (wres.get("cost_usd") is not None and float(wres.get("cost_usd") or 0.0) > 0.0)
    ):
        runs_delta = 1
        if reserved_credit is not None and reserved_credit[0] > 0:
            consume = min(runs_delta, reserved_credit[0])
            runs_delta -= consume
            reserved_credit[0] -= consume
        settle_id = reserved_ids.pop(0) if reserved_ids else None
        _record_and_spool_usage(
            state_data,
            cost_usd=wres.get("cost_usd"),
            cost_unknown=bool(wres.get("cost_unknown", False)),
            fallback_max_cost_usd=wres.get("fallback_max_cost_usd"),
            runs_delta=runs_delta,
            date_str=date_str,
            cycle_usage_entries=cycle_usage_entries,
            settle_reservation_id=settle_id,
        )


def _record_work_usage_payload(
    state_data: dict[str, Any],
    usage_info: dict[str, Any],
    *,
    date_str: str,
    reserved_credit: list[int] | None = None,
    reserved_ids: list[str] | None = None,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
) -> bool:
    """Record a `work_issue` flow execution into the daily ledger (fail-closed on usage activity)."""
    if usage_info.get("skipped_duplicate"):
        return False
    raw_usage = usage_info.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    agent_steps = usage_info.get("agent_steps_executed")
    has_usage_activity = (
        bool(usage.get("cost_unknown"))
        or int(usage.get("input_tokens") or 0) > 0
        or int(usage.get("output_tokens") or 0) > 0
        or (
            usage.get("cost_usd") is not None
            and not isinstance(usage.get("cost_usd"), bool)
            and float(usage.get("cost_usd") or 0.0) > 0.0
        )
    )
    if isinstance(agent_steps, int) and not isinstance(agent_steps, bool):
        ran_agent = agent_steps > 0 or has_usage_activity
        runs_delta = max(agent_steps, 1) if ran_agent else 0
    else:
        ran_agent = has_usage_activity or isinstance(raw_usage, dict)
        runs_delta = 1 if ran_agent else 0
    if not ran_agent:
        return False
    if reserved_credit is not None and reserved_credit[0] > 0:
        consume = min(runs_delta, reserved_credit[0])
        runs_delta -= consume
        reserved_credit[0] -= consume
    settle_id = reserved_ids.pop(0) if reserved_ids else None
    _record_and_spool_usage(
        state_data,
        cost_usd=usage.get("cost_usd"),
        cost_unknown=bool(usage.get("cost_unknown", usage.get("cost_usd") is None)),
        fallback_max_cost_usd=usage_info.get("max_cost_usd"),
        runs_delta=runs_delta,
        date_str=date_str,
        cycle_usage_entries=cycle_usage_entries,
        settle_reservation_id=settle_id,
    )
    return True


# What takes `garden:pr-ready` off again. Other states (running checks, a moved base branch,
# a pending review) either pass by themselves or are the merging person's call.
_STALE_PR_READY_REASONS = ("merge_conflict", "failed_checks:", "unresolved_reviews:")


def _stale_pr_ready_reasons(status: dict[str, Any]) -> list[str]:
    """Why a `garden:pr-ready` PR is no longer ready, from a `watch_pr(dry_run=True)` result."""
    if status.get("status") != "needs_fix":
        return []
    return [r for r in status.get("reasons") or [] if r.startswith(_STALE_PR_READY_REASONS)]


def _care_for_open_prs(
    resolved_targets: list[WorkerTarget],
    *,
    paused_label: str,
    flow_name: str | None,
    agent_name: str | None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    fallback_agents_strict: bool = False,
    approval_branch: str,
    watch_poll_sec: int,
    watch_max_rounds: int,
    watch_max_wait_sec: int,
    dry_run: bool,
    max_prs_per_run: int,
    trusted_bots: frozenset[str],
    claim_trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
    own_pr_authors: frozenset[str],
    own_pr_authors_by_host: dict[str, frozenset[str]] | None = None,
    sandbox_cmd: tuple[str, ...],
    trust_pr_code: bool,
    should_stop: Callable[[], bool] | None,
    pr_care_state: dict[str, float] | None = None,
    clock: Callable[[], float] = time.time,
    state_data: dict[str, Any] | None = None,
    daily_cost_usd: float | None = None,
    daily_max_runs: int | None = None,
    budget_blocked_reason: str | None = None,
    reserve_agent_run: Callable[..., tuple[bool, str | None, bool, str | None]] | None = None,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
    skip_waiting: bool = False,
    loop_share: tuple[str, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]], bool]:
    """Run one `watch_pr(..., once=True)` pass over this plane's open PRs before Issue pickup (§6.6).

    A PR labeled `garden:pr-ready` only has its state read, without an agent. When that finds a
    conflict, a failed check or an unresolved review, the label comes off and the PR joins the
    pass, with the reasons in `pr_ready_removed`. `max_prs_per_run` counts the PRs in the pass,
    not the ones whose state was read. `skip_waiting` (planning only) leaves out PRs that only wait
    for a check or a review, so that they alone do not start a lane.

    Returns `(processed, selected, skipped, errors, stop_requested)`.
    """
    processed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    stop_requested = False

    if not own_pr_authors and not own_pr_authors_by_host:
        skipped.append({"repo": "*", "pr_number": None, "reason": "pr_care_unknown_self_login"})
        return processed, [], skipped, errors, stop_requested

    blocking = _PR_CARE_BLOCKING_LABELS | {paused_label}
    comments_cache: dict[tuple[str, int], list[str] | None] = {}
    eligible: list[dict[str, Any]] = []

    def _own_authors(target: WorkerTarget) -> frozenset[str]:
        if own_pr_authors_by_host is None:
            return own_pr_authors
        ident = _split_repo_identity(target)
        host = ident[0] if ident is not None else "github.com"
        return own_pr_authors_by_host.get(host, frozenset())

    for target in resolved_targets:
        if not target.hub_id:
            continue
        target_own_authors = _own_authors(target)
        if not target_own_authors:
            skipped.append(
                {
                    "repo": target.repo_id,
                    "pr_number": None,
                    "reason": "pr_care_unknown_self_login",
                }
            )
            continue
        open_prs, ok, err = _fetch_open_prs_for_care(target)
        if not ok:
            errors.append({"repo": target.repo_id, "error": f"pr_care_scan_failed: {err}"})
            continue
        for pr in open_prs:
            pr_num = pr["number"]
            label_set = set(pr["labels"])
            blocked_by = sorted(label_set & blocking)
            blocked_skip = {
                "repo": target.repo_id,
                "pr_number": pr_num,
                "reason": f"pr_blocked_by_labels:{','.join(blocked_by)}",
            }
            if blocked_by and blocked_by != [PR_READY_LABEL]:
                skipped.append(blocked_skip)
                continue
            if not _pr_author_matches_self(pr.get("author"), target_own_authors):
                skipped.append(
                    {
                        "repo": target.repo_id,
                        "pr_number": pr_num,
                        "reason": "pr_author_not_own_machine_identity",
                    }
                )
                continue
            linked_issues = pr.get("linked_issues") or []
            if not linked_issues:
                skipped.append(
                    {
                        "repo": target.repo_id,
                        "pr_number": pr_num,
                        "reason": "pr_no_linked_issue",
                    }
                )
                continue
            matched_hub = any(
                _issue_has_trusted_work_pr_marker(
                    target,
                    issue_num,
                    pr_number=pr_num,
                    hub_id=target.hub_id,
                    trusted_bots=claim_trusted_bots,
                    trusted_reviewers=trusted_reviewers,
                    comments_cache=comments_cache,
                )
                for issue_num in linked_issues
            )
            if not matched_hub:
                skipped.append(
                    {
                        "repo": target.repo_id,
                        "pr_number": pr_num,
                        "reason": "pr_missing_trusted_work_pr_marker",
                    }
                )
                continue
            if blocked_by:
                try:
                    stale_reasons = _stale_pr_ready_reasons(
                        watch_pr(
                            target.root,
                            pr_num,
                            approval_branch=approval_branch,
                            dry_run=True,
                            once=True,
                            trusted_bots=trusted_bots,
                            trusted_reviewers=trusted_reviewers,
                            garden_dir=target.garden_dir,
                            hub_id=target.hub_id,
                        )
                    )
                    if stale_reasons and not dry_run:
                        still_ok, pre_reason, pre_is_err = _verify_pr_still_care_eligible(
                            target, pr_num, paused_label=paused_label, allow_pr_ready=True
                        )
                        if pre_is_err:
                            raise RuntimeError(pre_reason)
                        if not still_ok:
                            skipped.append(blocked_skip | {"reason": pre_reason})
                            continue
                        _remove_pr_ready_label(target, pr_num)
                except (DefinitionError, GitError, ValueError, RuntimeError, OSError) as error:
                    detail = f"pr_ready_check_failed: {error}"
                    skipped.append(
                        {"repo": target.repo_id, "pr_number": pr_num, "reason": detail}
                    )
                    errors.append({"repo": target.repo_id, "error": f"pr #{pr_num} {detail}"})
                    continue
                if not stale_reasons:
                    skipped.append(blocked_skip)
                    continue
                pr = pr | {"pr_ready_removed": stale_reasons}
            elif skip_waiting:
                try:
                    status = watch_pr(
                        target.root,
                        pr_num,
                        approval_branch=approval_branch,
                        dry_run=True,
                        once=True,
                        trusted_bots=trusted_bots,
                        trusted_reviewers=trusted_reviewers,
                        garden_dir=target.garden_dir,
                        hub_id=target.hub_id,
                    )
                except (DefinitionError, GitError, ValueError, RuntimeError, OSError):
                    status = {}  # the lane reports the failure
                if status.get("status") == "waiting":
                    reasons = ",".join(str(r) for r in status.get("reasons") or [])
                    skipped.append(
                        {
                            "repo": target.repo_id,
                            "pr_number": pr_num,
                            "reason": f"pr_waiting:{reasons}",
                        }
                    )
                    continue
            eligible.append({"target": target, "pr": pr})

    care_state = pr_care_state if pr_care_state is not None else {}
    eligible.sort(
        key=lambda item: (
            care_state.get(_pr_care_key(item["target"], item["pr"]["number"]), 0.0),
            item["pr"]["created_at"],
            item["pr"]["number"],
            item["target"].repo_id,
        )
    )

    selected_items = eligible[:max_prs_per_run]
    for overflow in eligible[max_prs_per_run:]:
        skipped.append(
            {
                "repo": overflow["target"].repo_id,
                "pr_number": overflow["pr"]["number"],
                "reason": "max_prs_per_run_reached",
                **_pr_ready_removed(overflow["pr"]),
            }
        )

    selected_summary = [
        {
            "repo": item["target"].repo_id,
            "pr_number": item["pr"]["number"],
            "pr_url": item["pr"]["url"],
            "created_at": item["pr"]["created_at"],
            **_pr_ready_removed(item["pr"]),
        }
        for item in selected_items
    ]
    if dry_run:
        return processed, selected_summary, skipped, errors, stop_requested

    for item in selected_items:
        target = item["target"]
        pr = item["pr"]
        pr_num = pr["number"]
        if should_stop is not None and should_stop():
            stop_requested = True
            skipped.append(
                {
                    "repo": target.repo_id,
                    "pr_number": pr_num,
                    "reason": "stop_requested",
                    **_pr_ready_removed(pr),
                }
            )
            continue
        still_ok, pre_reason, pre_is_err = _verify_pr_still_care_eligible(
            target, pr_num, paused_label=paused_label
        )
        if not still_ok:
            skipped.append(
                {
                    "repo": target.repo_id,
                    "pr_number": pr_num,
                    "reason": pre_reason,
                    **_pr_ready_removed(pr),
                }
            )
            if pre_is_err:
                errors.append(
                    {"repo": target.repo_id, "error": f"pr #{pr_num} {pre_reason}"}
                )
            continue
        watch_extra: dict[str, Any] = {}
        if target.garden_dir is not None:
            watch_extra["garden_dir"] = target.garden_dir
        if target.hub_id is not None:
            watch_extra["hub_id"] = target.hub_id
        if claim_trusted_bots:
            # The runner that opened the PR may have recorded rounds and addressed findings on it.
            watch_extra["claim_trusted_bots"] = claim_trusted_bots | _own_authors(target)
        if worker_default_agent is not None:
            watch_extra["worker_default_agent"] = worker_default_agent
        if fallback_agents:
            watch_extra["fallback_agents"] = tuple(fallback_agents)
        if fallback_agents_strict:
            watch_extra["fallback_agents_strict"] = True
        today_utc = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d")
        allow_fixes = budget_blocked_reason is None
        if allow_fixes and state_data is not None:
            within_budget, _ = check_daily_budget(
                state_data,
                daily_cost_usd=daily_cost_usd,
                daily_max_runs=daily_max_runs,
                loop_share=loop_share,
                date_str=today_utc,
            )
            allow_fixes = within_budget
        if not allow_fixes:
            watch_extra["allow_agent_fixes"] = False
        round_cb_fired = False
        pr_reserved_credit = [0]
        pr_reserved_ids: list[str] = []
        if state_data is not None:
            def _can_run_care_fix(
                est_cost: float = 0.0, _day: str = today_utc
            ) -> tuple[bool, str | None]:
                if reserve_agent_run is not None:
                    ok_res, r_reason, is_err, res_id = reserve_agent_run(
                        "pr_fix", reserved_cost_usd=est_cost
                    )
                    if ok_res:
                        pr_reserved_credit[0] += 1
                        if res_id and est_cost > 0.0:
                            pr_reserved_ids.append(res_id)
                        return True, None
                    if is_err and r_reason:
                        errors.append({"repo": target.repo_id, "error": f"pr #{pr_num} {r_reason}"})
                    return False, r_reason
                within, b_reason = check_daily_budget(
                    state_data,
                    daily_cost_usd=daily_cost_usd,
                    daily_max_runs=daily_max_runs,
                    loop_share=loop_share,
                    date_str=_day,
                )
                return within, b_reason

            def _on_care_agent_usage(u_info: dict[str, Any], _day: str = today_utc) -> None:
                nonlocal round_cb_fired
                round_cb_fired = True
                _record_watch_round_usage(
                    state_data,
                    u_info,
                    date_str=_day,
                    reserved_credit=pr_reserved_credit,
                    reserved_ids=pr_reserved_ids,
                    cycle_usage_entries=cycle_usage_entries,
                )

            def _on_care_round(round_res: dict[str, Any], _day: str = today_utc) -> None:
                nonlocal round_cb_fired
                round_cb_fired = True
                _record_watch_round_usage(
                    state_data,
                    round_res,
                    date_str=_day,
                    reserved_credit=pr_reserved_credit,
                    reserved_ids=pr_reserved_ids,
                    cycle_usage_entries=cycle_usage_entries,
                )

            if allow_fixes:
                watch_extra["can_run_agent_fix"] = _can_run_care_fix
            watch_extra["on_agent_usage"] = _on_care_agent_usage
            watch_extra["on_round_complete"] = _on_care_round
        try:
            wres = watch_pr(
                target.root,
                pr_num,
                flow_name=flow_name,
                agent_name=agent_name,
                approval_branch=approval_branch,
                poll_interval_sec=watch_poll_sec,
                max_rounds=watch_max_rounds,
                max_wait_sec=watch_max_wait_sec,
                dry_run=False,
                once=True,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
                **watch_extra,
            )
            care_state[_pr_care_key(target, pr_num)] = clock()
            if state_data is not None and not round_cb_fired:
                _record_watch_result_usage(
                    state_data,
                    wres,
                    date_str=today_utc,
                    reserved_credit=pr_reserved_credit,
                    reserved_ids=pr_reserved_ids,
                    cycle_usage_entries=cycle_usage_entries,
                )
            processed.append(
                {
                    "repo": target.repo_id,
                    "pr_number": pr_num,
                    "pr_url": wres.get("pr_url") or pr["url"],
                    "status": wres.get("status"),
                    "reasons": list(wres.get("reasons") or []),
                    "rounds_used": int(wres.get("rounds_used", 0)),
                    "cost_usd": wres.get("cost_usd"),
                    "cost_unknown": bool(wres.get("cost_unknown", False)),
                    "round_marker_warning": wres.get("round_marker_warning"),
                    "label_warning": wres.get("label_warning"),
                    "exit_code": int(wres.get("exit_code", 0)),
                    **_pr_ready_removed(pr),
                }
            )
        except (DefinitionError, GitError, ValueError, RuntimeError, OSError) as error:
            care_state[_pr_care_key(target, pr_num)] = clock()
            processed.append(
                {
                    "repo": target.repo_id,
                    "pr_number": pr_num,
                    "pr_url": pr["url"],
                    "status": "error",
                    "error": str(error),
                    "exit_code": 1,
                    **_pr_ready_removed(pr),
                }
            )

    return processed, selected_summary, skipped, errors, stop_requested


def _approved_definition(target: WorkerTarget, *, approval_branch: str) -> GardenDefinition | None:
    """The approved garden definition; None for a target without one."""
    if target.garden_dir is None and not (target.root / ".garden" / "garden.toml").is_file():
        return None
    layout = resolve_garden_layout(target.root, garden_dir=target.garden_dir)
    anchor = verify_trust_anchor(
        layout.config_repo_root,
        layout.definition_rel_path,
        approval_branch=approval_branch,
        spec_base_rel_dir=layout.spec_base_rel_dir,
    )
    return anchor.active_definition


def _garden_max_duration_sec(target: WorkerTarget, *, approval_branch: str) -> int | None:
    """The approved garden definition's `max_duration_sec`; flows cannot exceed it."""
    definition = _approved_definition(target, approval_branch=approval_branch)
    return definition.delegation.max_duration_sec if definition is not None else None


def poll_worker_once(
    resolved_targets: list[WorkerTarget],
    *,
    ready_label: str = DEFAULT_READY_LABEL,
    priority_label: str = DEFAULT_PRIORITY_LABEL,
    paused_label: str = DEFAULT_PAUSED_LABEL,
    flow_name: str | None = None,
    agent_name: str | None = None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    fallback_agents_strict: bool = False,
    base_branch: str = "main",
    approval_branch: str = "main",
    max_issues: int = 1,
    watch: bool = True,
    watch_poll_sec: int = 30,
    watch_max_rounds: int = 3,
    watch_max_wait_sec: int = 1800,
    dry_run: bool = False,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    require_authorized_labeler: bool = True,
    failure_state: dict[str, dict[str, float]] | None = None,
    failure_retry_sec: int = DEFAULT_FAILURE_RETRY_SEC,
    should_stop: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.time,
    runner_id: str | None = None,
    claim_ttl_sec: int | None = None,
    claim_trusted_bots: frozenset[str] | None = None,
    disallowed_ready_labelers: frozenset[str] = frozenset(),
    care_open_prs: bool | None = None,
    max_prs_per_run: int = DEFAULT_MAX_PRS_PER_RUN,
    own_pr_authors: frozenset[str] = frozenset(),
    own_pr_authors_by_host: dict[str, frozenset[str]] | None = None,
    pr_care_state: dict[str, float] | None = None,
    state_data: dict[str, Any] | None = None,
    daily_cost_usd: float | None = None,
    daily_max_runs: int | None = None,
    budget_blocked_reason: str | None = None,
    reserve_agent_run: Callable[..., tuple[bool, str | None, bool, str | None]] | None = None,
    cycle_usage_entries: list[dict[str, Any]] | None = None,
    intake_catalog_path: Path | None = None,
    intake_bot_logins: frozenset[str] = frozenset(),
    workspace: Path | None = None,
    plan_schedule: Callable[
        [list[ScheduleItem], dict[str, set[int]], int | None, list[str]], dict[str, Any]
    ]
    | None = None,
    planning_only: bool = False,
    only_issues: Collection[int] | None = None,
    lane_runner_ids: Callable[[str], Collection[str]] | None = None,
    confirm_launch: Callable[[ScheduleItem, int], tuple[str, bool] | None] | None = None,
    care_only: bool = False,
    care_repo_ids: Collection[str] | None = None,
    loop_share: tuple[str, int] | None = None,
    other_runner_repos: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a single poll cycle across resolved_targets, processing up to max_issues.

    In cloud mode (`runner_id` set), runs a bounded "PR care" pass (`watch_pr --once`
    up to `max_prs_per_run`) BEFORE Issue pickup and invokes `work_issue(..., watch=False)`
    so timed-out or short-lived runners never orphan open PRs (§6.6).

    `failure_state` (persisted across cycles and `--once` launches by `run_worker`) defers Issues whose
    launch failed, with exponential backoff, so a repeatedly failing Issue does not
    monopolize the launch slot. When `target.hub_id` is configured, failure backoff is also
    read from and written to `garden:claim` release markers so stateless/cloud runners honor
    exponential backoff across fresh environments, while re-applying `garden:ready` after
    the failure timestamp clears backoff immediately. `should_stop` is checked before every launch.

    `plan_schedule` receives the authorized candidates, those only waiting for a `garden:work`
    dependency, the unmet dependencies per garden, the runs left today, and (in a dry run) the
    gardens whose PRs need care. Its result is reported as `schedule`. Without `confirm_launch` it does not change what is launched. With it,
    only the planned Issues launch, in plan order, and none do when the plan failed. It is called
    before the admission checks with the item and the number already launched, and returns
    `(reason, is_error)` to refuse.

    `planning_only` goes with `dry_run`: the lanes do the work later. `only_issues` limits a lane
    to its own Issues. `lane_runner_ids` names a garden's lanes, whose leftover claims do not keep
    an Issue out of a new plan.

    `care_only` (a PR care loop) looks at no Issue at all, so it neither starts nor analyzes one.
    `care_repo_ids` limits PR care to these gardens; another loop owns the others. `loop_share` is
    the loop and its part of `daily_max_runs`.

    `other_runner_repos` maps the gardens whose Issues another runner implements to that runner.
    Their Issues are not looked at; their PRs are still cared for.
    """
    if runner_id is not None:
        if not isinstance(runner_id, str) or not RUNNER_ID_RE.match(runner_id):
            raise ValueError(
                f"invalid runner_id {runner_id!r}: must match {RUNNER_ID_RE.pattern}"
            )
        missing_hub = [t.repo_id for t in resolved_targets if not t.hub_id]
        if missing_hub:
            raise ValueError(
                f"cloud worker execution (runner_id={runner_id!r}) requires an explicit hub_id "
                f"for every target (missing on: {', '.join(missing_hub)})"
            )
    if isinstance(max_prs_per_run, bool) or not isinstance(max_prs_per_run, int) or max_prs_per_run < 1:
        raise ValueError(f"max_prs_per_run must be >= 1, got {max_prs_per_run!r}")
    effective_claim_ttl = claim_ttl_sec if claim_ttl_sec is not None else DEFAULT_CLAIM_TTL_SEC
    emit_claim_expires = runner_id is not None or claim_ttl_sec is not None
    effective_claim_bots = (
        claim_trusted_bots if claim_trusted_bots is not None else trusted_bots
    )
    effective_care_open_prs = (
        care_open_prs if care_open_prs is not None else (runner_id is not None)
    )
    effective_work_watch = False if runner_id is not None else watch

    processed: list[dict[str, Any]] = []
    discovered: list[dict[str, Any]] = []
    skipped_issues: list[dict[str, Any]] = []
    skipped_targets: list[dict[str, str]] = []
    repo_errors: list[dict[str, str]] = []
    perm_caches: dict[str, dict[str, str | None]] = {}
    claim_failures_by_key: dict[str, int] = {}
    if failure_state is None:
        failure_state = {}
    stop_requested = False

    pr_care_processed: list[dict[str, Any]] = []
    pr_care_selected: list[dict[str, Any]] = []
    pr_care_skipped: list[dict[str, Any]] = []
    if effective_care_open_prs:
        (
            pr_care_processed,
            pr_care_selected,
            pr_care_skipped,
            pr_care_errors,
            pr_stop_requested,
        ) = _care_for_open_prs(
            [t for t in resolved_targets if care_repo_ids is None or t.repo_id in care_repo_ids],
            paused_label=paused_label,
            flow_name=flow_name,
            agent_name=agent_name,
            worker_default_agent=worker_default_agent,
            fallback_agents=fallback_agents,
            fallback_agents_strict=fallback_agents_strict,
            approval_branch=approval_branch,
            watch_poll_sec=watch_poll_sec,
            watch_max_rounds=watch_max_rounds,
            watch_max_wait_sec=watch_max_wait_sec,
            dry_run=dry_run,
            max_prs_per_run=max_prs_per_run,
            trusted_bots=trusted_bots,
            claim_trusted_bots=effective_claim_bots,
            trusted_reviewers=trusted_reviewers,
            own_pr_authors=own_pr_authors,
            own_pr_authors_by_host=own_pr_authors_by_host,
            sandbox_cmd=sandbox_cmd,
            trust_pr_code=trust_pr_code,
            should_stop=should_stop,
            pr_care_state=pr_care_state,
            clock=clock,
            state_data=state_data,
            daily_cost_usd=daily_cost_usd,
            daily_max_runs=daily_max_runs,
            budget_blocked_reason=budget_blocked_reason,
            reserve_agent_run=reserve_agent_run,
            cycle_usage_entries=cycle_usage_entries,
            skip_waiting=planning_only,
            loop_share=loop_share,
        )
        repo_errors.extend(pr_care_errors)
        if pr_stop_requested:
            stop_requested = True

    all_candidates: list[dict[str, Any]] = []
    investigate_only_targets: dict[str, str] = {}
    dependency_waiting: list[ScheduleItem] = []
    unresolved_work_deps: dict[str, set[int]] = {}
    for target in () if care_only else resolved_targets:
        other_runner = (other_runner_repos or {}).get(target.repo_id)
        if other_runner is not None:
            skipped_targets.append(
                {"repo": target.repo_id, "reason": f"assigned_to_runner:{other_runner}"}
            )
            continue
        readiness = _check_worker_target_flow_ready(
            target,
            flow_name=flow_name,
            approval_branch=approval_branch,
            allow_investigate_fallback=bool(intake_bot_logins),
        )
        if readiness is not None and readiness[0] == "investigate_only":
            investigate_only_targets[target.repo_id] = readiness[1]
            readiness = None
        if readiness is not None:
            kind, detail = readiness
            if kind == "skip":
                skipped_targets.append({"repo": target.repo_id, "reason": detail})
            else:
                repo_errors.append({"repo": target.repo_id, "error": detail})
            continue
        linked_prs, prs_ok, prs_err = _fetch_open_linked_issue_numbers(target)
        if not prs_ok:
            repo_errors.append(
                {"repo": target.repo_id, "error": f"open_pr_scan_failed: {prs_err}"}
            )
            continue

        raw_issues, iss_ok, iss_err = _fetch_ready_issues(
            target, ready_label=ready_label
        )
        if not iss_ok:
            repo_errors.append(
                {"repo": target.repo_id, "error": f"issue_scan_failed: {iss_err}"}
            )
            continue

        paused_tracking, unresolved_deps, gate_errs = _inspect_work_issue_gates(
            target, raw_issues, paused_label=paused_label
        )
        for gerr in gate_errs:
            repo_errors.append({"repo": target.repo_id, "error": gerr})

        candidates, skipped = select_candidate_issues(
            raw_issues,
            open_pr_issue_numbers=linked_prs,
            ready_label=ready_label,
            priority_label=priority_label,
            paused_label=paused_label,
            paused_tracking_issues=paused_tracking,
            unresolved_dependency_issues=unresolved_deps,
        )
        for sk in skipped:
            skipped_issues.append({"repo": target.repo_id, **sk})
        if only_issues is not None:
            candidates = [cand for cand in candidates if cand.number in only_issues]
            unresolved_deps = set()  # the plan and the check before each launch cover these
        for cand in candidates:
            all_candidates.append({"target": target, "candidate": cand})
        if plan_schedule is not None and unresolved_deps:
            unresolved_work_deps[target.repo_id] = unresolved_deps
            eligible_numbers = {cand.number for cand in candidates}
            with_waiting, _ = select_candidate_issues(
                raw_issues,
                open_pr_issue_numbers=linked_prs,
                ready_label=ready_label,
                priority_label=priority_label,
                paused_label=paused_label,
                paused_tracking_issues=paused_tracking,
            )
            dependency_waiting.extend(
                ScheduleItem(target, cand)
                for cand in with_waiting
                if cand.number not in eligible_numbers
            )

    # Global priority sort across all polled repositories before authorization API calls
    all_candidates.sort(
        key=lambda item: (item["candidate"].sort_key(), item["target"].repo_id)
    )

    now = clock()
    for item in all_candidates:
        target = item["target"]
        cand = item["candidate"]
        key = _failure_key(target, cand.number)
        local_backoff = failure_state.get(key)
        claim_backoff: dict[str, int] | None = None
        if target.hub_id is not None:
            claim_comments = _fetch_issue_claim_comments(
                target,
                cand.number,
                trusted_bots=effective_claim_bots,
                trusted_reviewers=trusted_reviewers,
            )
            if claim_comments is not None:
                foreign_active = find_foreign_active_claim(
                    claim_comments,
                    own_hub_id=target.hub_id,
                    own_runner_id=runner_id,
                    own_lane_runner_ids=(
                        lane_runner_ids(target.repo_id) if lane_runner_ids is not None else ()
                    ),
                    now=now,
                    ttl_sec=effective_claim_ttl,
                )
                if foreign_active is not None:
                    skipped_issues.append(
                        {
                            "repo": target.repo_id,
                            "number": cand.number,
                            "reason": f"claimed_by_other_hub:{foreign_active}",
                        }
                    )
                    continue
                claim_backoff = find_latest_claim_failure_backoff(
                    claim_comments, hub_id=target.hub_id
                )

        # Check whether re-applying `garden:ready` after the failure timestamp clears backoff (§7.2).
        relabeled_at_checked = False
        relabeled_at: float | None = None

        def _get_relabeled_at() -> float | None:
            nonlocal relabeled_at_checked, relabeled_at
            if not relabeled_at_checked:
                relabeled_at = _fetch_ready_label_timestamp(
                    target, cand.number, ready_label=ready_label
                )
                relabeled_at_checked = True
            return relabeled_at

        if local_backoff is not None and local_backoff["retry_at"] > now:
            local_ts = local_backoff.get("ts")
            if local_ts is not None:
                lbl_ts = _get_relabeled_at()
                if lbl_ts is not None and lbl_ts > local_ts:
                    failure_state.pop(key, None)
                    local_backoff = None

        if claim_backoff is not None:
            lbl_ts = _get_relabeled_at()
            if lbl_ts is not None and lbl_ts > claim_backoff["ts"]:
                claim_backoff = None
                failure_state.pop(key, None)
                local_backoff = None
            else:
                claim_failures_by_key[key] = claim_backoff["failures"]

        active_retry_at: float | None = None
        active_failures = 0
        if local_backoff is not None and local_backoff["retry_at"] > now:
            active_retry_at = local_backoff["retry_at"]
            active_failures = int(local_backoff["failures"])
        if claim_backoff is not None and claim_backoff["retry_after"] > now:
            if active_retry_at is None or claim_backoff["retry_after"] > active_retry_at:
                active_retry_at = float(claim_backoff["retry_after"])
                active_failures = max(active_failures, int(claim_backoff["failures"]))
        if active_retry_at is not None and active_retry_at > now:
            skipped_issues.append(
                {
                    "repo": target.repo_id,
                    "number": cand.number,
                    "reason": (
                        f"deferred_after_failures:{active_failures}"
                        f"(retry_in={int(active_retry_at - now)}s)"
                    ),
                }
            )
            continue
        if require_authorized_labeler:
            perm_cache = perm_caches.setdefault(target.repo_identity, {})
            auth_kwargs: dict[str, Any] = {
                "ready_label": ready_label,
                "trusted_reviewers": trusted_reviewers,
                "permission_cache": perm_cache,
            }
            if disallowed_ready_labelers:
                auth_kwargs["disallowed_labelers"] = disallowed_ready_labelers
            if intake_bot_logins:
                auth_kwargs["intake_catalog_path"] = intake_catalog_path
                auth_kwargs["intake_bot_logins"] = intake_bot_logins
                auth_kwargs["approval_branch"] = approval_branch
                if workspace is not None:
                    auth_kwargs["workspace"] = workspace
            auth_ok, auth_reason, auth_is_error = _verify_ready_label_authorized(
                target,
                cand.number,
                **auth_kwargs,
            )
            if not auth_ok:
                skipped_issues.append(
                    {
                        "repo": target.repo_id,
                        "number": cand.number,
                        "reason": auth_reason,
                    }
                )
                if auth_is_error:
                    repo_errors.append(
                        {
                            "repo": target.repo_id,
                            "error": f"issue #{cand.number} authorization lookup failed: {auth_reason}",
                        }
                    )
                continue
        discovered.append(item)

    budget_exhausted_reason: str | None = budget_blocked_reason
    if budget_exhausted_reason is None and state_data is not None:
        within_budget, b_reason = check_daily_budget(
            state_data,
            daily_cost_usd=daily_cost_usd,
            daily_max_runs=daily_max_runs,
            loop_share=loop_share,
            date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
        )
        if not within_budget:
            budget_exhausted_reason = b_reason

    schedule_result: dict[str, Any] | None = None
    if plan_schedule is not None:
        remaining_runs: int | None = None
        if budget_exhausted_reason is not None:
            remaining_runs = 0
        elif daily_max_runs is not None and state_data is not None:
            today = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d")
            used = get_daily_ledger_entry(state_data, date_str=today)["runs"]
            remaining_runs = max(daily_max_runs - used, 0)
            if loop_share is not None:
                left = loop_share[1] - get_loop_runs(state_data, loop_share[0], date_str=today)
                remaining_runs = min(remaining_runs, max(left, 0))
        schedule_result = plan_schedule(
            [
                *(ScheduleItem(item["target"], item["candidate"]) for item in discovered),
                *dependency_waiting,
            ],
            unresolved_work_deps,
            remaining_runs,
            sorted({item["repo"] for item in pr_care_selected}) if dry_run else [],
        )
        if confirm_launch is not None:
            by_issue = {(i["target"].repo_id, i["candidate"].number): i for i in discovered}
            if "error" in schedule_result:
                discovered = []
                repo_errors.append({"repo": "*", "error": schedule_result["error"]})
            else:
                planned = [
                    (lane["repo"], number)
                    for lane in schedule_result["lanes"]
                    for number in lane["issues"]
                ]
                discovered = [by_issue[key] for key in planned if key in by_issue]
                # Only a lane can miss one: its plan is older than this look at the Issues.
                explained = {(s.get("repo"), s.get("number")) for s in skipped_issues}
                skipped_issues.extend(
                    {"repo": repo, "number": number, "reason": "schedule_no_longer_eligible"}
                    for repo, number in planned
                    if (repo, number) not in by_issue and (repo, number) not in explained
                )

    if dry_run:
        if budget_exhausted_reason is not None:
            for item in discovered:
                skipped_issues.append(
                    {
                        "repo": item["target"].repo_id,
                        "number": item["candidate"].number,
                        "reason": budget_exhausted_reason,
                    }
                )
            selected: list[dict[str, Any]] = []
        else:
            selected = discovered[:max_issues]
        dry_payload: dict[str, Any] = {
            "status": "dry_run",
            "dry_run": True,
            "targets_checked": [t.repo_id for t in resolved_targets],
            "skipped_targets": skipped_targets,
            "eligible_count": len(discovered),
            "selected": [
                {"repo": item["target"].repo_id, **item["candidate"].to_dict()}
                for item in selected
            ],
            "skipped_issues": skipped_issues,
            "repo_errors": repo_errors,
            "processed": [],
            "exit_code": 1 if repo_errors else 0,
        }
        if runner_id is not None:
            dry_payload["runner_id"] = runner_id
        if effective_care_open_prs:
            dry_payload["pr_care"] = {
                "selected": pr_care_selected,
                "skipped": pr_care_skipped,
                "processed": [],
            }
        if schedule_result is not None:
            dry_payload["schedule"] = schedule_result
        if budget_exhausted_reason is not None:
            dry_payload["budget_exhausted"] = True
            dry_payload["budget_reason"] = budget_exhausted_reason
        if state_data is not None:
            dry_payload["daily_ledger"] = get_daily_ledger_entry(
                state_data,
                date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
            )
        return dry_payload

    launched = 0
    for item in discovered:
        if launched >= max_issues:
            break
        target: WorkerTarget = item["target"]
        cand: CandidateIssue = item["candidate"]
        today_utc = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d")
        if budget_exhausted_reason is None and state_data is not None:
            within_budget, b_reason = check_daily_budget(
                state_data,
                daily_cost_usd=daily_cost_usd,
                daily_max_runs=daily_max_runs,
                loop_share=loop_share,
                date_str=today_utc,
            )
            if not within_budget:
                budget_exhausted_reason = b_reason
        if budget_exhausted_reason is not None:
            skipped_issues.append(
                {
                    "repo": target.repo_id,
                    "number": cand.number,
                    "reason": budget_exhausted_reason,
                }
            )
            continue
        if should_stop is not None and should_stop():
            stop_requested = True
            skipped_issues.append(
                {"repo": target.repo_id, "number": cand.number, "reason": "stop_requested"}
            )
            continue
        # These lookups are slow, so the admission and stop checks below come after them.
        refusal = (
            confirm_launch(ScheduleItem(target, cand), launched)
            if confirm_launch is not None
            else None
        )
        if refusal is not None:
            refusal_reason, refusal_is_error = refusal
            skipped_issues.append(
                {"repo": target.repo_id, "number": cand.number, "reason": refusal_reason}
            )
            if refusal_is_error:
                repo_errors.append(
                    {"repo": target.repo_id, "error": f"issue #{cand.number} {refusal_reason}"}
                )
            continue
        verified_proposal: dict[str, Any] = {}
        admit_kwargs: dict[str, Any] = {
            "ready_label": ready_label,
            "paused_label": paused_label,
            "trusted_bots": effective_claim_bots,
            "trusted_reviewers": trusted_reviewers,
            "require_authorized_labeler": require_authorized_labeler,
        }
        if runner_id is not None:
            admit_kwargs["runner_id"] = runner_id
        if effective_claim_ttl != DEFAULT_CLAIM_TTL_SEC:
            admit_kwargs["claim_ttl_sec"] = effective_claim_ttl
        if disallowed_ready_labelers:
            admit_kwargs["disallowed_labelers"] = disallowed_ready_labelers
        if intake_bot_logins:
            admit_kwargs["intake_catalog_path"] = intake_catalog_path
            admit_kwargs["intake_bot_logins"] = intake_bot_logins
            admit_kwargs["approval_branch"] = approval_branch
            if workspace is not None:
                admit_kwargs["workspace"] = workspace
            admit_kwargs["verified_proposal_out"] = verified_proposal
        admit_kwargs["now"] = clock()
        admitted, pre_reason, pre_is_error = _admit_issue_for_launch(
            target,
            cand.number,
            **admit_kwargs,
        )
        if not admitted:
            skipped_issues.append(
                {
                    "repo": target.repo_id,
                    "number": cand.number,
                    "reason": pre_reason,
                }
            )
            if pre_is_error:
                repo_errors.append(
                    {
                        "repo": target.repo_id,
                        "error": f"issue #{cand.number} {pre_reason}",
                    }
                )
            continue
        if (
            target.repo_id in investigate_only_targets
            and verified_proposal.get("flow") != "investigate"
        ):
            # The default flow is unavailable here; only verified investigations may launch.
            skipped_issues.append(
                {
                    "repo": target.repo_id,
                    "number": cand.number,
                    "reason": f"flow_unavailable: {investigate_only_targets[target.repo_id]}",
                }
            )
            continue
        # The admission lookups above can take a while; a stop requested meanwhile
        # must still prevent this launch.
        if should_stop is not None and should_stop():
            stop_requested = True
            skipped_issues.append(
                {"repo": target.repo_id, "number": cand.number, "reason": "stop_requested"}
            )
            continue
        key = _failure_key(target, cand.number)
        prior_claim_failures = claim_failures_by_key.get(key, 0)
        claim_posted = False
        claim_release_outcome: str | None = None
        claim_release_failures: int | None = None
        claim_release_retry_after: int | None = None
        claim_release_ts: int | None = None
        verified_issue_tmp_dir: Path | None = None
        try:
            if target.hub_id is not None:
                claim_start_ts = int(clock())
                claim_kwargs: dict[str, Any] = {
                    "hub_id": target.hub_id,
                    "status": "active",
                    "ts": claim_start_ts,
                    "cwd": target.root,
                    "gh_repo": target.gh_repo,
                }
                if runner_id is not None:
                    claim_kwargs["runner_id"] = runner_id
                if emit_claim_expires:
                    claim_kwargs["expires"] = claim_start_ts + effective_claim_ttl
                _, claim_ts = post_github_claim_marker(cand.number, **claim_kwargs)
                claim_posted = True
                # Post-claim race arbitration (§4.3 / §6.4): re-read comments and yield if
                # another Control Plane or runner posted an active claim earlier than ours.
                recheck_proc = _run_gh(
                    ["issue", "view", str(cand.number), "--json", "comments"],
                    cwd=target.root,
                    gh_repo=target.gh_repo,
                    timeout=20,
                )
                if recheck_proc.returncode == 0:
                    try:
                        recheck_data = json.loads(recheck_proc.stdout)
                        raw_cmts = (
                            recheck_data.get("comments")
                            if isinstance(recheck_data, dict)
                            else None
                        )
                        if isinstance(raw_cmts, list):
                            enriched_cmts = _enrich_typed_issue_comments_if_needed(
                                target,
                                cand.number,
                                raw_cmts,
                                trusted_bots=effective_claim_bots,
                            )
                            if enriched_cmts is None:
                                skipped_issues.append(
                                    {
                                        "repo": target.repo_id,
                                        "number": cand.number,
                                        "reason": "post_claim_typed_comments_fetch_failed",
                                    }
                                )
                                continue
                            trusted_bodies = filter_trusted_claim_comments(
                                enriched_cmts,
                                trusted_bots=effective_claim_bots,
                                trusted_reviewers=trusted_reviewers,
                            )
                            earlier_hub = find_earlier_foreign_active_claim(
                                trusted_bodies,
                                own_hub_id=target.hub_id,
                                own_runner_id=runner_id,
                                own_ts=claim_ts,
                                now=clock(),
                                ttl_sec=effective_claim_ttl,
                            )
                            if earlier_hub is not None:
                                skipped_issues.append(
                                    {
                                        "repo": target.repo_id,
                                        "number": cand.number,
                                        "reason": f"claimed_by_other_hub_race:{earlier_hub}",
                                    }
                                )
                                continue
                    except (json.JSONDecodeError, ValueError):
                        pass

            issue_reserved_credit = [0]
            issue_reserved_ids: list[str] = []

            launched += 1
            work_extra: dict[str, Any] = {}
            if target.garden_dir is not None:
                work_extra["garden_dir"] = target.garden_dir
            if target.hub_id is not None:
                work_extra["hub_id"] = target.hub_id
            is_proposal_investigation = verified_proposal.get("flow") == "investigate"
            effective_flow_name = "investigate" if is_proposal_investigation else flow_name
            if is_proposal_investigation:
                # Re-checked when the engine loads the definition, so an approval-branch change
                # after admission cannot run this Issue under a writable mode.
                work_extra["require_observe_only"] = True
            verified_issue_payload = verified_proposal.get("issue")
            if isinstance(verified_issue_payload, dict):
                verified_issue_tmp_dir = Path(
                    tempfile.mkdtemp(prefix="garden-verified-issue-")
                )
                verified_issue_path = verified_issue_tmp_dir / f"issue-{cand.number}.json"
                atomic_write_private_bytes(
                    verified_issue_path,
                    json.dumps(verified_issue_payload, ensure_ascii=False).encode("utf-8"),
                )
                work_extra["issue_file"] = verified_issue_path
            work_usage_cb_fired = False
            nested_watch_cb_fired = False
            nested_reserved_credit = [0]
            nested_reserved_ids: list[str] = []
            if state_data is not None:
                def _before_work_agent_step(step_info: dict[str, Any]) -> tuple[bool, str | None]:
                    est_cost = float(step_info.get("max_cost_usd") or 0.0)
                    # Atomically reserve BOTH the run slot AND in-flight cost in one CAS write
                    # immediately before each agent invocation (never leaks a run if cost is rejected).
                    if reserve_agent_run is not None:
                        ok_s, r_s, is_err_s, res_id_s = reserve_agent_run(
                            "issue_step", reserved_cost_usd=est_cost, runs_delta=1
                        )
                        if ok_s:
                            issue_reserved_credit[0] += 1
                            if res_id_s and est_cost > 0.0:
                                issue_reserved_ids.append(res_id_s)
                            return True, None
                        if is_err_s and r_s:
                            repo_errors.append(
                                {"repo": target.repo_id, "error": f"issue #{cand.number} {r_s}"}
                            )
                        return False, r_s
                    return check_daily_budget(
                        state_data,
                        daily_cost_usd=daily_cost_usd,
                        daily_max_runs=daily_max_runs,
                        loop_share=loop_share,
                        date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
                    )

                def _on_work_usage(info: dict[str, Any]) -> None:
                    nonlocal work_usage_cb_fired
                    work_usage_cb_fired = True
                    _record_work_usage_payload(
                        state_data,
                        info,
                        date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
                        reserved_credit=issue_reserved_credit,
                        reserved_ids=issue_reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )

                def _can_run_nested_pr_fix(est_cost: float = 0.0) -> tuple[bool, str | None]:
                    if reserve_agent_run is not None:
                        ok_n, r_n, is_err_n, res_id_n = reserve_agent_run(
                            "nested_pr_fix", reserved_cost_usd=est_cost
                        )
                        if ok_n:
                            nested_reserved_credit[0] += 1
                            if res_id_n and est_cost > 0.0:
                                nested_reserved_ids.append(res_id_n)
                            return True, None
                        if is_err_n and r_n:
                            repo_errors.append(
                                {"repo": target.repo_id, "error": f"issue #{cand.number} {r_n}"}
                            )
                        return False, r_n
                    return check_daily_budget(
                        state_data,
                        daily_cost_usd=daily_cost_usd,
                        daily_max_runs=daily_max_runs,
                        loop_share=loop_share,
                        date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
                    )

                def _on_nested_agent_usage(u_info: dict[str, Any]) -> None:
                    nonlocal nested_watch_cb_fired
                    nested_watch_cb_fired = True
                    _record_watch_round_usage(
                        state_data,
                        u_info,
                        date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
                        reserved_credit=nested_reserved_credit,
                        reserved_ids=nested_reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )

                def _on_nested_watch_round(round_res: dict[str, Any]) -> None:
                    nonlocal nested_watch_cb_fired
                    nested_watch_cb_fired = True
                    _record_watch_round_usage(
                        state_data,
                        round_res,
                        date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
                        reserved_credit=nested_reserved_credit,
                        reserved_ids=nested_reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )

                work_extra["before_agent_step"] = _before_work_agent_step
                work_extra["on_usage"] = _on_work_usage
                if effective_work_watch:
                    work_extra["can_run_pr_agent_fix"] = _can_run_nested_pr_fix
                    work_extra["on_pr_watch_agent_usage"] = _on_nested_agent_usage
                    work_extra["on_pr_watch_round"] = _on_nested_watch_round
            if worker_default_agent is not None:
                work_extra["worker_default_agent"] = worker_default_agent
            if fallback_agents:
                work_extra["fallback_agents"] = tuple(fallback_agents)
            if fallback_agents_strict:
                work_extra["fallback_agents_strict"] = True
            work_res = work_issue(
                target.root,
                issue_number=cand.number,
                flow_name=effective_flow_name,
                agent_name=agent_name,
                base_branch=base_branch,
                approval_branch=approval_branch,
                watch=effective_work_watch,
                watch_poll_sec=watch_poll_sec,
                watch_max_rounds=watch_max_rounds,
                watch_max_wait_sec=watch_max_wait_sec,
                dry_run=False,
                post_issue_updates=True,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
                **work_extra,
            )
            if state_data is not None:
                usage_day = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d")
                if not work_usage_cb_fired:
                    _record_work_usage_payload(
                        state_data,
                        work_res,
                        date_str=usage_day,
                        reserved_credit=issue_reserved_credit,
                        reserved_ids=issue_reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )
                nested_watch = work_res.get("watch")
                if isinstance(nested_watch, dict) and not nested_watch_cb_fired:
                    _record_watch_result_usage(
                        state_data,
                        nested_watch,
                        date_str=usage_day,
                        reserved_credit=nested_reserved_credit,
                        reserved_ids=nested_reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )
            reflect_info = work_res.get("reflect")
            expected_observe_only_complete = (
                effective_flow_name == "investigate"
                and work_res.get("verdict") == "SATISFIED"
                and isinstance(reflect_info, dict)
                and reflect_info.get("allowed_action") == "blocked"
                and list(reflect_info.get("reasons") or ()) == ["mode_observe_only"]
            )
            blocked = _reflect_blocked(work_res) and not expected_observe_only_complete
            exit_code = int(work_res.get("exit_code", 0))
            investigation_close_failed: str | None = None
            if expected_observe_only_complete:
                # A successful investigation ends with its report on the Issue and the Issue
                # closed; `sync` reads that closure as the proposal's completion.
                investigation_close_failed = _close_completed_investigation(
                    target, cand.number
                )
            handoff_note_failed = bool(
                not effective_work_watch
                and work_res.get("pr_number") is not None
                and work_res.get("issue_note_warning")
            )
            ready_remove_warn: str | None = None
            # Keep the ready label when publication was blocked, cloud PR-marker handoff failed,
            # or a finished investigation could not be closed, so a later poll can retry.
            if not handoff_note_failed and investigation_close_failed is None and (
                work_res.get("pr_number") is not None
                or (work_res.get("verdict") == "SATISFIED" and not blocked)
            ):
                ready_remove_warn = _remove_ready_label(
                    target, cand.number, ready_label=ready_label
                )
            if investigation_close_failed is not None:
                repo_errors.append(
                    {
                        "repo": target.repo_id,
                        "error": f"issue #{cand.number} investigation_close_failed: {investigation_close_failed}",
                    }
                )
            launch_failed = (
                blocked
                or handoff_note_failed
                or investigation_close_failed is not None
                or exit_code not in (0, 4)
            )
            outcome_now = clock()
            retry_at = _record_launch_outcome(
                failure_state,
                key,
                failed=launch_failed,
                now=outcome_now,
                retry_base_sec=failure_retry_sec,
                prior_failures=prior_claim_failures,
            )
            claim_release_ts = int(outcome_now)
            if launch_failed and retry_at is not None:
                claim_release_outcome = "failed"
                claim_release_failures = int(failure_state[key]["failures"])
                claim_release_retry_after = int(retry_at)
            else:
                claim_release_outcome = "succeeded"
            processed.append(
                {
                    "repo": target.repo_id,
                    "issue_number": cand.number,
                    "title": cand.title,
                    "verdict": work_res.get("verdict"),
                    "pr_url": work_res.get("pr_url"),
                    "pr_number": work_res.get("pr_number"),
                    "watch_status": (work_res.get("watch") or {}).get("status"),
                    "ready_label_warning": ready_remove_warn,
                    "reflect_blocked": blocked,
                    "deferred": retry_at is not None,
                    "exit_code": exit_code,
                }
            )
        except (DefinitionError, GitError, ValueError, RuntimeError, OSError) as error:
            outcome_now = clock()
            retry_at = _record_launch_outcome(
                failure_state,
                key,
                failed=True,
                now=outcome_now,
                retry_base_sec=failure_retry_sec,
                prior_failures=prior_claim_failures,
            )
            claim_release_ts = int(outcome_now)
            claim_release_outcome = "failed"
            claim_release_failures = int(failure_state[key]["failures"])
            claim_release_retry_after = int(retry_at) if retry_at is not None else int(outcome_now + failure_retry_sec)
            processed.append(
                {
                    "repo": target.repo_id,
                    "issue_number": cand.number,
                    "title": cand.title,
                    "verdict": "ERROR",
                    "error": str(error),
                    "deferred": retry_at is not None,
                    "exit_code": 1,
                }
            )
        finally:
            if verified_issue_tmp_dir is not None:
                shutil.rmtree(verified_issue_tmp_dir, ignore_errors=True)
            if claim_posted and target.hub_id is not None:
                try:
                    release_kwargs: dict[str, Any] = {
                        "hub_id": target.hub_id,
                        "status": "released",
                        "ts": claim_release_ts if claim_release_ts is not None else int(clock()),
                        "cwd": target.root,
                        "gh_repo": target.gh_repo,
                    }
                    if runner_id is not None:
                        release_kwargs["runner_id"] = runner_id
                    if claim_release_outcome is not None:
                        release_kwargs["outcome"] = claim_release_outcome
                    if claim_release_failures is not None:
                        release_kwargs["failures"] = claim_release_failures
                    if claim_release_retry_after is not None:
                        release_kwargs["retry_after"] = claim_release_retry_after
                    post_github_claim_marker(cand.number, **release_kwargs)
                except Exception:
                    pass

    if budget_exhausted_reason is None and state_data is not None:
        within_after, b_reason_after = check_daily_budget(
            state_data,
            daily_cost_usd=daily_cost_usd,
            daily_max_runs=daily_max_runs,
            loop_share=loop_share,
            date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
        )
        if not within_after:
            budget_exhausted_reason = b_reason_after

    has_error = (
        bool(repo_errors)
        or any(int(p.get("exit_code", 0)) not in (0, 4) for p in processed)
        or any(int(p.get("exit_code", 0)) not in (0, 4) for p in pr_care_processed)
    )
    res_payload: dict[str, Any] = {
        "status": "processed" if (processed or pr_care_processed) else "idle",
        "dry_run": False,
        "targets_checked": [t.repo_id for t in resolved_targets],
        "skipped_targets": skipped_targets,
        "eligible_count": len(discovered),
        "processed": processed,
        "skipped_issues": skipped_issues,
        "repo_errors": repo_errors,
        "stop_requested": stop_requested,
        "exit_code": 1 if has_error else 0,
    }
    if runner_id is not None:
        res_payload["runner_id"] = runner_id
    if effective_care_open_prs:
        res_payload["pr_care"] = {
            "processed": pr_care_processed,
            "skipped": pr_care_skipped,
        }
    if schedule_result is not None:
        res_payload["schedule"] = schedule_result
    if budget_exhausted_reason is not None:
        res_payload["budget_exhausted"] = True
        res_payload["budget_reason"] = budget_exhausted_reason
    if state_data is not None:
        res_payload["daily_ledger"] = get_daily_ledger_entry(
            state_data,
            date_str=datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d"),
        )
    return res_payload


class _StopRequest:
    """Lock-free stop flag safe to set from a signal handler.

    The first SIGINT/SIGTERM only records the request (the current `work_issue`
    finishes and no further Issue is launched). A second signal raises
    KeyboardInterrupt so `finally` cleanup still runs.
    """

    def __init__(self) -> None:
        self.requested = False

    def __call__(self) -> bool:
        return self.requested

    def handle(self, signum: int, frame: Any) -> None:
        if self.requested:
            raise KeyboardInterrupt(f"second stop signal {signum}")
        self.requested = True


@contextmanager
def _graceful_stop_handlers(stop: _StopRequest) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    prev_sigint = signal.signal(signal.SIGINT, stop.handle)
    prev_sigterm = signal.signal(signal.SIGTERM, stop.handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


def _sleep_until_stop(stop: _StopRequest, seconds: float) -> None:
    """Bounded sleep that observes the stop flag at least once per second."""
    deadline = time.monotonic() + seconds
    while not stop():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def _poll_outcome(cycle: dict[str, Any]) -> str:
    if cycle.get("exit_code") or cycle.get("repo_errors"):
        return "error"
    if cycle["status"] != "idle":
        return cycle["status"]
    if (
        cycle["skipped_targets"]
        or cycle.get("skipped_issues")
        or cycle.get("eligible_count")
        or cycle.get("budget_exhausted")
        or cycle.get("stop_requested")
        or (cycle.get("pr_care") or {}).get("skipped")
    ):
        return "skipped"
    return "idle"


def run_worker(
    *,
    targets: list[Path] | None = None,
    catalog_path: Path | None = None,
    workspace: Path | None = None,
    repo_ids: list[str] | None = None,
    ready_label: str = DEFAULT_READY_LABEL,
    priority_label: str = DEFAULT_PRIORITY_LABEL,
    paused_label: str = DEFAULT_PAUSED_LABEL,
    flow_name: str | None = None,
    agent_name: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    base_branch: str = "main",
    approval_branch: str = "main",
    interval_sec: int = 60,
    once: bool = False,
    max_issues: int | None = None,
    watch: bool = True,
    watch_poll_sec: int = 30,
    watch_max_rounds: int = 3,
    watch_max_wait_sec: int = 1800,
    dry_run: bool = False,
    lock_file: Path | None = None,
    clean_clone_cache: Path | None = None,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    require_authorized_labeler: bool = True,
    failure_retry_sec: int = DEFAULT_FAILURE_RETRY_SEC,
    runner_id: str | None = None,
    intake_enabled: bool = False,
    schedule_preview: bool = False,
    plan_only: bool = False,
    lane: str | None = None,
    plan_id: str | None = None,
    result_file: Path | None = None,
    loop: str | None = None,
) -> dict[str, Any]:
    """Run the Garden label-polling worker once or continuously until SIGINT/SIGTERM.

    `schedule_preview` (`garden schedule`) builds the execution plan whatever
    `[worker.schedule].mode` says. It requires `dry_run`, so nothing is written.

    `plan_only` saves the plan and starts nothing; `lane` then works that one lane of plan
    `plan_id` under its own runner ID and leaves `result_file` for `finish_worker_run`
    (worker-schedule design §7). When `mode` is not "on" there is no plan to follow, and the lane
    `UNPLANNED_LANE` is an ordinary run.

    `loop` is the operation loop to run (operation-loops design §5.1). A PR care loop only cares
    for PRs. The implement loop, also the one that runs without a name, leaves the PRs of a
    garden to the PR care loop that owns it.

    A runner ID named in `[worker.runners]` only implements the Issues of its own gardens, with
    its own agent. PR care, the state store, the plan and the loops stay with the base runner.
    """
    if schedule_preview and not dry_run:
        raise ValueError("schedule_preview requires dry_run")
    if plan_only and lane is not None:
        raise ValueError("--plan and --lane cannot be combined")
    if (plan_only or lane is not None) and not (once and catalog_path is not None and not targets):
        raise ValueError("--plan and --lane require --once and a Control Plane catalog")
    if lane is not None and dry_run:
        raise ValueError("--lane cannot be combined with --dry-run")
    if result_file is not None and lane is None and not plan_only:
        raise ValueError("--result-file requires --lane or --plan")
    started = time.monotonic()
    worker_cfg = (
        read_worker_config(catalog_path)
        if catalog_path is not None
        else WorkerConfig()
    )
    hub_cfg = (
        read_hub_config(catalog_path)
        if catalog_path is not None
        else None
    )
    effective_hub_id = _resolve_effective_hub_id(
        hub_cfg.hub_id if hub_cfg is not None else None,
        worker_cfg,
    )
    effective_runner_id = resolve_runner_id(runner_id, worker_cfg)
    assigned_runner = worker_cfg.runners.get(effective_runner_id or "") if not targets else None
    if assigned_runner is not None:
        repo_ids = [r for r in (repo_ids or assigned_runner.repos) if r in assigned_runner.repos]
        if not repo_ids:
            raise ValueError(
                f"runner {effective_runner_id} is assigned none of the requested repositories"
            )
        worker_cfg = replace(
            worker_cfg,
            default_agent=assigned_runner.default_agent,
            fallback_agents=assigned_runner.fallback_agents,
            max_issues_per_run=None,
            daily_cost_usd=None,
            daily_max_runs=None,
            care_pr_authors=(),
            state=None,
            schedule=WorkerScheduleConfig(),
        )
    elif (
        worker_cfg.runners
        and worker_cfg.runner_id is not None
        and effective_runner_id != worker_cfg.runner_id
    ):
        # A misspelled name must not act as the base runner, with its plan and state store.
        raise ValueError(
            f"runner {effective_runner_id} is neither [worker].runner_id nor in [worker.runners]"
        )
    other_runner_repos = {
        repo: name
        for name, runner in worker_cfg.runners.items()
        if name != effective_runner_id and not targets
        for repo in runner.repos
    }
    named_runner = effective_runner_id is not None
    cloud_mode = named_runner and assigned_runner is None
    if (plan_only or lane is not None) and not cloud_mode:
        raise ValueError("--plan and --lane require a runner ID")
    loops = (
        read_loops(catalog_path, worker_cfg)
        if cloud_mode and catalog_path is not None and not targets
        else {}
    )
    if loop is not None and loop not in loops:
        raise ValueError(
            f"--loop {loop}: no such loop; a cloud run needs [loops.{loop}] in the catalog"
        )
    loop_cfg = loops[loop] if loop is not None else implement_loop(loops)
    care_only = loop_cfg is not None and loop_cfg.run == RUN_PR_CARE
    if care_only and intake_enabled:
        raise ValueError("--intake belongs to the implement loop, not to a PR care loop")
    if loop_cfg is not None and loop_cfg.repos is not None:
        repo_ids = [r for r in (repo_ids or loop_cfg.repos) if r in loop_cfg.repos]
        if not repo_ids:
            raise ValueError(f"loop {loop_cfg.name} covers none of the requested repositories")
    loop_share = (
        (loop_cfg.name, loop_cfg.daily_max_runs)
        if loop_cfg is not None and loop_cfg.daily_max_runs is not None
        else None
    )
    if plan_only and worker_cfg.schedule.mode != "on" and not care_only:
        if not dry_run:
            return {
                "status": "planned",
                "lanes": [{"id": UNPLANNED_LANE, "repo": ""}],
                "plan_id": UNPLANNED_LANE,
                "max_parallel": 1,
                "targets_checked": [],
                "exit_code": 0,
            }
        plan_only = False  # an ordinary preview
    planned_lane = lane if lane != UNPLANNED_LANE else None
    lane_index = 1
    if planned_lane is not None:
        if plan_id is None:
            raise ValueError("--lane requires --plan-id")
        if worker_cfg.schedule.mode != "on" and not care_only:
            raise ValueError('--lane requires [worker.schedule] mode = "on"')
        lane_repo, lane_index = split_lane_id(planned_lane)
        if loop_cfg is not None and not loop_cfg.covers(lane_repo):
            raise ValueError(f"loop {loop_cfg.name} does not cover {lane_repo}")
        repo_ids = [lane_repo]

    def _lane_runner_ids(repo_id: str) -> tuple[str, ...]:
        assert effective_base_runner_id is not None
        return tuple(
            lane_runner_id(effective_base_runner_id, f"{repo_id}-{index + 1}")
            for index in range(worker_cfg.schedule.max_parallel_per_garden)
        )

    effective_base_runner_id = effective_runner_id
    if planned_lane is not None:
        effective_runner_id = lane_runner_id(effective_runner_id, planned_lane)

    cli_agent = agent_name.strip() if isinstance(agent_name, str) and agent_name.strip() else None
    env_agent = (os.environ.get("GARDEN_WORKER_AGENT") or "").strip() or None
    effective_agent_name = cli_agent or env_agent
    effective_worker_default_agent = worker_cfg.default_agent
    cli_fallbacks = tuple(
        item.strip() for item in fallback_agents if isinstance(item, str) and item.strip()
    )
    env_fallbacks_raw = (os.environ.get("GARDEN_WORKER_FALLBACK_AGENTS") or "").strip()
    env_fallbacks = (
        tuple(tok for tok in env_fallbacks_raw.split() if tok) if env_fallbacks_raw else ()
    )
    effective_fallback_agents = (
        cli_fallbacks or env_fallbacks or worker_cfg.fallback_agents
    )
    effective_fallback_agents_strict = bool(cli_fallbacks)

    effective_max_issues = (
        max_issues
        if max_issues is not None
        else (
            worker_cfg.max_issues_per_run
            if worker_cfg.max_issues_per_run is not None
            else 1
        )
    )
    effective_max_prs_per_run = (
        worker_cfg.max_prs_per_run
        if worker_cfg.max_prs_per_run is not None
        else DEFAULT_MAX_PRS_PER_RUN
    )
    validate_worker_options(
        ready_label=ready_label,
        priority_label=priority_label,
        paused_label=paused_label,
        interval_sec=interval_sec,
        max_issues=effective_max_issues,
        watch=watch or named_runner,
        watch_poll_sec=watch_poll_sec,
        watch_max_rounds=watch_max_rounds,
        watch_max_wait_sec=watch_max_wait_sec,
    )
    if named_runner and effective_hub_id is None:
        raise ValueError(
            f"cloud worker execution (runner_id={effective_runner_id!r}) requires an explicit "
            "hub_id in [hub].id or [worker].hub_id"
        )
    if (
        (worker_cfg.daily_cost_usd is not None or worker_cfg.daily_max_runs is not None)
        and worker_cfg.state is None
    ):
        raise ValueError(
            "worker execution with daily_cost_usd or daily_max_runs requires [worker.state]"
        )

    intake_catalog_path: Path | None = None
    intake_bot_logins: frozenset[str] = frozenset()
    if intake_enabled:
        if catalog_path is None:
            raise ValueError("worker --intake requires a Control Plane catalog (--catalog)")
        intake_cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
        validate_intake_git_safety(intake_cfg)
        intake_catalog_path = catalog_path
        intake_bot_logins = frozenset(
            b.strip().lower() for b in intake_cfg.handoff.bot_logins if b.strip()
        )
        if intake_cfg.hub_id is not None:
            effective_hub_id = intake_cfg.hub_id
    elif catalog_path is not None:
        intake_cfg = read_optional_intake_config(
            catalog_path, approval_branch=approval_branch
        )
        if intake_cfg is not None:
            intake_catalog_path = catalog_path
            intake_bot_logins = frozenset(
                b.strip().lower() for b in intake_cfg.handoff.bot_logins if b.strip()
            )
            if intake_cfg.hub_id is not None:
                effective_hub_id = intake_cfg.hub_id

    # Trust resolution (§8 #3 & §6.4 #6): with a runner ID, approved `[worker]` config
    # takes precedence so CLI arguments cannot widen trusted reviewers or bots.
    if named_runner:
        effective_trusted_reviewers = frozenset(worker_cfg.trusted_reviewers)
        effective_trusted_bots = DEFAULT_TRUSTED_REVIEW_BOTS | frozenset(worker_cfg.trusted_bots)
    else:
        effective_trusted_reviewers = frozenset(worker_cfg.trusted_reviewers) | frozenset(
            u.strip().lower() for u in trusted_reviewers if u.strip()
        )
        effective_trusted_bots = frozenset(
            b.strip().lower() for b in trusted_bots if b.strip()
        ) | frozenset(worker_cfg.trusted_bots)

    effective_claim_ttl_sec = (
        worker_cfg.effective_claim_ttl_sec
        if (
            named_runner
            or worker_cfg.claim_ttl_sec is not None
            or worker_cfg.max_runtime_sec is not None
        )
        else None
    )

    effective_lock_file = (
        lock_file
        if lock_file is not None
        else (
            default_plane_lock_file(catalog_path)
            if catalog_path is not None and not targets
            else DEFAULT_LOCK_FILE
        )
    )

    # Acquire the plane lock BEFORE resolving targets so a `locked` worker never
    # runs `sync_clean_clone` on the shared clean-clone cache while another run is active.
    with _acquire_worker_lock(effective_lock_file) as acquired:
        if not acquired:
            return {
                "status": "locked",
                "detail": f"another garden worker holds {effective_lock_file}",
                "targets_checked": [],
                "skipped_targets": [],
                "cycles": 0,
                "exit_code": 0,
            }

        resolved_targets, skipped_targets = resolve_worker_targets(
            targets=targets,
            catalog_path=catalog_path,
            workspace=workspace,
            repo_ids=repo_ids,
            clean_clone_cache=clean_clone_cache,
            base_branch=base_branch,
            default_hub_id=effective_hub_id,
        )
        if not resolved_targets:
            return {
                "status": "no_targets",
                "targets_checked": [],
                "skipped_targets": skipped_targets,
                "cycles": 0,
                "exit_code": 1,
            }

        # Auto-trust the worker's own authenticated machine identity for reading
        # `garden:claim` / `work_pr_created` markers ONLY (§6.4 #6), while disallowing
        # that identity from ever authorizing `garden:ready` (§8 #1).
        # Note: third-party PR review bots (`DEFAULT_TRUSTED_REVIEW_BOTS`) are NEVER
        # added to `claim_trusted_bots`; only `[worker].trusted_bots` and own identity are.
        self_logins: set[str] = set()
        self_logins_by_host: dict[str, frozenset[str]] = {}
        if named_runner:
            probed_hosts: set[str] = set()
            for tgt in resolved_targets:
                ident = _split_repo_identity(tgt)
                host = ident[0] if ident is not None else "github.com"
                if host in probed_hosts:
                    continue
                probed_hosts.add(host)
                login = _fetch_authenticated_gh_login(tgt.root, hostname=host)
                if login:
                    self_logins.add(login)
                    self_logins_by_host[host] = frozenset({login})
                else:
                    self_logins_by_host[host] = frozenset()
        claim_trusted_bots = frozenset(worker_cfg.trusted_bots) | frozenset(self_logins)
        # An unknown own login stays empty, so PR care still stops on that host.
        care_pr_authors_by_host = {
            host: logins | frozenset(worker_cfg.care_pr_authors) if logins else logins
            for host, logins in self_logins_by_host.items()
        }
        # A preview runs as the operator, whose own labels are the ones that count.
        disallowed_ready_labelers = (
            frozenset(self_logins) if cloud_mode and not schedule_preview else frozenset()
        )

        stop = _StopRequest()
        # Persisted next to the lock so the recommended launchd `--once` schedule
        # also skips a repeatedly failing Issue instead of retrying it every launch.
        state_path = _failure_state_path(effective_lock_file)
        failure_state = _load_failure_state(state_path, now=time.time())
        pr_care_path = _pr_care_state_path(effective_lock_file)
        pr_care_state = _load_pr_care_state(pr_care_path, now=time.time())
        pending_usage_path = _pending_usage_path(effective_lock_file)

        remote_state_store = (
            open_state_store(
                worker_cfg.state,
                hub_id=effective_hub_id,
                base_dir=catalog_path.resolve().parent if catalog_path is not None else None,
            )
            if worker_cfg.state is not None
            else None
        )

        def _cycle(*, is_dry_run: bool) -> dict[str, Any]:
            # A one-shot run is bounded from process start, a resident worker per cycle.
            run_started = started if once or dry_run else time.monotonic()
            # Refresh `[intake]` from `approval_branch` on every cycle so continuous
            # workers observe updated `bot_logins` and fail closed if `[intake]` breaks.
            cycle_intake_catalog = intake_catalog_path
            cycle_intake_bots = intake_bot_logins
            if catalog_path is not None:
                try:
                    fresh_intake = (
                        read_intake_config(catalog_path, approval_branch=approval_branch)
                        if intake_enabled
                        else read_optional_intake_config(
                            catalog_path, approval_branch=approval_branch
                        )
                    )
                except (ValueError, GitError) as err:
                    return {
                        "status": "error",
                        "dry_run": is_dry_run,
                        "targets_checked": [t.repo_id for t in resolved_targets],
                        "skipped_targets": [],
                        "eligible_count": 0,
                        "processed": [],
                        "skipped_issues": [],
                        "repo_errors": [
                            {"repo": "*", "error": f"intake_config_reload_failed: {err}"}
                        ],
                        "stop_requested": False,
                        "exit_code": 1,
                    }
                if fresh_intake is not None:
                    cycle_intake_catalog = catalog_path
                    cycle_intake_bots = frozenset(
                        b.strip().lower()
                        for b in fresh_intake.handoff.bot_logins
                        if b.strip()
                    )
                else:
                    cycle_intake_catalog = None
                    cycle_intake_bots = frozenset()

            intake_summary: dict[str, Any] | None = None
            intake_cycle_errors: list[dict[str, str]] = []
            if intake_enabled and cycle_intake_catalog is not None:
                scan_res: dict[str, Any] | None = None
                sync_res: dict[str, Any] | None = None
                try:
                    scan_res = scan_intake(
                        cycle_intake_catalog,
                        approval_branch=approval_branch,
                        workspace=workspace,
                        dry_run=is_dry_run,
                    )
                    if int(scan_res.get("exit_code", 0)) != 0:
                        intake_cycle_errors.append(
                            {
                                "repo": "*",
                                "error": f"intake_scan_partial_failure: {len(scan_res.get('errors') or [])} error(s)",
                            }
                        )
                except (IntakeConfigError, GitError, ValueError, OSError) as err:
                    intake_cycle_errors.append(
                        {"repo": "*", "error": f"intake_scan_failed: {err}"}
                    )
                try:
                    sync_res = sync_intake(
                        cycle_intake_catalog,
                        approval_branch=approval_branch,
                        workspace=workspace,
                        dry_run=is_dry_run,
                    )
                    if int(sync_res.get("exit_code", 0)) != 0:
                        intake_cycle_errors.append(
                            {
                                "repo": "*",
                                "error": f"intake_sync_partial_failure: {len(sync_res.get('errors') or [])} error(s)",
                            }
                        )
                except (IntakeConfigError, GitError, ValueError, OSError) as err:
                    intake_cycle_errors.append(
                        {"repo": "*", "error": f"intake_sync_failed: {err}"}
                    )
                intake_summary = {"scan": scan_res, "sync": sync_res}

            state_snapshot: StateSnapshot | None = None
            state_read_err: str | None = None
            pending_entries: list[dict[str, Any]] = []
            cycle_usage_entries: list[dict[str, Any]] = []
            if remote_state_store is not None:
                try:
                    pending_entries = _load_pending_usage(pending_usage_path)
                    if pending_entries and not is_dry_run:
                        state_snapshot = reconcile_state_store_usage(
                            remote_state_store, pending_entries
                        )
                        _save_pending_usage(pending_usage_path, [])
                        pending_entries = []
                    else:
                        state_snapshot = remote_state_store.read()
                        if pending_entries:
                            for p_entry in pending_entries:
                                record_ledger_usage(
                                    state_snapshot.data,
                                    cost_usd=p_entry.get("cost_usd"),
                                    cost_unknown=bool(p_entry.get("cost_unknown", False)),
                                    fallback_max_cost_usd=p_entry.get("fallback_max_cost_usd"),
                                    runs_delta=int(p_entry.get("runs_delta", 0)),
                                    date_str=str(p_entry.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                                    exec_id=p_entry.get("exec_id"),
                                )
                    for k, v in (state_snapshot.data.get("pr_care") or {}).items():
                        if isinstance(k, str) and is_finite_number(v):
                            pr_care_state[k] = max(pr_care_state.get(k, 0.0), float(v))
                except (StateStoreError, OSError, ValueError, json.JSONDecodeError) as error:
                    state_read_err = str(error)

            reserve_cb: Callable[..., tuple[bool, str | None, bool, str | None]] | None = None
            if (
                remote_state_store is not None
                and not is_dry_run
                and state_snapshot is not None
                and (
                    worker_cfg.daily_cost_usd is not None
                    or worker_cfg.daily_max_runs is not None
                )
            ):
                def _reserve_remote_slot(
                    kind: str, *, reserved_cost_usd: float = 0.0, runs_delta: int = 1
                ) -> tuple[bool, str | None, bool, str | None]:
                    nonlocal state_snapshot
                    assert remote_state_store is not None
                    assert state_snapshot is not None
                    day_now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    res_id = f"reserve-{kind}-{uuid.uuid4().hex}"
                    try:
                        ok_r, reason_r, fresh_snap = reserve_state_store_run(
                            remote_state_store,
                            daily_cost_usd=worker_cfg.daily_cost_usd,
                            daily_max_runs=worker_cfg.daily_max_runs,
                            date_str=day_now,
                            reservation_id=res_id,
                            reserved_cost_usd=reserved_cost_usd,
                            runs_delta=runs_delta,
                            lease_ttl_sec=effective_claim_ttl_sec or DEFAULT_CLAIM_TTL_SEC,
                            pending_entries=cycle_usage_entries,
                            loop=loop_cfg.name if loop_cfg is not None else None,
                            loop_max_runs=loop_cfg.daily_max_runs if loop_cfg is not None else None,
                        )
                    except StateStoreError as err:
                        return False, f"state_store_reserve_failed: {err}", True, None
                    # Keep in-memory state_snapshot.data synchronized with the fresh remote snapshot
                    state_snapshot.data.clear()
                    state_snapshot.data.update(fresh_snap.data)
                    state_snapshot = StateSnapshot(
                        data=state_snapshot.data, version=fresh_snap.version
                    )
                    return ok_r, reason_r, False, (res_id if ok_r else None)

                reserve_cb = _reserve_remote_slot

            garden_ids = {t.repo_identity.lower(): t.repo_id for t in resolved_targets}
            schedule_settings = ScheduleSettings(
                max_issues_per_run=effective_max_issues,
                # Without lanes the Issues run one after another anyway.
                max_parallel_per_garden=(
                    worker_cfg.schedule.max_parallel_per_garden if plan_only else 1
                ),
                overlap_ignore=worker_cfg.schedule.overlap_ignore,
            )
            current_plan_id: str | None = None
            current_plan: dict[str, Any] = {}

            def _load_definition(target: WorkerTarget) -> GardenDefinition:
                definition = _approved_definition(target, approval_branch=approval_branch)
                if definition is None:
                    raise DefinitionError(f"{target.repo_id}: no garden definition")
                return definition

            def _estimate(inputs: Any, section: dict[str, Any], remaining: int | None) -> Estimates:
                reserved_ids: list[str] = []
                credit = [0]

                def _reserve(max_cost: float) -> tuple[bool, str | None]:
                    if stop():
                        return False, "stop_requested"
                    if reserve_cb is None:
                        return True, None
                    ok, reason, _is_error, res_id = reserve_cb(
                        "schedule_analysis", reserved_cost_usd=max_cost
                    )
                    if ok:
                        credit[0] += 1
                        if res_id and max_cost > 0.0:
                            reserved_ids.append(res_id)
                    return ok, reason

                def _record(usage: AgentUsage, max_cost: float) -> None:
                    if state_snapshot is None:
                        return
                    _record_watch_round_usage(
                        state_snapshot.data,
                        {
                            "agent_invoked": True,
                            "cost_usd": usage.cost_usd,
                            "max_cost_usd": max_cost,
                        },
                        date_str=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        reserved_credit=credit,
                        reserved_ids=reserved_ids,
                        cycle_usage_entries=cycle_usage_entries,
                    )

                return estimate_scopes(
                    inputs,
                    section,
                    load_definition=_load_definition,
                    base_branch=base_branch,
                    agent_name=agent_name,
                    max_issues=worker_cfg.schedule.analysis_max_issues,
                    remaining_runs=remaining,
                    now=time.time(),
                    reserve=None if is_dry_run or state_snapshot is None else _reserve,
                    record=_record,
                )

            def _plan_schedule(
                items: list[ScheduleItem],
                unresolved: dict[str, set[int]],
                remaining_runs: int | None,
                pr_care_repos: list[str],
            ) -> dict[str, Any]:
                nonlocal current_plan_id, current_plan
                if planned_lane is not None:
                    return current_plan | {"lanes": lane_plan, "waiting": [], "after_merge": []}
                section = normalize_schedule_section(
                    state_snapshot.data.get(SCHEDULE_STATE_KEY) if state_snapshot else None
                )
                estimates: Estimates | None = None
                # Failing to build or save a plan is reported, not raised: `shadow` ignores it,
                # and `on` starts nothing.
                try:
                    inputs = collect_plan_inputs(
                        items, garden_ids=garden_ids, unresolved_work_dependencies=unresolved
                    )
                    if worker_cfg.schedule.analysis == "agent":
                        estimates = _estimate(inputs, section, remaining_runs)
                        if remaining_runs is not None:
                            remaining_runs = max(remaining_runs - estimates.runs_used, 0)
                    plan = plan_worker_run(
                        inputs,
                        remaining_runs=remaining_runs,
                        settings=schedule_settings,
                        mode="preview" if schedule_preview else worker_cfg.schedule.mode,
                        now=time.time(),
                        scopes=estimates.scopes if estimates is not None else None,
                        pr_care_repos=pr_care_repos,
                        allowed_paths=estimates.allowed_paths if estimates is not None else None,
                        deferred=[
                            IssueRef(d["repo"], d["issue"]) for d in section["replan"]["deferred"]
                        ],
                    )
                except ScheduleInputError as error:
                    return {"error": f"schedule_inputs_failed: {error}"}
                if not is_dry_run and remote_state_store is not None and state_read_err is None:
                    try:
                        if estimates is None:
                            save_schedule_plan(remote_state_store, plan)
                        else:
                            found = estimates
                            update_schedule_section(
                                remote_state_store,
                                lambda stored: stored.update(
                                    plan=plan, analysis=found.analysis, analysis_retry=found.retry
                                ),
                            )
                    except StateStoreError as error:
                        return plan | {"error": f"schedule_save_failed: {error}"}
                current_plan_id = plan["plan_id"]
                current_plan = plan
                if estimates is not None and estimates.runs:
                    return plan | {"analysis_runs": estimates.runs}
                return plan

            def _confirm_launch(item: ScheduleItem, launched: int) -> tuple[str, bool] | None:
                """The checks right before a launch (worker-schedule design §7.3)."""
                target = item.target
                try:
                    if remote_state_store is None:
                        raise StateStoreError("no state store")
                    stored = remote_state_store.read().data.get(SCHEDULE_STATE_KEY)
                    stored_plan = normalize_schedule_section(stored)["plan"] or {}
                    if stored_plan.get("plan_id") != current_plan_id:
                        return "schedule_superseded", False
                    reasons = recheck_before_launch(
                        item,
                        garden_ids=garden_ids,
                        settings=schedule_settings,
                        scope=planned_scope(current_plan, item_ref(item)),
                    )
                    if reasons:
                        return f"schedule_recheck:{','.join(reasons)}", False
                    if launched and clean_clone_cache is not None and target.garden_dir is not None:
                        # Earlier work in this run may have taken long enough for `main` to move.
                        sync_clean_clone(
                            read_catalog(catalog_path)[target.repo_id]["remote"],
                            clean_clone_cache / hub_cfg.local_namespace,
                            target.repo_id,
                            branch=base_branch,
                        )
                    if worker_cfg.max_runtime_sec is not None:
                        needed = _garden_max_duration_sec(target, approval_branch=approval_branch)
                        remaining = worker_cfg.max_runtime_sec - (time.monotonic() - run_started)
                        if needed is not None and remaining <= needed:
                            return "schedule_time_limit", False
                except (
                    StateStoreError,
                    ScheduleInputError,
                    DefinitionError,
                    GitError,
                    ValueError,
                    OSError,
                ) as error:
                    return f"schedule_recheck_failed: {error}", True
                return None

            def _leave_lane_result(result: dict[str, Any]) -> None:
                if result_file is not None:
                    write_lane_result(
                        result_file,
                        lane_id=PLAN_RESULT if lane is None else lane,
                        plan_id=(
                            current_plan_id
                            if lane is None
                            else plan_id if planned_lane is not None else None
                        ),
                        result=result,
                        usage_entries=cycle_usage_entries,
                    )

            stale_loops: list[str] = []
            loop_errors: list[dict[str, str]] = []
            if care_only and plan_only:
                current_plan_id = new_plan_id(time.time())
            if (
                loop_cfg is not None
                and lane in (None, UNPLANNED_LANE)
                and not is_dry_run
                and state_snapshot is not None
            ):
                assert remote_state_store is not None
                now_ts = time.time()
                records = normalize_loops_section(state_snapshot.data.get(LOOPS_STATE_KEY))
                stale_loops = [
                    other.name
                    for other in loops.values()
                    if other.name != loop_cfg.name
                    and is_stale(records.get(other.name), other, now=now_ts)
                ]
                trigger = (os.environ.get("GARDEN_LOOP_TRIGGER") or "").strip() or "manual"

                def _started(record: dict[str, Any]) -> None:
                    record["started_ts"] = now_ts
                    record["triggers"][trigger] = now_ts
                    if care_only and current_plan_id is not None:
                        record.update(plan_id=current_plan_id, lanes=[])

                try:
                    update_loop_record(remote_state_store, loop_cfg.name, _started)
                except StateStoreError as error:
                    loop_errors.append({"repo": "*", "error": f"loop_start_not_saved: {error}"})

            lane_plan: list[dict[str, Any]] = []
            if planned_lane is not None and care_only:
                # Nothing to follow: PR care decides from each PR's current state.
                current_plan_id = plan_id
            elif planned_lane is not None:
                stored_plan = (
                    normalize_schedule_section(state_snapshot.data.get(SCHEDULE_STATE_KEY))["plan"]
                    if state_snapshot is not None
                    else None
                ) or {}
                lane_plan = [
                    entry for entry in stored_plan.get("lanes") or [] if entry.get("id") == planned_lane
                ]
                if stored_plan.get("plan_id") != plan_id or not lane_plan:
                    detail = state_read_err or f"lane {planned_lane} is not in the stored plan"
                    superseded = {
                        "status": "error",
                        "dry_run": False,
                        "targets_checked": [t.repo_id for t in resolved_targets],
                        "processed": [],
                        "skipped_issues": [],
                        "repo_errors": [
                            {"repo": "*", "error": f"schedule_superseded: {detail}"}
                        ],
                        "exit_code": 1,
                    }
                    _leave_lane_result(superseded)
                    return superseded
                current_plan_id, current_plan = plan_id, stored_plan

            def _record_accuracy(result: dict[str, Any], *, is_dry_run: bool) -> dict[str, Any] | None:
                """Compare the new PRs with what was expected of them (§6.1). Never fails the run."""
                assert remote_state_store is not None
                section = normalize_schedule_section(
                    state_snapshot.data.get(SCHEDULE_STATE_KEY) if state_snapshot else None
                )
                by_id = {t.repo_id: t for t in resolved_targets}
                records: list[dict[str, Any]] = []
                opened = [
                    done
                    for done in result.get("processed") or []
                    if not is_dry_run and is_strict_int(done.get("pr_number"))
                ]
                if opened:
                    try:
                        # A plan made in this cycle may have stored new estimates.
                        section = normalize_schedule_section(
                            remote_state_store.read().data.get(SCHEDULE_STATE_KEY)
                        )
                    except StateStoreError:
                        return None
                for done in opened:
                    entry = section["analysis"].get(analysis_key(done["repo"], done["issue_number"]))
                    if entry is None or not entry["paths"]:
                        continue
                    changed = fetch_pr_files(by_id[done["repo"]], done["pr_number"])
                    if changed is not None:
                        records.append(
                            {
                                "repo": done["repo"],
                                "issue": done["issue_number"],
                                "pr": done["pr_number"],
                                **measure_accuracy(entry["paths"], changed),
                            }
                        )
                if records:
                    try:
                        saved = update_schedule_section(
                            remote_state_store,
                            lambda stored: stored["accuracy"].extend(records),
                        )
                    except StateStoreError:
                        return None
                    section = normalize_schedule_section(saved.data.get(SCHEDULE_STATE_KEY))
                return summarize_accuracy(section["accuracy"])

            schedule_enabled = not care_only and (
                schedule_preview or worker_cfg.schedule.mode != "off"
            )
            result = poll_worker_once(
                resolved_targets,
                ready_label=ready_label,
                priority_label=priority_label,
                paused_label=paused_label,
                flow_name=flow_name,
                agent_name=effective_agent_name,
                worker_default_agent=effective_worker_default_agent,
                fallback_agents=effective_fallback_agents,
                fallback_agents_strict=effective_fallback_agents_strict,
                base_branch=base_branch,
                approval_branch=approval_branch,
                max_issues=(
                    max(len(lane_plan[0]["issues"]), 1) if lane_plan else effective_max_issues
                ),
                watch=watch,
                watch_poll_sec=watch_poll_sec,
                watch_max_rounds=watch_max_rounds,
                watch_max_wait_sec=watch_max_wait_sec,
                dry_run=is_dry_run or plan_only,
                planning_only=plan_only,
                only_issues=lane_plan[0]["issues"] if lane_plan else None,
                lane_runner_ids=_lane_runner_ids if plan_only else None,
                trusted_bots=effective_trusted_bots,
                trusted_reviewers=effective_trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
                require_authorized_labeler=require_authorized_labeler,
                failure_state=failure_state,
                failure_retry_sec=failure_retry_sec,
                should_stop=stop,
                runner_id=effective_runner_id,
                claim_ttl_sec=effective_claim_ttl_sec,
                claim_trusted_bots=claim_trusted_bots,
                disallowed_ready_labelers=disallowed_ready_labelers,
                care_open_prs=cloud_mode and not schedule_preview and lane_index == 1,
                max_prs_per_run=effective_max_prs_per_run,
                own_pr_authors=frozenset(self_logins),
                own_pr_authors_by_host=care_pr_authors_by_host if cloud_mode else None,
                pr_care_state=pr_care_state,
                state_data=state_snapshot.data if state_snapshot is not None else None,
                daily_cost_usd=worker_cfg.daily_cost_usd,
                daily_max_runs=worker_cfg.daily_max_runs,
                budget_blocked_reason=(
                    "state_store_unreadable" if state_read_err and not schedule_preview else None
                ),
                reserve_agent_run=reserve_cb,
                cycle_usage_entries=cycle_usage_entries,
                intake_catalog_path=cycle_intake_catalog,
                intake_bot_logins=cycle_intake_bots,
                workspace=workspace,
                plan_schedule=_plan_schedule if schedule_enabled else None,
                confirm_launch=(
                    _confirm_launch
                    if worker_cfg.schedule.mode == "on" and not schedule_preview and not care_only
                    else None
                ),
                care_only=care_only,
                care_repo_ids=(
                    None
                    if care_only or not loops
                    else [t.repo_id for t in resolved_targets if pr_care_loop(loops, t.repo_id) is None]
                ),
                loop_share=loop_share,
                other_runner_repos=other_runner_repos,
            )
            if loop_cfg is not None:
                result = result | {"loop": loop_cfg.name, "stale_loops": stale_loops}
            if intake_summary is not None:
                result = result | {"intake": intake_summary}
            if plan_only and care_only:
                care_lanes = [
                    {"id": f"{repo}-1", "repo": repo}
                    for repo in sorted({pr["repo"] for pr in result["pr_care"]["selected"]})
                ]
                if state_read_err is not None or is_dry_run:
                    care_lanes = []
                elif care_lanes:
                    assert remote_state_store is not None and loop_cfg is not None
                    lane_ids = [entry["id"] for entry in care_lanes]
                    try:
                        update_loop_record(
                            remote_state_store,
                            loop_cfg.name,
                            lambda record: record.update(plan_id=current_plan_id, lanes=lane_ids),
                        )
                    except StateStoreError as error:
                        care_lanes = []
                        loop_errors.append({"repo": "*", "error": f"loop_plan_not_saved: {error}"})
                result = result | {
                    "status": "planned",
                    "dry_run": is_dry_run,
                    "lanes": care_lanes,
                    "plan_id": current_plan_id,
                    "max_parallel": worker_cfg.schedule.max_parallel,
                }
            elif plan_only:
                plan_result = result.get("schedule") or {}
                plan_ready = "error" not in plan_result
                result = result | {
                    "status": "planned",
                    "dry_run": is_dry_run,
                    "lanes": lane_matrix(plan_result) if plan_ready and not is_dry_run else [],
                    "plan_id": current_plan_id,
                    "max_parallel": worker_cfg.schedule.max_parallel,
                }
            if (
                worker_cfg.schedule.analysis == "agent"
                and remote_state_store is not None
                and not care_only
            ):
                accuracy = _record_accuracy(result, is_dry_run=is_dry_run)
                if accuracy is not None:
                    result = result | {"schedule_accuracy": accuracy}
            if intake_cycle_errors or loop_errors:
                result = result | {
                    "repo_errors": [
                        *(result.get("repo_errors") or []),
                        *intake_cycle_errors,
                        *loop_errors,
                    ],
                    "exit_code": 1,
                }
            if state_read_err is not None:
                result = result | {
                    "repo_errors": [
                        *(result.get("repo_errors") or []),
                        {"repo": "*", "error": f"state_store_read_failed: {state_read_err}"},
                    ],
                    "exit_code": 1,
                }
            if not is_dry_run:
                try:
                    _save_failure_state(state_path, failure_state)
                    if cloud_mode:
                        _save_pr_care_state(pr_care_path, pr_care_state)
                except (OSError, ValueError) as error:
                    result = result | {
                        "repo_errors": [
                            *(result.get("repo_errors") or []),
                            {"repo": "*", "error": f"failure_state_save_failed: {error}"},
                        ],
                        "exit_code": 1,
                    }
                if remote_state_store is not None and state_snapshot is not None:
                    pr_care_cutoff = time.time() - 7 * 24 * 3600
                    pruned_pr_care = {
                        k: v
                        for k, v in pr_care_state.items()
                        if isinstance(k, str)
                        and not isinstance(v, bool)
                        and isinstance(v, (int, float))
                        and float(v) >= pr_care_cutoff
                    }
                    last_run_payload = {
                        "runner_id": effective_runner_id,
                        "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "status": result.get("status"),
                        "exit_code": int(result.get("exit_code", 0)),
                        "issues_processed": len(result.get("processed") or []),
                        "prs_cared": len((result.get("pr_care") or {}).get("processed") or []),
                    }
                    try:
                        reconcile_state_store_usage(
                            remote_state_store,
                            cycle_usage_entries,
                            pr_care_updates=pruned_pr_care,
                            # `--finish` records a run that has lanes.
                            last_run=(
                                None if lane is not None or result.get("lanes") else last_run_payload
                            ),
                            loop=loop_cfg.name if loop_cfg is not None else None,
                        )
                    except StateStoreError as error:
                        if cycle_usage_entries:
                            try:
                                existing_pending = _load_pending_usage(pending_usage_path)
                            except (OSError, ValueError, json.JSONDecodeError):
                                existing_pending = []
                            try:
                                _save_pending_usage(
                                    pending_usage_path,
                                    [*existing_pending, *cycle_usage_entries],
                                )
                            except (OSError, ValueError):
                                pass
                        result = result | {
                            "repo_errors": [
                                *(result.get("repo_errors") or []),
                                {"repo": "*", "error": f"state_store_write_failed: {error}"},
                            ],
                            "usage_unsaved": bool(cycle_usage_entries),
                            "exit_code": 1,
                        }
            _leave_lane_result(result)
            return result

        startup_sec = round(time.monotonic() - started, 6)
        poll_counts: Counter[str] = Counter()

        def _poll() -> dict[str, Any]:
            cycle = _cycle(is_dry_run=dry_run)
            cycle["skipped_targets"] = [*skipped_targets, *(cycle.get("skipped_targets") or [])]
            poll_counts[_poll_outcome(cycle)] += 1
            return cycle

        if dry_run:
            result = _poll()
        else:
            with _graceful_stop_handlers(stop):
                if once:
                    result = _poll()
                else:
                    result = {"skipped_targets": skipped_targets}
                    while not stop():
                        result = _poll()
                        _sleep_until_stop(stop, interval_sec)
                    result = result | {"status": "stopped", "exit_code": 0}

        return result | {
            "cycles": poll_counts.total(),
            "poll_counts": dict(poll_counts),
            "startup_sec": startup_sec,
        }
