"""Report generation, HTML marker parsing, and GitHub Issue/PR comment & label transitions."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from garden.artifacts import render_summary_markdown, resolve_report_kind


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
}
MARKER_RE = re.compile(r"<!--\s*garden:v1\s+([^>]+?)\s*-->")
KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")


def parse_garden_markers(text: str) -> list[dict[str, str]]:
    """Extract all `<!-- garden:v1 key=value ... -->` markers from comment text."""
    markers: list[dict[str, str]] = []
    for match in MARKER_RE.finditer(text):
        pairs = dict(KV_RE.findall(match.group(1)))
        if pairs:
            markers.append(pairs)
    return markers


def find_satisfied_marker(
    comments: list[str], idempotency_key: str
) -> dict[str, str] | None:
    """Return the most recent SATISFIED marker matching idempotency_key, if any."""
    for body in reversed(comments):
        for marker in reversed(parse_garden_markers(body)):
            if (
                marker.get("idempotency_key") == idempotency_key
                and marker.get("verdict") == "SATISFIED"
            ):
                return marker
    return None


def fetch_github_issue_comments(
    issue_number: int, *, cwd: Path | None = None
) -> list[str]:
    """Fetch comment bodies from a GitHub Issue or PR using `gh issue view`."""
    proc = subprocess.run(
        ["gh", "issue", "view", str(issue_number), "--json", "comments"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    raw_comments = data.get("comments") if isinstance(data, dict) else []
    if not isinstance(raw_comments, list):
        return []
    return [
        str(item.get("body") or "")
        for item in raw_comments
        if isinstance(item, dict)
    ]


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
