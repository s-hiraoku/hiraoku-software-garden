"""PR watch and guarded auto-fix loop (`garden pr-watch`) — Phase 2.

Monitors an open GitHub PR for CI failures, merge conflicts, behind-base status,
and unresolved actionable review comments (repo write-permission humans +
explicitly trusted reviewers + CodeRabbit/Codex bots). Fixes execute inside an
isolated git worktree with scrubbed environment + OS/custom sandboxing, bounded
by the freshly fetched remote Trust Anchor (`guard.py`). The candidate commit is
frozen BEFORE running local checks on an immutable snapshot of that exact SHA,
and only that verified SHA is pushed non-force. `garden pr-watch` NEVER merges a
PR and marks merge-ready PRs with `garden:pr-ready` (distinct from Garden's
spec-verified `garden:harvest-ready` label).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from typing import Any
import base64
from urllib.parse import quote as _url_quote, unquote as _url_unquote

from garden.core.adapters import (
    AgentRequest,
    AgentResponse,
    classify_agent_fallback_reason,
    resolve_agent_candidates,
    run_command_adapter,
    run_mock_adapter,
)
from garden.core.adapters.providers import select_pr_fix_findings
from garden.core.checks import run_check
from garden.core.definition import (
    AgentConfig,
    CheckConfig,
    DelegationConfig,
    FlowConfig,
    GardenDefinition,
    PrWatchConfig,
    load_definition_bytes,
)
from garden.core.engine import (
    VERDICT_EXIT_CODES,
    _apply_effective_delegation,
    _referenced_active_checks,
)
from garden.core.env_sanitize import (
    DEFAULT_ADAPTER_ALLOWED_ENV_KEYS as _ADAPTER_ALLOWED_ENV_KEYS,
    build_allowed_env,
)
from garden.core.git_utils import (
    GitError,
    git_run,
    head_commit,
    list_remotes,
    read_file_at,
    repo_root,
    resolve_branch_commit,
)
from garden.core.guard import snapshot_untracked_files, verify_post_agent_guard
from garden.core.harness import (
    FlowSkillError,
    collect_skill_catalog,
    evaluate_harness_requirements,
    resolve_flow_skill,
)
from garden.control.hub import HUB_ID_RE, GardenLayout, resolve_garden_layout
from garden.control.issues import (
    _is_bot_author,
    fetch_authenticated_gh_login,
    parse_repo_identity,
)
from garden.control.report import (
    MANAGED_LABEL_SPECS,
    _fetch_issue_comments_graphql,
    _resolve_github_target,
    comments_need_author_type_enrichment,
    filter_trusted_claim_comments,
    parse_garden_markers,
)
from garden.core.spec import verify_trust_anchor
from garden.control.wake import WAKE_SENDER_JOB_NAME, WAKE_SENDER_WORKFLOW_NAME


DEFAULT_TRUSTED_REVIEW_BOTS: frozenset[str] = frozenset(
    {
        "coderabbitai",
        "coderabbitai[bot]",
        "chatgpt-codex-connector",
        "chatgpt-codex-connector[bot]",
        "copilot-pull-request-reviewer",
        "copilot-pull-request-reviewer[bot]",
    }
)
PR_WATCH_MANAGED_LABELS: tuple[str, ...] = (
    "garden:running",
    "garden:needs-human",
    "garden:pr-ready",
)
_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_CODEX_BOT_LOGINS = frozenset({"chatgpt-codex-connector", "chatgpt-codex-connector[bot]"})
_CODERABBIT_BOT_LOGINS = frozenset({"coderabbitai", "coderabbitai[bot]"})
_CODEX_STATE_RE = re.compile(r"<!--\s*codex-review-state:v1\s+(\{.*?\})\s*-->", re.DOTALL)
# CodeRabbit edits this into its summary comment once a review has finished. It stays there
# after later pushes, even when the same comment then says that the new push was skipped.
_CODERABBIT_COVERAGE_RE = re.compile(r"<!--\s*final_review_risk_coverage:(\{.*?\})\s*-->")
_CODERABBIT_NO_FINDINGS_TEXT = "No actionable comments were generated in the recent review."

_PENDING_CHECK_STATUSES = frozenset(
    {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"}
)
_FAILED_CHECK_CONCLUSIONS = frozenset(
    {
        "FAILURE",
        "TIMED_OUT",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
        "STALE",
        "ERROR",
    }
)
_PASSING_CHECK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_MERGE_READY_STATES = frozenset({"CLEAN", "HAS_HOOKS"})
AWAITING_REVIEW_REASON = "awaiting_review"
_CANCELLED_CHECKS_REASON_PREFIX = "cancelled_checks:"
_PR_URL_NUM_RE = re.compile(r"/pull/(\d+)(?:[/?#].*)?$")
_PR_WATCH_ROUND_COMMIT_RE = re.compile(
    r"^fix\(garden\): address PR #(\d+) CI/review feedback \(round (\d+)\)"
)
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}\s|={7}$|>{7}\s)", re.MULTILINE)
_GH_TIMEOUT_SEC = 30
_MAX_LOG_EXCERPT_CHARS = 3500
_ADAPTER_HOME_WRITE_SUBDIRS: dict[str, tuple[str, ...]] = {
    "claude": (".claude", ".claude.json"),
    "gemini": (".gemini",),
    "codex": (".codex",),
    "antigravity": (".gemini",),
}
_DENIED_HOME_SUBDIRS: tuple[str, ...] = (
    ".ssh",
    ".config/gh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".kube",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".docker",
)
_GEMINI_OAUTH_HOME_FILES: tuple[str, ...] = (
    ".gemini/oauth_creds.json",
    ".gemini/google_accounts.json",
)


@dataclass(frozen=True)
class PrCheckItem:
    name: str
    # passed | failed | pending | cancelled | ignored (superseded run or wake sender)
    status: str
    conclusion: str
    details_url: str = ""
    log_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "conclusion": self.conclusion,
            "details_url": self.details_url,
            "log_excerpt": self.log_excerpt,
        }


@dataclass(frozen=True)
class PrReviewFinding:
    finding_id: str
    author: str
    author_association: str
    body: str
    path: str = ""
    line: int | None = None
    created_at: str = ""
    source: str = "thread"  # thread | review

    @property
    def version_key(self) -> str:
        digest = hashlib.sha256(self.body.encode("utf-8")).hexdigest()[:16]
        return f"{self.finding_id}:{digest}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "version_key": self.version_key,
            "author": self.author,
            "author_association": self.author_association,
            "path": self.path,
            "line": self.line,
            "body": self.body,
            "created_at": self.created_at,
            "source": self.source,
        }


@dataclass(frozen=True)
class PrSnapshot:
    number: int
    url: str
    state: str
    is_draft: bool
    is_cross_repository: bool
    mergeable: str
    merge_state_status: str
    head_ref_name: str
    base_ref_name: str
    head_ref_oid: str
    checks: tuple[PrCheckItem, ...]
    findings: tuple[PrReviewFinding, ...]
    review_decision: str = ""
    review_pending: bool = False
    reviewed: bool = False
    review_threads_complete: bool = True
    review_threads_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "url": self.url,
            "state": self.state,
            "is_draft": self.is_draft,
            "is_cross_repository": self.is_cross_repository,
            "mergeable": self.mergeable,
            "merge_state_status": self.merge_state_status,
            "review_decision": self.review_decision,
            "head_ref_name": self.head_ref_name,
            "base_ref_name": self.base_ref_name,
            "head_ref_oid": self.head_ref_oid,
            "checks": [c.to_dict() for c in self.checks],
            "findings": [f.to_dict() for f in self.findings],
            "review_pending": self.review_pending,
            "reviewed": self.reviewed,
            "review_threads_complete": self.review_threads_complete,
            "review_threads_error": self.review_threads_error,
        }


def validate_watch_options(
    *,
    poll_interval_sec: int,
    max_rounds: int,
    max_wait_sec: int,
) -> None:
    if isinstance(poll_interval_sec, bool) or poll_interval_sec < 1:
        raise ValueError("poll_interval_sec must be >= 1")
    if isinstance(max_rounds, bool) or max_rounds < 0:
        raise ValueError("max_rounds must be >= 0")
    if isinstance(max_wait_sec, bool) or max_wait_sec < 1:
        raise ValueError("max_wait_sec must be >= 1")


def parse_pr_number_from_url(pr_url: str) -> int | None:
    match = _PR_URL_NUM_RE.search(str(pr_url or "").strip())
    if not match:
        return None
    num = int(match.group(1))
    return num if num > 0 else None


def _resolve_origin_repo(root: Path) -> tuple[str | None, str | None]:
    """Return (repo_identity 'host/owner/repo', gh_repo_flag) for git remote 'origin'."""
    try:
        remotes = list_remotes(root)
    except Exception:
        return None, None
    origin_url = remotes.get("origin")
    repo_id = parse_repo_identity(origin_url)
    if not repo_id:
        return None, None
    parts = repo_id.split("/")
    if len(parts) != 3:
        return None, None
    host, owner, repo = parts
    # Always host-qualify the `-R` selector so a GH_HOST/default-host setting can
    # never redirect a github.com origin to a same-named repository elsewhere.
    gh_arg = f"{host}/{owner}/{repo}"
    return repo_id, gh_arg


def _run_gh(
    args: list[str],
    *,
    cwd: Path,
    gh_repo: str | None = None,
    timeout: int = _GH_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    if not shutil.which("gh"):
        raise RuntimeError("gh CLI is required for PR watch operations")
    full_args = list(args)
    if gh_repo and full_args and full_args[0] in ("pr", "issue", "label", "run"):
        full_args.extend(["-R", gh_repo])
    try:
        return subprocess.run(
            ["gh", *full_args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"gh {' '.join(args[:3])} timed out after {error.timeout}s"
        ) from error


def _post_pr_comment(
    pr_number: int, body: str, *, cwd: Path, gh_repo: str | None = None
) -> str | None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        body_path = Path(tmp_dir) / "pr-comment.md"
        body_path.write_text(body, encoding="utf-8")
        proc = _run_gh(
            ["pr", "comment", str(pr_number), "--body-file", str(body_path)],
            cwd=cwd,
            gh_repo=gh_repo,
        )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _ensure_pr_label(lbl: str, *, cwd: Path, gh_repo: str | None = None) -> None:
    color, desc = MANAGED_LABEL_SPECS.get(lbl, ("ededed", "Managed by Software Garden"))
    _run_gh(
        ["label", "create", lbl, "--color", color, "--description", desc],
        cwd=cwd,
        gh_repo=gh_repo,
    )


def _fetch_pr_attached_labels(
    pr_number: int, *, cwd: Path, gh_repo: str | None = None
) -> set[str] | None:
    proc = _run_gh(
        ["issue", "view", str(pr_number), "--json", "labels"],
        cwd=cwd,
        gh_repo=gh_repo,
    )
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return {
        str(item.get("name"))
        for item in (parsed.get("labels") or [])
        if isinstance(item, dict) and item.get("name")
    }


def _set_pr_managed_label(
    pr_number: int,
    target_label: str | None,
    *,
    cwd: Path,
    gh_repo: str | None = None,
) -> dict[str, Any]:
    """Transition PR-watch labels (`garden:pr-ready`, `garden:needs-human`, `garden:running`).

    Intentionally never adds or removes `garden:harvest-ready`, which is reserved
    for Garden's spec-verified harvest reports.
    """
    add = [target_label] if target_label else []
    remove = [lbl for lbl in PR_WATCH_MANAGED_LABELS if lbl not in add]
    warnings: list[str] = []
    added: list[str] = []
    removed: list[str] = []

    for lbl in add:
        _ensure_pr_label(lbl, cwd=cwd, gh_repo=gh_repo)

    add_failed = False
    if add:
        args = ["issue", "edit", str(pr_number)]
        for lbl in add:
            args.extend(["--add-label", lbl])
        proc = _run_gh(args, cwd=cwd, gh_repo=gh_repo)
        if proc.returncode == 0:
            added = list(add)
        else:
            add_failed = True
            warnings.append(proc.stderr.strip() or "add-label failed")

    if remove and not add_failed:
        existing = _fetch_pr_attached_labels(pr_number, cwd=cwd, gh_repo=gh_repo)
        to_remove = (
            [lbl for lbl in remove if lbl in existing]
            if existing is not None
            else remove
        )
        if to_remove:
            args = ["issue", "edit", str(pr_number)]
            for lbl in to_remove:
                args.extend(["--remove-label", lbl])
            proc = _run_gh(args, cwd=cwd, gh_repo=gh_repo)
            if proc.returncode == 0:
                removed = to_remove
            else:
                warnings.append(proc.stderr.strip() or "remove-label failed")

    return {
        "added_labels": added,
        "removed_labels": removed,
        "label_warning": "; ".join(warnings) if warnings else None,
    }


def _remove_stale_pr_ready_label(
    pr_number: int, reasons: list[str], *, cwd: Path, gh_repo: str | None
) -> dict[str, Any]:
    """Drop `garden:pr-ready` when the PR now waits on a cancelled check or a review.

    Other waits (running checks, unknown mergeability) pass by themselves and keep it.
    """
    result: dict[str, Any] = {"added_labels": [], "removed_labels": [], "label_warning": None}
    if not any(
        r == AWAITING_REVIEW_REASON or r.startswith(_CANCELLED_CHECKS_REASON_PREFIX)
        for r in reasons
    ):
        return result
    attached = _fetch_pr_attached_labels(pr_number, cwd=cwd, gh_repo=gh_repo)
    if attached is None:
        result["label_warning"] = "could not read labels to remove garden:pr-ready"
    elif "garden:pr-ready" in attached:
        proc = _run_gh(
            ["issue", "edit", str(pr_number), "--remove-label", "garden:pr-ready"],
            cwd=cwd,
            gh_repo=gh_repo,
        )
        if proc.returncode == 0:
            result["removed_labels"] = ["garden:pr-ready"]
        else:
            result["label_warning"] = proc.stderr.strip() or "remove-label failed"
    return result


def _read_pr_watch_config(layout: GardenLayout, approval_branch: str) -> PrWatchConfig:
    """Read `[pr_watch]` from the approval branch, so a PR cannot change its own conditions."""
    config_root = layout.config_repo_root
    try:
        try:
            _, commit = resolve_branch_commit(config_root, approval_branch, prefer_remote=True)
        except GitError:  # a Control Plane without a remote
            _, commit = resolve_branch_commit(config_root, approval_branch)
    except GitError:
        return PrWatchConfig()
    raw = read_file_at(config_root, commit, layout.definition_rel_path)
    if raw is None:
        return PrWatchConfig()
    return load_definition_bytes(raw, f"{approval_branch}:{layout.definition_rel_path}").pr_watch


def _fetch_user_repo_permission(
    owner: str,
    repo: str,
    login: str,
    *,
    cwd: Path,
    cache: dict[str, str | None],
    hostname: str | None = None,
) -> str | None:
    key = login.strip().lower()
    if key in cache:
        return cache[key]
    api_args = [
        "api",
        f"repos/{owner}/{repo}/collaborators/{login}/permission",
        "--jq",
        ".permission",
    ]
    if hostname:
        api_args.extend(["--hostname", hostname])
    try:
        proc = _run_gh(
            api_args,
            cwd=cwd,
            timeout=15,
        )
    except RuntimeError:
        cache[key] = None
        return None
    perm = proc.stdout.strip().lower() if proc.returncode == 0 else None
    cache[key] = perm or None
    return cache[key]


def _author_login_lower(author_raw: Any) -> str:
    if isinstance(author_raw, dict):
        return str(author_raw.get("login") or "").strip().lower()
    return str(author_raw or "").strip().lower()


def _is_trusted_reviewer(
    author_raw: Any,
    author_association: str,
    *,
    trusted_bots: frozenset[str],
    trusted_humans: frozenset[str] | None = None,
) -> bool:
    """Allow only explicitly trusted review bots, repo OWNER, or verified write-access humans.

    Enforces strict Bot/User parity (H7): entries ending in `[bot]` in `trusted_bots`
    only match verified bot accounts, never a regular User account sharing the same slug.
    """
    login = _author_login_lower(author_raw)
    if not login:
        return False
    is_bot = _is_bot_author(author_raw)
    normalized_bots = {b.strip().lower() for b in trusted_bots if b.strip()}
    bot_slugs = {
        b[:-5] if b.endswith("[bot]") and len(b) > 5 else b
        for b in normalized_bots
    }
    if is_bot:
        bare_login = login[:-5] if login.endswith("[bot]") and len(login) > 5 else login
        return (
            login in normalized_bots
            or f"{login}[bot]" in normalized_bots
            or bare_login in bot_slugs
        )
    if trusted_humans is not None and login in trusted_humans:
        return True
    return author_association.strip().upper() == "OWNER"


def _check_run_order(entry: dict[str, Any], status: str) -> str:
    """Sortable ISO time of a check run; a pending run with no time yet is the newest."""
    for key in ("startedAt", "completedAt"):
        value = str(entry.get(key) or "")
        if value and not value.startswith("0001-"):
            return value
    return "9999" if status == "pending" else ""


def _parse_status_rollup(raw_rollup: Any) -> list[PrCheckItem]:
    """Normalize `statusCheckRollup`.

    Only the latest run of each (workflow, check name) counts. Older runs and the
    `garden-wake` sender's check stay in the list as `ignored`. Runs with no
    workflow name cannot be told apart by origin, so all of them count.
    """
    items: list[PrCheckItem] = []
    if not isinstance(raw_rollup, list):
        return items
    # (workflow, name) -> ((time, not passed), index into items); ties keep the non-pass.
    latest: dict[tuple[str, str], tuple[tuple[str, bool], int]] = {}
    for entry in raw_rollup:
        if not isinstance(entry, dict):
            continue
        typename = str(entry.get("__typename") or "")
        if typename == "StatusContext" or ("context" in entry and "state" in entry):
            name = str(entry.get("context") or "status").strip()
            state = str(entry.get("state") or "PENDING").strip().upper()
            url = str(entry.get("targetUrl") or "").strip()
            if state in _PENDING_CHECK_STATUSES or state == "EXPECTED":
                status = "pending"
            elif state == "CANCELLED":
                status = "cancelled"
            elif state in _FAILED_CHECK_CONCLUSIONS:
                status = "failed"
            else:
                status = "passed"
            items.append(
                PrCheckItem(name=name, status=status, conclusion=state, details_url=url)
            )
            continue

        name = str(entry.get("name") or "check").strip()
        raw_status = str(entry.get("status") or "").strip().upper()
        conclusion = str(entry.get("conclusion") or "").strip().upper()
        url = str(entry.get("detailsUrl") or "").strip()
        if raw_status in _PENDING_CHECK_STATUSES or (
            raw_status != "COMPLETED" and not conclusion
        ):
            status = "pending"
            concl = raw_status or "PENDING"
        elif conclusion == "CANCELLED":
            status = "cancelled"
            concl = conclusion
        elif conclusion in _FAILED_CHECK_CONCLUSIONS:
            status = "failed"
            concl = conclusion
        else:
            status = "passed"
            concl = conclusion or "SUCCESS"
        workflow = str(entry.get("workflowName") or "").strip()
        if workflow == WAKE_SENDER_WORKFLOW_NAME and name == WAKE_SENDER_JOB_NAME:
            status = "ignored"
        elif workflow:
            order = (_check_run_order(entry, status), status != "passed")
            previous = latest.get((workflow, name))
            if previous is not None:
                if order < previous[0]:
                    status = "ignored"
                else:
                    items[previous[1]] = replace(items[previous[1]], status="ignored")
            if status != "ignored":
                latest[(workflow, name)] = (order, len(items))
        items.append(
            PrCheckItem(name=name, status=status, conclusion=concl, details_url=url)
        )
    return items


def _fetch_failed_check_log(
    details_url: str, *, cwd: Path, gh_repo: str | None = None
) -> str:
    match = _ACTIONS_RUN_ID_RE.search(details_url or "")
    if not match:
        return ""
    run_id = match.group(1)
    try:
        proc = _run_gh(
            ["run", "view", run_id, "--log-failed"],
            cwd=cwd,
            gh_repo=gh_repo,
            timeout=20,
        )
    except RuntimeError:
        return ""
    if proc.returncode != 0 or not proc.stdout.strip():
        return ""
    text = proc.stdout.strip()
    if len(text) > _MAX_LOG_EXCERPT_CHARS:
        return "...(truncated)...\n" + text[-_MAX_LOG_EXCERPT_CHARS:]
    return text


def _fetch_more_thread_comments(
    thread_id: str,
    start_cursor: str,
    *,
    cwd: Path,
    hostname: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    query = """
query($id: ID!, $after: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          body
          createdAt
          authorAssociation
          author {
            login
            __typename
          }
        }
      }
    }
  }
}
"""
    extra: list[dict[str, Any]] = []
    cursor: str | None = start_cursor
    for _ in range(20):
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"id={thread_id}"]
        if hostname:
            args.extend(["--hostname", hostname])
        if cursor:
            args.extend(["-f", f"after={cursor}"])
        try:
            proc = _run_gh(args, cwd=cwd)
        except RuntimeError:
            return extra, False
        if proc.returncode != 0:
            return extra, False
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return extra, False
        if payload.get("errors"):
            return extra, False
        comments_conn = ((payload.get("data") or {}).get("node") or {}).get("comments") or {}
        nodes = comments_conn.get("nodes") or []
        extra.extend(n for n in nodes if isinstance(n, dict))
        page_info = comments_conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return extra, True
        cursor = page_info.get("endCursor")
        if not cursor:
            return extra, False
    return extra, False


_RESOLVE_THREAD_MUTATION = """
mutation($threadId: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $threadId, body: $body}) {
    clientMutationId
  }
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""


def _resolve_addressed_review_threads(
    thread_ids: list[str], commit_sha: str, *, cwd: Path
) -> list[str]:
    """Reply on and resolve each review thread a pushed fix round addressed.

    Unresolved threads keep a PR out of ``garden:pr-ready`` (and block merges
    where conversation resolution is required), so the round closes the
    threads it delivered to the agent. The reviewer can reopen a thread; a new
    review comment becomes a new finding. Returns warnings; never raises.
    """
    warnings: list[str] = []
    body = (
        f"<!-- garden:v1 kind=pr_watch_thread_resolved commit={commit_sha} -->\n"
        f"[Garden] {commit_sha[:7]} で対応しました。違っていれば会話を再開してください。"
    )
    for thread_id in thread_ids:
        args = [
            "api", "graphql",
            "-f", f"query={_RESOLVE_THREAD_MUTATION}",
            "-f", f"threadId={thread_id}",
            "-f", f"body={body}",
        ]
        try:
            proc = _run_gh(args, cwd=cwd)
        except RuntimeError as error:
            warnings.append(f"resolve {thread_id}: {error}")
            continue
        detail = ""
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or "gh api graphql failed"
        else:
            try:
                payload = json.loads(proc.stdout or "{}")
            except json.JSONDecodeError:
                payload = {}
            if payload.get("errors"):
                detail = str(payload["errors"])[:300]
        if detail:
            warnings.append(f"resolve {thread_id}: {detail}")
    return warnings


def _fetch_review_threads_graphql(
    owner: str,
    repo: str,
    pr_number: int,
    *,
    cwd: Path,
    hostname: str | None = None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch ALL review threads & replies with full cursor pagination.

    Returns `(threads, complete, error_message)`. Never silently truncates or
    masquerades GraphQL failures as zero unresolved threads.
    """
    query = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          comments(first: 100) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              body
              createdAt
              authorAssociation
              author {
                login
                __typename
              }
            }
          }
        }
      }
    }
  }
}
"""
    all_threads: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(20):
        args = [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"repo={repo}",
            "-F",
            f"number={pr_number}",
        ]
        if hostname:
            args.extend(["--hostname", hostname])
        if cursor:
            args.extend(["-f", f"after={cursor}"])
        try:
            proc = _run_gh(args, cwd=cwd)
        except RuntimeError as error:
            return all_threads, False, str(error)
        if proc.returncode != 0:
            return (
                all_threads,
                False,
                proc.stderr.strip() or proc.stdout.strip() or "graphql reviewThreads failed",
            )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as error:
            return all_threads, False, f"invalid graphql JSON: {error}"
        if payload.get("errors"):
            return all_threads, False, f"graphql errors: {payload['errors']}"

        pr_node = (
            (payload.get("data") or {}).get("repository") or {}
        ).get("pullRequest")
        if not isinstance(pr_node, dict):
            return all_threads, False, "graphql response missing pullRequest node"
        conn = pr_node.get("reviewThreads")
        if not isinstance(conn, dict):
            return all_threads, False, "graphql response missing reviewThreads connection"

        nodes = conn.get("nodes") or []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            comments_conn = node.get("comments") or {}
            c_page = comments_conn.get("pageInfo") or {}
            if c_page.get("hasNextPage"):
                tid = str(node.get("id") or "")
                c_cursor = str(c_page.get("endCursor") or "")
                if not tid or not c_cursor:
                    return all_threads, False, f"incomplete comment pagination for thread {tid}"
                extra_comments, c_ok = _fetch_more_thread_comments(
                    tid, c_cursor, cwd=cwd, hostname=hostname
                )
                if not c_ok:
                    return all_threads, False, f"failed to paginate comments for thread {tid}"
                merged_nodes = list(comments_conn.get("nodes") or []) + extra_comments
                node = dict(node)
                node["comments"] = {"nodes": merged_nodes}
            all_threads.append(node)

        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return all_threads, True, None
        cursor = page_info.get("endCursor")
        if not cursor:
            return all_threads, False, "graphql reviewThreads hasNextPage without endCursor"

    return all_threads, False, "reviewThreads pagination exceeded page limit"


def _fetch_pr_typed_comments_and_reviews_graphql(
    owner: str,
    repo: str,
    pr_number: int,
    *,
    cwd: Path,
    hostname: str | None = None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, str | None]:
    """Fetch ALL paginated PR comments and reviews with exact `author.__typename` via GraphQL.

    `gh pr view --json comments,reviews` strips GraphQL `__typename` and `[bot]`
    suffixes from `author`, making Bot vs User indistinguishable. Paginating both
    connections via GraphQL restores strict Bot/User parity (H7) without silently
    evicting sticky bot comments (e.g. CodeRabbit comment #1) or older reviews.
    """
    comments_query = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      comments(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          body
          createdAt
          authorAssociation
          author {
            login
            __typename
          }
        }
      }
    }
  }
}
"""
    reviews_query = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviews(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          state
          body
          submittedAt
          authorAssociation
          author {
            login
            __typename
          }
        }
      }
    }
  }
}
"""

    def _paginate_connection(
        query: str, field_name: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            args = [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
                "-F",
                f"number={pr_number}",
            ]
            if hostname:
                args.extend(["--hostname", hostname])
            if cursor:
                args.extend(["-f", f"after={cursor}"])
            try:
                proc = _run_gh(args, cwd=cwd)
            except RuntimeError as error:
                return None, str(error)
            if proc.returncode != 0:
                return (
                    None,
                    proc.stderr.strip()
                    or proc.stdout.strip()
                    or f"graphql {field_name} failed",
                )
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError as error:
                return None, f"invalid graphql JSON for {field_name}: {error}"
            if not isinstance(payload, dict) or payload.get("errors"):
                return (
                    None,
                    f"graphql errors for {field_name}: "
                    f"{payload.get('errors') if isinstance(payload, dict) else 'non-object'}",
                )
            pr_node = (
                (payload.get("data") or {}).get("repository") or {}
            ).get("pullRequest")
            if not isinstance(pr_node, dict):
                return None, f"graphql response missing pullRequest node for {field_name}"
            conn = pr_node.get(field_name)
            if not isinstance(conn, dict):
                return None, f"graphql response missing {field_name} connection"
            nodes = conn.get("nodes")
            if not isinstance(nodes, list):
                return None, f"graphql response missing {field_name} nodes"
            items.extend(n for n in nodes if isinstance(n, dict))
            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return items, None
            cursor = page_info.get("endCursor")
            if not cursor:
                return None, f"graphql {field_name} hasNextPage without endCursor"
        return None, f"graphql {field_name} pagination exceeded page limit"

    typed_comments, comments_err = _paginate_connection(comments_query, "comments")
    if comments_err is not None or typed_comments is None:
        return None, None, comments_err or "failed to fetch PR comments"
    typed_reviews, reviews_err = _paginate_connection(reviews_query, "reviews")
    if reviews_err is not None or typed_reviews is None:
        return None, None, reviews_err or "failed to fetch PR reviews"
    return typed_comments, typed_reviews, None


def _detect_review_bot_pending(raw_comments: Any, head_oid: str) -> bool:
    """Detect active bot reviews strictly bound to verified bot authors and current HEAD."""
    if not isinstance(raw_comments, list):
        return False
    for cmt in raw_comments:
        if not isinstance(cmt, dict):
            continue
        author_raw = cmt.get("author")
        if not _is_bot_author(author_raw):
            continue
        login = _author_login_lower(author_raw)
        body = str(cmt.get("body") or "")
        if login in _CODERABBIT_BOT_LOGINS:
            if "review in progress by coderabbit.ai" in body.lower():
                return True
        if login in _CODEX_BOT_LOGINS:
            for match in _CODEX_STATE_RE.finditer(body):
                try:
                    state_obj = json.loads(match.group(1))
                except json.JSONDecodeError:
                    continue
                if not isinstance(state_obj, dict):
                    continue
                for section in state_obj.values():
                    if not isinstance(section, dict):
                        continue
                    status = str(section.get("status") or "").strip().lower()
                    commit_sha = section.get("commit_sha")
                    if status in ("running", "in_progress", "pending", "queued"):
                        if not commit_sha or not head_oid or str(commit_sha) == head_oid:
                            return True
    return False


def _is_pr_author(author_raw: Any, pr_author_raw: Any) -> bool:
    """Compare logins across APIs: a bot is `app/x`, `x[bot]` or `x` depending on the source."""

    def bare(raw: Any) -> str:
        return _author_login_lower(raw).removeprefix("app/").removesuffix("[bot]")

    return bool(bare(author_raw)) and bare(author_raw) == bare(pr_author_raw)


def _has_completed_review(
    raw_reviews: Any,
    raw_comments: Any,
    *,
    pr_author: Any,
    trusted_bots: frozenset[str],
    trusted_humans: frozenset[str] | None,
) -> bool:
    """True once a trusted reviewer other than the PR author has reviewed the PR.

    Not bound to the current HEAD: a push after the review does not require another one.
    """

    def trusted(item: dict[str, Any]) -> bool:
        return not _is_pr_author(item.get("author"), pr_author) and _is_trusted_reviewer(
            item.get("author"),
            str(item.get("authorAssociation") or ""),
            trusted_bots=trusted_bots,
            trusted_humans=trusted_humans,
        )

    for review in raw_reviews if isinstance(raw_reviews, list) else []:
        if (
            isinstance(review, dict)
            and str(review.get("state") or "").strip().upper() != "PENDING"
            and not parse_garden_markers(str(review.get("body") or ""))
            and trusted(review)
        ):
            return True

    # CodeRabbit posts no review when it has no findings; it only edits its summary comment.
    for comment in raw_comments if isinstance(raw_comments, list) else []:
        if (
            not isinstance(comment, dict)
            or not _is_bot_author(comment.get("author"))
            or _author_login_lower(comment.get("author")) not in _CODERABBIT_BOT_LOGINS
            or not trusted(comment)
        ):
            continue
        body = str(comment.get("body") or "")
        if _CODERABBIT_NO_FINDINGS_TEXT in body:
            return True
        for match in _CODERABBIT_COVERAGE_RE.finditer(body):
            try:
                coverage = json.loads(match[1])
            except json.JSONDecodeError:
                continue
            if coverage.get("kind") == "reviewed":
                return True
    return False


def build_pr_snapshot(
    pr_view_data: dict[str, Any],
    *,
    review_threads: list[dict[str, Any]] | None = None,
    review_threads_complete: bool = True,
    review_threads_error: str | None = None,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_humans: frozenset[str] | None = None,
    failed_logs_by_url: dict[str, str] | None = None,
) -> PrSnapshot:
    """Build a normalized PrSnapshot from raw GitHub PR JSON + GraphQL review threads."""
    number = int(pr_view_data.get("number") or 0)
    url = str(pr_view_data.get("url") or "").strip()
    state = str(pr_view_data.get("state") or "OPEN").strip().upper()
    is_draft = bool(pr_view_data.get("isDraft"))
    is_cross_repo = bool(pr_view_data.get("isCrossRepository"))
    mergeable = str(pr_view_data.get("mergeable") or "UNKNOWN").strip().upper()
    merge_state = str(pr_view_data.get("mergeStateStatus") or "UNKNOWN").strip().upper()
    review_decision = str(pr_view_data.get("reviewDecision") or "").strip().upper()
    head_ref = str(pr_view_data.get("headRefName") or "").strip()
    base_ref = str(pr_view_data.get("baseRefName") or "main").strip()
    head_oid = str(pr_view_data.get("headRefOid") or "").strip()

    raw_checks = _parse_status_rollup(pr_view_data.get("statusCheckRollup"))
    logs_map = failed_logs_by_url or {}
    checks: list[PrCheckItem] = []
    for chk in raw_checks:
        excerpt = logs_map.get(chk.details_url, "") if chk.status == "failed" else ""
        checks.append(
            PrCheckItem(
                name=chk.name,
                status=chk.status,
                conclusion=chk.conclusion,
                details_url=chk.details_url,
                log_excerpt=excerpt,
            )
        )

    findings: list[PrReviewFinding] = []
    seen_ids: set[str] = set()

    for thread in review_threads or []:
        if thread.get("isResolved") is True or thread.get("isOutdated") is True:
            continue
        comments_nodes = (thread.get("comments") or {}).get("nodes") or []
        if not isinstance(comments_nodes, list) or not comments_nodes:
            continue
        first_comment = comments_nodes[0]
        if not isinstance(first_comment, dict):
            continue
        author_raw = first_comment.get("author")
        assoc = str(first_comment.get("authorAssociation") or "").strip().upper()
        if not _is_trusted_reviewer(
            author_raw, assoc, trusted_bots=trusted_bots, trusted_humans=trusted_humans
        ):
            continue
        body = str(first_comment.get("body") or "").strip()
        if not body or parse_garden_markers(body):
            continue
        reply_texts: list[str] = [body]
        for reply in comments_nodes[1:]:
            if not isinstance(reply, dict):
                continue
            r_assoc = str(reply.get("authorAssociation") or "").strip().upper()
            if not _is_trusted_reviewer(
                reply.get("author"),
                r_assoc,
                trusted_bots=trusted_bots,
                trusted_humans=trusted_humans,
            ):
                continue
            r_body = str(reply.get("body") or "").strip()
            if r_body and not parse_garden_markers(r_body):
                r_login = _author_login_lower(reply.get("author")) or "reviewer"
                reply_texts.append(f"[Follow-up by {r_login}]: {r_body}")

        fid = str(thread.get("id") or first_comment.get("id") or f"thread-{len(findings)}")
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        author_login = _author_login_lower(author_raw) or "reviewer"
        raw_line = thread.get("line")
        line_num = (
            int(raw_line)
            if isinstance(raw_line, int) and not isinstance(raw_line, bool)
            else None
        )
        findings.append(
            PrReviewFinding(
                finding_id=fid,
                author=author_login,
                author_association=assoc,
                path=str(thread.get("path") or "").strip(),
                line=line_num,
                body="\n\n".join(reply_texts),
                created_at=str(first_comment.get("createdAt") or "").strip(),
                source="thread",
            )
        )

    raw_reviews = pr_view_data.get("reviews") or []
    if isinstance(raw_reviews, list):
        latest_by_author: dict[str, dict[str, Any]] = {}
        for rev in raw_reviews:
            if not isinstance(rev, dict):
                continue
            author_raw = rev.get("author")
            assoc = str(rev.get("authorAssociation") or "").strip().upper()
            if not _is_trusted_reviewer(
                author_raw, assoc, trusted_bots=trusted_bots, trusted_humans=trusted_humans
            ):
                continue
            login = _author_login_lower(author_raw)
            if not login:
                continue
            latest_by_author[login] = rev

        for login, rev in latest_by_author.items():
            if str(rev.get("state") or "").strip().upper() != "CHANGES_REQUESTED":
                continue
            body = str(rev.get("body") or "").strip()
            if not body or parse_garden_markers(body):
                continue
            fid = str(rev.get("id") or f"review-{login}")
            if fid in seen_ids:
                continue
            seen_ids.add(fid)
            findings.append(
                PrReviewFinding(
                    finding_id=fid,
                    author=login,
                    author_association=str(rev.get("authorAssociation") or "").strip().upper(),
                    body=body,
                    created_at=str(rev.get("submittedAt") or "").strip(),
                    source="review",
                )
            )

    review_pending = _detect_review_bot_pending(pr_view_data.get("comments"), head_oid)

    return PrSnapshot(
        number=number,
        url=url,
        state=state,
        is_draft=is_draft,
        is_cross_repository=is_cross_repo,
        mergeable=mergeable,
        merge_state_status=merge_state,
        review_decision=review_decision,
        head_ref_name=head_ref,
        base_ref_name=base_ref,
        head_ref_oid=head_oid,
        checks=tuple(checks),
        findings=tuple(findings),
        review_pending=review_pending,
        reviewed=_has_completed_review(
            raw_reviews,
            pr_view_data.get("comments"),
            pr_author=pr_view_data.get("author"),
            trusted_bots=trusted_bots,
            trusted_humans=trusted_humans,
        ),
        review_threads_complete=review_threads_complete,
        review_threads_error=review_threads_error,
    )


def fetch_pr_snapshot(
    pr_number: int,
    *,
    cwd: Path,
    gh_repo: str | None = None,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    permission_cache: dict[str, str | None] | None = None,
    fetch_failed_logs: bool = True,
) -> PrSnapshot:
    """Query GitHub for the current PR state, status checks, and paginated review threads."""
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError(f"pr_number must be a positive integer, got {pr_number!r}")

    proc = _run_gh(
        [
            "pr",
            "view",
            str(pr_number),
            "--json",
            "number,url,author,state,isDraft,isCrossRepository,mergeable,mergeStateStatus,"
            "reviewDecision,headRefName,baseRefName,headRefOid,statusCheckRollup,reviews,comments",
        ],
        cwd=cwd,
        gh_repo=gh_repo,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh pr view #{pr_number} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        pr_data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"gh pr view #{pr_number} returned invalid JSON: {error}") from error
    if not isinstance(pr_data, dict):
        raise RuntimeError(f"gh pr view #{pr_number} returned non-object JSON")

    repo_id = parse_repo_identity(pr_data.get("url"))
    threads: list[dict[str, Any]] = []
    threads_complete = False
    threads_error: str | None = None
    owner_repo: tuple[str, str] | None = None
    hostname: str | None = None
    if repo_id:
        parts = repo_id.split("/")
        if len(parts) == 3:
            hostname = parts[0]
            owner_repo = (parts[1], parts[2])
            threads, threads_complete, threads_error = _fetch_review_threads_graphql(
                parts[1], parts[2], pr_number, cwd=cwd, hostname=hostname
            )
            typed_comments, typed_reviews, meta_error = (
                _fetch_pr_typed_comments_and_reviews_graphql(
                    parts[1], parts[2], pr_number, cwd=cwd, hostname=hostname
                )
            )
            if typed_comments is not None and typed_reviews is not None:
                pr_data = dict(pr_data)
                pr_data["comments"] = typed_comments
                pr_data["reviews"] = typed_reviews
            else:
                pr_data = dict(pr_data)
                pr_data["comments"] = []
                pr_data["reviews"] = []
                threads_complete = False
                if not threads_error:
                    threads_error = meta_error or "failed to fetch typed PR comments/reviews"
    else:
        threads_error = "cannot determine repository owner/name from PR URL"

    # Resolve effective write/maintain/admin permissions for candidate human reviewers
    verified_humans: set[str] = set(trusted_reviewers)
    perm_cache = permission_cache if permission_cache is not None else {}
    if owner_repo is not None:
        candidate_logins: set[str] = set()
        for thread in threads:
            if thread.get("isResolved") is True or thread.get("isOutdated") is True:
                continue
            for node in (thread.get("comments") or {}).get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                author_raw = node.get("author")
                login = _author_login_lower(author_raw)
                assoc = str(node.get("authorAssociation") or "").strip().upper()
                if (
                    login
                    and assoc != "OWNER"
                    and login not in verified_humans
                    and login not in trusted_bots
                    and f"{login}[bot]" not in trusted_bots
                    and not _is_bot_author(author_raw)
                ):
                    candidate_logins.add(login)
        for rev in pr_data.get("reviews") or []:
            if not isinstance(rev, dict):
                continue
            author_raw = rev.get("author")
            login = _author_login_lower(author_raw)
            assoc = str(rev.get("authorAssociation") or "").strip().upper()
            if (
                login
                and assoc != "OWNER"
                and login not in verified_humans
                and login not in trusted_bots
                and f"{login}[bot]" not in trusted_bots
                and not _is_bot_author(author_raw)
            ):
                candidate_logins.add(login)

        for login in sorted(candidate_logins):
            perm = _fetch_user_repo_permission(
                owner_repo[0],
                owner_repo[1],
                login,
                cwd=cwd,
                cache=perm_cache,
                hostname=hostname,
            )
            if perm in _WRITE_PERMISSIONS:
                verified_humans.add(login)

    failed_logs: dict[str, str] = {}
    if fetch_failed_logs:
        for chk in _parse_status_rollup(pr_data.get("statusCheckRollup")):
            if chk.status == "failed" and chk.details_url and chk.details_url not in failed_logs:
                failed_logs[chk.details_url] = _fetch_failed_check_log(
                    chk.details_url, cwd=cwd, gh_repo=gh_repo
                )

    return build_pr_snapshot(
        pr_data,
        review_threads=threads,
        review_threads_complete=threads_complete,
        review_threads_error=threads_error,
        trusted_bots=trusted_bots,
        trusted_humans=frozenset(verified_humans),
        failed_logs_by_url=failed_logs,
    )


def classify_pr_snapshot(
    snapshot: PrSnapshot, *, require_review: bool = False
) -> dict[str, Any]:
    """Deterministically classify a PrSnapshot into an action state.

    Status values:
      - merged: PR is already merged
      - closed: PR is closed without merge
      - needs_human: PR is draft, cross-repository, or blocked by branch/review policy
      - inconclusive: review threads could not be completely retrieved (never merge_ready)
      - waiting: checks or review bots still running, GitHub mergeability UNKNOWN,
                 or cancelled checks or a missing review (`require_review`) are the
                 only things left
      - needs_fix: failed checks, merge conflict, behind base, or unresolved actionable reviews
      - merge_ready: MERGEABLE, mergeStateStatus CLEAN/HAS_HOOKS (or UNSTABLE explained
                     by ignored checks), all checks green, complete review thread
                     inspection with 0 unresolved findings
    """
    if snapshot.state == "MERGED":
        return {"status": "merged", "reasons": []}
    if snapshot.state != "OPEN":
        return {"status": "closed", "reasons": [f"pr_state_{snapshot.state.lower()}"]}
    if snapshot.is_cross_repository:
        return {"status": "needs_human", "reasons": ["cross_repository_pr_disallowed"]}
    if snapshot.is_draft:
        return {"status": "needs_human", "reasons": ["pr_is_draft"]}

    pending_checks = [c for c in snapshot.checks if c.status == "pending"]
    failed_checks = [c for c in snapshot.checks if c.status == "failed"]
    cancelled_names = sorted({c.name for c in snapshot.checks if c.status == "cancelled"})
    cancelled_reasons = (
        [f"{_CANCELLED_CHECKS_REASON_PREFIX}{','.join(cancelled_names)}"] if cancelled_names else []
    )
    has_conflict = (
        snapshot.mergeable == "CONFLICTING" or snapshot.merge_state_status == "DIRTY"
    )
    is_behind = snapshot.merge_state_status == "BEHIND"
    mergeable_unknown = (
        snapshot.mergeable == "UNKNOWN" or snapshot.merge_state_status == "UNKNOWN"
    ) and not has_conflict

    if pending_checks or snapshot.review_pending or mergeable_unknown:
        reasons: list[str] = []
        if pending_checks:
            reasons.append(f"pending_checks:{len(pending_checks)}")
        if snapshot.review_pending:
            reasons.append("review_in_progress")
        if mergeable_unknown:
            reasons.append("mergeable_unknown")
        if require_review and not snapshot.reviewed:
            reasons.append(AWAITING_REVIEW_REASON)
        return {"status": "waiting", "reasons": reasons + cancelled_reasons}

    fix_reasons: list[str] = []
    if has_conflict:
        fix_reasons.append("merge_conflict")
    if is_behind:
        fix_reasons.append("behind_base_branch")
    if failed_checks:
        fix_reasons.append(f"failed_checks:{len(failed_checks)}")
    if snapshot.findings:
        fix_reasons.append(f"unresolved_reviews:{len(snapshot.findings)}")

    if fix_reasons:
        return {"status": "needs_fix", "reasons": fix_reasons + cancelled_reasons}

    if not snapshot.review_threads_complete:
        return {
            "status": "inconclusive",
            "reasons": ["review_threads_incomplete", *cancelled_reasons],
        }

    if snapshot.review_decision == "CHANGES_REQUESTED":
        return {
            "status": "needs_human",
            "reasons": ["review_changes_requested", *cancelled_reasons],
        }
    # After needs_fix: broken CI or a conflict is fixed first, so the reviewer sees working code.
    # Before REVIEW_REQUIRED: `garden:needs-human` would stop PR care ahead of the review.
    if require_review and not snapshot.reviewed:
        return {"status": "waiting", "reasons": [AWAITING_REVIEW_REASON, *cancelled_reasons]}
    if snapshot.review_decision == "REVIEW_REQUIRED":
        return {"status": "needs_human", "reasons": ["review_required", *cancelled_reasons]}

    # A cancelled check is neither a failure for the agent to fix nor a pass.
    if cancelled_reasons:
        return {"status": "waiting", "reasons": cancelled_reasons}

    # GitHub reports UNSTABLE for any non-passing check, including ones ignored here.
    unstable_from_ignored = snapshot.merge_state_status == "UNSTABLE" and any(
        c.status == "ignored" and c.conclusion not in _PASSING_CHECK_CONCLUSIONS
        for c in snapshot.checks
    )
    if snapshot.mergeable != "MERGEABLE" or (
        snapshot.merge_state_status not in _MERGE_READY_STATES
        and not unstable_from_ignored
    ):
        return {
            "status": "needs_human",
            "reasons": [
                f"unmergeable_state:{snapshot.mergeable}:{snapshot.merge_state_status}"
            ],
        }

    return {"status": "merge_ready", "reasons": []}


def _select_flow_and_agents(
    definition: GardenDefinition,
    *,
    flow_name: str | None,
    agent_name: str | None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    agent_override_strict: bool = True,
    fallback_agents_strict: bool = False,
) -> tuple[str, FlowConfig, tuple[AgentConfig, ...]]:
    if flow_name:
        if flow_name not in definition.flows:
            raise ValueError(
                f"unknown flow '{flow_name}'; available: {', '.join(sorted(definition.flows))}"
            )
        chosen_flow_name = flow_name
    else:
        ranked = sorted(
            definition.flows.items(),
            key=lambda kv: (
                0 if kv[1].delegation.mode != "observe_only" else 1,
                0 if kv[1].scope == "all_specs" else 1,
                kv[0],
            ),
        )
        chosen_flow_name = ranked[0][0]

    flow_cfg = definition.flows[chosen_flow_name]
    if not definition.agents:
        if agent_name:
            raise ValueError(f"unknown agent '{agent_name}'; available: ")
        raise ValueError(
            "no [agents.<name>] configured in .garden/garden.toml for pr-watch fixes"
        )

    flow_agents = [
        s.agent
        for s in flow_cfg.steps
        if s.type == "agent" and s.agent and s.agent in definition.agents
    ]
    step_agent = flow_agents[0] if flow_agents else None
    candidates = resolve_agent_candidates(
        definition,
        primary_ref=agent_name,
        step_agent=step_agent,
        worker_default_agent=worker_default_agent,
        fallback_refs=fallback_agents,
        strict_primary=agent_override_strict,
        strict_fallbacks=fallback_agents_strict,
    )
    if not candidates:
        raise ValueError(
            "no [agents.<name>] configured in .garden/garden.toml for pr-watch fixes"
        )
    return chosen_flow_name, flow_cfg, candidates


def _select_flow_and_agent(
    definition: GardenDefinition,
    *,
    flow_name: str | None,
    agent_name: str | None,
) -> tuple[str, FlowConfig, AgentConfig]:
    chosen_flow_name, flow_cfg, candidates = _select_flow_and_agents(
        definition,
        flow_name=flow_name,
        agent_name=agent_name,
    )
    return chosen_flow_name, flow_cfg, candidates[0]


def _checks_to_verify_before_push(
    definition: GardenDefinition,
    flow: FlowConfig,
    delegation: DelegationConfig,
) -> list[CheckConfig]:
    names = list(delegation.require_checks)
    for cname in sorted(_referenced_active_checks(definition, flow)):
        if cname not in names:
            names.append(cname)
    if not names:
        for cname, cfg in definition.checks.items():
            if cfg.status == "active":
                names.append(cname)
    return [definition.checks[n] for n in names if n in definition.checks]


def _list_unmerged_files(worktree: Path) -> list[str]:
    """Read unmerged paths using NUL-delimited Git output so non-ASCII names are never escaped."""
    proc = git_run(worktree, "diff", "--name-only", "--diff-filter=U", "-z", text=False)
    if proc.returncode != 0 or not proc.stdout:
        return []
    return [
        entry.decode("utf-8", errors="replace")
        for entry in proc.stdout.split(b"\x00")
        if entry
    ]


def _has_conflict_markers(file_path: Path) -> bool:
    if not file_path.exists():
        # Allow intentional deletion as a valid resolution of modify/delete conflicts
        return False
    if not file_path.is_file():
        return True
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return _CONFLICT_MARKER_RE.search(content) is not None


def _hash_worktree_entry(path: Path) -> str | None:
    if path.is_symlink():
        return "symlink:" + hashlib.sha256(str(path.readlink()).encode("utf-8")).hexdigest()
    if path.is_file():
        return "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
    return None


def _list_diff_paths_z(worktree: Path, *diff_args: str) -> list[str]:
    proc = git_run(worktree, "diff", "--name-only", "--no-renames", "-z", *diff_args, text=False)
    if proc.returncode != 0 or not proc.stdout:
        return []
    return [
        entry.decode("utf-8", errors="replace")
        for entry in proc.stdout.split(b"\x00")
        if entry
    ]


def _build_scrubbed_env(
    *,
    kind: str,
    adapter: str | None = None,
    env_allow: tuple[str, ...] = (),
    env_allow_declared: bool = False,
) -> dict[str, str]:
    """Build a strict allowlist-sanitized environment before running untrusted PR-branch code."""
    return build_allowed_env(
        kind=kind,
        adapter=adapter,
        env_allow=env_allow,
        env_allow_declared=env_allow_declared,
    )


def _seatbelt_escape(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


_BWRAP_OK_CACHE: dict[bool, bool] = {}


def _bwrap_usable(*, allow_network: bool) -> bool:
    """Probe once whether bubblewrap works in this kernel/AppArmor environment."""
    if allow_network in _BWRAP_OK_CACHE:
        return _BWRAP_OK_CACHE[allow_network]
    if platform.system() != "Linux" or not shutil.which("bwrap"):
        _BWRAP_OK_CACHE[allow_network] = False
        return False
    probe_cmd = [
        "bwrap",
        "--unshare-pid",
        "--unshare-ipc",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if not allow_network:
        probe_cmd.append("--unshare-net")
    probe_cmd.extend(["--", "/bin/true"])
    try:
        probe = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        ok = probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _BWRAP_OK_CACHE[allow_network] = ok
    return ok


def _worktree_gitdir(wt_res: Path) -> Path | None:
    git_file = wt_res / ".git"
    if not git_file.is_file():
        return None
    try:
        raw = git_file.read_text(encoding="utf-8").strip()
        if raw.startswith("gitdir:"):
            gd = Path(raw.split(":", 1)[1].strip())
            if not gd.is_absolute():
                gd = (wt_res / gd).resolve()
            return gd
    except OSError:
        return None
    return None


def _resolve_pr_sandbox_prefix(
    worktree: Path,
    step_dir: Path,
    *,
    allow_network: bool,
    adapter: str | None = None,
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
) -> tuple[str, ...] | None:
    """Resolve an OS/custom sandbox command prefix for executing PR-branch code.

    Returns a prefix tuple (possibly empty ONLY when `trust_pr_code=True`), or
    None when no sandbox is available and `trust_pr_code` is False (fail-closed).
    """
    if sandbox_cmd:
        return tuple(sandbox_cmd)

    wt_res = worktree.resolve()
    step_res = step_dir.resolve()
    home_res = Path.home().resolve()
    gd = _worktree_gitdir(wt_res)
    denied_home_rels = (
        _DENIED_HOME_SUBDIRS
        if (allow_network and adapter == "gemini")
        else (*_DENIED_HOME_SUBDIRS, *_GEMINI_OAUTH_HOME_FILES)
    )

    if platform.system() == "Darwin" and shutil.which("sandbox-exec"):
        write_allow_paths = [
            wt_res,
            step_res,
            Path("/tmp"),
            Path("/private/tmp"),
            Path("/var/folders"),
            Path("/private/var/folders"),
        ]
        if gd is not None:
            write_allow_paths.append(gd)
        if allow_network and adapter:
            for rel in _ADAPTER_HOME_WRITE_SUBDIRS.get(adapter, ()):
                write_allow_paths.append(home_res / rel)

        allow_clauses = " ".join(
            f'(subpath "{_seatbelt_escape(p)}")' for p in write_allow_paths
        )
        deny_clauses = " ".join(
            f'(subpath "{_seatbelt_escape(home_res / rel)}")'
            for rel in denied_home_rels
        )
        net_rule = "" if allow_network else "(deny network*)\n"
        profile = (
            "(version 1)\n"
            "(allow default)\n"
            f"{net_rule}"
            "(deny file-write*)\n"
            f'(allow file-write* {allow_clauses} (literal "/dev/null"))\n'
            f"(deny file-read* {deny_clauses})\n"
        )
        return ("sandbox-exec", "-p", profile)

    if _bwrap_usable(allow_network=allow_network):
        # Root is mounted read-only (`--ro-bind / /`), so /tmp stays readable for
        # executables/scripts while writes are restricted strictly to wt_res,
        # step_res (including sandbox TMPDIR), and worktree gitdir.
        sandbox_tmp = step_res / ".tmp"
        sandbox_tmp.mkdir(parents=True, exist_ok=True)
        cmd = [
            "bwrap",
            "--unshare-pid",
            "--unshare-ipc",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--bind",
            str(wt_res),
            str(wt_res),
            "--bind",
            str(step_res),
            str(step_res),
            "--setenv",
            "TMPDIR",
            str(sandbox_tmp),
            # The step dir usually sits inside the control plane checkout
            # (gardens/<target>/runs/...), so without a ceiling git run from
            # the step dir, TMPDIR or below finds that repository and code that
            # expects to be outside any repository misbehaves. Git still checks
            # a cwd equal to a ceiling and walks up from it, so the ceiling is
            # the step dir's parent: cwd at step_res stops there too.
            "--setenv",
            "GIT_CEILING_DIRECTORIES",
            str(step_res.parent),
        ]
        if gd is not None and gd.exists():
            cmd.extend(["--bind", str(gd), str(gd)])
        if not allow_network:
            cmd.append("--unshare-net")
        masked_targets: set[Path] = set()
        for rel in denied_home_rels:
            raw_target = home_res / rel
            try:
                resolved = raw_target.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if (
                resolved in masked_targets
                or resolved == Path("/")
                or resolved == home_res
                or resolved == wt_res
                or resolved == step_res
                or wt_res.is_relative_to(resolved)
                or step_res.is_relative_to(resolved)
                or (gd is not None and gd.is_relative_to(resolved))
            ):
                continue
            masked_targets.add(resolved)
            if resolved.is_dir():
                cmd.extend(["--tmpfs", str(resolved)])
            elif resolved.is_file():
                cmd.extend(["--ro-bind", "/dev/null", str(resolved)])
        if allow_network and adapter:
            for rel in _ADAPTER_HOME_WRITE_SUBDIRS.get(adapter, ()):
                target = home_res / rel
                if target.exists():
                    cmd.extend(["--bind", str(target), str(target)])
        cmd.append("--")
        return tuple(cmd)

    if trust_pr_code:
        return ()

    return None


CONTROL_PLANE_TOKEN_ENV = "GARDEN_CONTROL_PLANE_TOKEN"


# Same fallback identity the engine uses for its own commits. Ephemeral CI
# runners have no git identity, so a fix-round commit would otherwise fail.
_FALLBACK_COMMIT_IDENTITY = ("Software Garden", "garden@local.invalid")


def _commit_identity_args(wt_path: Path) -> list[str]:
    """Return ``-c author.*`` / ``-c committer.*`` overrides for each role git
    cannot resolve, leaving a role that already resolves untouched."""
    name, email = _FALLBACK_COMMIT_IDENTITY
    args: list[str] = []
    for role, var in (("author", "GIT_AUTHOR_IDENT"), ("committer", "GIT_COMMITTER_IDENT")):
        if git_run(wt_path, "var", var).returncode != 0:
            args += ["-c", f"{role}.name={name}", "-c", f"{role}.email={email}"]
    return args


def _fetch_control_plane_approval(cfg_root: Path, origin_url: str, approval_branch: str) -> subprocess.CompletedProcess:
    """Fetch the Control Plane approval branch, optionally with a read-only token.

    On the cloud worker the machine identity is not a collaborator on the Control
    Plane, so `GARDEN_CONTROL_PLANE_TOKEN` (the job's own `github.token`, contents:
    read on the Control Plane) authenticates this single fetch. It is passed through
    `GIT_CONFIG_*` for an https origin only, never written to git config or argv, and
    is not in any agent/check env allowlist.
    """
    refspec = f"+refs/heads/{approval_branch}:refs/remotes/origin/{approval_branch}"
    env = os.environ.copy()
    token = env.pop(CONTROL_PLANE_TOKEN_ENV, "").strip()
    if token and origin_url.startswith("https://"):
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        try:
            index = max(int(env.get("GIT_CONFIG_COUNT", "0")), 0)
        except ValueError:
            index = 0
        env["GIT_CONFIG_COUNT"] = str(index + 1)
        env[f"GIT_CONFIG_KEY_{index}"] = f"http.{origin_url}.extraheader"
        env[f"GIT_CONFIG_VALUE_{index}"] = f"AUTHORIZATION: basic {basic}"
    return subprocess.run(
        ["git", "-C", str(cfg_root), "fetch", "origin", refspec],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _run_pr_fix_round(
    root: Path,
    snapshot: PrSnapshot,
    *,
    round_num: int,
    flow_name: str | None,
    agent_name: str | None,
    approval_branch: str,
    cumulative_cost_known: float,
    unaddressed_findings: list[PrReviewFinding],
    previous_local_failure: dict[str, Any] | None = None,
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    garden_dir: Path | None = None,
    before_agent_invoke: Callable[[float], bool | tuple[bool, str | None]] | None = None,
    on_agent_usage: Callable[[dict[str, Any]], None] | None = None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    agent_override_strict: bool = True,
    fallback_agents_strict: bool = False,
) -> dict[str, Any]:
    """Execute one isolated, sandboxed, commit-before-verify fix round for a PR."""
    round_started_mono = time.monotonic()
    layout = resolve_garden_layout(root, garden_dir=garden_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target_tag = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:8]
    round_nonce = secrets.token_hex(4)
    round_dir = layout.runs_root / f"pr-watch-{snapshot.number}-{stamp}-r{round_num}"
    round_dir.mkdir(parents=True, exist_ok=True)
    wt_root = layout.worktrees_root
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / f"pr-{target_tag}-{snapshot.number}-{stamp}-r{round_num}-{round_nonce}"
    verify_wt_path = (
        wt_root / f"pr-verify-{target_tag}-{snapshot.number}-{stamp}-r{round_num}-{round_nonce}"
    )

    # 1) Fetch PR head, base branch, AND approval_branch from origin (require approval_branch fetch!)
    anchor_prefer_remote = True
    if layout.mode == "external":
        cfg_origin = git_run(layout.config_repo_root, "remote", "get-url", "origin")
        if cfg_origin.returncode == 0 and cfg_origin.stdout.strip():
            fetch_approval = _fetch_control_plane_approval(
                layout.config_repo_root, cfg_origin.stdout.strip(), approval_branch
            )
            if fetch_approval.returncode != 0:
                return {
                    "outcome": "needs_human",
                    "reason": "approval_branch_fetch_failed",
                    "detail": fetch_approval.stderr.strip() or fetch_approval.stdout.strip(),
                    "pushed": False,
                    "cost_usd": 0.0,
                    "agent_invoked": False,
                }
        else:
            anchor_prefer_remote = False
    else:
        fetch_approval = git_run(
            root,
            "fetch",
            "origin",
            f"+refs/heads/{approval_branch}:refs/remotes/origin/{approval_branch}",
        )
        if fetch_approval.returncode != 0:
            return {
                "outcome": "needs_human",
                "reason": "approval_branch_fetch_failed",
                "detail": fetch_approval.stderr.strip() or fetch_approval.stdout.strip(),
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

    fetch_head = git_run(
        root,
        "fetch",
        "origin",
        f"+refs/heads/{snapshot.head_ref_name}:refs/remotes/origin/{snapshot.head_ref_name}",
    )
    if fetch_head.returncode != 0:
        return {
            "outcome": "needs_human",
            "reason": "git_fetch_head_failed",
            "detail": fetch_head.stderr.strip() or fetch_head.stdout.strip(),
            "pushed": False,
            "cost_usd": 0.0,
            "agent_invoked": False,
        }

    if layout.mode == "external" or snapshot.base_ref_name != approval_branch:
        fetch_base = git_run(
            root,
            "fetch",
            "origin",
            f"+refs/heads/{snapshot.base_ref_name}:refs/remotes/origin/{snapshot.base_ref_name}",
        )
        if fetch_base.returncode != 0:
            return {
                "outcome": "needs_human",
                "reason": "git_fetch_base_failed",
                "detail": fetch_base.stderr.strip() or fetch_base.stdout.strip(),
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

    add_wt = git_run(
        root, "worktree", "add", "--detach", str(wt_path), snapshot.head_ref_oid
    )
    if add_wt.returncode != 0:
        add_wt = git_run(
            root,
            "worktree",
            "add",
            "--detach",
            str(wt_path),
            f"origin/{snapshot.head_ref_name}",
        )
    if add_wt.returncode != 0:
        return {
            "outcome": "needs_human",
            "reason": "worktree_create_failed",
            "detail": add_wt.stderr.strip() or add_wt.stdout.strip(),
            "pushed": False,
            "cost_usd": 0.0,
            "agent_invoked": False,
        }

    try:
        actual_head = head_commit(wt_path)
        if snapshot.head_ref_oid and actual_head != snapshot.head_ref_oid:
            return {
                "outcome": "waiting",
                "reason": "pr_head_moved_concurrently",
                "detail": f"expected {snapshot.head_ref_oid[:12]}, remote is now {actual_head[:12]}",
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        # Verify Trust Anchor strictly against freshly fetched origin/<approval_branch>
        if layout.mode == "external":
            anchor = verify_trust_anchor(
                layout.config_repo_root,
                layout.definition_rel_path,
                approval_branch=approval_branch,
                prefer_remote=anchor_prefer_remote,
                spec_base_rel_dir=layout.spec_base_rel_dir,
            )
        else:
            anchor = verify_trust_anchor(
                wt_path, approval_branch=approval_branch, prefer_remote=True
            )
        if not anchor.specs_approved:
            return {
                "outcome": "needs_human",
                "reason": "spec_not_approved",
                "detail": anchor.spec_failure_reason or "approved specs unavailable",
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        definition = anchor.active_definition
        chosen_flow_name, flow_cfg, candidate_agents = _select_flow_and_agents(
            definition,
            flow_name=flow_name,
            agent_name=agent_name,
            worker_default_agent=worker_default_agent,
            fallback_agents=fallback_agents,
            agent_override_strict=agent_override_strict,
            fallback_agents_strict=fallback_agents_strict,
        )
        agent_cfg = candidate_agents[0]
        eff_delegation = _apply_effective_delegation(flow_cfg.delegation, anchor)

        if anchor.evaluation_criteria_changed:
            return {
                "outcome": "needs_human",
                "reason": "evaluation_criteria_changed_in_pr",
                "detail": (
                    "PR modifies .garden/garden.toml or approved specs; "
                    "automated PR fixes are disabled for evaluation-criteria changes"
                ),
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        if eff_delegation.mode == "observe_only":
            return {
                "outcome": "needs_human",
                "reason": "observe_only_fix_disallowed",
                "detail": (
                    f"flow '{chosen_flow_name}' effective delegation mode is observe_only; "
                    "automated PR fixes require propose_pr (or higher)"
                ),
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        # Fail-closed sandbox check BEFORE executing any PR-branch agent or check!
        agent_step_dir = round_dir / "agent"
        agent_step_dir.mkdir(parents=True, exist_ok=True)
        candidate_sandboxes: dict[str, tuple[str, ...] | None] = {
            cand.name: _resolve_pr_sandbox_prefix(
                wt_path,
                agent_step_dir,
                allow_network=cand.adapter != "mock",
                adapter=cand.adapter,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
            )
            for cand in candidate_agents
        }
        if all(sbx is None for sbx in candidate_sandboxes.values()):
            return {
                "outcome": "needs_human",
                "reason": "pr_sandbox_unavailable",
                "detail": (
                    "no OS sandbox (sandbox-exec/bwrap) or --sandbox-cmd available to isolate PR code; "
                    "configure --sandbox-cmd or pass --trust-pr-code only in an already isolated environment"
                ),
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        candidate_harness_errors: dict[str, str | None] = {}
        for cand in candidate_agents:
            if cand.adapter == "mock":
                candidate_harness_errors[cand.name] = None
                continue
            harness_eval = evaluate_harness_requirements(
                wt_path,
                definition,
                enforce_core=True,
                adapters=(cand.adapter,),
            )
            candidate_harness_errors[cand.name] = (
                ("; ".join(harness_eval.remedy_hints) or "missing required skills or MCP servers")
                if harness_eval.has_blocking_missing
                else None
            )
        if all(
            candidate_sandboxes[c.name] is None or candidate_harness_errors[c.name] is not None
            for c in candidate_agents
        ):
            first_err = next(
                (candidate_harness_errors[c.name] for c in candidate_agents if candidate_harness_errors[c.name]),
                "missing required skills or MCP servers",
            )
            return {
                "outcome": "inconclusive",
                "reason": "harness_requirements_missing",
                "detail": first_err,
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            }

        baseline_untracked = snapshot_untracked_files(wt_path)
        has_conflict = (
            snapshot.mergeable == "CONFLICTING"
            or snapshot.merge_state_status == "DIRTY"
        )
        is_behind = snapshot.merge_state_status == "BEHIND"
        conflict_files: list[str] = []
        merged_base_cleanly = False
        auto_merged_base_hashes: dict[str, str | None] = {}

        if has_conflict or is_behind:
            merge_proc = git_run(
                wt_path,
                *_commit_identity_args(wt_path),
                "merge",
                "--no-commit",
                "--no-ff",
                f"origin/{snapshot.base_ref_name}",
            )
            if merge_proc.returncode == 0:
                merged_base_cleanly = True
                # Record cleanly auto-merged files from origin/<base> so guard distinguishes them
                for rel in _list_diff_paths_z(wt_path, actual_head):
                    auto_merged_base_hashes[rel] = _hash_worktree_entry(wt_path / rel)
            else:
                conflict_files = _list_unmerged_files(wt_path)
                if not conflict_files:
                    git_run(wt_path, "merge", "--abort")
                    return {
                        "outcome": "needs_human",
                        "reason": "merge_base_failed",
                        "detail": merge_proc.stderr.strip() or merge_proc.stdout.strip(),
                        "pushed": False,
                        "cost_usd": 0.0,
                        "agent_invoked": False,
                    }
                conflict_set = set(conflict_files)
                for rel in _list_diff_paths_z(wt_path, actual_head):
                    if rel not in conflict_set:
                        auto_merged_base_hashes[rel] = _hash_worktree_entry(wt_path / rel)

        failed_checks = [c.to_dict() for c in snapshot.checks if c.status == "failed"]
        selected_findings_dicts, _ = select_pr_fix_findings(
            [f.to_dict() for f in unaddressed_findings]
        )
        delivered_finding_versions = [
            str(item["version_key"])
            for item in selected_findings_dicts
            if item.get("version_key")
        ]
        delivered_thread_ids = [
            str(item["finding_id"])
            for item in selected_findings_dicts
            if item.get("source") == "thread" and item.get("finding_id")
        ]
        needs_agent = bool(conflict_files or failed_checks or selected_findings_dicts)

        round_max_cost_usd = (
            agent_cfg.max_cost_usd
            if agent_cfg.max_cost_usd is not None
            else eff_delegation.max_cost_usd
        )
        step_cost_usd: float | None = 0.0
        agent_invoked = False
        agent_response: AgentResponse | None = None
        fallback_attempts: list[dict[str, Any]] = []
        if needs_agent:
            specs_block: list[dict[str, Any]] = []
            approved_specs_dir: Path | None = None
            if layout.mode == "external" and anchor.approval_commit:
                approved_specs_dir = agent_step_dir / "approved_specs"
                approved_specs_dir.mkdir(parents=True, exist_ok=True)
            for spec_idx, rec in enumerate(anchor.specs, 1):
                entry: dict[str, Any] = {
                    "spec_id": rec.spec_id,
                    "path": rec.path,
                    "version": rec.version,
                    "blob_sha": rec.blob_sha,
                }
                if approved_specs_dir is not None and anchor.approval_commit:
                    raw_spec = read_file_at(
                        layout.config_repo_root, anchor.approval_commit, rec.path
                    )
                    if raw_spec is not None:
                        spec_text = raw_spec.decode("utf-8", errors="replace")
                        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "_", rec.spec_id).strip("_") or f"spec-{spec_idx}"
                        snap_path = approved_specs_dir / f"{spec_idx:02d}-{safe_sid}.md"
                        snap_path.write_text(spec_text, encoding="utf-8")
                        entry["resolved_path"] = str(snap_path.resolve())
                        entry["content"] = spec_text
                specs_block.append(entry)

            pre_agent_diff_paths = set(_list_diff_paths_z(wt_path, actual_head))
            pre_agent_untracked = snapshot_untracked_files(wt_path)
            pre_agent_hashes = {
                rel: _hash_worktree_entry(wt_path / rel) for rel in pre_agent_diff_paths
            }

            for cand_idx, cand_cfg in enumerate(candidate_agents):
                is_last_candidate = cand_idx == len(candidate_agents) - 1
                agent_cfg = cand_cfg
                round_max_cost_usd = (
                    cand_cfg.max_cost_usd
                    if cand_cfg.max_cost_usd is not None
                    else eff_delegation.max_cost_usd
                )
                attempt_dir = (
                    agent_step_dir
                    if cand_idx == 0
                    else (agent_step_dir / f"fallback-{cand_idx:02d}-{cand_cfg.name}")
                )
                attempt_dir.mkdir(parents=True, exist_ok=True)
                attempt_sandbox = (
                    candidate_sandboxes[cand_cfg.name]
                    if cand_idx == 0
                    else _resolve_pr_sandbox_prefix(
                        wt_path,
                        attempt_dir,
                        allow_network=cand_cfg.adapter != "mock",
                        adapter=cand_cfg.adapter,
                        sandbox_cmd=sandbox_cmd,
                        trust_pr_code=trust_pr_code,
                    )
                )
                if attempt_sandbox is None:
                    if not is_last_candidate:
                        fallback_attempts.append(
                            {
                                "agent": cand_cfg.name,
                                "adapter": cand_cfg.adapter,
                                "outcome": "skipped",
                                "exit_code": None,
                                "fallback_reason": "pr_sandbox_unavailable",
                                "summary": "sandbox unavailable for adapter",
                            }
                        )
                        continue
                    return {
                        "outcome": "needs_human",
                        "reason": "pr_sandbox_unavailable",
                        "detail": "no sandbox available for agent",
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                    }

                harness_err = candidate_harness_errors.get(cand_cfg.name)
                if harness_err is not None:
                    if not is_last_candidate:
                        fallback_attempts.append(
                            {
                                "agent": cand_cfg.name,
                                "adapter": cand_cfg.adapter,
                                "outcome": "skipped",
                                "exit_code": None,
                                "fallback_reason": "harness_requirements_missing",
                                "summary": harness_err,
                            }
                        )
                        continue
                    return {
                        "outcome": "inconclusive",
                        "reason": "harness_requirements_missing",
                        "detail": harness_err,
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                    }

                remaining_budget = max(0.0, eff_delegation.max_cost_usd - cumulative_cost_known)
                effective_step_cap = (
                    min(cand_cfg.max_cost_usd, remaining_budget)
                    if cand_cfg.max_cost_usd is not None
                    else remaining_budget
                )
                if before_agent_invoke is not None:
                    inv_gate = before_agent_invoke(effective_step_cap)
                    if isinstance(inv_gate, tuple):
                        inv_ok, inv_reason = bool(inv_gate[0]), inv_gate[1]
                    else:
                        inv_ok, inv_reason = bool(inv_gate), None
                    if not inv_ok:
                        return {
                            "outcome": "waiting",
                            "reason": str(inv_reason or "agent_fixes_deferred_budget_or_state"),
                            "detail": "PR fix agent blocked by live daily budget/reservation gate",
                            "pushed": False,
                            "cost_usd": 0.0,
                            "agent_invoked": agent_invoked,
                        }

                try:
                    flow_skill_res = resolve_flow_skill(
                        layout.config_repo_root if layout.mode == "external" else wt_path,
                        definition,
                        anchor,
                        step_dir=attempt_dir,
                        adapter=cand_cfg.adapter,
                    )
                except FlowSkillError as error:
                    if not is_last_candidate:
                        fallback_attempts.append(
                            {
                                "agent": cand_cfg.name,
                                "adapter": cand_cfg.adapter,
                                "outcome": "skipped",
                                "exit_code": None,
                                "fallback_reason": "flow_skill_unavailable",
                                "summary": str(error),
                            }
                        )
                        continue
                    return {
                        "outcome": "inconclusive",
                        "reason": "flow_skill_unavailable",
                        "detail": str(error),
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                    }

                toolbox_skills = collect_skill_catalog(
                    wt_path,
                    definition,
                    adapter=cand_cfg.adapter,
                    trusted_flow_skill=flow_skill_res,
                )
                request = AgentRequest(
                    run_id=round_dir.name,
                    step_id=f"pr_fix_r{round_num}",
                    purpose="pr_fix",
                    skill=None,
                    flow_skill=flow_skill_res.to_dict(),
                    available_skills=tuple(entry.to_dict() for entry in toolbox_skills),
                    worktree_path=str(wt_path.resolve()),
                    specs=specs_block,
                    delegation={
                        "mode": eff_delegation.mode,
                        "allowed_paths": list(eff_delegation.allowed_paths),
                        "forbidden_paths": list(eff_delegation.forbidden_paths),
                        "max_cost_usd": effective_step_cap,
                    },
                    context={
                        "pr_fix": {
                            "pr_number": snapshot.number,
                            "pr_url": snapshot.url,
                            "base_branch": snapshot.base_ref_name,
                            "head_branch": snapshot.head_ref_name,
                            "conflict_files": conflict_files,
                            "failed_checks": failed_checks,
                            "review_findings": selected_findings_dicts,
                            "previous_local_failure": previous_local_failure,
                        }
                    },
                )
                scrubbed_agent_env = _build_scrubbed_env(
                    kind="agent",
                    adapter=cand_cfg.adapter,
                    env_allow=cand_cfg.env_allow,
                    env_allow_declared=cand_cfg.env_allow_declared,
                )
                if cand_cfg.adapter == "mock":
                    agent_response, attempt_exit_code = run_mock_adapter(
                        cand_cfg,
                        request,
                        worktree=wt_path,
                        step_dir=attempt_dir,
                        env_override=scrubbed_agent_env,
                        command_prefix=attempt_sandbox,
                    )
                else:
                    agent_response, attempt_exit_code = run_command_adapter(
                        cand_cfg,
                        request,
                        worktree=wt_path,
                        step_dir=attempt_dir,
                        env_override=scrubbed_agent_env,
                        command_prefix=attempt_sandbox,
                    )
                attempt_cost_usd = agent_response.usage.cost_usd
                if (
                    agent_response.outcome == "timeout"
                    and attempt_cost_usd == 0.0
                    and agent_response.usage.input_tokens == 0
                    and agent_response.usage.output_tokens == 0
                ):
                    attempt_cost_usd = None
                agent_invoked = True

                fallback_reason: str | None = None
                if agent_response.outcome == "failed" and not is_last_candidate:
                    post_diff_paths = set(_list_diff_paths_z(wt_path, actual_head))
                    post_untracked = snapshot_untracked_files(wt_path)
                    mutated_worktree = (
                        post_diff_paths != pre_agent_diff_paths
                        or post_untracked != pre_agent_untracked
                        or any(
                            _hash_worktree_entry(wt_path / rel) != prev_h
                            for rel, prev_h in pre_agent_hashes.items()
                        )
                    )
                    if not mutated_worktree:
                        fallback_reason = classify_agent_fallback_reason(
                            adapter=cand_cfg.adapter,
                            response=agent_response,
                            exit_code=attempt_exit_code,
                            step_dir=attempt_dir,
                        )

                reported_cost = attempt_cost_usd
                if (
                    fallback_reason is not None
                    and reported_cost is None
                    and agent_response.usage.input_tokens == 0
                    and agent_response.usage.output_tokens == 0
                ):
                    reported_cost = 0.0

                if reported_cost is None:
                    step_cost_usd = None
                elif step_cost_usd is not None:
                    step_cost_usd = round(step_cost_usd + reported_cost, 6)

                if on_agent_usage is not None:
                    on_agent_usage(
                        {
                            "agent": cand_cfg.name,
                            "cost_usd": reported_cost,
                            "cost_unknown": reported_cost is None,
                            "max_cost_usd": round_max_cost_usd,
                            "agent_invoked": True,
                        }
                    )

                if fallback_reason is not None:
                    fallback_attempts.append(
                        {
                            "agent": cand_cfg.name,
                            "adapter": cand_cfg.adapter,
                            "outcome": agent_response.outcome,
                            "exit_code": attempt_exit_code,
                            "fallback_reason": fallback_reason,
                            "summary": agent_response.summary,
                        }
                    )
                    continue

                if agent_response.outcome == "needs_spec_decision":
                    res_nsd: dict[str, Any] = {
                        "outcome": "needs_human",
                        "reason": "needs_spec_decision",
                        "detail": agent_response.summary,
                        "question": agent_response.question,
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                        "agent": cand_cfg.name,
                        "adapter": cand_cfg.adapter,
                    }
                    if fallback_attempts:
                        res_nsd["primary_agent"] = candidate_agents[0].name
                        res_nsd["fallback_used"] = True
                        res_nsd["fallback_attempts"] = fallback_attempts
                    return res_nsd
                if agent_response.outcome != "completed":
                    res_fail: dict[str, Any] = {
                        "outcome": "needs_human",
                        "reason": f"agent_{agent_response.outcome}",
                        "detail": agent_response.summary,
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                        "agent": cand_cfg.name,
                        "adapter": cand_cfg.adapter,
                    }
                    if fallback_attempts:
                        res_fail["primary_agent"] = candidate_agents[0].name
                        res_fail["fallback_used"] = True
                        res_fail["fallback_attempts"] = fallback_attempts
                    return res_fail
                break

        remaining_unmerged = _list_unmerged_files(wt_path)
        still_conflicted = [
            rel for rel in remaining_unmerged if _has_conflict_markers(wt_path / rel)
        ]
        if still_conflicted:
            return {
                "outcome": "needs_human",
                "reason": "unresolved_merge_conflicts",
                "detail": f"unresolved conflict marker(s) in: {', '.join(still_conflicted)}",
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        # Distinguish cleanly auto-merged base paths untouched by agent from agent edits/resolutions
        untouched_base_paths = frozenset(
            rel
            for rel, expected_hash in auto_merged_base_hashes.items()
            if _hash_worktree_entry(wt_path / rel) == expected_hash
        )

        next_cum_cost = (
            round(cumulative_cost_known + step_cost_usd, 6)
            if step_cost_usd is not None
            else cumulative_cost_known
        )
        guard_res = verify_post_agent_guard(
            wt_path,
            actual_head,
            eff_delegation,
            step_cost_usd=step_cost_usd,
            agent_max_cost_usd=agent_cfg.max_cost_usd,
            cumulative_cost_usd=next_cum_cost,
            allow_unknown_cost=agent_cfg.allow_unknown_cost,
            elapsed_sec=time.monotonic() - round_started_mono,
            baseline_untracked=baseline_untracked,
            ignore_prefixes=(".garden/runs/", ".garden/worktrees/"),
            ignore_paths=untouched_base_paths,
        )
        if not guard_res.ok:
            return {
                "outcome": "needs_human",
                "reason": "guard_violation",
                "detail": "; ".join(guard_res.violations),
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        if not guard_res.changed_files and not merged_base_cleanly and not remaining_unmerged:
            return {
                "outcome": "needs_human",
                "reason": "no_changes_produced",
                "detail": "fix round produced no file changes to push",
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        # 2) Freeze the exact candidate commit BEFORE running checks so checks cannot
        #    mutate or stage files into the commit that gets pushed!
        paths_to_stage = list(
            dict.fromkeys([*guard_res.changed_files, *remaining_unmerged])
        )
        if paths_to_stage:
            add_proc = git_run(wt_path, "add", "-A", "--", *paths_to_stage)
            if add_proc.returncode != 0:
                return {
                    "outcome": "needs_human",
                    "reason": "git_add_failed",
                    "detail": add_proc.stderr.strip(),
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }

        status_proc = git_run(wt_path, "status", "--porcelain")
        if status_proc.stdout.strip() or merged_base_cleanly or remaining_unmerged:
            commit_msg = (
                f"fix(garden): address PR #{snapshot.number} CI/review feedback (round {round_num})"
            )
            commit_proc = git_run(
                wt_path, *_commit_identity_args(wt_path), "commit", "--no-verify", "-m", commit_msg
            )
            if commit_proc.returncode != 0:
                return {
                    "outcome": "needs_human",
                    "reason": "git_commit_failed",
                    "detail": commit_proc.stderr.strip() or commit_proc.stdout.strip(),
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }

        candidate_sha = head_commit(wt_path)
        if candidate_sha == actual_head:
            return {
                "outcome": "needs_human",
                "reason": "no_commit_created",
                "detail": "fix round produced no new commit to push",
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        # 3) Checkout an immutable clean verification worktree at candidate_sha and verify there!
        add_verify_wt = git_run(
            root, "worktree", "add", "--detach", str(verify_wt_path), candidate_sha
        )
        if add_verify_wt.returncode != 0:
            return {
                "outcome": "needs_human",
                "reason": "verify_worktree_create_failed",
                "detail": add_verify_wt.stderr.strip() or add_verify_wt.stdout.strip(),
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        # Re-verify Trust Anchor on the frozen candidate commit (catches upstream criteria edits)
        if layout.mode == "external":
            if anchor_prefer_remote:
                refetch_approval = _fetch_control_plane_approval(
                    layout.config_repo_root, cfg_origin.stdout.strip(), approval_branch
                )
                if refetch_approval.returncode != 0:
                    return {
                        "outcome": "needs_human",
                        "reason": "approval_branch_fetch_failed",
                        "detail": refetch_approval.stderr.strip() or refetch_approval.stdout.strip(),
                        "pushed": False,
                        "cost_usd": step_cost_usd,
                        "max_cost_usd": round_max_cost_usd,
                        "agent_invoked": agent_invoked,
                    }
            post_anchor = verify_trust_anchor(
                layout.config_repo_root,
                layout.definition_rel_path,
                approval_branch=approval_branch,
                prefer_remote=anchor_prefer_remote,
                spec_base_rel_dir=layout.spec_base_rel_dir,
            )
            if (
                post_anchor.evaluation_criteria_changed
                or not post_anchor.specs_approved
                or post_anchor.approval_commit != anchor.approval_commit
            ):
                return {
                    "outcome": "needs_human",
                    "reason": "evaluation_criteria_changed_in_candidate",
                    "detail": (
                        "Control Plane approved evaluation criteria changed during fix round "
                        f"({(anchor.approval_commit or '')[:12]} -> {(post_anchor.approval_commit or '')[:12]})"
                    ),
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }
        else:
            post_anchor = verify_trust_anchor(
                verify_wt_path, approval_branch=approval_branch, prefer_remote=True
            )
            if post_anchor.evaluation_criteria_changed:
                return {
                    "outcome": "needs_human",
                    "reason": "evaluation_criteria_changed_in_candidate",
                    "detail": "candidate commit differs from approved evaluation criteria on approval_branch",
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }

        checks_to_run = _checks_to_verify_before_push(definition, flow_cfg, eff_delegation)
        for chk in checks_to_run:
            scrubbed_check_env = _build_scrubbed_env(
                kind="check", env_allow=chk.env_allow
            )
            chk_dir = round_dir / "checks" / chk.name
            chk_dir.mkdir(parents=True, exist_ok=True)
            check_sandbox = _resolve_pr_sandbox_prefix(
                verify_wt_path,
                chk_dir,
                allow_network=False,
                sandbox_cmd=sandbox_cmd,
                trust_pr_code=trust_pr_code,
            )
            if check_sandbox is None:
                return {
                    "outcome": "needs_human",
                    "reason": "pr_sandbox_unavailable",
                    "detail": "no sandbox available for local check verification",
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }
            res = run_check(
                chk,
                worktree=verify_wt_path,
                run_id=round_dir.name,
                step_id=f"pr-verify-{chk.name}",
                step_dir=chk_dir,
                env_override=scrubbed_check_env,
                command_prefix=check_sandbox,
                garden_dir=layout.garden_dir if layout.mode == "external" else None,
            )
            if res.status == "inconclusive":
                return {
                    "outcome": "inconclusive",
                    "reason": f"local_check_inconclusive:{chk.name}",
                    "detail": res.detail,
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }
            if res.status != "passed":
                return {
                    "outcome": "local_check_failed",
                    "reason": f"local_check_failed:{chk.name}",
                    "detail": res.detail,
                    "pushed": False,
                    "cost_usd": step_cost_usd,
                    "max_cost_usd": round_max_cost_usd,
                    "agent_invoked": agent_invoked,
                }

        # 4) Verify remote PR branch still exists at actual_head before pushing (never recreate deleted branch)
        ls_proc = git_run(
            wt_path, "ls-remote", "origin", f"refs/heads/{snapshot.head_ref_name}"
        )
        remote_lines = [ln.strip() for ln in ls_proc.stdout.splitlines() if ln.strip()]
        if ls_proc.returncode != 0 or not remote_lines:
            return {
                "outcome": "needs_human",
                "reason": "pr_branch_deleted_remotely",
                "detail": f"remote branch refs/heads/{snapshot.head_ref_name} no longer exists; refusing to recreate",
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }
        remote_sha = remote_lines[0].split()[0]
        if remote_sha != actual_head:
            return {
                "outcome": "waiting",
                "reason": "pr_head_moved_concurrently",
                "detail": f"remote branch advanced to {remote_sha[:12]} during verification",
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        # Push the EXACT verified candidate_sha non-force!
        push_proc = git_run(
            wt_path,
            "push",
            "origin",
            f"{candidate_sha}:refs/heads/{snapshot.head_ref_name}",
        )
        if push_proc.returncode != 0:
            return {
                "outcome": "needs_human",
                "reason": "git_push_failed",
                "detail": push_proc.stderr.strip() or push_proc.stdout.strip(),
                "pushed": False,
                "cost_usd": step_cost_usd,
                "max_cost_usd": round_max_cost_usd,
                "agent_invoked": agent_invoked,
            }

        pushed_payload: dict[str, Any] = {
            "outcome": "pushed",
            "reason": "fix_pushed",
            "detail": (
                agent_response.summary
                if agent_response is not None and agent_response.summary
                else f"pushed verified fix commit {candidate_sha[:7]}"
            ),
            "pushed": True,
            "new_head_oid": candidate_sha,
            "changed_files": list(guard_res.changed_files),
            "delivered_finding_versions": delivered_finding_versions,
            "delivered_thread_ids": delivered_thread_ids,
            "cost_usd": step_cost_usd,
            "max_cost_usd": round_max_cost_usd,
            "agent_invoked": agent_invoked,
            "agent": agent_cfg.name,
            "adapter": agent_cfg.adapter,
        }
        if fallback_attempts:
            pushed_payload["primary_agent"] = candidate_agents[0].name
            pushed_payload["fallback_used"] = True
            pushed_payload["fallback_attempts"] = fallback_attempts
        return pushed_payload
    finally:
        for path_to_clean in (verify_wt_path, wt_path):
            git_run(root, "worktree", "remove", "--force", str(path_to_clean))
            if path_to_clean.exists():
                shutil.rmtree(path_to_clean, ignore_errors=True)


def _fetch_authenticated_pr_watch_login(
    cwd: Path, *, hostname: str = "github.com"
) -> str | None:
    """Query the currently authenticated `gh` identity for standalone `pr-watch --once`."""
    login, _ = fetch_authenticated_gh_login(cwd, hostname=hostname, gh_runner=_run_gh)
    return login


def _filter_pr_watch_round_comments(
    raw_comments: list[Any],
    *,
    claim_trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
) -> list[str]:
    """Filter PR comments using the strict round-marker author policy.

    When explicit marker authors (`claim_trusted_bots`, e.g. the worker's own
    machine identity and `[worker].trusted_bots`) are known, ONLY those authors
    may restore round state (repository members/collaborators cannot mutate
    round counts). When no explicit marker authors are known, falls back to
    `OWNER` or explicitly configured `trusted_reviewers`.
    """
    normalized_bots = {b.strip().lower() for b in claim_trusted_bots if b.strip()}
    bot_app_entries = {b for b in normalized_bots if b.endswith("[bot]") and len(b) > 5}
    bot_app_slugs = {b[:-5] for b in bot_app_entries}
    machine_user_entries = normalized_bots - bot_app_entries - bot_app_slugs
    normalized_reviewers = {u.strip().lower() for u in trusted_reviewers if u.strip()}

    bodies: list[str] = []
    for entry in raw_comments:
        if isinstance(entry, str):
            bodies.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        author_obj = entry.get("author")
        login = ""
        if isinstance(author_obj, dict):
            login = str(author_obj.get("login") or "").strip().lower()
        elif isinstance(author_obj, str):
            login = author_obj.strip().lower()
        is_bot = _is_bot_author(author_obj)
        if normalized_bots:
            matched = bool(
                login
                and (
                    (not is_bot and login in machine_user_entries)
                    or (
                        is_bot
                        and (
                            login in bot_app_entries
                            or f"{login}[bot]" in bot_app_entries
                            or login in bot_app_slugs
                        )
                    )
                )
            )
            if matched:
                bodies.append(str(entry.get("body") or ""))
        else:
            assoc = str(
                entry.get("authorAssociation") or entry.get("author_association") or ""
            ).strip().upper()
            if assoc == "OWNER" or (login and not is_bot and login in normalized_reviewers):
                bodies.append(str(entry.get("body") or ""))
    return bodies


def _hydrate_pr_watch_round_state(
    pr_number: int,
    *,
    cwd: Path,
    gh_repo: str | None,
    hub_id: str | None,
    claim_trusted_bots: frozenset[str],
    trusted_reviewers: frozenset[str],
) -> tuple[int, set[str], str | None, bool, str | None]:
    """Restore `(rounds_used, addressed_finding_versions, stale_pre_push_head, ok, error)`.

    Reads both trusted `pr_watch_round` PR comments AND pushed `fix(garden)` commits
    on the PR branch so a worker killed after `git push` (before posting the comment)
    still reconciles `rounds_used` accurately. Fails closed (`ok=False`) on lookup error.
    """
    try:
        proc = _run_gh(
            ["pr", "view", str(pr_number), "--json", "comments,commits"],
            cwd=cwd,
            gh_repo=gh_repo,
            timeout=20,
        )
    except RuntimeError as error:
        return 0, set(), None, False, f"pr_watch_round_hydration_failed: {error}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "gh pr view failed"
        return 0, set(), None, False, f"pr_watch_round_hydration_failed: {detail}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return 0, set(), None, False, f"pr_watch_round_hydration_invalid_json: {error}"
    if not isinstance(data, dict):
        return 0, set(), None, False, "pr_watch_round_hydration_invalid_json: non-dict payload"
    raw_comments = data.get("comments")
    if not isinstance(raw_comments, list):
        return 0, set(), None, False, "pr_watch_round_hydration_invalid_json: missing comments list"

    if comments_need_author_type_enrichment(raw_comments, trusted_bots=claim_trusted_bots):
        target = _resolve_github_target(cwd, gh_repo)
        if target is None:
            return (
                0,
                set(),
                None,
                False,
                "pr_watch_round_hydration_failed: cannot resolve repository for typed comment enrichment",
            )
        t_host, t_owner, t_repo = target
        typed_comments = _fetch_issue_comments_graphql(
            t_owner, t_repo, pr_number, cwd=cwd, hostname=t_host, gh_runner=_run_gh
        )
        if typed_comments is None:
            return (
                0,
                set(),
                None,
                False,
                "pr_watch_round_hydration_failed: graphql typed comments lookup failed",
            )
        raw_comments = typed_comments

    trusted_bodies = _filter_pr_watch_round_comments(
        raw_comments,
        claim_trusted_bots=claim_trusted_bots,
        trusted_reviewers=trusted_reviewers,
    )
    want_pr = str(pr_number)
    rounds_used = 0
    addressed: set[str] = set()
    stale_pre_push_head: str | None = None
    for body in trusted_bodies:
        for marker in parse_garden_markers(body):
            if marker.get("kind") != "pr_watch_round":
                continue
            if marker.get("pr") != want_pr:
                continue
            marker_hub = marker.get("hub")
            if hub_id is not None and marker_hub != hub_id:
                continue
            if hub_id is None and marker_hub is not None:
                continue
            raw_round = marker.get("round", "").strip()
            if raw_round.isdigit():
                rounds_used = max(rounds_used, int(raw_round))
            raw_addr = marker.get("addressed", "").strip()
            if raw_addr:
                for token in raw_addr.split(","):
                    decoded = _url_unquote(token.strip())
                    if decoded:
                        addressed.add(decoded)
            raw_prev_head = marker.get("prev_head", "").strip()
            if raw_prev_head:
                stale_pre_push_head = raw_prev_head

    # Reconcile pushed fix commits on the PR branch so an interrupted worker that
    # pushed a fix before posting its marker comment can never exceed `max_rounds`.
    raw_commits = data.get("commits")
    if isinstance(raw_commits, list):
        commit_round_count = 0
        max_commit_round = 0
        for item in raw_commits:
            if not isinstance(item, dict):
                continue
            headline = str(item.get("messageHeadline") or item.get("message") or "").splitlines()[0].strip() if (item.get("messageHeadline") or item.get("message")) else ""
            match = _PR_WATCH_ROUND_COMMIT_RE.match(headline)
            if match and match.group(1) == want_pr:
                commit_round_count += 1
                max_commit_round = max(max_commit_round, int(match.group(2)))
        rounds_used = max(rounds_used, commit_round_count, max_commit_round)

    return rounds_used, addressed, stale_pre_push_head, True, None


def watch_pr(
    target_path: Path,
    pr_number: int,
    *,
    flow_name: str | None = None,
    agent_name: str | None = None,
    worker_default_agent: str | None = None,
    fallback_agents: tuple[str, ...] = (),
    agent_override_strict: bool = True,
    fallback_agents_strict: bool = False,
    approval_branch: str = "main",
    poll_interval_sec: int = 30,
    max_rounds: int = 3,
    max_wait_sec: int = 1800,
    dry_run: bool = False,
    once: bool = False,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_REVIEW_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
    sandbox_cmd: tuple[str, ...] = (),
    trust_pr_code: bool = False,
    garden_dir: Path | None = None,
    claim_trusted_bots: frozenset[str] = frozenset(),
    hub_id: str | None = None,
    allow_agent_fixes: bool = True,
    can_run_agent_fix: Callable[..., bool | tuple[bool, str | None]] | None = None,
    on_agent_usage: Callable[[dict[str, Any]], None] | None = None,
    on_round_complete: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Watch an open PR until merge_ready (`garden:pr-ready`, never auto-merges) or bounded stop."""
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError(f"pr_number must be a positive integer, got {pr_number!r}")
    validate_watch_options(
        poll_interval_sec=poll_interval_sec,
        max_rounds=max_rounds,
        max_wait_sec=max_wait_sec,
    )

    root = repo_root(target_path)
    layout = resolve_garden_layout(root, garden_dir=garden_dir)
    effective_hub_id = layout.hub_id or (
        hub_id.strip() if isinstance(hub_id, str) and HUB_ID_RE.match(hub_id.strip()) else None
    )
    hub_marker_attr = f" hub={effective_hub_id}" if effective_hub_id else ""
    origin_repo_id, gh_repo = _resolve_origin_repo(root)
    require_review = _read_pr_watch_config(layout, approval_branch).require_review
    started_mono = time.monotonic()
    deadline_mono = started_mono + max_wait_sec
    rounds_used = 0
    cumulative_cost_known = 0.0
    cost_unknown = False
    last_round_max_cost: float | None = None
    round_history: list[dict[str, Any]] = []
    stale_pre_push_head: str | None = None
    addressed_finding_versions: set[str] = set()
    previous_local_failure: dict[str, Any] | None = None
    perm_cache: dict[str, str | None] = {}

    if once and not dry_run:
        effective_claim_bots = claim_trusted_bots
        if not effective_claim_bots:
            host = (
                origin_repo_id.split("/", 1)[0]
                if origin_repo_id and "/" in origin_repo_id
                else "github.com"
            )
            detected_login = _fetch_authenticated_pr_watch_login(root, hostname=host)
            if detected_login:
                effective_claim_bots = frozenset({detected_login})
        (
            rounds_used,
            addressed_finding_versions,
            stale_pre_push_head,
            hydrated_ok,
            hydration_err,
        ) = _hydrate_pr_watch_round_state(
            pr_number,
            cwd=root,
            gh_repo=gh_repo,
            hub_id=effective_hub_id,
            claim_trusted_bots=effective_claim_bots,
            trusted_reviewers=trusted_reviewers,
        )
        if not hydrated_ok:
            return {
                "pr_number": pr_number,
                "pr_url": "",
                "status": "inconclusive",
                "reasons": ["pr_watch_round_hydration_failed"],
                "detail": hydration_err,
                "rounds_used": 0,
                "rounds": [],
                "cost_usd": 0.0,
                "cost_unknown": False,
                "exit_code": VERDICT_EXIT_CODES["INCONCLUSIVE"],
            }

    def _sleep_capped() -> None:
        remaining = deadline_mono - time.monotonic()
        if remaining > 0:
            time.sleep(min(poll_interval_sec, remaining))

    while True:
        snapshot = fetch_pr_snapshot(
            pr_number,
            cwd=root,
            gh_repo=gh_repo,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
            permission_cache=perm_cache,
            fetch_failed_logs=not dry_run,
        )

        # Verify GitHub PR repository matches Git remote 'origin' before any mutation/push
        pr_repo_id = parse_repo_identity(snapshot.url)
        if origin_repo_id and pr_repo_id and origin_repo_id != pr_repo_id:
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "needs_human",
                "reasons": ["pr_origin_repo_mismatch"],
                "detail": f"PR belongs to {pr_repo_id}, but git origin is {origin_repo_id}",
                "rounds_used": rounds_used,
                "rounds": round_history,
                "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
            }

        classification = classify_pr_snapshot(snapshot, require_review=require_review)
        status = classification["status"]
        cancelled_reasons = [
            r
            for r in classification["reasons"]
            if r.startswith(_CANCELLED_CHECKS_REASON_PREFIX)
        ]

        if dry_run:
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": status,
                "reasons": classification["reasons"],
                "dry_run": True,
                "rounds_used": 0,
                "snapshot": snapshot.to_dict(),
                "exit_code": 0,
            }

        if status == "merged":
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "merged",
                "reasons": [],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "exit_code": 0,
            }

        if status == "closed":
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "closed",
                "reasons": classification["reasons"],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "exit_code": 1,
            }

        if status == "inconclusive":
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "inconclusive",
                "reasons": classification["reasons"],
                "detail": snapshot.review_threads_error,
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "exit_code": VERDICT_EXIT_CODES["INCONCLUSIVE"],
            }

        # If GitHub hasn't yet refreshed past the pre-push HEAD we already fixed, wait!
        if stale_pre_push_head is not None and snapshot.head_ref_oid == stale_pre_push_head:
            if once or time.monotonic() >= deadline_mono:
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "waiting",
                    "reasons": ["awaiting_refresh_after_push"],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": last_round_max_cost,
                    "exit_code": 0,
                }
            _sleep_capped()
            continue
        if stale_pre_push_head is not None and snapshot.head_ref_oid != stale_pre_push_head:
            stale_pre_push_head = None

        if status == "merge_ready":
            label_res = _set_pr_managed_label(
                pr_number, "garden:pr-ready", cwd=root, gh_repo=gh_repo
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "merge_ready",
                "reasons": [],
                "head_ref_oid": snapshot.head_ref_oid,
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "labels": label_res,
                "label_warning": label_res.get("label_warning"),
                "exit_code": 0,
            }

        if status == "needs_human":
            label_res = _set_pr_managed_label(
                pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "needs_human",
                "reasons": classification["reasons"],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "labels": label_res,
                "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
            }

        if status == "waiting":
            label_res = _remove_stale_pr_ready_label(
                pr_number, classification["reasons"], cwd=root, gh_repo=gh_repo
            )
            if once:
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "waiting",
                    "reasons": classification["reasons"],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": last_round_max_cost,
                    "labels": label_res,
                    "label_warning": label_res["label_warning"],
                    "exit_code": 0,
                }
            if time.monotonic() >= deadline_mono:
                label_res = _set_pr_managed_label(
                    pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
                )
                _post_pr_comment(
                    pr_number,
                    f"<!-- garden:v1 kind=pr_watch_timeout pr={pr_number}{hub_marker_attr} -->\n"
                    f"### [Garden] PR 監視の上限時間に到達しました\n\n"
                    f"- 状態: `waiting` ({', '.join(classification['reasons'])})\n"
                    f"- 修正ラウンド: {rounds_used}/{max_rounds}\n",
                    cwd=root,
                    gh_repo=gh_repo,
                )
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "needs_human",
                    "reasons": ["max_wait_sec_exceeded", *classification["reasons"]],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": last_round_max_cost,
                    "labels": label_res,
                    "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
                }
            _sleep_capped()
            continue

        # Check watch deadline BEFORE starting a new fix round (unless --once)
        if not once and time.monotonic() >= deadline_mono:
            label_res = _set_pr_managed_label(
                pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
            )
            _post_pr_comment(
                pr_number,
                f"<!-- garden:v1 kind=pr_watch_timeout pr={pr_number}{hub_marker_attr} -->\n"
                f"### [Garden] PR 監視の上限時間に到達しました\n\n"
                f"- 残課題: {', '.join(classification['reasons'])}\n"
                f"- 修正ラウンド: {rounds_used}/{max_rounds}\n",
                cwd=root,
                gh_repo=gh_repo,
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "needs_human",
                "reasons": ["max_wait_sec_exceeded", *classification["reasons"]],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "labels": label_res,
                "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
            }

        # status == "needs_fix"
        has_conflict = (
            snapshot.mergeable == "CONFLICTING"
            or snapshot.merge_state_status == "DIRTY"
        )
        is_behind = snapshot.merge_state_status == "BEHIND"
        failed_checks_now = [c for c in snapshot.checks if c.status == "failed"]
        unaddressed_findings = [
            f
            for f in snapshot.findings
            if f.version_key not in addressed_finding_versions
        ]
        if (
            not has_conflict
            and not is_behind
            and not failed_checks_now
            and snapshot.findings
            and not unaddressed_findings
        ):
            label_res = _set_pr_managed_label(
                pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
            )
            _post_pr_comment(
                pr_number,
                f"<!-- garden:v1 kind=pr_watch_awaiting_resolution pr={pr_number}{hub_marker_attr} -->\n"
                f"### [Garden] 修正反映済み・レビュースレッドの解決待ちです（PR #{pr_number}）\n\n"
                f"- 失敗している CI はなく、未解決スレッド（{len(snapshot.findings)} 件）の最新版はすべて前回の修正ラウンドで対応済みです。\n"
                f"- 内容を確認のうえ、スレッドの解決または再レビューをお願いします。\n",
                cwd=root,
                gh_repo=gh_repo,
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "needs_human",
                "reasons": [
                    "awaiting_review_thread_resolution",
                    *cancelled_reasons,
                ],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "labels": label_res,
                "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
            }

        if not allow_agent_fixes:
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "waiting",
                "reasons": ["agent_fixes_deferred_budget_or_state", *classification["reasons"]],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "exit_code": 0,
            }

        if rounds_used >= max_rounds:
            label_res = _set_pr_managed_label(
                pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
            )
            _post_pr_comment(
                pr_number,
                f"<!-- garden:v1 kind=pr_watch_cap_reached pr={pr_number}{hub_marker_attr} -->\n"
                f"### [Garden] 自動修正の上限回数（{max_rounds} 回）に到達しました\n\n"
                f"- 残課題: {', '.join(classification['reasons'])}\n"
                f"- 人の確認・判断をお願いします。\n",
                cwd=root,
                gh_repo=gh_repo,
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "needs_human",
                "reasons": ["max_rounds_exceeded", *classification["reasons"]],
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": last_round_max_cost,
                "labels": label_res,
                "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
            }

        if can_run_agent_fix is not None:
            gate_res = can_run_agent_fix()
            if isinstance(gate_res, tuple):
                gate_ok, gate_reason = bool(gate_res[0]), gate_res[1]
            else:
                gate_ok, gate_reason = bool(gate_res), None
            if not gate_ok:
                defer_reasons = ["agent_fixes_deferred_budget_or_state"]
                if gate_reason:
                    defer_reasons.append(str(gate_reason))
                defer_reasons.extend(classification["reasons"])
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "waiting",
                    "reasons": defer_reasons,
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": last_round_max_cost,
                    "exit_code": 0,
                }

        rounds_used += 1
        usage_emitted_in_round = False
        round_extra: dict[str, Any] = {}
        if on_agent_usage is not None:
            def _round_agent_usage_cb(u_info: dict[str, Any]) -> None:
                nonlocal usage_emitted_in_round
                usage_emitted_in_round = True
                on_agent_usage(u_info)

            round_extra["on_agent_usage"] = _round_agent_usage_cb
        round_res = _run_pr_fix_round(
            root,
            snapshot,
            round_num=rounds_used,
            flow_name=flow_name,
            agent_name=agent_name,
            approval_branch=approval_branch,
            cumulative_cost_known=cumulative_cost_known,
            unaddressed_findings=unaddressed_findings,
            previous_local_failure=previous_local_failure,
            sandbox_cmd=sandbox_cmd,
            trust_pr_code=trust_pr_code,
            garden_dir=garden_dir,
            worker_default_agent=worker_default_agent,
            fallback_agents=fallback_agents,
            agent_override_strict=agent_override_strict,
            fallback_agents_strict=fallback_agents_strict,
            **round_extra,
        )
        if usage_emitted_in_round:
            round_res["usage_reported"] = True
        round_history.append(round_res)
        if on_round_complete is not None:
            on_round_complete(round_res)
        step_cost = round_res.get("cost_usd")
        if step_cost is None:
            cost_unknown = True
        else:
            cumulative_cost_known = round(cumulative_cost_known + float(step_cost), 6)
        round_max_cost = round_res.get("max_cost_usd")
        if round_max_cost is not None:
            last_round_max_cost = round_max_cost

        outcome = round_res["outcome"]
        if outcome == "pushed":
            stale_pre_push_head = snapshot.head_ref_oid
            previous_local_failure = None
            for vkey in round_res.get("delivered_finding_versions") or []:
                addressed_finding_versions.add(str(vkey))
            thread_warnings = _resolve_addressed_review_threads(
                [str(t) for t in round_res.get("delivered_thread_ids") or []],
                str(round_res.get("new_head_oid") or ""),
                cwd=root,
            )
            if once:
                encoded_addr = ",".join(
                    _url_quote(v, safe=":") for v in sorted(addressed_finding_versions)
                )
                addr_attr = f" addressed={encoded_addr}" if encoded_addr else ""
                prev_head_attr = (
                    f" prev_head={snapshot.head_ref_oid}"
                    if snapshot.head_ref_oid
                    else ""
                )
                round_marker_warning: str | None = None
                try:
                    posted = _post_pr_comment(
                        pr_number,
                        f"<!-- garden:v1 kind=pr_watch_round pr={pr_number} round={rounds_used}{prev_head_attr}{addr_attr}{hub_marker_attr} -->\n"
                        f"[Garden] PR #{pr_number} の自動修正ラウンド {rounds_used}/{max_rounds} を反映しました。\n",
                        cwd=root,
                        gh_repo=gh_repo,
                    )
                    if posted is None:
                        round_marker_warning = "failed to post pr_watch_round marker comment"
                except Exception as error:
                    round_marker_warning = f"failed to post pr_watch_round marker comment: {error}"
                push_payload: dict[str, Any] = {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "fix_pushed",
                    "reasons": classification["reasons"],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": round_max_cost,
                    "exit_code": 0,
                }
                if round_marker_warning is not None:
                    push_payload["round_marker_warning"] = round_marker_warning
                if thread_warnings:
                    push_payload["thread_resolve_warnings"] = thread_warnings
                return push_payload
            if time.monotonic() >= deadline_mono:
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "waiting",
                    "reasons": ["max_wait_sec_after_push"],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": round_max_cost,
                    "exit_code": 0,
                }
            _sleep_capped()
            continue

        if outcome == "waiting":
            if once:
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "waiting",
                    "reasons": [str(round_res.get("reason") or "waiting"), *cancelled_reasons],
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": round_max_cost,
                    "exit_code": 0,
                }
            _sleep_capped()
            continue

        if outcome == "inconclusive":
            label_res = _set_pr_managed_label(
                pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
            )
            return {
                "pr_number": pr_number,
                "pr_url": snapshot.url,
                "status": "inconclusive",
                "reasons": [str(round_res.get("reason") or "inconclusive"), *cancelled_reasons],
                "detail": round_res.get("detail"),
                "rounds_used": rounds_used,
                "rounds": round_history,
                "cost_usd": None if cost_unknown else cumulative_cost_known,
                "cost_unknown": cost_unknown,
                "fallback_max_cost_usd": round_max_cost,
                "labels": label_res,
                "exit_code": VERDICT_EXIT_CODES["INCONCLUSIVE"],
            }

        if outcome == "local_check_failed":
            previous_local_failure = {
                "reason": str(round_res.get("reason") or "local_check_failed"),
                "detail": str(round_res.get("detail") or ""),
            }
            if once or rounds_used >= max_rounds:
                label_res = _set_pr_managed_label(
                    pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
                )
                _post_pr_comment(
                    pr_number,
                    f"<!-- garden:v1 kind=pr_watch_local_failed pr={pr_number} -->\n"
                    f"### [Garden] PR 自動修正後のローカル検証に失敗しました\n\n"
                    f"- 理由: `{round_res.get('reason')}`\n"
                    f"- 詳細: {round_res.get('detail')}\n"
                    f"- 未検証のコミットは push していません。\n",
                    cwd=root,
                    gh_repo=gh_repo,
                )
                return {
                    "pr_number": pr_number,
                    "pr_url": snapshot.url,
                    "status": "needs_human",
                    "reasons": [str(round_res.get("reason") or "local_check_failed"), *cancelled_reasons],
                    "detail": round_res.get("detail"),
                    "rounds_used": rounds_used,
                    "rounds": round_history,
                    "cost_usd": None if cost_unknown else cumulative_cost_known,
                    "cost_unknown": cost_unknown,
                    "fallback_max_cost_usd": round_max_cost,
                    "labels": label_res,
                    "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
                }
            continue

        label_res = _set_pr_managed_label(
            pr_number, "garden:needs-human", cwd=root, gh_repo=gh_repo
        )
        q = round_res.get("question")
        if isinstance(q, dict) and q.get("prompt"):
            opts = q.get("options") or []
            opts_md = "\n".join(f"  - {o}" for o in opts) if isinstance(opts, list) and opts else ""
            body = (
                f"<!-- garden:v1 kind=pr_watch_spec_question pr={pr_number} -->\n"
                f"### [Garden] 仕様の判断が必要です（PR #{pr_number}）\n\n"
                f"- **問い**: {q['prompt']}\n"
                + (f"- **選択肢**:\n{opts_md}\n" if opts_md else "")
                + f"- **補足**: {round_res.get('detail') or ''}\n"
            )
        else:
            body = (
                f"<!-- garden:v1 kind=pr_watch_needs_human pr={pr_number} -->\n"
                f"### [Garden] 人の確認が必要です（PR #{pr_number}）\n\n"
                f"- **理由**: `{round_res.get('reason')}`\n"
                f"- **詳細**: {round_res.get('detail') or ''}\n"
            )
        _post_pr_comment(pr_number, body, cwd=root, gh_repo=gh_repo)
        return {
            "pr_number": pr_number,
            "pr_url": snapshot.url,
            "status": "needs_human",
            "reasons": [str(round_res.get("reason") or "needs_human"), *cancelled_reasons],
            "detail": round_res.get("detail"),
            "rounds_used": rounds_used,
            "rounds": round_history,
            "cost_usd": None if cost_unknown else cumulative_cost_known,
            "cost_unknown": cost_unknown,
            "fallback_max_cost_usd": round_max_cost,
            "labels": label_res,
            "exit_code": VERDICT_EXIT_CODES["NEEDS_HUMAN"],
        }
