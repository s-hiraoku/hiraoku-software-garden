"""Report generation, HTML marker parsing, and GitHub Issue/PR comment & label transitions."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from garden.core.adapters import AgentResponse, classify_agent_fallback_reason
from garden.core.adapters.command import PROCESS_FACTS_FILENAME
from garden.core.env_sanitize import redact_text, redact_value
from garden.core.fs_utils import (
    atomic_write_private_bytes,
    ensure_no_symlink_subpath,
    is_finite_number,
    is_strict_int,
    read_regular_file_bytes,
)
from garden.core.artifacts import (
    KV_RE,
    MARKER_RE,
    _extract_explicit_hub_id,
    detect_workflow_run_url,
    find_satisfied_marker,
    load_run_data,
    parse_garden_markers,
    render_spec_harvest_markdown,
    render_summary_markdown,
    resolve_report_kind,
    resolve_spec_harvest_decisions,
)


# Progress labels show in GitHub's lists where an Issue or PR stands (worker-cloud guide §3.7).
# A label is only a view: nothing here grants `garden:ready`, and `garden:needs-human`, which
# also stops the worker, is never removed by a progress update.
NEEDS_HUMAN_LABEL = "garden:needs-human"
RUNNING_LABEL = "garden:running"
PR_OPEN_LABEL = "garden:pr-open"
WAITING_LABEL = "garden:waiting"
FIXING_LABEL = "garden:fixing"
CI_PENDING_LABEL = "garden:ci-pending"
REVIEW_PENDING_LABEL = "garden:review-pending"
CRITERIA_PENDING_LABEL = "garden:criteria-pending"
PR_READY_LABEL = "garden:pr-ready"

# What an Issue update outside a launch may take off. `garden:running` belongs to its launch.
ISSUE_WAIT_LABELS: tuple[str, ...] = (PR_OPEN_LABEL, WAITING_LABEL)
# PR labels that are only true until the next look at the PR, in display order.
PR_TRANSIENT_LABELS: tuple[str, ...] = (
    FIXING_LABEL,
    CI_PENDING_LABEL,
    REVIEW_PENDING_LABEL,
    WAITING_LABEL,
    CRITERIA_PENDING_LABEL,
)

# Schedule reasons that mean "behind other work". The rest (run limits) is plain queueing.
_SCHEDULE_WAIT_PREFIXES = (
    "waiting_dependency:",
    "waiting_merge:",
    "waiting_running:",
    "overlaps_selected:",
    "dependency_cycle:",
)


def schedule_wait_reasons(reasons: Sequence[str]) -> list[str]:
    return [r for r in reasons if r.startswith(_SCHEDULE_WAIT_PREFIXES)]


def pr_wait_label(reasons: Sequence[str]) -> str | None:
    """The label for a `waiting` PR; None when the reasons name nothing that is known."""
    found = set()
    for reason in reasons:
        if reason.startswith(("pending_checks:", "cancelled_checks:")) or reason in (
            "mergeable_unknown",
            "awaiting_refresh_after_push",
            "max_wait_sec_after_push",
        ):
            found.add(CI_PENDING_LABEL)
        elif reason in ("review_in_progress", "awaiting_review"):
            found.add(REVIEW_PENDING_LABEL)
        elif reason.startswith("awaiting_prior_pr:"):
            found.add(WAITING_LABEL)
    return next((label for label in PR_TRANSIENT_LABELS if label in found), None)


def issue_label_change(
    current: Collection[str], desired: str | None, *, managed: Collection[str] = ISSUE_WAIT_LABELS
) -> tuple[list[str], list[str]]:
    """`(add, remove)` that makes an Issue show `desired` (None: no progress label)."""
    if NEEDS_HUMAN_LABEL in current or (RUNNING_LABEL in current and RUNNING_LABEL not in managed):
        desired = None
    add = [desired] if desired and desired not in current else []
    remove = [label for label in managed if label in current and label != desired]
    return add, remove


def pr_label_change(current: Collection[str], desired: str | None) -> tuple[list[str], list[str]]:
    """`(add, remove)` for a PR state other than "needs a person" and "ready to merge".

    `garden:pr-ready` outlasts waits that pass by themselves; a fix round takes it off.
    """
    if NEEDS_HUMAN_LABEL in current or (PR_READY_LABEL in current and desired != FIXING_LABEL):
        desired = None
    managed = PR_TRANSIENT_LABELS + ((PR_READY_LABEL,) if desired == FIXING_LABEL else ())
    add = [desired] if desired and desired not in current else []
    remove = [label for label in managed if label in current and label != desired]
    return add, remove


def label_edit_args(number: int, add: Sequence[str], remove: Sequence[str]) -> list[str]:
    """One `gh issue edit` for both directions; it serves PRs too."""
    args = ["issue", "edit", str(number)]
    for label in add:
        args.extend(["--add-label", label])
    for label in remove:
        args.extend(["--remove-label", label])
    return args


KIND_TO_LABEL = {
    "harvest": "garden:harvest-ready",
    "spec_question": "garden:needs-human",
    "escalation": "garden:needs-human",
}
MANAGED_LABELS = (
    "garden:running",
    "garden:needs-human",
    "garden:harvest-ready",
    *ISSUE_WAIT_LABELS,
)
MANAGED_LABEL_SPECS: dict[str, tuple[str, str]] = {
    "garden:harvest-ready": ("0e8a16", "Software Garden verified all approved criteria"),
    "garden:pr-ready": ("0e8a16", "Software Garden PR is green and ready for human merge"),
    "garden:needs-human": ("d93f0b", "Software Garden requires human review or decision"),
    "garden:running": ("1d76db", "Software Garden verification is in progress"),
    "garden:work": ("5319e7", "Software Garden split work item tied to approved spec criteria"),
    PR_OPEN_LABEL: ("5319e7", "Software Garden opened a PR for this Issue"),
    WAITING_LABEL: ("fbca04", "Software Garden waits for a dependency or an earlier PR"),
    FIXING_LABEL: ("1d76db", "Software Garden is fixing this PR"),
    CI_PENDING_LABEL: ("fbca04", "Software Garden waits for CI"),
    REVIEW_PENDING_LABEL: ("fbca04", "Software Garden waits for a review"),
    CRITERIA_PENDING_LABEL: ("d93f0b", "A person has to check the Issue criteria in the PR body"),
}
CLAIM_MARKER_RE = re.compile(r"<!--\s*garden:claim\s+v1\s+([^>]+?)\s*-->")
HUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
RUNNER_ID_RE = HUB_ID_RE
DEFAULT_CLAIM_TTL_SEC = 12_000  # longer than the lane job (180 minutes) that holds the claims
VALID_CLAIM_OUTCOMES = ("succeeded", "failed")
TRUSTED_CLAIM_ASSOCIATIONS: frozenset[str] = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR"}
)


def parse_claim_markers(text: str) -> list[dict[str, str]]:
    """Extract all `<!-- garden:claim v1 key=value ... -->` ownership markers from comment text."""
    markers: list[dict[str, str]] = []
    for match in CLAIM_MARKER_RE.finditer(text or ""):
        pairs = dict(KV_RE.findall(match.group(1)))
        if pairs:
            markers.append(pairs)
    return markers


def render_claim_marker(
    *,
    hub_id: str,
    issue_number: int,
    status: str = "active",
    ts: int | None = None,
    runner_id: str | None = None,
    expires: int | None = None,
    outcome: str | None = None,
    failures: int | None = None,
    retry_after: int | None = None,
) -> str:
    """Render a Control Plane ownership claim marker with optional runner, expiry, and failure backoff."""
    if not isinstance(hub_id, str) or not HUB_ID_RE.match(hub_id):
        raise ValueError(f"invalid hub_id for claim marker: {hub_id!r}")
    if runner_id is not None and (not isinstance(runner_id, str) or not RUNNER_ID_RE.match(runner_id)):
        raise ValueError(f"invalid runner_id for claim marker: {runner_id!r}")
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError(f"invalid issue_number for claim marker: {issue_number!r}")
    if status not in ("active", "released"):
        raise ValueError(f"invalid claim status: {status!r}")
    stamp = int(time.time()) if ts is None else int(ts)
    if stamp < 0:
        raise ValueError(f"invalid claim timestamp: {ts!r}")
    if expires is not None:
        if status != "active":
            raise ValueError("expires is only valid for active claim markers")
        if isinstance(expires, bool) or not isinstance(expires, int) or expires < stamp:
            raise ValueError(f"invalid claim expires timestamp: {expires!r}")
    if outcome is not None:
        if status != "released":
            raise ValueError("outcome is only valid for released claim markers")
        if outcome not in VALID_CLAIM_OUTCOMES:
            raise ValueError(f"invalid claim outcome: {outcome!r}")
    if failures is not None:
        if status != "released" or outcome != "failed":
            raise ValueError("failures is only valid for released claim markers with outcome='failed'")
        if isinstance(failures, bool) or not isinstance(failures, int) or failures < 1:
            raise ValueError(f"invalid claim failures count: {failures!r}")
    if retry_after is not None:
        if status != "released" or outcome != "failed":
            raise ValueError("retry_after is only valid for released claim markers with outcome='failed'")
        if isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 0:
            raise ValueError(f"invalid claim retry_after timestamp: {retry_after!r}")

    parts = [f"hub={hub_id}"]
    if runner_id is not None:
        parts.append(f"runner={runner_id}")
    parts.append(f"issue={issue_number}")
    parts.append(f"status={status}")
    if status == "released":
        if outcome is not None:
            parts.append(f"outcome={outcome}")
        if failures is not None:
            parts.append(f"failures={failures}")
        if retry_after is not None:
            parts.append(f"retry_after={retry_after}")
        parts.append(f"ts={stamp}")
    else:
        parts.append(f"ts={stamp}")
        if expires is not None:
            parts.append(f"expires={expires}")
    return f"<!-- garden:claim v1 {' '.join(parts)} -->"


def _comment_author_is_bot(author_obj: Any, login: str) -> bool:
    if isinstance(author_obj, dict):
        if author_obj.get("is_bot") is True:
            return True
        for key in ("type", "__typename"):
            val = author_obj.get(key)
            if isinstance(val, str) and val.strip().lower() == "bot":
                return True
    return login.endswith("[bot]")


def filter_trusted_claim_comments(
    raw_comments: list[Any],
    *,
    trusted_bots: frozenset[str] = frozenset(),
    trusted_reviewers: frozenset[str] = frozenset(),
) -> list[str]:
    """Keep only comment bodies posted by authorized collaborators, trusted reviewers, or trusted bots.

    Prevents unprivileged commenters from forging `garden:claim` markers to block launches.
    Plain string entries (from synthetic unit tests) are passed through unchanged.
    """
    normalized_reviewers = {u.strip().lower() for u in trusted_reviewers if u.strip()}
    normalized_bots = {b.strip().lower() for b in trusted_bots if b.strip()}
    bot_app_entries = {b for b in normalized_bots if b.endswith("[bot]") and len(b) > 5}
    bot_app_slugs = {b[:-5] for b in bot_app_entries}
    machine_user_entries = normalized_bots - bot_app_entries - bot_app_slugs
    bodies: list[str] = []
    for entry in raw_comments:
        if isinstance(entry, str):
            bodies.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        assoc = str(entry.get("authorAssociation") or entry.get("author_association") or "").strip().upper()
        author_obj = entry.get("author")
        login = ""
        if isinstance(author_obj, dict):
            login = str(author_obj.get("login") or "").strip().lower()
        elif isinstance(author_obj, str):
            login = author_obj.strip().lower()
        is_bot = _comment_author_is_bot(author_obj, login)
        is_trusted_author = bool(
            login
            and (
                (not is_bot and login in normalized_reviewers)
                or (not is_bot and login in machine_user_entries)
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
        if assoc in TRUSTED_CLAIM_ASSOCIATIONS or is_trusted_author:
            bodies.append(str(entry.get("body") or ""))
    return bodies


def _claim_is_expired(
    marker: dict[str, str], *, now: float, ttl_sec: int
) -> bool:
    if "expires" in marker:
        raw_exp = marker.get("expires", "").strip()
        if not raw_exp or not raw_exp.isdigit():
            # Fail-safe: malformed `expires` must never block other runners indefinitely.
            return True
        return now >= int(raw_exp)
    raw_ts = marker.get("ts", "").strip()
    if not raw_ts or not raw_ts.isdigit():
        # Fail-safe: a claim marker without a valid unix epoch `ts` cannot be
        # bounded by TTL and must never block other Control Planes indefinitely.
        return True
    return (now - int(raw_ts)) > ttl_sec


def _claim_owner_key(marker: dict[str, str]) -> tuple[str, str | None] | None:
    claim_hub = marker.get("hub", "").strip()
    if not claim_hub or not HUB_ID_RE.match(claim_hub):
        return None
    if "runner" in marker:
        claim_runner = marker.get("runner", "").strip()
        if not claim_runner or not RUNNER_ID_RE.match(claim_runner):
            return None
        return claim_hub, claim_runner
    return claim_hub, None


def _format_claim_owner(hub_id: str, runner_id: str | None) -> str:
    return f"{hub_id}/{runner_id}" if runner_id else hub_id


def _is_own_claim(
    claim_hub: str,
    claim_runner: str | None,
    *,
    own_hub_id: str | None,
    own_runner_id: str | None,
) -> bool:
    return (
        own_hub_id is not None
        and claim_hub == own_hub_id
        and claim_runner == own_runner_id
    )


def find_foreign_active_claim(
    comments: list[str],
    *,
    own_hub_id: str | None,
    own_runner_id: str | None = None,
    own_lane_runner_ids: Collection[str] = (),
    now: float | None = None,
    ttl_sec: int = DEFAULT_CLAIM_TTL_SEC,
) -> str | None:
    """Return another Control Plane / runner owner if any foreign claim is active and non-expired.

    `own_lane_runner_ids` are this plane's lanes. Only the planner passes them: runs of one plane
    never overlap, so their claims were left by a lane that was killed.
    """
    check_now = time.time() if now is None else now
    active_by_owner: dict[tuple[str, str | None], dict[str, str]] = {}
    for body in comments:
        for marker in parse_claim_markers(body):
            owner_key = _claim_owner_key(marker)
            if owner_key is None:
                continue
            status = marker.get("status", "active").strip()
            if status == "released":
                active_by_owner.pop(owner_key, None)
            elif status == "active":
                if not _claim_is_expired(marker, now=check_now, ttl_sec=ttl_sec):
                    active_by_owner[owner_key] = marker
    for claim_hub, claim_runner in active_by_owner:
        if not _is_own_claim(
            claim_hub,
            claim_runner,
            own_hub_id=own_hub_id,
            own_runner_id=own_runner_id,
        ) and not (claim_hub == own_hub_id and claim_runner in own_lane_runner_ids):
            return _format_claim_owner(claim_hub, claim_runner)
    return None


def find_earlier_foreign_active_claim(
    comments: list[str],
    *,
    own_hub_id: str,
    own_ts: int,
    own_runner_id: str | None = None,
    now: float | None = None,
    ttl_sec: int = DEFAULT_CLAIM_TTL_SEC,
) -> str | None:
    """Detect if another plane or runner posted an active claim BEFORE our claim at `own_ts`."""
    check_now = time.time() if now is None else now
    active_by_owner: dict[tuple[str, str | None], dict[str, str]] = {}
    for body in comments:
        for marker in parse_claim_markers(body):
            owner_key = _claim_owner_key(marker)
            if owner_key is None:
                continue
            claim_hub, claim_runner = owner_key
            status = marker.get("status", "active").strip()
            raw_ts = marker.get("ts", "").strip()
            m_ts = int(raw_ts) if raw_ts.isdigit() else None
            if (
                _is_own_claim(
                    claim_hub,
                    claim_runner,
                    own_hub_id=own_hub_id,
                    own_runner_id=own_runner_id,
                )
                and status == "active"
                and (m_ts is None or m_ts >= own_ts)
            ):
                for other_hub, other_runner in active_by_owner:
                    if not _is_own_claim(
                        other_hub,
                        other_runner,
                        own_hub_id=own_hub_id,
                        own_runner_id=own_runner_id,
                    ):
                        return _format_claim_owner(other_hub, other_runner)
                return None
            if status == "released":
                active_by_owner.pop(owner_key, None)
            elif status == "active":
                if not _claim_is_expired(marker, now=check_now, ttl_sec=ttl_sec):
                    active_by_owner[owner_key] = marker
    # Eventual-consistency fallback: if our own claim is not yet visible in the
    # comment feed, any visible non-expired foreign active claim precedes us.
    for other_hub, other_runner in active_by_owner:
        if not _is_own_claim(
            other_hub,
            other_runner,
            own_hub_id=own_hub_id,
            own_runner_id=own_runner_id,
        ):
            return _format_claim_owner(other_hub, other_runner)
    return None


def find_latest_claim_failure_backoff(
    comments: list[str],
    *,
    hub_id: str,
) -> dict[str, int] | None:
    """Extract the latest failure backoff state for `hub_id` from trusted `garden:claim` releases.

    Returns `{"failures": int, "retry_after": int, "ts": int}` if the most recent
    outcome-bearing release for `hub_id` failed, or `None` if no failure is active
    (including when reset by a subsequent `outcome=succeeded` release).
    """
    if not isinstance(hub_id, str) or not HUB_ID_RE.match(hub_id):
        return None
    latest: dict[str, int] | None = None
    for body in comments:
        for marker in parse_claim_markers(body):
            owner_key = _claim_owner_key(marker)
            if owner_key is None or owner_key[0] != hub_id:
                continue
            if marker.get("status", "").strip() != "released":
                continue
            outcome = marker.get("outcome", "").strip()
            if outcome == "succeeded":
                latest = None
            elif outcome == "failed":
                raw_failures = marker.get("failures", "").strip()
                raw_retry = marker.get("retry_after", "").strip()
                raw_ts = marker.get("ts", "").strip()
                if (
                    raw_failures.isdigit()
                    and int(raw_failures) >= 1
                    and raw_retry.isdigit()
                    and raw_ts.isdigit()
                ):
                    latest = {
                        "failures": int(raw_failures),
                        "retry_after": int(raw_retry),
                        "ts": int(raw_ts),
                    }
    return latest


def post_github_claim_marker(
    issue_number: int,
    *,
    hub_id: str,
    status: str = "active",
    ts: int | None = None,
    runner_id: str | None = None,
    expires: int | None = None,
    outcome: str | None = None,
    failures: int | None = None,
    retry_after: int | None = None,
    cwd: Path | None = None,
    gh_repo: str | None = None,
) -> tuple[str, int]:
    """Post a Control Plane claim (`active` or `released`) comment and return `(comment_url, ts)`."""
    stamp = int(time.time()) if ts is None else int(ts)
    marker = render_claim_marker(
        hub_id=hub_id,
        issue_number=issue_number,
        status=status,
        ts=stamp,
        runner_id=runner_id,
        expires=expires,
        outcome=outcome,
        failures=failures,
        retry_after=retry_after,
    )
    owner_desc = (
        f"コントロールプレーン `{hub_id}`（実行者 `{runner_id}`）"
        if runner_id
        else f"コントロールプレーン `{hub_id}`"
    )
    if status == "released":
        line = f"[Garden] {owner_desc} が Issue #{issue_number} の着手ロックを解放しました。"
    else:
        line = f"[Garden] {owner_desc} が Issue #{issue_number} の作業に着手します。"
    body = f"{marker}\n{line}\n"
    proc = subprocess.run(
        _with_repo(["gh", "issue", "comment", str(issue_number), "--body", body], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh issue comment (claim:{status}) failed for #{issue_number}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip(), stamp


def find_spec_harvest_marker(
    comments: list[str],
    *,
    spec_id: str,
    spec_version: int | str,
    spec_blob: str,
    commit: str,
) -> dict[str, str] | None:
    """Return the most recent per-spec harvest marker matching (spec_id, version, blob, commit)."""
    want_ver = str(spec_version)
    want_blob = spec_blob[:12]
    want_commit = commit[:12]
    for body in reversed(comments):
        for marker in reversed(parse_garden_markers(body)):
            if (
                marker.get("kind") == "harvest"
                and marker.get("spec_id") == spec_id
                and marker.get("spec_version") == want_ver
                and marker.get("spec_blob") == want_blob
                and marker.get("commit") == want_commit
            ):
                return marker
    return None


DEFAULT_TRUSTED_MARKER_BOTS: frozenset[str] = frozenset({"github-actions[bot]"})


def filter_trusted_marker_comments(
    raw_comments: list[Any],
    *,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_MARKER_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
) -> list[str]:
    """Return comment bodies posted by identities trusted to emit `garden:v1` markers.

    Fail-closed against marker forgery by external PR authors or read-only collaborators:
    a comment dict is accepted only when `viewerDidAuthor` is True, or its author is a
    non-bot `OWNER` / explicit `trusted_reviewers` / machine user, or a verified Bot
    matching `trusted_bots` (with strict Bot/User parity).
    """
    normalized_bots = {b.strip().lower() for b in trusted_bots if b.strip()}
    normalized_reviewers = {u.strip().lower() for u in trusted_reviewers if u.strip()}
    bot_app_entries = {b for b in normalized_bots if b.endswith("[bot]") and len(b) > 5}
    bot_app_slugs = {b[:-5] for b in bot_app_entries}
    machine_user_entries = normalized_bots - bot_app_entries - bot_app_slugs

    bodies: list[str] = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        if item.get("viewerDidAuthor") is True:
            bodies.append(str(item.get("body") or ""))
            continue
        assoc = str(
            item.get("authorAssociation") or item.get("author_association") or ""
        ).strip().upper()
        author_obj = item.get("author")
        login = ""
        if isinstance(author_obj, dict):
            login = str(author_obj.get("login") or "").strip().lower()
        elif isinstance(author_obj, str):
            login = author_obj.strip().lower()
        is_bot = _comment_author_is_bot(author_obj, login)
        if is_bot:
            if login and (
                login in bot_app_entries
                or f"{login}[bot]" in bot_app_entries
                or login in bot_app_slugs
            ):
                bodies.append(str(item.get("body") or ""))
            continue
        if login and (
            assoc == "OWNER"
            or login in normalized_reviewers
            or login in machine_user_entries
        ):
            bodies.append(str(item.get("body") or ""))
    return bodies


_ISSUE_COMMENTS_GRAPHQL_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    issueOrPullRequest(number: $number) {
      ... on Issue {
        comments(first: 100, after: $after) {
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            body
            authorAssociation
            viewerDidAuthor
            author {
              login
              __typename
            }
          }
        }
      }
      ... on PullRequest {
        comments(first: 100, after: $after) {
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            body
            authorAssociation
            viewerDidAuthor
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
"""


def _resolve_github_target(
    cwd: Path | None, gh_repo: str | None
) -> tuple[str | None, str, str] | None:
    """Resolve `(hostname, owner, repo)` using `garden.control.issues` single-owner parsers.

    Preserves explicit hostnames (including `github.com`) from host-qualified selectors
    and inferred remote URLs so an enterprise `GH_HOST` can never hijack queries.
    """
    from garden.core.git_utils import list_remotes
    from garden.control.issues import parse_github_owner_repo, parse_repo_identity

    if gh_repo:
        raw = gh_repo.strip()
        ident = parse_repo_identity(raw)
        if ident is None and "://" not in raw and ":" not in raw:
            parts = [p for p in raw.strip("/").split("/") if p]
            if len(parts) == 3:
                ident = parse_repo_identity(f"https://{raw}")
            elif len(parts) == 2:
                parsed = parse_github_owner_repo("/".join(parts))
                if parsed is not None:
                    return None, parsed[0], parsed[1]
        if ident is not None:
            parts = ident.split("/")
            if len(parts) == 3:
                return parts[0], parts[1], parts[2]
        return None

    if cwd is not None:
        try:
            origin = list_remotes(cwd).get("origin")
        except Exception:
            origin = None
        ident = parse_repo_identity(origin)
        if ident is not None:
            parts = ident.split("/")
            if len(parts) == 3:
                return parts[0], parts[1], parts[2]
    return None


def comments_need_author_type_enrichment(
    raw_comments: list[Any],
    *,
    trusted_bots: frozenset[str] = frozenset(),
) -> bool:
    """Return True if any comment dict carries an untyped bare `author.login` matching a configured `[bot]` slug.

    Avoids extra GraphQL round-trips when comments are already typed or belong only to
    logins that cannot match any configured GitHub App bot slug.
    """
    bot_app_slugs = {
        b.strip().lower()[:-5]
        for b in trusted_bots
        if b.strip().lower().endswith("[bot]") and len(b.strip()) > 5
    }
    if not bot_app_slugs:
        return False
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        author = item.get("author")
        if not isinstance(author, dict):
            continue
        login = str(author.get("login") or "").strip().lower()
        if not login or login.endswith("[bot]") or login not in bot_app_slugs:
            continue
        if any(key in author for key in ("__typename", "type", "is_bot")):
            continue
        return True
    return False


def _fetch_issue_comments_graphql(
    owner: str,
    repo: str,
    issue_number: int,
    *,
    cwd: Path | None = None,
    hostname: str | None = None,
    gh_runner: Any | None = None,
) -> list[dict[str, Any]] | None:
    """Fetch paginated Issue/PR comments with exact `author.__typename` via GraphQL."""
    all_nodes: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(20):
        gh_args = [
            "api",
            "graphql",
            "-f",
            f"query={_ISSUE_COMMENTS_GRAPHQL_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"repo={repo}",
            "-F",
            f"number={issue_number}",
        ]
        if hostname:
            gh_args.extend(["--hostname", hostname])
        if cursor:
            gh_args.extend(["-f", f"after={cursor}"])
        try:
            if gh_runner is not None:
                proc = gh_runner(gh_args, cwd=cwd, timeout=15)
            else:
                proc = subprocess.run(
                    ["gh", *gh_args],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or payload.get("errors"):
            return None
        item = (
            (payload.get("data") or {}).get("repository") or {}
        ).get("issueOrPullRequest")
        if not isinstance(item, dict):
            return None
        conn = item.get("comments")
        if not isinstance(conn, dict):
            return None
        nodes = conn.get("nodes")
        if not isinstance(nodes, list):
            return None
        all_nodes.extend(n for n in nodes if isinstance(n, dict))
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return all_nodes
        cursor = page_info.get("endCursor")
        if not cursor:
            return None
    return None


def _fetch_github_issue_comments_checked(
    issue_number: int,
    *,
    cwd: Path | None = None,
    gh_repo: str | None = None,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_MARKER_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
) -> list[str] | None:
    """Fetch trusted marker comment bodies from a GitHub Issue or PR; returns None on lookup failure."""
    target = _resolve_github_target(cwd, gh_repo)
    if target is not None:
        hostname, owner, repo = target
        raw_comments = _fetch_issue_comments_graphql(
            owner, repo, issue_number, cwd=cwd, hostname=hostname
        )
        if raw_comments is None:
            return None
        return filter_trusted_marker_comments(
            raw_comments,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )

    try:
        proc = subprocess.run(
            _with_repo(["gh", "issue", "view", str(issue_number), "--json", "comments"], gh_repo),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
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
    return filter_trusted_marker_comments(
        raw_comments,
        trusted_bots=trusted_bots,
        trusted_reviewers=trusted_reviewers,
    )


def fetch_github_issue_comments(
    issue_number: int,
    *,
    cwd: Path | None = None,
    gh_repo: str | None = None,
    trusted_bots: frozenset[str] = DEFAULT_TRUSTED_MARKER_BOTS,
    trusted_reviewers: frozenset[str] = frozenset(),
) -> list[str]:
    """Fetch trusted marker comment bodies from a GitHub Issue or PR using `gh issue view`."""
    return (
        _fetch_github_issue_comments_checked(
            issue_number,
            cwd=cwd,
            gh_repo=gh_repo,
            trusted_bots=trusted_bots,
            trusted_reviewers=trusted_reviewers,
        )
        or []
    )


def format_report(run_dir: Path, fmt: str = "md") -> str:
    data = load_run_data(run_dir)
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    summary_path = run_dir / "summary.md"
    if summary_path.is_file():
        return summary_path.read_text(encoding="utf-8")
    return render_summary_markdown(data)


def label_transition_for(run_data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (labels_to_add, labels_to_remove) for a run's final state."""
    kind = resolve_report_kind(run_data)
    target_label = KIND_TO_LABEL.get(kind)
    add = [target_label] if target_label else []
    remove = [lbl for lbl in MANAGED_LABELS if lbl not in add]
    return add, remove


def _with_repo(args: list[str], gh_repo: str | None) -> list[str]:
    """Pin a `gh issue`/`gh label` command to `gh_repo` when it is known."""
    return [*args, "-R", gh_repo] if gh_repo else list(args)


def _ensure_managed_label(
    lbl: str, *, cwd: Path | None = None, gh_repo: str | None = None
) -> None:
    """Create a managed label with default styling if missing, preserving existing definitions."""
    color, desc = MANAGED_LABEL_SPECS.get(lbl, ("ededed", "Managed by Software Garden"))
    subprocess.run(
        _with_repo(
            ["gh", "label", "create", lbl, "--color", color, "--description", desc],
            gh_repo,
        ),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _fetch_attached_labels(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> set[str] | None:
    view_proc = subprocess.run(
        _with_repo(["gh", "issue", "view", str(issue_number), "--json", "labels"], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if view_proc.returncode != 0:
        return None
    try:
        parsed = json.loads(view_proc.stdout)
    except json.JSONDecodeError:
        return None
    return {
        str(item.get("name"))
        for item in (parsed.get("labels") or [])
        if isinstance(item, dict) and item.get("name")
    }


def mark_github_running(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> dict[str, Any]:
    """Attach `garden:running` to a GitHub Issue or PR when a Garden run starts."""
    if issue_number <= 0:
        raise ValueError("issue_number must be a positive integer")
    lbl = "garden:running"
    _ensure_managed_label(lbl, cwd=cwd, gh_repo=gh_repo)
    add_proc = subprocess.run(
        _with_repo(["gh", "issue", "edit", str(issue_number), "--add-label", lbl], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if add_proc.returncode != 0:
        return {
            "issue": issue_number,
            "added_labels": [],
            "label_warning": add_proc.stderr.strip() or "add-label failed",
        }
    # Running replaces what the Issue was waiting for.
    current = _fetch_attached_labels(issue_number, cwd=cwd, gh_repo=gh_repo)
    warning = "could not read labels" if current is None else None
    stale = set(ISSUE_WAIT_LABELS) & (current or set())
    if stale:
        rem_proc = subprocess.run(
            _with_repo(["gh", *label_edit_args(issue_number, [], sorted(stale))], gh_repo),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if rem_proc.returncode != 0:
            warning = rem_proc.stderr.strip() or "remove-label failed"
    return {"issue": issue_number, "added_labels": [lbl], "label_warning": warning}


def mark_github_pr_open(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> dict[str, Any]:
    """Replace `garden:running` with `garden:pr-open` after this launch handed over its PR."""
    result: dict[str, Any] = {"issue": issue_number, "added_labels": [], "label_warning": None}
    current = _fetch_attached_labels(issue_number, cwd=cwd, gh_repo=gh_repo)
    if current is None:
        return result | {"label_warning": "could not read labels"}
    add, remove = issue_label_change(
        current, PR_OPEN_LABEL, managed=(RUNNING_LABEL, *ISSUE_WAIT_LABELS)
    )
    if not add and not remove:
        return result
    for lbl in add:
        _ensure_managed_label(lbl, cwd=cwd, gh_repo=gh_repo)
    proc = subprocess.run(
        _with_repo(["gh", *label_edit_args(issue_number, add, remove)], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return result | {"label_warning": proc.stderr.strip() or "label edit failed"}
    return result | {"added_labels": add}


def running_left_by_own_launch(comments: list[str], *, hub_id: str, labeled_at: float) -> bool:
    """True when `garden:running` was put on while a claim of `hub_id` was open.

    Only then is it known to be a leftover of this Control Plane, and not another worker's
    or a person's. The caller first checks that no claim of another owner is active.
    """
    windows: list[tuple[float, float]] = []
    open_claims: dict[tuple[str, str | None], tuple[float, float]] = {}
    for body in comments:
        for marker in parse_claim_markers(body):
            owner = _claim_owner_key(marker)
            raw_ts = marker.get("ts", "").strip()
            if owner is None or owner[0] != hub_id or not raw_ts.isdigit():
                continue
            if marker.get("status", "active").strip() == "released":
                started = open_claims.pop(owner, None)
                if started is not None:
                    windows.append((started[0], float(raw_ts)))
            else:
                raw_exp = marker.get("expires", "").strip()
                end = int(raw_exp) if raw_exp.isdigit() else int(raw_ts) + DEFAULT_CLAIM_TTL_SEC
                open_claims[owner] = (float(raw_ts), float(end))
    windows.extend(open_claims.values())
    return any(start <= labeled_at <= end for start, end in windows)


def apply_needs_human_label(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> dict[str, Any]:
    """Attach `garden:needs-human` to an Issue that cannot be started."""
    lbl = "garden:needs-human"
    _ensure_managed_label(lbl, cwd=cwd, gh_repo=gh_repo)
    proc = subprocess.run(
        _with_repo(["gh", "issue", "edit", str(issue_number), "--add-label", lbl], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return {"issue": issue_number, "added_labels": [lbl], "label_warning": None}
    return {
        "issue": issue_number,
        "added_labels": [],
        "label_warning": proc.stderr.strip() or "add-label failed",
    }


def clear_github_running(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> dict[str, Any]:
    """Remove `garden:running` if attached (used when post_github_report is skipped)."""
    if issue_number <= 0:
        raise ValueError("issue_number must be a positive integer")
    lbl = "garden:running"
    existing = _fetch_attached_labels(issue_number, cwd=cwd, gh_repo=gh_repo)
    if existing is not None and lbl not in existing:
        return {"issue": issue_number, "removed_labels": [], "label_warning": None}
    rem_proc = subprocess.run(
        _with_repo(["gh", "issue", "edit", str(issue_number), "--remove-label", lbl], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if rem_proc.returncode == 0:
        return {"issue": issue_number, "removed_labels": [lbl], "label_warning": None}
    return {
        "issue": issue_number,
        "removed_labels": [],
        "label_warning": rem_proc.stderr.strip() or "remove-label failed",
    }


# Why a run stopped for a person, for Issue runs and PR care. The record holds only numbers,
# identifiers and fixed sentences: no agent output, check output, prompt or environment value.
DIAGNOSTICS_FILENAME = "diagnostics.json"
MAX_DIAGNOSTICS_BYTES = 16 * 1024
_MAX_ITEM_CHARS = 200
_MAX_ITEMS = 20
# Failure classes that are read off the wording of the output, not seen directly.
_INFERRED_FAILURES = frozenset({"auth_error", "service_overloaded", "rate_limit"})
# Stops before an agent step could write its record.
_AGENT_START_REASONS = frozenset(
    {"duration_limit_exceeded", "harness_requirements_missing", "flow_skill_unavailable"}
)
_NEXT_CHECKS: dict[str, str] = {
    "timeout": "作業が上限時間に収まる大きさかを確かめ、Issue を分けるか `[delegation].max_duration_sec` を見直す。",
    "agent_unavailable": "実行環境にエージェントの CLI があるかを確かめる（`GARDEN_AGENT_NPM_PACKAGES`、`garden doctor`）。",
    "auth_error": "エージェントの認証（例: `CLAUDE_CODE_OAUTH_TOKEN`）の有効期限と登録先を確かめる。",
    "service_overloaded": "提供元の障害情報を確かめてから、ラベルを外してやり直す。",
    "delegation_violation": "違反したパスを確かめ、Issue の範囲かガーデン定義の許可パスを直す。",
    "guard_violation": "違反したパスを確かめ、指摘の範囲かガーデン定義の許可パスを直す。",
    "local_check_failed": "失敗したチェックを手元で実行し、PR に修正を push する。",
    "unresolved_merge_conflicts": "PR のブランチで競合を手で解消して push する。",
    "duration_limit_exceeded": "`[delegation].max_duration_sec` と作業の大きさを見直す。",
    "spec_not_approved": "対象の仕様が承認ブランチで承認済みかを確かめる。",
    "needs_spec_decision": "問いに答え、必要なら仕様を更新して承認する。",
    "issue_criteria_missing": "Issue 本文に受け入れ条件の箇条書きを足す。",
    "max_rounds_exceeded": "残った CI の失敗とレビュー指摘を読み、手で直すか Issue を見直す。",
    "max_wait_sec_exceeded": "終わっていない CI やレビューの状態を確かめる。",
    "awaiting_review_thread_resolution": "対応済みのレビュースレッドを確かめて解決する。",
    "review_required": "PR をレビューする。",
    "pr_is_draft": "PR を Ready for review にする。",
    "cross_repository_pr_disallowed": "フォークからの PR は自動で直さないため、手で対応する。",
    "pr_sandbox_unavailable": "実行環境のサンドボックス（bwrap、`--sandbox-cmd`）を確かめる。",
}
_DEFAULT_NEXT_CHECK = "実行ログで、停止した工程の直前の出力を確かめる。"


@dataclass(frozen=True)
class AgentStop:
    """The agent attempt that a run stopped on."""

    agent: str
    adapter: str
    attempt_dir: Path
    failure: str | None = None  # `classify_agent_fallback_reason`
    changed_files: int | None = None


def safe_item(value: object) -> str:
    """One line that cannot open a code span or an HTML marker in a comment."""
    text = " ".join(redact_text(str(value)).split())
    text = text.replace("`", "'").replace("<", "‹").replace(">", "›")
    return text if len(text) <= _MAX_ITEM_CHARS else f"{text[: _MAX_ITEM_CHARS - 1]}…"


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(read_regular_file_bytes(path).decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_process_facts(attempt_dir: Path) -> dict[str, Any] | None:
    raw = _read_json_object(attempt_dir / PROCESS_FACTS_FILENAME)
    if raw is None:
        return None
    numbers = ("limit_sec", "elapsed_sec", "stdout_bytes", "stderr_bytes")
    if not all(is_finite_number(raw.get(key)) for key in numbers):
        return None
    facts: dict[str, Any] = {key: raw[key] for key in numbers}
    for key in ("started", "timed_out", "response_file"):
        facts[key] = raw.get(key) is True
    facts["exit_code"] = raw["exit_code"] if is_strict_int(raw.get("exit_code")) else None
    return facts


def build_diagnosis(
    *,
    source: str,
    run_id: str | None,
    stage: str,
    reason: str,
    agent: AgentStop | None = None,
    fallbacks: Iterable[tuple[str, str]] = (),
    retries_used: int | None = None,
    rounds_used: int | None = None,
    unrun_checks: Sequence[str] | None = None,
) -> dict[str, Any]:
    """`unrun_checks=None` means the run stopped before it knew which checks it had to run."""
    observed: list[str] = []
    inferred: list[str] = []
    unknown: list[str] = []
    cause: str | None = None
    facts = None if agent is None else _read_process_facts(agent.attempt_dir)

    if agent is not None:
        observed.append(f"エージェント: {safe_item(agent.agent)}（種別 {safe_item(agent.adapter)}）")
        if facts is None:
            unknown.append("エージェントのプロセスの記録を取得できず、終了状態と経過時間は不明。")
    if facts is not None:
        observed.append(
            f"上限 {facts['limit_sec']:.0f} 秒に対して経過 {facts['elapsed_sec']:.1f} 秒"
        )
        if not facts["started"]:
            cause = "agent_unavailable"
            observed.append("終了状態: エージェントのプロセスを起動できなかった")
        elif facts["timed_out"]:
            cause = "timeout"
            observed.append("終了状態: 上限時間に達したため強制終了した")
        else:
            observed.append(f"終了状態: 終了コード {facts['exit_code']}")
        observed.append(
            f"応答ファイル: {'あり' if facts['response_file'] else 'なし'} / "
            f"標準出力 {facts['stdout_bytes']} bytes / 標準エラー {facts['stderr_bytes']} bytes"
        )
    if agent is not None and agent.changed_files is not None:
        observed.append(f"停止時点で変更されていたファイル: {agent.changed_files} 件")
    if agent is not None and agent.failure and cause is None:
        cause = agent.failure
        if cause in _INFERRED_FAILURES:
            inferred.append(f"出力の文言から、原因は {cause} と推定")

    if cause == "timeout" and facts is not None:
        unknown.append("何の処理で止まったかは不明。")
        if facts["stdout_bytes"] or facts["stderr_bytes"]:
            unknown.append(
                "途中出力はあったが、内容は通知と Artifact に含めないため、ここからは分からない。"
            )
        else:
            unknown.append("途中出力は取得できなかった（0 bytes）。")
    if agent is not None:
        unknown.append(
            "エージェントの出力は実行したホストの実行ディレクトリにだけ残り、クラウドではジョブ終了とともに失われる。"
        )

    if retries_used is not None:
        observed.append(f"再試行: {retries_used} 回")
    if rounds_used is not None:
        observed.append(f"自動修正ラウンド: {rounds_used} 回")
    attempts = [f"{safe_item(name)}（{safe_item(why)}）" for name, why in fallbacks][:_MAX_ITEMS]
    if agent is not None:
        observed.append(f"代わりのエージェントに切り替えた試行: {', '.join(attempts) or 'なし'}")
    skipped = None if unrun_checks is None else [safe_item(c) for c in unrun_checks][:_MAX_ITEMS]
    if skipped is None:
        unknown.append("後続チェックの一覧を確定できず、未実行のチェックは不明。")
    else:
        observed.append(f"未実行の後続チェック: {', '.join(skipped) or 'なし'}")

    code = reason.split(":", 1)[0]
    return {
        "schema_version": 1,
        "source": source,
        "run_id": run_id,
        "stage": safe_item(stage),
        "reason": safe_item(reason),
        "cause": None if cause is None else safe_item(cause),
        "agent": None
        if agent is None
        else {
            "agent": safe_item(agent.agent),
            "adapter": safe_item(agent.adapter),
            "changed_files": agent.changed_files,
            "process": facts,
        },
        "retries_used": retries_used,
        "rounds_used": rounds_used,
        "fallback_attempts": attempts,
        "unrun_checks": skipped,
        "observed": observed,
        "inferred": inferred,
        "unknown": unknown,
        "next_checks": [
            _NEXT_CHECKS.get(cause or "") or _NEXT_CHECKS.get(code) or _DEFAULT_NEXT_CHECK,
            "対応したら `garden:needs-human` を外す（付いている間は自動で再開しない）。",
        ],
        "log_url": detect_workflow_run_url(),
    }


def write_diagnostics(run_dir: Path, diagnosis: dict[str, Any]) -> bool:
    """Save the record, 0600 and at most `MAX_DIAGNOSTICS_BYTES`. Never raises."""

    def encode(data: dict[str, Any]) -> bytes:
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    try:
        payload = encode(diagnosis)
        if len(payload) > MAX_DIAGNOSTICS_BYTES:
            keep = ("schema_version", "source", "run_id", "stage", "reason", "cause")
            payload = encode({**{key: diagnosis.get(key) for key in keep}, "truncated": True})
        run_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_private_bytes(
            ensure_no_symlink_subpath(run_dir, DIAGNOSTICS_FILENAME), payload
        )
    except (OSError, ValueError, TypeError):
        return False
    return True


def render_diagnosis_markdown(diagnosis: dict[str, Any], *, saved: bool) -> list[str]:
    run_id = diagnosis["run_id"]
    cause = diagnosis["cause"]
    log_url = diagnosis["log_url"]
    if run_id is None:
        record = f"なし（[実行ログ]({log_url})）" if log_url else "なし"
    elif not saved:
        record = "保存できませんでした（この通知の内容が残る記録です）"
        record += f"。[実行ログ]({log_url})" if log_url else ""
    else:
        record = f"`runs/{run_id}/{DIAGNOSTICS_FILENAME}`" + (
            f"（[この実行の Artifact]({log_url})、保持 30 日）"
            if log_url
            else "（実行したホスト上。Artifact はありません）"
        )
    lines = [
        "#### 停止の診断",
        f"- **停止した工程**: `{diagnosis['stage']}`",
        f"- **構造化された理由**: `{diagnosis['reason']}`" + (f"（原因: `{cause}`）" if cause else ""),
        f"- **実行 ID**: {f'`{run_id}`' if run_id else 'なし（実行を始めていない）'}",
        f"- **診断記録**: {record}",
    ]
    for title, key in (
        ("観測した事実", "observed"),
        ("推定", "inferred"),
        ("不明な情報", "unknown"),
        ("次に確認すること", "next_checks"),
    ):
        lines.extend(["", f"**{title}**", *(f"- {item}" for item in diagnosis[key] or ["なし"])])
    return lines


def _diagnose_issue_run(
    run_dir: Path, data: dict[str, Any], planned_checks: Sequence[str] | None
) -> dict[str, Any]:
    """Diagnose a stopped run from what the engine left in its run directory."""
    records: list[tuple[Path, dict[str, Any]]] = []
    for rel in data.get("steps") or []:
        path = ensure_no_symlink_subpath(run_dir, str(rel))
        record = _read_json_object(path)
        if record is not None:
            records.append((path.parent, record))
    step_dir, last = records[-1] if records else (run_dir, {})
    reason = str(
        (data.get("escalation") or {}).get("reason")
        or f"verdict_{str(data.get('verdict')).lower()}"
    )
    stage = str(last.get("step_id") or "preflight")
    agent: AgentStop | None = None
    attempts: list[dict[str, Any]] = []
    if reason in _AGENT_START_REASONS:
        stage = "agent_start" if records else "preflight"
    elif last.get("type") == "agent":
        attempts = list(last.get("fallback_attempts") or [])
        name = str(last.get("agent"))
        adapter = str(last.get("adapter"))
        attempt_dir = step_dir / f"fallback-{len(attempts):02d}-{name}" if attempts else step_dir
        agent = AgentStop(
            agent=name,
            adapter=adapter,
            attempt_dir=attempt_dir,
            failure=classify_agent_fallback_reason(
                adapter=adapter,
                response=AgentResponse(
                    outcome=str(last.get("outcome")), summary=str(last.get("summary") or "")
                ),
                exit_code=last.get("exit_code"),
                step_dir=attempt_dir,
            ),
            changed_files=len(last.get("changed_files") or []),
        )
    ran = {record.get("check") for _, record in records if record.get("type") == "check"}
    return build_diagnosis(
        source="issue",
        run_id=str(data.get("run_id")),
        stage=stage,
        reason=reason,
        agent=agent,
        fallbacks=[(str(a.get("agent")), str(a.get("fallback_reason"))) for a in attempts],
        retries_used=data.get("retries_used"),
        unrun_checks=None
        if planned_checks is None
        else [name for name in planned_checks if name not in ran],
    )


def _attach_issue_diagnosis(
    run_dir: Path, data: dict[str, Any], body: str, planned_checks: Sequence[str] | None
) -> str:
    """Add the diagnosis to the comment and to the uploaded files. Never stops the notice."""
    try:
        diagnosis = _diagnose_issue_run(run_dir, data, planned_checks)
        saved = write_diagnostics(run_dir, diagnosis)
        section = render_diagnosis_markdown(diagnosis, saved=saved)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return (
            f"{body}\n#### 停止の診断\n"
            f"- **実行 ID**: `{safe_item(data.get('run_id'))}`\n"
            "- 診断情報を取得できませんでした。停止した工程は不明です。実行ログを確認してください。\n"
        )
    body = redact_text(body + "\n" + "\n".join(section) + "\n")
    try:
        atomic_write_private_bytes(run_dir / "summary.md", body.encode("utf-8"))
        # run.json is uploaded as well, also where the workflow does not list diagnostics.json.
        run_json = json.dumps(
            redact_value({**data, "diagnosis": diagnosis}), ensure_ascii=False, indent=2
        )
        atomic_write_private_bytes(run_dir / "run.json", (run_json + "\n").encode("utf-8"))
    except (OSError, ValueError):
        pass  # the comment below still carries the diagnosis
    return body


def post_github_report(
    run_dir: Path,
    issue_number: int,
    *,
    cwd: Path | None = None,
    gh_repo: str | None = None,
    planned_checks: Sequence[str] | None = None,
) -> dict[str, Any]:
    data = load_run_data(run_dir)
    body = format_report(run_dir, fmt="md")
    add_labels, remove_labels = label_transition_for(data)
    if "garden:needs-human" in add_labels and "diagnosis" not in data:
        body = _attach_issue_diagnosis(run_dir, data, body, planned_checks)
    body = redact_text(body)

    comment_proc = subprocess.run(
        _with_repo(["gh", "issue", "comment", str(issue_number), "--body", body], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if comment_proc.returncode != 0:
        raise RuntimeError(
            f"gh issue comment failed: {comment_proc.stderr.strip() or comment_proc.stdout.strip()}"
        )

    label_warnings: list[str] = []
    # Create missing managed labels with defaults without overwriting existing definitions
    for lbl in add_labels:
        _ensure_managed_label(lbl, cwd=cwd, gh_repo=gh_repo)

    actually_added: list[str] = []
    add_failed = False
    if add_labels:
        add_args = ["gh", "issue", "edit", str(issue_number)]
        for lbl in add_labels:
            add_args.extend(["--add-label", lbl])
        add_proc = subprocess.run(
            _with_repo(add_args, gh_repo),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode == 0:
            actually_added = list(add_labels)
        else:
            add_failed = True
            label_warnings.append(add_proc.stderr.strip() or "add-label failed")

    # Only remove attached managed labels if adding the target label succeeded
    actually_removed: list[str] = []
    if remove_labels and not add_failed:
        existing_labels = _fetch_attached_labels(issue_number, cwd=cwd, gh_repo=gh_repo)
        to_remove = (
            [lbl for lbl in remove_labels if lbl in existing_labels]
            if existing_labels is not None
            else remove_labels
        )
        if to_remove:
            rem_args = ["gh", "issue", "edit", str(issue_number)]
            for lbl in to_remove:
                rem_args.extend(["--remove-label", lbl])
            rem_proc = subprocess.run(
                _with_repo(rem_args, gh_repo),
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            if rem_proc.returncode == 0:
                actually_removed = to_remove
            else:
                label_warnings.append(rem_proc.stderr.strip() or "remove-label failed")

    label_warning = "; ".join(label_warnings) if label_warnings else None

    return {
        "issue": issue_number,
        "comment_url": comment_proc.stdout.strip(),
        "added_labels": actually_added,
        "removed_labels": actually_removed,
        "label_warning": label_warning,
    }


def notify_tracking_issues(
    run_dir: Path,
    *,
    cwd: Path | None = None,
    gh_repo: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Notify per-spec tracking Issues for harvest or harvest withdrawal per Detailed Design §6.5."""
    data = load_run_data(run_dir)
    decisions = resolve_spec_harvest_decisions(data)

    # Enforce 1 spec = 1 tracking_issue deterministically before any GitHub side effect
    seen_tracking: dict[int, str] = {}
    for spec_id, dec in decisions.items():
        ti = dec["tracking_issue"]
        if ti is not None:
            prev = seen_tracking.get(ti)
            if prev is not None and prev != spec_id:
                raise ValueError(
                    f"duplicate tracking_issue #{ti} referenced by specs '{prev}' and '{spec_id}'"
                )
            seen_tracking[ti] = spec_id

    notifications: list[dict[str, Any]] = []

    for spec_id, dec in decisions.items():
        tracking_issue = dec["tracking_issue"]
        action = dec["action"]
        if tracking_issue is None:
            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": None,
                    "verdict": dec["verdict"],
                    "action": "artifact_only",
                    "reason": "no_tracking_issue",
                }
            )
            continue

        if action == "none":
            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": tracking_issue,
                    "verdict": dec["verdict"],
                    "action": "skipped",
                    "reason": "not_integrated_harvest_run",
                }
            )
            continue

        if action == "harvest":
            body = render_spec_harvest_markdown(data, spec_id, action="harvest")
            if dry_run:
                notifications.append(
                    {
                        "spec_id": spec_id,
                        "tracking_issue": tracking_issue,
                        "verdict": dec["verdict"],
                        "action": "harvest",
                        "dry_run": True,
                        "body": body,
                    }
                )
                continue

            existing_comments = _fetch_github_issue_comments_checked(
                tracking_issue, cwd=cwd, gh_repo=gh_repo
            )
            if existing_comments is None:
                raise RuntimeError(
                    f"gh issue view comments failed for tracking issue #{tracking_issue}; "
                    "refusing to post potential duplicate harvest notification"
                )
            dup_marker = find_spec_harvest_marker(
                existing_comments,
                spec_id=spec_id,
                spec_version=dec["spec_version"],
                spec_blob=dec["blob_sha"],
                commit=dec["commit"],
            )
            if dup_marker is not None:
                notifications.append(
                    {
                        "spec_id": spec_id,
                        "tracking_issue": tracking_issue,
                        "verdict": dec["verdict"],
                        "action": "skipped_duplicate",
                        "marker": dup_marker,
                    }
                )
                continue
            existing_labels = _fetch_attached_labels(
                tracking_issue, cwd=cwd, gh_repo=gh_repo
            )

            comment_proc = subprocess.run(
                _with_repo(
                    ["gh", "issue", "comment", str(tracking_issue), "--body", body],
                    gh_repo,
                ),
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            if comment_proc.returncode != 0:
                raise RuntimeError(
                    f"gh issue comment failed for tracking issue #{tracking_issue}: "
                    f"{comment_proc.stderr.strip() or comment_proc.stdout.strip()}"
                )

            label_warnings: list[str] = []
            _ensure_managed_label("garden:harvest-ready", cwd=cwd, gh_repo=gh_repo)
            add_proc = subprocess.run(
                _with_repo(
                    [
                        "gh",
                        "issue",
                        "edit",
                        str(tracking_issue),
                        "--add-label",
                        "garden:harvest-ready",
                    ],
                    gh_repo,
                ),
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            added: list[str] = []
            removed: list[str] = []
            if add_proc.returncode == 0:
                added.append("garden:harvest-ready")
                rem_candidates = [
                    lbl for lbl in ("garden:needs-human", "garden:running")
                    if existing_labels is None or lbl in existing_labels
                ]
                if rem_candidates:
                    rem_args = ["gh", "issue", "edit", str(tracking_issue)]
                    for lbl in rem_candidates:
                        rem_args.extend(["--remove-label", lbl])
                    rem_proc = subprocess.run(
                        _with_repo(rem_args, gh_repo),
                        cwd=cwd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rem_proc.returncode == 0:
                        removed = rem_candidates
                    else:
                        label_warnings.append(
                            rem_proc.stderr.strip() or "remove-label failed"
                        )
            else:
                label_warnings.append(add_proc.stderr.strip() or "add-label failed")

            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": tracking_issue,
                    "verdict": dec["verdict"],
                    "action": "harvest",
                    "comment_url": comment_proc.stdout.strip(),
                    "added_labels": added,
                    "removed_labels": removed,
                    "label_warning": "; ".join(label_warnings) if label_warnings else None,
                }
            )
            continue

        # action == "withdraw_or_escalate"
        body = render_spec_harvest_markdown(data, spec_id, action="withdraw_or_escalate")
        if dry_run:
            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": tracking_issue,
                    "verdict": dec["verdict"],
                    "action": "withdraw_if_harvest_ready",
                    "dry_run": True,
                    "body": body,
                }
            )
            continue

        existing_labels = _fetch_attached_labels(
            tracking_issue, cwd=cwd, gh_repo=gh_repo
        )
        if existing_labels is None:
            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": tracking_issue,
                    "verdict": dec["verdict"],
                    "action": "skipped",
                    "reason": "label_lookup_failed",
                }
            )
            continue
        if "garden:harvest-ready" not in existing_labels:
            notifications.append(
                {
                    "spec_id": spec_id,
                    "tracking_issue": tracking_issue,
                    "verdict": dec["verdict"],
                    "action": "skipped",
                    "reason": "not_previously_harvested",
                }
            )
            continue

        comment_proc = subprocess.run(
            _with_repo(
                ["gh", "issue", "comment", str(tracking_issue), "--body", body],
                gh_repo,
            ),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if comment_proc.returncode != 0:
            raise RuntimeError(
                f"gh issue comment failed for tracking issue #{tracking_issue}: "
                f"{comment_proc.stderr.strip() or comment_proc.stdout.strip()}"
            )

        label_warnings = []
        added = []
        removed = []
        _ensure_managed_label("garden:needs-human", cwd=cwd, gh_repo=gh_repo)
        add_proc = subprocess.run(
            _with_repo(
                [
                    "gh",
                    "issue",
                    "edit",
                    str(tracking_issue),
                    "--add-label",
                    "garden:needs-human",
                ],
                gh_repo,
            ),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode == 0:
            added.append("garden:needs-human")
        else:
            label_warnings.append(add_proc.stderr.strip() or "add-label failed")

        # Always remove stale garden:harvest-ready when withdrawing harvest
        rem_candidates = [
            lbl for lbl in ("garden:harvest-ready", "garden:running")
            if lbl in existing_labels
        ]
        if rem_candidates:
            rem_args = ["gh", "issue", "edit", str(tracking_issue)]
            for lbl in rem_candidates:
                rem_args.extend(["--remove-label", lbl])
            rem_proc = subprocess.run(
                _with_repo(rem_args, gh_repo),
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            if rem_proc.returncode == 0:
                removed = rem_candidates
            else:
                label_warnings.append(rem_proc.stderr.strip() or "remove-label failed")

        notifications.append(
            {
                "spec_id": spec_id,
                "tracking_issue": tracking_issue,
                "verdict": dec["verdict"],
                "action": "withdrawn",
                "comment_url": comment_proc.stdout.strip(),
                "added_labels": added,
                "removed_labels": removed,
                "label_warning": "; ".join(label_warnings) if label_warnings else None,
            }
        )

    return {
        "run_id": data.get("run_id"),
        "dry_run": dry_run,
        "notifications": notifications,
    }


_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
_GITHUB_HOST_REPO_RE = re.compile(
    r"^(?:https?://|ssh://git@|git@)([^/:]+)[:/]([^/]+/[^/]+?)(?:\.git)?/?$"
)


def commit_status_context(flow_name: str, *, hub_id: str | None = None) -> str:
    """Build a GitHub Commit Status context name (uses explicit hub_id only per §4.2)."""
    clean_flow = (flow_name or "verify").strip() or "verify"
    if isinstance(hub_id, str) and HUB_ID_RE.match(hub_id.strip()):
        return f"garden/{hub_id.strip()}/{clean_flow}"
    return f"garden/{clean_flow}"


def commit_status_state_for_verdict(verdict: str) -> str:
    """Map a Garden verdict to a GitHub Commit Status state (`success|failure|error`)."""
    v = (verdict or "").strip().upper()
    if v == "SATISFIED":
        return "success"
    if v == "UNSATISFIED":
        return "failure"
    return "error"


def _parse_remote_url_for_status(remote_url: str) -> tuple[str, str] | None:
    """Parse `(hostname, 'owner/repo')` from a Git remote URL (always keeping hostname)."""
    raw = (remote_url or "").strip()
    if not raw:
        return None
    m = _GITHUB_HOST_REPO_RE.match(raw)
    if not m:
        return None
    host = m.group(1).strip()
    owner_repo = m.group(2).strip()
    if _HOSTNAME_RE.match(host) and _OWNER_REPO_RE.match(owner_repo):
        return host, owner_repo
    return None


def _parse_gh_repo_for_status(
    gh_repo: str | None,
    *,
    recorded_remote: str | None = None,
    cwd: Path | None = None,
) -> tuple[str | None, str]:
    """Return `(hostname_or_none, 'owner/repo')` for Commit Status API calls.

    Precedence:
    1. Explicit `gh_repo` (`OWNER/REPO` or `HOST/OWNER/REPO`).
    2. `target.remote` recorded in `run.json` (never falls back to `cwd` when present,
       so External runs invoked from a Control Plane repo never post to the hub repo).
    3. `git remote get-url origin` in `cwd` (only when `target.remote` was not recorded).

    For inferred remotes, the parsed hostname (including `github.com`) is preserved so
    `gh api --hostname <host>` cannot be hijacked by an enterprise `GH_HOST` env var.
    """
    if gh_repo and gh_repo.strip():
        raw = gh_repo.strip()
        parts = raw.split("/")
        if len(parts) == 2 and _OWNER_REPO_RE.match(raw):
            return None, raw
        if len(parts) == 3:
            host, owner_repo = parts[0], f"{parts[1]}/{parts[2]}"
            if _HOSTNAME_RE.match(host) and _OWNER_REPO_RE.match(owner_repo):
                return host, owner_repo
        raise ValueError(
            f"invalid repository selector for commit status: {gh_repo!r} (expected OWNER/REPO or HOST/OWNER/REPO)"
        )

    if recorded_remote is not None and recorded_remote.strip():
        parsed = _parse_remote_url_for_status(recorded_remote)
        if parsed is not None:
            return parsed
        raise ValueError(
            f"could not resolve target repository from run.json target.remote ({recorded_remote!r}); "
            "pass --repo OWNER/REPO"
        )

    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        parsed = _parse_remote_url_for_status(proc.stdout.strip())
        if parsed is not None:
            return parsed
    raise ValueError(
        "could not resolve target repository for commit status; pass --repo OWNER/REPO"
    )


def post_github_commit_status(
    run_dir: Path,
    *,
    gh_repo: str | None = None,
    target_url: str | None = None,
    cwd: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Post a GitHub Commit Status for a run's target commit (External & In-repo modes, §4.2)."""
    data = load_run_data(run_dir)
    target_info = data.get("target") or {}
    commit_sha = str(target_info.get("commit") or "").strip()
    if not _COMMIT_SHA_RE.match(commit_sha):
        raise ValueError(
            f"run.json target.commit must be a 40-char hex SHA for commit status, got {commit_sha!r}"
        )

    flow_name = str(data.get("flow") or "verify")
    hub_id = _extract_explicit_hub_id(data)
    verdict = str(data.get("verdict") or "INCONCLUSIVE")
    state = commit_status_state_for_verdict(verdict)
    context = commit_status_context(flow_name, hub_id=hub_id)

    kind = resolve_report_kind(data)
    verdict_detail = {
        "SATISFIED": kind,
        "UNSATISFIED": "check failed",
        "NEEDS_HUMAN": "human decision required",
        "INCONCLUSIVE": "environment or evidence incomplete",
        "ABORTED": "aborted",
    }.get(verdict.strip().upper(), kind)
    desc_raw = f"Garden {verdict} ({verdict_detail}) — run {data.get('run_id', '')}".strip()
    description = desc_raw[:140]

    effective_url = target_url if target_url is not None else data.get("artifacts_url")
    if isinstance(effective_url, str):
        effective_url = effective_url.strip() or None
    else:
        effective_url = None

    effective_cwd = cwd
    if effective_cwd is None:
        raw_tpath = target_info.get("path")
        if isinstance(raw_tpath, str) and raw_tpath.strip() and Path(raw_tpath).is_dir():
            effective_cwd = Path(raw_tpath)

    recorded_remote = target_info.get("remote")
    hostname, owner_repo = _parse_gh_repo_for_status(
        gh_repo,
        recorded_remote=recorded_remote if isinstance(recorded_remote, str) else None,
        cwd=effective_cwd,
    )
    endpoint = f"repos/{owner_repo}/statuses/{commit_sha}"
    payload: dict[str, Any] = {
        "run_id": data.get("run_id"),
        "repository": f"{hostname}/{owner_repo}" if hostname else owner_repo,
        "commit": commit_sha,
        "state": state,
        "context": context,
        "description": description,
        "target_url": effective_url,
        "hub_id": hub_id,
        "dry_run": dry_run,
        "posted": False,
    }
    if dry_run:
        return payload

    cmd = ["gh", "api", "--method", "POST"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.extend(
        [
            endpoint,
            "-f",
            f"state={state}",
            "-f",
            f"context={context}",
            "-f",
            f"description={description}",
        ]
    )
    if effective_url:
        cmd.extend(["-f", f"target_url={effective_url}"])

    proc = subprocess.run(
        cmd,
        cwd=effective_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh api {endpoint} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    payload["posted"] = True
    try:
        resp = json.loads(proc.stdout)
        if isinstance(resp, dict) and resp.get("url"):
            payload["status_url"] = resp["url"]
    except json.JSONDecodeError:
        pass
    return payload
