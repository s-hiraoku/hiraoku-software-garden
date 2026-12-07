"""Report generation, HTML marker parsing, and GitHub Issue/PR comment & label transitions."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from garden.artifacts import (
    render_spec_harvest_markdown,
    render_summary_markdown,
    resolve_report_kind,
    resolve_spec_harvest_decisions,
)


KIND_TO_LABEL = {
    "harvest": "garden:harvest-ready",
    "spec_question": "garden:needs-human",
    "escalation": "garden:needs-human",
}
MANAGED_LABELS = ("garden:running", "garden:needs-human", "garden:harvest-ready")
MANAGED_LABEL_SPECS: dict[str, tuple[str, str]] = {
    "garden:harvest-ready": ("0e8a16", "Software Garden verified all approved criteria"),
    "garden:pr-ready": ("0e8a16", "Software Garden PR is green and ready for human merge"),
    "garden:needs-human": ("d93f0b", "Software Garden requires human review or decision"),
    "garden:running": ("1d76db", "Software Garden verification is in progress"),
    "garden:work": ("5319e7", "Software Garden split work item tied to approved spec criteria"),
}
MARKER_RE = re.compile(r"<!--\s*garden:v1\s+([^>]+?)\s*-->")
CLAIM_MARKER_RE = re.compile(r"<!--\s*garden:claim\s+v1\s+([^>]+?)\s*-->")
HUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")


def parse_garden_markers(text: str) -> list[dict[str, str]]:
    """Extract all `<!-- garden:v1 key=value ... -->` markers from comment text."""
    markers: list[dict[str, str]] = []
    for match in MARKER_RE.finditer(text):
        pairs = dict(KV_RE.findall(match.group(1)))
        if pairs:
            markers.append(pairs)
    return markers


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
) -> str:
    """Render a Control Plane ownership claim marker for §4.3 multi-plane safety."""
    if not isinstance(hub_id, str) or not HUB_ID_RE.match(hub_id):
        raise ValueError(f"invalid hub_id for claim marker: {hub_id!r}")
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError(f"invalid issue_number for claim marker: {issue_number!r}")
    if status not in ("active", "released"):
        raise ValueError(f"invalid claim status: {status!r}")
    return f"<!-- garden:claim v1 hub={hub_id} issue={issue_number} status={status} -->"


def find_foreign_active_claim(
    comments: list[str], *, own_hub_id: str | None
) -> str | None:
    """Return another Control Plane's `hub_id` if the latest claim marker belongs to a foreign plane."""
    for body in reversed(comments):
        for marker in reversed(parse_claim_markers(body)):
            claim_hub = marker.get("hub", "").strip()
            if not claim_hub or not HUB_ID_RE.match(claim_hub):
                continue
            if marker.get("status", "active") == "released":
                return None
            if claim_hub != own_hub_id:
                return claim_hub
            return None
    return None


def post_github_claim_marker(
    issue_number: int,
    *,
    hub_id: str,
    cwd: Path | None = None,
    gh_repo: str | None = None,
) -> str:
    """Post a lightweight ownership claim comment so concurrent planes automatically yield (§4.3)."""
    marker = render_claim_marker(hub_id=hub_id, issue_number=issue_number, status="active")
    body = (
        f"{marker}\n"
        f"[Garden] コントロールプレーン `{hub_id}` が Issue #{issue_number} の作業に着手します。\n"
    )
    proc = subprocess.run(
        _with_repo(["gh", "issue", "comment", str(issue_number), "--body", body], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh issue comment (claim) failed for #{issue_number}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def find_satisfied_marker(
    comments: list[str],
    idempotency_key: str,
    *,
    hub_id: str | None = None,
) -> dict[str, str] | None:
    """Return the most recent SATISFIED marker matching idempotency_key and hub_id, if any."""
    for body in reversed(comments):
        for marker in reversed(parse_garden_markers(body)):
            if (
                marker.get("idempotency_key") == idempotency_key
                and marker.get("verdict") == "SATISFIED"
                and marker.get("hub") == hub_id
            ):
                return marker
    return None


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


def _fetch_github_issue_comments_checked(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> list[str] | None:
    """Fetch comment bodies from a GitHub Issue or PR; returns None on lookup failure."""
    proc = subprocess.run(
        _with_repo(["gh", "issue", "view", str(issue_number), "--json", "comments"], gh_repo),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    raw_comments = data.get("comments") if isinstance(data, dict) else None
    if not isinstance(raw_comments, list):
        return None
    return [
        str(item.get("body") or "")
        for item in raw_comments
        if isinstance(item, dict)
    ]


def fetch_github_issue_comments(
    issue_number: int, *, cwd: Path | None = None, gh_repo: str | None = None
) -> list[str]:
    """Fetch comment bodies from a GitHub Issue or PR using `gh issue view`."""
    return _fetch_github_issue_comments_checked(issue_number, cwd=cwd, gh_repo=gh_repo) or []


def load_run_data(run_dir: Path) -> dict[str, Any]:
    run_json = run_dir / "run.json"
    if not run_json.is_file():
        raise ValueError(f"{run_json}: run.json not found")
    data = json.loads(run_json.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"{run_json}: invalid run.json schema")
    return data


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
    if add_proc.returncode == 0:
        return {"issue": issue_number, "added_labels": [lbl], "label_warning": None}
    return {
        "issue": issue_number,
        "added_labels": [],
        "label_warning": add_proc.stderr.strip() or "add-label failed",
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


def post_github_report(
    run_dir: Path,
    issue_number: int,
    *,
    cwd: Path | None = None,
    gh_repo: str | None = None,
) -> dict[str, Any]:
    data = load_run_data(run_dir)
    body = format_report(run_dir, fmt="md")
    add_labels, remove_labels = label_transition_for(data)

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
