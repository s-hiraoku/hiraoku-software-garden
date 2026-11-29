"""Label-polling local worker (`garden worker`) — Phase 3.

Polls registered target repositories (from `garden.toml` or explicit `--target`)
for open GitHub Issues carrying `garden:ready`, verifies that the labeler holds
effective write/maintain/admin repository permission, skips paused/running/
needs-human/already-has-PR issues, prioritizes `garden:priority`, prevents
overlapping runs via an exclusive POSIX file lock, and executes `work_issue`
(which never auto-merges).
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
from typing import Any, Iterator
from urllib.parse import urlencode

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from garden.catalog import read_catalog
from garden.definition import DefinitionError
from garden.git_utils import GitError, repo_root
from garden.issues import _is_bot_author, parse_repo_identity
from garden.pr_watch import (
    DEFAULT_TRUSTED_REVIEW_BOTS,
    _WRITE_PERMISSIONS,
    _fetch_user_repo_permission,
    _resolve_origin_repo,
    _run_gh,
    validate_watch_options,
)
from garden.work import work_issue


DEFAULT_READY_LABEL = "garden:ready"
DEFAULT_PRIORITY_LABEL = "garden:priority"
DEFAULT_PAUSED_LABEL = "garden:paused"
DEFAULT_BLOCKING_LABELS: frozenset[str] = frozenset(
    {
        "garden:running",
        "garden:needs-human",
        "garden:pr-ready",
        "garden:harvest-ready",
    }
)
DEFAULT_LOCK_FILE = Path.home() / ".cache" / "hiraoku-software-garden" / "worker.lock"

_CLOSING_KEYWORD_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b"
)


@dataclass(frozen=True)
class WorkerTarget:
    repo_id: str
    root: Path
    repo_identity: str
    gh_repo: str


@dataclass(frozen=True)
class CandidateIssue:
    number: int
    title: str
    url: str
    labels: tuple[str, ...]
    created_at: str
    priority: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "labels": list(self.labels),
            "created_at": self.created_at,
            "priority": self.priority,
        }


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
    """Acquire a non-blocking exclusive local file lock. Yields True if acquired, False if busy."""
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
        if fcntl is not None:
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
        if acquired and fcntl is not None:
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

    if catalog_path is None or workspace is None:
        raise ValueError("either --target or a valid catalog_path/workspace is required")

    catalog = read_catalog(catalog_path)
    selected_ids = list(repo_ids) if repo_ids else sorted(catalog.keys())
    unknown = [rid for rid in selected_ids if rid not in catalog]
    if unknown:
        raise ValueError(f"unknown catalog repo(s): {', '.join(unknown)}")

    for rid in selected_ids:
        entry = catalog[rid]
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
        if expected_id and origin_id != expected_id:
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
) -> tuple[list[CandidateIssue], list[dict[str, Any]]]:
    """Filter and prioritize open Issues deterministically.

    Returns `(eligible_sorted, skipped_items)`.
    Priority order: `priority_label` first, then oldest `createdAt`, then lowest `number`.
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

        eligible.append(
            CandidateIssue(
                number=num,
                title=" ".join(str(item.get("title") or "").split()),
                url=str(item.get("url") or "").strip(),
                labels=labels,
                created_at=str(item.get("createdAt") or item.get("created_at") or "").strip(),
                priority=priority_label in label_set,
            )
        )

    eligible.sort(key=lambda c: (0 if c.priority else 1, c.created_at, c.number))
    return eligible, skipped


def _fetch_open_linked_issue_numbers(
    target: WorkerTarget,
) -> tuple[set[int], bool, str | None]:
    """Return `(linked_issue_numbers, ok, error)` for all open PRs in target repo."""
    try:
        proc = _run_gh(
            [
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                "number,body,closingIssuesReferences",
            ],
            cwd=target.root,
            gh_repo=target.gh_repo,
        )
    except RuntimeError as error:
        return set(), False, str(error)
    if proc.returncode != 0:
        return (
            set(),
            False,
            proc.stderr.strip() or proc.stdout.strip() or "gh pr list failed",
        )
    try:
        prs = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return set(), False, f"invalid gh pr list JSON: {error}"
    if not isinstance(prs, list):
        return set(), False, "gh pr list returned non-list JSON"
    if len(prs) >= 100:
        return (
            set(),
            False,
            "open PR count reached 100 limit; refusing incomplete duplicate-PR check",
        )

    linked: set[int] = set()
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        for ref in pr.get("closingIssuesReferences") or []:
            if isinstance(ref, dict):
                num = ref.get("number")
                if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                    linked.add(num)
        body = str(pr.get("body") or "")
        for match in _CLOSING_KEYWORD_RE.finditer(body):
            linked.add(int(match.group(1)))
    return linked, True, None


def _fetch_ready_issues(
    target: WorkerTarget, *, ready_label: str
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch ALL open Issues carrying `ready_label` via paginated GitHub REST API.

    Paginates across all pages so global priority sorting never misses older or
    higher-priority Issues beyond the first 100 items. Pull Requests returned by
    GitHub's `/issues` endpoint are excluded.
    """
    parts = target.repo_identity.split("/")
    if len(parts) != 3:
        return [], False, f"unparseable repo identity: {target.repo_identity}"
    host, owner, repo = parts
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
        "--paginate",
        "--slurp",
    ]
    if host != "github.com":
        api_args.extend(["--hostname", host])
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
) -> tuple[bool, str, bool]:
    """Re-fetch live Issue state and labels immediately before launching `work_issue`.

    Returns `(eligible, reason, is_error)`.
    """
    try:
        proc = _run_gh(
            ["issue", "view", str(issue_number), "--json", "state,labels"],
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

    return True, "eligible", False


def _verify_ready_label_authorized(
    target: WorkerTarget,
    issue_number: int,
    *,
    ready_label: str,
    trusted_reviewers: frozenset[str],
    permission_cache: dict[str, str | None],
) -> tuple[bool, str]:
    """Verify the most recent actor who attached `ready_label` has write/maintain/admin permission."""
    parts = target.repo_identity.split("/")
    if len(parts) != 3:
        return False, "unparseable_repo_identity"
    host, owner, repo = parts
    api_args = [
        "api",
        f"repos/{owner}/{repo}/issues/{issue_number}/events",
        "--paginate",
        "--slurp",
    ]
    if host != "github.com":
        api_args.extend(["--hostname", host])
    try:
        proc = _run_gh(
            api_args,
            cwd=target.root,
            timeout=20,
        )
    except RuntimeError as error:
        return False, f"label_events_fetch_failed: {error}"
    if proc.returncode != 0:
        return False, "label_events_fetch_failed"
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False, "label_events_invalid_json"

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
        return False, "ready_label_event_not_found"
    if _is_bot_author(latest_actor):
        return False, "bot_ready_labeler_disallowed"

    login = str(latest_actor.get("login") or "").strip().lower()
    if not login:
        return False, "ready_labeler_unknown"
    if login in trusted_reviewers:
        return True, f"authorized:{login}(explicit)"

    perm = _fetch_user_repo_permission(
        owner, repo, login, cwd=target.root, cache=permission_cache
    )
    if perm in _WRITE_PERMISSIONS:
        return True, f"authorized:{login}({perm})"
    return False, f"untrusted_ready_labeler:{login}({perm or 'unknown'})"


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
) -> dict[str, Any]:
    """Execute a single poll cycle across resolved_targets, processing up to max_issues."""
    processed: list[dict[str, Any]] = []
    discovered: list[dict[str, Any]] = []
    skipped_issues: list[dict[str, Any]] = []
    repo_errors: list[dict[str, str]] = []
    perm_caches: dict[str, dict[str, str | None]] = {}

    all_candidates: list[dict[str, Any]] = []
    for target in resolved_targets:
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

        candidates, skipped = select_candidate_issues(
            raw_issues,
            open_pr_issue_numbers=linked_prs,
            ready_label=ready_label,
            priority_label=priority_label,
            paused_label=paused_label,
        )
        for sk in skipped:
            skipped_issues.append({"repo": target.repo_id, **sk})
        for cand in candidates:
            all_candidates.append({"target": target, "candidate": cand})

    # Global priority sort across all polled repositories before authorization API calls
    all_candidates.sort(
        key=lambda item: (
            0 if item["candidate"].priority else 1,
            item["candidate"].created_at,
            item["candidate"].number,
            item["target"].repo_id,
        )
    )

    for item in all_candidates:
        if not dry_run and len(discovered) >= max_issues:
            break
        target = item["target"]
        cand = item["candidate"]
        if require_authorized_labeler:
            perm_cache = perm_caches.setdefault(target.repo_identity, {})
            auth_ok, auth_reason = _verify_ready_label_authorized(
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
                continue
        discovered.append(item)

    selected = discovered[:max_issues]
    if dry_run:
        return {
            "status": "dry_run",
            "dry_run": True,
            "targets_checked": [t.repo_id for t in resolved_targets],
            "eligible_count": len(discovered),
            "selected": [
                {"repo": item["target"].repo_id, **item["candidate"].to_dict()}
                for item in selected
            ],
            "skipped_issues": skipped_issues,
            "repo_errors": repo_errors,
            "processed": [],
            "exit_code": 0,
        }

    for item in selected:
        target: WorkerTarget = item["target"]
        cand: CandidateIssue = item["candidate"]
        still_ok, pre_reason, pre_is_error = _verify_issue_still_eligible(
            target,
            cand.number,
            ready_label=ready_label,
            paused_label=paused_label,
        )
        if not still_ok:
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
        try:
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
            )
            ready_remove_warn: str | None = None
            if work_res.get("pr_number") is not None or work_res.get("verdict") == "SATISFIED":
                ready_remove_warn = _remove_ready_label(
                    target, cand.number, ready_label=ready_label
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
                    "exit_code": work_res.get("exit_code", 0),
                }
            )
        except (DefinitionError, GitError, ValueError, RuntimeError, OSError) as error:
            processed.append(
                {
                    "repo": target.repo_id,
                    "issue_number": cand.number,
                    "title": cand.title,
                    "verdict": "ERROR",
                    "error": str(error),
                    "exit_code": 1,
                }
            )

    has_error = bool(repo_errors) or any(
        int(p.get("exit_code", 0)) not in (0, 4) for p in processed
    )
    return {
        "status": "processed" if processed else "idle",
        "dry_run": False,
        "targets_checked": [t.repo_id for t in resolved_targets],
        "eligible_count": len(discovered),
        "processed": processed,
        "skipped_issues": skipped_issues,
        "repo_errors": repo_errors,
        "exit_code": 1 if has_error else 0,
    }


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
    lock_file: Path = DEFAULT_LOCK_FILE,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    require_authorized_labeler: bool = True,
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

    resolved_targets, skipped_targets = resolve_worker_targets(
        targets=targets,
        catalog_path=catalog_path,
        workspace=workspace,
        repo_ids=repo_ids,
    )
    if not resolved_targets:
        return {
            "status": "no_targets",
            "targets_checked": [],
            "skipped_targets": skipped_targets,
            "cycles": 0,
            "exit_code": 1,
        }

    with _acquire_worker_lock(lock_file) as acquired:
        if not acquired:
            return {
                "status": "locked",
                "detail": f"another garden worker holds {lock_file}",
                "targets_checked": [t.repo_id for t in resolved_targets],
                "skipped_targets": skipped_targets,
                "cycles": 0,
                "exit_code": 0,
            }

        if once or dry_run:
            cycle = poll_worker_once(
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
                dry_run=dry_run,
                trusted_bots=trusted_bots,
                trusted_reviewers=trusted_reviewers,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
                require_authorized_labeler=require_authorized_labeler,
            )
            return cycle | {"skipped_targets": skipped_targets, "cycles": 1}

        stop_event = threading.Event()
        prev_sigint = None
        prev_sigterm = None
        in_main_thread = threading.current_thread() is threading.main_thread()

        def _handle_stop(signum: int, frame: Any) -> None:
            stop_event.set()

        if in_main_thread:
            prev_sigint = signal.signal(signal.SIGINT, _handle_stop)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)

        cycles = 0
        last_cycle: dict[str, Any] = {}
        try:
            while not stop_event.is_set():
                cycles += 1
                last_cycle = poll_worker_once(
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
                    dry_run=False,
                    trusted_bots=trusted_bots,
                    trusted_reviewers=trusted_reviewers,
                    sandbox_cmd=sandbox_cmd,
                    trust_pr_code=trust_pr_code,
                    require_authorized_labeler=require_authorized_labeler,
                )
                stop_event.wait(interval_sec)
        finally:
            if in_main_thread:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)

        return last_cycle | {
            "status": "stopped",
            "skipped_targets": skipped_targets,
            "cycles": cycles,
            "exit_code": 0,
        }
