"""Deterministic work-plan validation, garden:work markers, and selective replanning (Design §4.5)."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from garden.report import _ensure_managed_label, _with_repo
from garden.spec import ApprovedSpecRecord
from garden.spec_diff import sanitize_markdown_inline


class PlanValidationError(ValueError):
    """Raised when a `plan.json` violates any deterministic §4.5 work-plan invariant."""


class PlanApplyError(RuntimeError):
    """Raised when `materialize_work_plan` fails partway through, preserving partial state."""

    def __init__(
        self,
        message: str,
        *,
        created_issues: dict[str, int] | None = None,
        reused_issues: dict[str, int] | None = None,
        updated_issues: dict[str, int] | None = None,
    ) -> None:
        super().__init__(message)
        self.created_issues = dict(created_issues or {})
        self.reused_issues = dict(reused_issues or {})
        self.updated_issues = dict(updated_issues or {})


WORK_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WORK_MARKER_RE = re.compile(r"<!--\s*garden:work\s+v1\s+([^>]+?)\s*-->")
WORK_KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")
WORK_LABEL = "garden:work"


@dataclass(frozen=True)
class WorkItemPlan:
    key: str
    title: str
    criteria: tuple[str, ...]
    depends_on: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "criteria": list(self.criteria),
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class WorkPlan:
    spec_id: str
    spec_version: int
    spec_blob_sha: str
    work_items: tuple[WorkItemPlan, ...]
    order: tuple[str, ...]
    order_rationale: str
    human_priority_applied: bool

    def items_by_key(self) -> dict[str, WorkItemPlan]:
        return {item.key: item for item in self.work_items}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "spec_id": self.spec_id,
            "spec_version": self.spec_version,
            "spec_blob_sha": self.spec_blob_sha,
            "work_items": [item.to_dict() for item in self.work_items],
            "order": list(self.order),
            "order_rationale": self.order_rationale,
            "human_priority_applied": self.human_priority_applied,
        }


def validate_work_plan(
    raw: Any, spec_record: ApprovedSpecRecord
) -> WorkPlan:
    """Validate a raw `plan.json` object deterministically against an approved spec (§4.5).

    Enforces:
      - schema_version == 1 and exact (spec_id, spec_version, spec_blob_sha) match
      - non-empty unique keys, non-empty titles, >= 1 criterion per item
      - exact union of work_items[*].criteria == spec_record.document.all_criteria_ids
      - depends_on references existing keys only, with no self-dependencies or cycles
      - order contains every key exactly once in a valid topological order
    """
    if not isinstance(raw, dict):
        raise PlanValidationError("plan.json must be a JSON object")
    if raw.get("schema_version") != 1 or isinstance(raw.get("schema_version"), bool):
        raise PlanValidationError("plan.schema_version must be 1")

    spec_id = raw.get("spec_id")
    if not isinstance(spec_id, str) or spec_id != spec_record.spec_id:
        raise PlanValidationError(
            f"plan.spec_id ({spec_id!r}) does not match approved spec '{spec_record.spec_id}'"
        )
    spec_version = raw.get("spec_version")
    if (
        isinstance(spec_version, bool)
        or not isinstance(spec_version, int)
        or spec_version != spec_record.version
    ):
        raise PlanValidationError(
            f"plan.spec_version ({spec_version!r}) does not match approved spec version {spec_record.version}"
        )
    spec_blob_sha = raw.get("spec_blob_sha")
    if not isinstance(spec_blob_sha, str) or spec_blob_sha != spec_record.blob_sha:
        raise PlanValidationError(
            f"plan.spec_blob_sha ({spec_blob_sha!r}) does not match approved spec blob {spec_record.blob_sha}"
        )

    raw_items = raw.get("work_items")
    if not isinstance(raw_items, list) or not raw_items:
        raise PlanValidationError("plan.work_items must be a non-empty list")

    items: list[WorkItemPlan] = []
    seen_keys: set[str] = set()
    covered_union: set[str] = set()
    expected_criteria = set(spec_record.document.all_criteria_ids)
    if not expected_criteria:
        raise PlanValidationError(
            f"approved spec '{spec_record.spec_id}' defines no AC/INV criteria to plan"
        )

    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise PlanValidationError(f"work_items[{idx}] must be an object")
        key = entry.get("key")
        if not isinstance(key, str) or not WORK_KEY_RE.match(key):
            raise PlanValidationError(
                f"work_items[{idx}].key ({key!r}) must match {WORK_KEY_RE.pattern}"
            )
        if key in seen_keys:
            raise PlanValidationError(f"duplicate work_item key '{key}'")
        seen_keys.add(key)

        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            raise PlanValidationError(f"work_items[{idx}].title must be a non-empty string")

        raw_criteria = entry.get("criteria")
        if not isinstance(raw_criteria, list) or not raw_criteria:
            raise PlanValidationError(
                f"work_items[{idx}] ('{key}') must reference at least one criterion"
            )
        item_criteria: list[str] = []
        seen_item_cids: set[str] = set()
        for cid in raw_criteria:
            if not isinstance(cid, str) or not cid.strip():
                raise PlanValidationError(
                    f"work_items[{idx}] ('{key}') contains invalid criterion {cid!r}"
                )
            if cid in seen_item_cids:
                raise PlanValidationError(
                    f"work_items[{idx}] ('{key}') duplicates criterion '{cid}'"
                )
            seen_item_cids.add(cid)
            item_criteria.append(cid)
            covered_union.add(cid)

        raw_deps = entry.get("depends_on", [])
        if not isinstance(raw_deps, list):
            raise PlanValidationError(f"work_items[{idx}] ('{key}').depends_on must be a list")
        deps: list[str] = []
        seen_deps: set[str] = set()
        for dep in raw_deps:
            if not isinstance(dep, str) or not dep.strip():
                raise PlanValidationError(
                    f"work_items[{idx}] ('{key}').depends_on contains invalid key {dep!r}"
                )
            if dep == key:
                raise PlanValidationError(f"work_item '{key}' cannot depend on itself")
            if dep not in seen_deps:
                seen_deps.add(dep)
                deps.append(dep)

        items.append(
            WorkItemPlan(
                key=key,
                title=title.strip(),
                criteria=tuple(item_criteria),
                depends_on=tuple(deps),
            )
        )

    unknown_criteria = sorted(covered_union - expected_criteria)
    if unknown_criteria:
        raise PlanValidationError(
            f"plan references unknown criteria not in spec '{spec_record.spec_id}': {', '.join(unknown_criteria)}"
        )
    missing_criteria = sorted(expected_criteria - covered_union)
    if missing_criteria:
        raise PlanValidationError(
            f"plan omits spec criteria from '{spec_record.spec_id}': {', '.join(missing_criteria)}"
        )

    items_by_key = {item.key: item for item in items}
    for item in items:
        for dep in item.depends_on:
            if dep not in items_by_key:
                raise PlanValidationError(
                    f"work_item '{item.key}' depends on unknown key '{dep}'"
                )

    # Cycle detection (3-color DFS)
    color: dict[str, int] = {k: 0 for k in items_by_key}

    def _dfs(node: str) -> None:
        color[node] = 1
        for dep in items_by_key[node].depends_on:
            if color[dep] == 1:
                raise PlanValidationError(
                    f"dependency cycle detected involving '{node}' -> '{dep}'"
                )
            if color[dep] == 0:
                _dfs(dep)
        color[node] = 2

    for k in items_by_key:
        if color[k] == 0:
            _dfs(k)

    raw_order = raw.get("order")
    if not isinstance(raw_order, list) or not all(isinstance(k, str) for k in raw_order):
        raise PlanValidationError("plan.order must be a list of work_item keys")
    if len(raw_order) != len(items) or set(raw_order) != seen_keys:
        raise PlanValidationError(
            "plan.order must contain every work_item key exactly once"
        )
    pos = {k: idx for idx, k in enumerate(raw_order)}
    for item in items:
        for dep in item.depends_on:
            if pos[dep] >= pos[item.key]:
                raise PlanValidationError(
                    f"plan.order places '{item.key}' before its dependency '{dep}'"
                )

    rationale = raw.get("order_rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise PlanValidationError("plan.order_rationale must be a non-empty string")
    human_prio = raw.get("human_priority_applied", False)
    if not isinstance(human_prio, bool):
        raise PlanValidationError("plan.human_priority_applied must be a boolean")

    return WorkPlan(
        spec_id=spec_id,
        spec_version=spec_version,
        spec_blob_sha=spec_blob_sha,
        work_items=tuple(items),
        order=tuple(raw_order),
        order_rationale=rationale.strip(),
        human_priority_applied=human_prio,
    )


def render_work_marker(
    *,
    spec_id: str,
    spec_version: int,
    criteria: tuple[str, ...] | list[str],
    depends_on: tuple[int, ...] | list[int] = (),
    tracking_issue: int | None = None,
    key: str | None = None,
) -> str:
    """Render the machine-readable `<!-- garden:work v1 ... -->` HTML marker (§4.5)."""
    parts = [
        f"spec_id={spec_id}",
        f"spec_version={spec_version}",
        f"criteria={','.join(criteria)}",
        f"depends_on={','.join(str(n) for n in depends_on) if depends_on else 'none'}",
    ]
    if tracking_issue is not None:
        parts.append(f"tracking_issue={tracking_issue}")
    if key:
        parts.append(f"key={key}")
    return f"<!-- garden:work v1 {' '.join(parts)} -->"


def parse_work_marker(text: str) -> dict[str, Any] | None:
    """Parse the first `<!-- garden:work v1 ... -->` marker from an Issue body."""
    match = WORK_MARKER_RE.search(text or "")
    if not match:
        return None
    pairs = dict(WORK_KV_RE.findall(match.group(1)))
    spec_id = pairs.get("spec_id", "").strip()
    raw_ver = pairs.get("spec_version", "").strip()
    raw_criteria = pairs.get("criteria", "").strip()
    if not spec_id or not raw_ver.isdigit() or int(raw_ver) < 1 or not raw_criteria:
        return None

    criteria = tuple(c.strip() for c in raw_criteria.split(",") if c.strip())
    if not criteria:
        return None

    raw_deps = pairs.get("depends_on", "").strip()
    depends_on: list[int] = []
    if raw_deps and raw_deps.lower() != "none":
        for tok in raw_deps.split(","):
            tok = tok.strip().lstrip("#")
            if tok.isdigit() and int(tok) > 0:
                depends_on.append(int(tok))

    raw_ti = pairs.get("tracking_issue", "").strip().lstrip("#")
    tracking_issue = int(raw_ti) if raw_ti.isdigit() and int(raw_ti) > 0 else None

    return {
        "spec_id": spec_id,
        "spec_version": int(raw_ver),
        "criteria": criteria,
        "depends_on": tuple(dict.fromkeys(depends_on)),
        "tracking_issue": tracking_issue,
        "key": pairs.get("key") or None,
    }


def compute_replan_scope(
    existing_work_issues: list[dict[str, Any]],
    *,
    changed_criteria: set[str],
    added_criteria: set[str] | frozenset[str] = frozenset(),
    spec_id: str | None = None,
) -> dict[str, Any]:
    """Partition existing `garden:work` issues into preserved vs replan-required on spec revision (§4.5)."""
    preserved: list[dict[str, Any]] = []
    replan_required: list[dict[str, Any]] = []
    covered_by_preserved: set[str] = set()

    for issue in existing_work_issues:
        if not isinstance(issue, dict):
            continue
        marker = parse_work_marker(str(issue.get("body") or ""))
        if marker is None:
            continue
        if spec_id is not None and marker.get("spec_id") != spec_id:
            continue
        item_cids = set(marker["criteria"])
        overlap = sorted(item_cids & changed_criteria)
        entry = {
            "number": issue.get("number"),
            "title": issue.get("title") or "",
            "spec_id": marker.get("spec_id"),
            "key": marker.get("key"),
            "criteria": list(marker["criteria"]),
            "depends_on": list(marker["depends_on"]),
            "tracking_issue": marker.get("tracking_issue"),
        }
        if overlap:
            replan_required.append({**entry, "impacted_criteria": overlap})
        else:
            preserved.append(entry)
            covered_by_preserved.update(item_cids)

    uncovered_added = sorted(set(added_criteria) - covered_by_preserved)
    return {
        "spec_id": spec_id,
        "preserved_work_issues": preserved,
        "replan_work_issues": replan_required,
        "uncovered_added_criteria": uncovered_added,
        "needs_replan": bool(replan_required or uncovered_added),
    }


def _md_table_cell(value: Any) -> str:
    return sanitize_markdown_inline(value).replace("|", "\\|")


def render_plan_summary_markdown(
    plan: WorkPlan,
    *,
    issue_numbers: dict[str, int] | None = None,
    previous_plan: WorkPlan | None = None,
    previous_order: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Render a human-readable work plan summary for a tracking Issue comment (§4.5)."""
    by_key = plan.items_by_key()
    nums = issue_numbers or {}
    safe_spec_id = sanitize_markdown_inline(plan.spec_id)
    safe_rationale = sanitize_markdown_inline(plan.order_rationale)
    lines = [
        f"### [Garden] 仕事分割計画（`{safe_spec_id}` v{plan.spec_version}）",
        "",
        f"- **仕様版**: `{safe_spec_id}` v{plan.spec_version} (`{plan.spec_blob_sha[:7]}`)",
        f"- **人の優先指定反映**: `{'true' if plan.human_priority_applied else 'false'}`",
        f"- **着手順の理由**: {safe_rationale}",
        "",
        "| 順 | キー | Issue | タイトル | 担当条件 | 依存 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for idx, key in enumerate(plan.order, start=1):
        item = by_key[key]
        issue_cell = f"#{nums[key]}" if key in nums else "-"
        crit_cell = ", ".join(f"`{sanitize_markdown_inline(c)}`" for c in item.criteria)
        if item.depends_on:
            dep_cell = ", ".join(
                f"#{nums[d]}" if d in nums else f"`{sanitize_markdown_inline(d)}`"
                for d in item.depends_on
            )
        else:
            dep_cell = "なし"
        lines.append(
            f"| {idx} | `{sanitize_markdown_inline(key)}` | {issue_cell} | "
            f"{_md_table_cell(item.title)} | {crit_cell} | {dep_cell} |"
        )

    prev_ord = (
        tuple(previous_order)
        if previous_order is not None
        else (previous_plan.order if previous_plan is not None else None)
    )
    if prev_ord:
        lines.extend(
            [
                "",
                "- **再計画前の順序**: "
                + " → ".join(f"`{sanitize_markdown_inline(k)}`" for k in prev_ord),
                "- **再計画後の順序**: "
                + " → ".join(f"`{sanitize_markdown_inline(k)}`" for k in plan.order),
            ]
        )

    return "\n".join(lines) + "\n"


def render_work_issue_body(
    plan: WorkPlan,
    item: WorkItemPlan,
    *,
    tracking_issue: int | None,
    dep_issue_numbers: tuple[int, ...] = (),
) -> str:
    marker = render_work_marker(
        spec_id=plan.spec_id,
        spec_version=plan.spec_version,
        criteria=item.criteria,
        depends_on=dep_issue_numbers,
        tracking_issue=tracking_issue,
        key=item.key,
    )
    safe_spec_id = sanitize_markdown_inline(plan.spec_id)
    safe_title = sanitize_markdown_inline(item.title)
    lines = [
        marker,
        "",
        f"## 仕事: {safe_title}",
        "",
        f"- **仕様**: `{safe_spec_id}` v{plan.spec_version} (`{plan.spec_blob_sha[:7]}`)",
        f"- **担当条件**: {', '.join(f'`{sanitize_markdown_inline(c)}`' for c in item.criteria)}",
    ]
    if tracking_issue is not None:
        lines.append(f"- **追跡 Issue**: #{tracking_issue}")
    if dep_issue_numbers:
        lines.append(
            f"- **依存仕事**: {', '.join(f'#{n}' for n in dep_issue_numbers)}"
        )
    elif item.depends_on:
        lines.append(
            f"- **依存キー**: {', '.join(f'`{k}`' for k in item.depends_on)}"
        )
    return "\n".join(lines) + "\n"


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
