"""Acceptance criteria written in an Issue body, and the agent's self-report on them.

The report never affects a verdict. Garden's own checks decide that.
"""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from garden.core.adapters.base import CriterionReport


MAX_CRITERIA = 50
MAX_CRITERION_CHARS = 300

_CRITERIA_HEADINGS = frozenset({"受け入れ条件", "完了条件"})
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s+(?:\[[ xX]\]\s+)?(.*))?$")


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
    return list(dict.fromkeys(text for text in texts if text))[:MAX_CRITERIA]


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
