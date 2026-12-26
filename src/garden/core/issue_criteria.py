"""Acceptance criteria written in an Issue body, and the agent's self-report on them.

Implementation does not start on an Issue without readable criteria. The report never
affects a verdict (Garden's own checks decide that), but a required criterion left
unconfirmed keeps the PR from being marked ready.
"""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from garden.core.adapters.base import CriterionReport
    from garden.core.definition import FlowConfig


MAX_CRITERIA = 50
MAX_CRITERION_CHARS = 300

# A person checks these before merging, so they never hold back the PR.
_HUMAN_PREFIXES = ("（人が確認）", "(人が確認)")
# Lines around the criteria in a PR body. An unchecked box between them is still pending.
PR_SECTION_BEGIN = "<!-- garden:criteria begin -->"
PR_SECTION_END = "<!-- garden:criteria end -->"
_UNCHECKED_RE = re.compile(r"^\s*[-*+]\s+\[ \]\s")
# The self-report line `reflect` writes for a criterion the agent did not confirm.
_UNCONFIRMED_RE = re.compile(r"^\s+- \*\*未確認\*\*: `(.*)")

_CRITERIA_HEADINGS = frozenset({"受け入れ条件", "完了条件"})
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s+(?:\[[ xX]\](?:\s+|$))?(.*))?$")


def _normalize(text: str) -> str:
    return " ".join(text.split())[:MAX_CRITERION_CHARS]


def _strip_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """Remove HTML comments from a line; the flag says whether one stays open after it."""
    kept = ""
    while True:
        if in_comment:
            _, closed, line = line.partition("-->")
            if not closed:
                return kept, True
        text, opened, line = line.partition("<!--")
        kept += text
        if not opened:
            return kept, False
        in_comment = True


def extract_issue_criteria(body: str) -> list[str] | None:
    """Return the first `MAX_CRITERIA` criteria of `_extract_all`."""
    criteria = _extract_all(body)
    return None if criteria is None else criteria[:MAX_CRITERIA]


def _extract_all(body: str) -> list[str] | None:
    """Return the bullets under the acceptance criteria headings, or None without a heading.

    Every bullet counts, nested ones included. A section ends at the next heading of
    the same or a higher level.
    """
    found = False
    level = 0  # heading level of the open criteria section; 0 outside one
    fence: str | None = None
    items: list[list[str]] = []
    in_item = False
    in_comment = False
    for line in body.splitlines():
        if fence is not None:
            marker = line.strip()
            if marker.startswith(fence) and not marker.strip(fence[0]):
                fence = None
            continue
        line, in_comment = _strip_comments(line, in_comment)
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            fence = fence_match[1]
            in_item = False
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            in_item = False
            depth = len(heading[1])
            if heading[2].rstrip(":：").strip() in _CRITERIA_HEADINGS:
                found = True
                level = depth
            elif depth <= level:
                level = 0
            continue
        if not level:
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            items.append([bullet[1] or ""])
            in_item = True
        elif not line.strip():
            in_item = False
        elif in_item:
            items[-1].append(line)
    if not found:
        return None
    texts = (_normalize(" ".join(parts)) for parts in items)
    return list(dict.fromkeys(text for text in texts if text))


def criteria_problem(body: str) -> str | None:
    """Why implementation must not start on this Issue body, or None when it may."""
    criteria = _extract_all(body)
    if criteria is None:
        return "「受け入れ条件」または「完了条件」の見出しがありません"
    if not criteria:
        return "受け入れ条件の見出しの下に、内容のある箇条書きがありません"
    if len(criteria) > MAX_CRITERIA:
        # Criteria past the cap would never be checked.
        return f"受け入れ条件が {MAX_CRITERIA} 件を超えています。Issue を分けてください"
    return None


def flow_implements(flow: FlowConfig, delegation_mode: str) -> bool:
    """True when the flow has an agent step that may change the code."""
    return delegation_mode != "observe_only" and any(
        step.type == "agent" and step.purpose not in ("investigate", "plan")
        for step in flow.steps
    )


def is_required_criterion(text: str) -> bool:
    return not text.startswith(_HUMAN_PREFIXES)


def match_criteria_reports(
    criteria: list[str], reports: Iterable[CriterionReport]
) -> list[dict[str, Any]]:
    """Pair each criterion with the agent's report. Reports on anything else are dropped."""
    by_text = {_normalize(report.criterion): report for report in reports}
    results: list[dict[str, Any]] = []
    for text in criteria:
        report = by_text.get(text)
        entry: dict[str, Any] = {
            "criterion": text,
            "confirmed": report is not None and report.confirmed,
            "evidence": report.evidence if report is not None else "",
        }
        if report is not None and report.verification_kind:
            entry["verification_kind"] = report.verification_kind
        if report is not None and report.verification_ref:
            entry["verification_ref"] = report.verification_ref
        results.append(entry)
    return results


def render_pending_checklist(results: Iterable[dict[str, Any]]) -> str:
    """Checkboxes for the required, unconfirmed criteria, or "" when there are none."""
    pending = [
        item["criterion"]
        for item in results
        if not item["confirmed"] and is_required_criterion(item["criterion"])
    ]
    if not pending:
        return ""
    lines = [
        PR_SECTION_BEGIN,
        "### `garden:pr-ready` を止めている受け入れ条件",
        "",
        "共通チェックの合格は、次の条件の達成を示しません。確かめて解消した項目にチェックを入れてください。",
        "",
        *(f"- [ ] {_inert(text)}" for text in pending),
        PR_SECTION_END,
    ]
    return "\n".join(lines) + "\n"


def _inert(text: str) -> str:
    """Quote Issue text so that it mentions nobody and closes no Issue."""
    return "`" + text.replace("`", "'").replace("@", "＠").replace("#", "＃").replace("://", "：//") + "`"


def count_pending_criteria(pr_body: str) -> int:
    """Count the required criteria a PR body still shows as unresolved.

    The checklist decides when the body has one. Without it, the unconfirmed lines of
    the self-report count, so a checklist that could not be added does not open the gate.
    """
    inside = False
    has_checklist = False
    unchecked = 0
    unconfirmed = 0
    for line in pr_body.splitlines():
        marker = line.strip()
        if marker == PR_SECTION_BEGIN:
            inside = has_checklist = True
        elif marker == PR_SECTION_END:
            inside = False
        elif inside:
            unchecked += bool(_UNCHECKED_RE.match(line))
        else:
            report = _UNCONFIRMED_RE.match(line)
            unconfirmed += bool(report and is_required_criterion(report[1]))
    return unchecked if has_checklist else unconfirmed
