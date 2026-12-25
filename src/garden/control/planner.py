"""GitHub Issue materialization for validated work plans (Adapter layer; re-exports plan_core)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from garden.core.plan_core import (
    WORK_KEY_RE,
    WORK_KV_RE,
    WORK_LABEL,
    WORK_MARKER_RE,
    PlanApplyError,
    PlanValidationError,
    WorkItemPlan,
    WorkPlan,
    _md_table_cell,
    compute_replan_scope,
    parse_work_marker,
    render_plan_summary_markdown,
    render_work_issue_body,
    render_work_marker,
    validate_work_plan,
)
from garden.control.report import _ensure_managed_label, _with_repo


def _parse_created_issue_number(url_or_stdout: str) -> int:
    match = re.search(r"/issues/(\d+)\b", url_or_stdout)
    if not match:
        raise RuntimeError(
            f"could not parse created GitHub issue number from: {url_or_stdout.strip()!r}"
        )
    return int(match.group(1))


def _list_existing_work_issues(
    *,
    spec_id: str,
    spec_version: int,
    cwd: Path | None = None,
    gh_repo: str | None = None,
) -> dict[str, tuple[int, str, str]]:
    """Lookup existing `garden:work` Issues matching `(spec_id, spec_version)` keyed by `key`.

    Returns `{key: (issue_number, url, body)}`. Picks the lowest issue number if duplicates exist.
    Fails closed (raises `PlanApplyError`) if `gh issue list` fails or returns invalid JSON.
    """
    proc = subprocess.run(
        _with_repo(
            [
                "gh",
                "issue",
                "list",
                "--label",
                WORK_LABEL,
                "--state",
                "all",
                "--limit",
                "200",
                "--json",
                "number,url,body",
            ],
            gh_repo,
        ),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PlanApplyError(
            f"gh issue list failed while checking existing {WORK_LABEL} issues: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        raw_list = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise PlanApplyError(
            f"invalid JSON from gh issue list while checking {WORK_LABEL} issues: {error}"
        ) from error
    if not isinstance(raw_list, list):
        raise PlanApplyError("gh issue list returned non-list JSON")

    found: dict[str, tuple[int, str, str]] = {}
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        num = entry.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        body = str(entry.get("body") or "")
        marker = parse_work_marker(body)
        if marker is None:
            continue
        if marker.get("spec_id") != spec_id or marker.get("spec_version") != spec_version:
            continue
        key = marker.get("key")
        if not isinstance(key, str) or not key:
            continue
        url = str(entry.get("url") or "")
        prev = found.get(key)
        if prev is None or num < prev[0]:
            found[key] = (num, url, body)
    return found


def materialize_work_plan(
    plan: WorkPlan,
    *,
    tracking_issue: int | None,
    delegation_mode: str,
    dry_run: bool = True,
    previous_plan: WorkPlan | None = None,
    previous_order: tuple[str, ...] | list[str] | None = None,
    cwd: Path | None = None,
    gh_repo: str | None = None,
) -> dict[str, Any]:
    """Create/update `garden:work` Issues and post plan summary to `tracking_issue` (§4.5 step 4).

    - When `dry_run=True`, performs zero GitHub API calls and returns planned preview + Markdown.
    - When `dry_run=False` and `delegation_mode == "observe_only"`, creates no `garden:work` Issues
      and only posts the plan summary comment to `tracking_issue` when specified (§4.5 step 4).
    - When `dry_run=False` and `delegation_mode != "observe_only"`, idempotently reuses/updates
      existing `garden:work` Issues matching `(spec_id, spec_version, key)` and creates missing ones
      in topological order before posting the summary comment to `tracking_issue`.
    """
    by_key = plan.items_by_key()

    if dry_run or (delegation_mode == "observe_only" and tracking_issue is None):
        planned = [
            {
                "key": key,
                "title": by_key[key].title,
                "criteria": list(by_key[key].criteria),
                "depends_on": list(by_key[key].depends_on),
                "body": render_work_issue_body(
                    plan, by_key[key], tracking_issue=tracking_issue
                ),
            }
            for key in plan.order
        ]
        summary_md = render_plan_summary_markdown(
            plan, previous_plan=previous_plan, previous_order=previous_order
        )
        return {
            "executed": False,
            "mode": delegation_mode,
            "tracking_issue": tracking_issue,
            "planned_issues": planned,
            "created_issues": {},
            "reused_issues": {},
            "updated_issues": {},
            "summary_markdown": summary_md,
        }

    if delegation_mode == "observe_only":
        planned = [
            {
                "key": key,
                "title": by_key[key].title,
                "criteria": list(by_key[key].criteria),
                "depends_on": list(by_key[key].depends_on),
                "body": render_work_issue_body(
                    plan, by_key[key], tracking_issue=tracking_issue
                ),
            }
            for key in plan.order
        ]
        summary_md = render_plan_summary_markdown(
            plan, previous_plan=previous_plan, previous_order=previous_order
        )
        c_proc = subprocess.run(
            _with_repo(
                ["gh", "issue", "comment", str(tracking_issue), "--body", summary_md],
                gh_repo,
            ),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if c_proc.returncode != 0:
            raise PlanApplyError(
                f"gh issue comment failed for tracking issue #{tracking_issue}: "
                f"{c_proc.stderr.strip() or c_proc.stdout.strip()}"
            )
        return {
            "executed": True,
            "mode": delegation_mode,
            "tracking_issue": tracking_issue,
            "planned_issues": planned,
            "created_issues": {},
            "reused_issues": {},
            "updated_issues": {},
            "tracking_comment_url": c_proc.stdout.strip(),
            "summary_markdown": summary_md,
        }

    _ensure_managed_label(WORK_LABEL, cwd=cwd, gh_repo=gh_repo)
    existing_by_key = _list_existing_work_issues(
        spec_id=plan.spec_id,
        spec_version=plan.spec_version,
        cwd=cwd,
        gh_repo=gh_repo,
    )

    issue_numbers: dict[str, int] = {}
    issue_urls: dict[str, str] = {}
    created_numbers: dict[str, int] = {}
    reused_numbers: dict[str, int] = {}
    updated_numbers: dict[str, int] = {}

    for key in plan.order:
        item = by_key[key]
        dep_nums = tuple(issue_numbers[d] for d in item.depends_on)
        body = render_work_issue_body(
            plan, item, tracking_issue=tracking_issue, dep_issue_numbers=dep_nums
        )
        existing = existing_by_key.get(key)
        if existing is not None:
            num, url, old_body = existing
            issue_numbers[key] = num
            issue_urls[key] = url
            reused_numbers[key] = num
            if old_body.strip() != body.strip():
                edit_proc = subprocess.run(
                    _with_repo(
                        [
                            "gh",
                            "issue",
                            "edit",
                            str(num),
                            "--title",
                            item.title,
                            "--body",
                            body,
                        ],
                        gh_repo,
                    ),
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if edit_proc.returncode != 0:
                    raise PlanApplyError(
                        f"gh issue edit failed for existing work item '{key}' (#{num}) "
                        f"(created={created_numbers}, reused={reused_numbers}): "
                        f"{edit_proc.stderr.strip() or edit_proc.stdout.strip()}",
                        created_issues=created_numbers,
                        reused_issues=reused_numbers,
                        updated_issues=updated_numbers,
                    )
                updated_numbers[key] = num
            continue

        proc = subprocess.run(
            _with_repo(
                [
                    "gh",
                    "issue",
                    "create",
                    "--title",
                    item.title,
                    "--body",
                    body,
                    "--label",
                    WORK_LABEL,
                ],
                gh_repo,
            ),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise PlanApplyError(
                f"gh issue create failed for work item '{key}' "
                f"(created={created_numbers}, reused={reused_numbers}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}",
                created_issues=created_numbers,
                reused_issues=reused_numbers,
                updated_issues=updated_numbers,
            )
        url = proc.stdout.strip()
        num = _parse_created_issue_number(url)
        issue_numbers[key] = num
        issue_urls[key] = url
        created_numbers[key] = num

    summary_md = render_plan_summary_markdown(
        plan,
        issue_numbers=issue_numbers,
        previous_plan=previous_plan,
        previous_order=previous_order,
    )
    tracking_comment_url: str | None = None
    if tracking_issue is not None:
        c_proc = subprocess.run(
            _with_repo(
                ["gh", "issue", "comment", str(tracking_issue), "--body", summary_md],
                gh_repo,
            ),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if c_proc.returncode != 0:
            raise PlanApplyError(
                f"gh issue comment failed for tracking issue #{tracking_issue} "
                f"(created={created_numbers}, reused={reused_numbers}): "
                f"{c_proc.stderr.strip() or c_proc.stdout.strip()}",
                created_issues=created_numbers,
                reused_issues=reused_numbers,
                updated_issues=updated_numbers,
            )
        tracking_comment_url = c_proc.stdout.strip()

    return {
        "executed": True,
        "mode": delegation_mode,
        "tracking_issue": tracking_issue,
        "issue_numbers": issue_numbers,
        "created_issues": created_numbers,
        "reused_issues": reused_numbers,
        "updated_issues": updated_numbers,
        "created_urls": issue_urls,
        "tracking_comment_url": tracking_comment_url,
        "summary_markdown": summary_md,
    }
