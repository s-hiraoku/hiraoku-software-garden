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

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlencode

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from garden.catalog import read_catalog
from garden.definition import DefinitionError, ensure_flow_available
from garden.git_utils import GitError, repo_root
from garden.hub import (
    default_plane_lock_file,
    read_hub_config,
    resolve_garden_layout,
    sync_clean_clone,
)
from garden.issues import _is_bot_author, parse_repo_identity
from garden.planner import parse_work_marker
from garden.pr_watch import (
    DEFAULT_TRUSTED_REVIEW_BOTS,
    _WRITE_PERMISSIONS,
    _fetch_user_repo_permission,
    _resolve_origin_repo,
    _run_gh,
    validate_watch_options,
)
from garden.report import (
    filter_trusted_claim_comments,
    find_earlier_foreign_active_claim,
    find_foreign_active_claim,
    post_github_claim_marker,
)
from garden.spec import verify_trust_anchor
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


def resolve_worker_targets(
    *,
    targets: list[Path] | None = None,
    catalog_path: Path | None = None,
    workspace: Path | None = None,
    repo_ids: list[str] | None = None,
    clean_clone_cache: Path | None = None,
    base_branch: str | None = None,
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
                )
            )
        return valid, skipped

    if catalog_path is None:
        raise ValueError("either --target or a valid catalog_path is required")

    catalog = read_catalog(catalog_path)
    hub_cfg = read_hub_config(catalog_path)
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
                hub_id=hub_cfg.hub_id,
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
            if isinstance(ti, int) and ti in paused_tracking_issues:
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
            )
        )

    eligible.sort(key=lambda c: (c.priority_rank, c.created_at, c.number))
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


def _verify_issue_still_eligible(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    paused_label: str,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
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
        trusted_bodies = filter_trusted_claim_comments(
            raw_comments,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )
        foreign_hub = find_foreign_active_claim(
            trusted_bodies, own_hub_id=target.hub_id
        )
        if foreign_hub is not None:
            return False, f"claimed_by_other_hub:{foreign_hub}", False

    return True, "eligible", False


def _verify_ready_label_authorized(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    trusted_reviewers: frozenset[str],
    permission_cache: dict[str, str | None],
) -> tuple[bool, str, bool]:
    """Verify the most recent actor who attached `ready_label` may authorize work.

    A non-bot labeler is authorized when listed in `trusted_reviewers` or holding
    write/maintain/admin permission on the target repository. Bots are never
    authorized. Returns `(authorized, reason, is_lookup_error)`; lookup failures
    are distinguished from policy denials so callers can report them as errors.
    """
    ident = _split_repo_identity(target)
    if ident is None:
        return False, "unparseable_repo_identity", True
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
        return False, f"label_events_fetch_failed: {error}", True
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        return False, f"label_events_fetch_failed{': ' + detail if detail else ''}", True
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False, "label_events_invalid_json", True

    events: list[dict[str, Any]] = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, list):
                events.extend(e for e in page if isinstance(e, dict))
            elif isinstance(page, dict):
                events.append(page)

    latest_actor: dict[str, Any] | None = None
    for ev in reversed(events):
        if ev.get("event") != "labeled":
            continue
        lbl = ev.get("label")
        if isinstance(lbl, dict) and str(lbl.get("name") or "").strip() == ready_label:
            actor = ev.get("actor")
            if isinstance(actor, dict):
                latest_actor = actor
                break
    if latest_actor is None:
        return False, "ready_label_event_not_found", False
    if _is_bot_author(latest_actor):
        return False, "bot_ready_labeler_disallowed", False

    login = str(latest_actor.get("login") or "").strip().lower()
    if not login:
        return False, "ready_labeler_unknown", False
    if login in trusted_reviewers:
        return True, f"authorized:{login}(explicit)", False

    perm = _fetch_user_repo_permission(
        owner, repo, login, cwd=target.root, cache=permission_cache, hostname=host
    )
    if perm is None:
        return False, f"ready_labeler_permission_lookup_failed:{login}", True
    if perm in _WRITE_PERMISSIONS:
        return True, f"authorized:{login}({perm})", False
    return False, f"untrusted_ready_labeler:{login}({perm})", False


def _admit_issue_for_launch(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    paused_label: str,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str],
    require_authorized_labeler: bool,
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
        auth_ok, auth_reason, auth_is_error = _verify_ready_label_authorized(
            target,
            issue_number,
            ready_label=ready_label,
            trusted_reviewers=trusted_reviewers,
            permission_cache={},
        )
        if not auth_ok:
            return False, f"pre_exec_{auth_reason}", auth_is_error

    # Issue state and labels are checked LAST: the slower lookups above (open-PR
    # scan, permission) can take up to a minute, and a `garden:paused` label or a
    # close applied meanwhile must still stop this launch.
    still_ok, reason, is_error = _verify_issue_still_eligible(
        target,
        issue_number,
        ready_label=ready_label,
        paused_label=paused_label,
        trusted_bots=trusted_bots,
        trusted_reviewers=trusted_reviewers,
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
        state[key] = {"failures": float(int(failures)), "retry_at": float(retry_at)}
    return state


def _save_failure_state(path: Path, state: dict[str, dict[str, float]]) -> None:
    """Atomically persist backoff state (0600) for the next worker process."""
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema_version": 1,
            "failures": {
                key: {"failures": int(entry["failures"]), "retry_at": entry["retry_at"]}
                for key, entry in sorted(state.items())
            },
        },
        indent=2,
    )
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, (payload + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp_path, path)


def _failure_key(target: WorkerTarget, issue_number: int) -> str:
    return f"{target.repo_identity}#{issue_number}"


def _record_launch_outcome(
    failure_state: dict[str, dict[str, float]],
    key: str,
    *,
    failed: bool,
    now: float,
    retry_base_sec: int,
) -> float | None:
    """Update per-Issue failure backoff. Returns the retry deadline when deferred."""
    if not failed:
        failure_state.pop(key, None)
        return None
    entry = failure_state.setdefault(key, {"failures": 0, "retry_at": 0.0})
    entry["failures"] += 1
    delay = min(retry_base_sec * (2 ** (int(entry["failures"]) - 1)), MAX_FAILURE_RETRY_SEC)
    entry["retry_at"] = now + delay
    return entry["retry_at"]


def _reflect_blocked(work_res: dict[str, Any]) -> bool:
    reflect = work_res.get("reflect")
    return isinstance(reflect, dict) and reflect.get("allowed_action") == "blocked"


def _check_worker_target_flow_ready(
    target: WorkerTarget,
    *,
    flow_name: str | None,
    approval_branch: str,
) -> tuple[str, str] | None:
    """Return `("skip", reason)` or `("error", detail)` if target cannot run a worker flow, else `None`.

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
        if isinstance(ti, int):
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


def poll_worker_once(
    resolved_targets: list[WorkerTarget],
    *,
    ready_label: str = DEFAULT_READY_LABEL,
    priority_label: str = DEFAULT_PRIORITY_LABEL,
    paused_label: str = DEFAULT_PAUSED_LABEL,
    flow_name: str | None = None,
    agent_name: str | None = None,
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
) -> dict[str, Any]:
    """Execute a single poll cycle across resolved_targets, processing up to max_issues.

    `failure_state` (persisted across cycles and `--once` launches by `run_worker`) defers Issues whose
    launch failed, with exponential backoff, so a repeatedly failing Issue does not
    monopolize the launch slot. `should_stop` is checked before every launch.
    """
    processed: list[dict[str, Any]] = []
    discovered: list[dict[str, Any]] = []
    skipped_issues: list[dict[str, Any]] = []
    skipped_targets: list[dict[str, str]] = []
    repo_errors: list[dict[str, str]] = []
    perm_caches: dict[str, dict[str, str | None]] = {}
    if failure_state is None:
        failure_state = {}
    stop_requested = False

    all_candidates: list[dict[str, Any]] = []
    for target in resolved_targets:
        readiness = _check_worker_target_flow_ready(
            target, flow_name=flow_name, approval_branch=approval_branch
        )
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
        for cand in candidates:
            all_candidates.append({"target": target, "candidate": cand})

    # Global priority sort across all polled repositories before authorization API calls
    all_candidates.sort(
        key=lambda item: (
            item["candidate"].priority_rank,
            item["candidate"].created_at,
            item["candidate"].number,
            item["target"].repo_id,
        )
    )

    now = clock()
    for item in all_candidates:
        target = item["target"]
        cand = item["candidate"]
        backoff = failure_state.get(_failure_key(target, cand.number))
        if backoff is not None and backoff["retry_at"] > now:
            skipped_issues.append(
                {
                    "repo": target.repo_id,
                    "number": cand.number,
                    "reason": (
                        f"deferred_after_failures:{int(backoff['failures'])}"
                        f"(retry_in={int(backoff['retry_at'] - now)}s)"
                    ),
                }
            )
            continue
        if require_authorized_labeler:
            perm_cache = perm_caches.setdefault(target.repo_identity, {})
            auth_ok, auth_reason, auth_is_error = _verify_ready_label_authorized(
                target,
                cand.number,
                ready_label=ready_label,
                trusted_reviewers=trusted_reviewers,
                permission_cache=perm_cache,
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

    if dry_run:
        selected = discovered[:max_issues]
        return {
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

    launched = 0
    for item in discovered:
        if launched >= max_issues:
            break
        target: WorkerTarget = item["target"]
        cand: CandidateIssue = item["candidate"]
        if should_stop is not None and should_stop():
            stop_requested = True
            skipped_issues.append(
                {"repo": target.repo_id, "number": cand.number, "reason": "stop_requested"}
            )
            continue
        admitted, pre_reason, pre_is_error = _admit_issue_for_launch(
            target,
            cand.number,
            ready_label=ready_label,
            paused_label=paused_label,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
            require_authorized_labeler=require_authorized_labeler,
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
        # The admission lookups above can take a while; a stop requested meanwhile
        # must still prevent this launch.
        if should_stop is not None and should_stop():
            stop_requested = True
            skipped_issues.append(
                {"repo": target.repo_id, "number": cand.number, "reason": "stop_requested"}
            )
            continue
        key = _failure_key(target, cand.number)
        claim_posted = False
        try:
            if target.hub_id is not None:
                _, claim_ts = post_github_claim_marker(
                    cand.number,
                    hub_id=target.hub_id,
                    status="active",
                    cwd=target.root,
                    gh_repo=target.gh_repo,
                )
                claim_posted = True
                # Post-claim race arbitration (§4.3): re-read comments and yield if
                # another Control Plane posted an active claim earlier than ours.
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
                            trusted_bodies = filter_trusted_claim_comments(
                                raw_cmts,
                                trusted_bots=trusted_bots,
                                trusted_reviewers=trusted_reviewers,
                            )
                            earlier_hub = find_earlier_foreign_active_claim(
                                trusted_bodies,
                                own_hub_id=target.hub_id,
                                own_ts=claim_ts,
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

            launched += 1
            work_extra: dict[str, Any] = (
                {"garden_dir": target.garden_dir} if target.garden_dir is not None else {}
            )
            work_res = work_issue(
                target.root,
                issue_number=cand.number,
                flow_name=flow_name,
                agent_name=agent_name,
                base_branch=base_branch,
                approval_branch=approval_branch,
                watch=watch,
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
            blocked = _reflect_blocked(work_res)
            exit_code = int(work_res.get("exit_code", 0))
            ready_remove_warn: str | None = None
            # Keep the ready label when publication was blocked so a later poll can retry.
            if work_res.get("pr_number") is not None or (
                work_res.get("verdict") == "SATISFIED" and not blocked
            ):
                ready_remove_warn = _remove_ready_label(
                    target, cand.number, ready_label=ready_label
                )
            retry_at = _record_launch_outcome(
                failure_state,
                key,
                failed=blocked or exit_code not in (0, 4),
                now=clock(),
                retry_base_sec=failure_retry_sec,
            )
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
            retry_at = _record_launch_outcome(
                failure_state, key, failed=True, now=clock(), retry_base_sec=failure_retry_sec
            )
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
            if claim_posted and target.hub_id is not None:
                try:
                    post_github_claim_marker(
                        cand.number,
                        hub_id=target.hub_id,
                        status="released",
                        cwd=target.root,
                        gh_repo=target.gh_repo,
                    )
                except Exception:
                    pass

    has_error = bool(repo_errors) or any(
        int(p.get("exit_code", 0)) not in (0, 4) for p in processed
    )
    return {
        "status": "processed" if processed else "idle",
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
    base_branch: str = "main",
    approval_branch: str = "main",
    interval_sec: int = 60,
    once: bool = False,
    max_issues: int = 1,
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
) -> dict[str, Any]:
    """Run the Garden label-polling worker once or continuously until SIGINT/SIGTERM."""
    validate_worker_options(
        ready_label=ready_label,
        priority_label=priority_label,
        paused_label=paused_label,
        interval_sec=interval_sec,
        max_issues=max_issues,
        watch=watch,
        watch_poll_sec=watch_poll_sec,
        watch_max_rounds=watch_max_rounds,
        watch_max_wait_sec=watch_max_wait_sec,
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
        )
        if not resolved_targets:
            return {
                "status": "no_targets",
                "targets_checked": [],
                "skipped_targets": skipped_targets,
                "cycles": 0,
                "exit_code": 1,
            }

        stop = _StopRequest()
        # Persisted next to the lock so the recommended launchd `--once` schedule
        # also skips a repeatedly failing Issue instead of retrying it every launch.
        state_path = _failure_state_path(effective_lock_file)
        failure_state = _load_failure_state(state_path, now=time.time())

        def _cycle(*, is_dry_run: bool) -> dict[str, Any]:
            result = poll_worker_once(
                resolved_targets,
                ready_label=ready_label,
                priority_label=priority_label,
                paused_label=paused_label,
                flow_name=flow_name,
                agent_name=agent_name,
                base_branch=base_branch,
                approval_branch=approval_branch,
                max_issues=max_issues,
                watch=watch,
                watch_poll_sec=watch_poll_sec,
                watch_max_rounds=watch_max_rounds,
                watch_max_wait_sec=watch_max_wait_sec,
                dry_run=is_dry_run,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
                require_authorized_labeler=require_authorized_labeler,
                failure_state=failure_state,
                failure_retry_sec=failure_retry_sec,
                should_stop=stop,
            )
            if not is_dry_run:
                try:
                    _save_failure_state(state_path, failure_state)
                except (OSError, ValueError) as error:
                    result = result | {
                        "repo_errors": [
                            *(result.get("repo_errors") or []),
                            {"repo": "*", "error": f"failure_state_save_failed: {error}"},
                        ],
                        "exit_code": 1,
                    }
            return result

        if dry_run:
            cycle = _cycle(is_dry_run=True)
            return cycle | {
                "skipped_targets": [*skipped_targets, *(cycle.get("skipped_targets") or [])],
                "cycles": 1,
            }

        with _graceful_stop_handlers(stop):
            if once:
                cycle = _cycle(is_dry_run=False)
                return cycle | {
                    "skipped_targets": [*skipped_targets, *(cycle.get("skipped_targets") or [])],
                    "cycles": 1,
                }

            cycles = 0
            last_cycle: dict[str, Any] = {}
            while not stop():
                cycles += 1
                last_cycle = _cycle(is_dry_run=False)
                _sleep_until_stop(stop, interval_sec)

        return last_cycle | {
            "status": "stopped",
            "skipped_targets": [*skipped_targets, *(last_cycle.get("skipped_targets") or [])],
            "cycles": cycles,
            "exit_code": 0,
        }
