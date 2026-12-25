"""External work handoff adapter interface and proposal-origin marker codec (MVP-10 Step 2)."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal, Protocol


PROPOSAL_ORIGIN_PREFIX = "<!-- garden:proposal-origin v1 "
PROPOSAL_ORIGIN_SUFFIX = " -->"
_VALID_ORIGIN_FLOWS = ("fix", "investigate")
_REQUIRED_ORIGIN_KEYS = ("hub", "proposal", "decision", "summary_sha", "flow")
_ORIGIN_TOKEN_RE = re.compile(r"^([a-z_]+)=([^\s<>]+)\Z")


@dataclass(frozen=True)
class Origin:
    hub: str
    proposal: str
    decision: str
    summary_sha: str
    flow: Literal["fix", "investigate"]


@dataclass(frozen=True)
class WorkState:
    status: Literal["open", "completed", "dropped"]
    links: tuple[str, ...] = ()


class HandoffAdapter(Protocol):
    def create_work(
        self,
        repo_id: str,
        title: str,
        body: str,
        origin: Origin,
        flow: Literal["fix", "investigate"],
    ) -> str: ...

    def find_work(self, repo_id: str, decision_id: str) -> str | None: ...

    def work_state(self, work_ref: str, repo_id: str | None = None) -> WorkState: ...


def format_proposal_origin_marker(origin: Origin) -> str:
    """Format the canonical leading HTML comment marker (§7.2)."""
    if origin.flow not in _VALID_ORIGIN_FLOWS:
        raise ValueError(f"invalid origin flow: {origin.flow!r}")
    for field_name, val in (
        ("hub", origin.hub),
        ("proposal", origin.proposal),
        ("decision", origin.decision),
        ("summary_sha", origin.summary_sha),
    ):
        if (
            not val
            or any(ch.isspace() for ch in val)
            or "<" in val
            or ">" in val
        ):
            raise ValueError(f"invalid origin {field_name}: {val!r}")
    return (
        f"{PROPOSAL_ORIGIN_PREFIX}"
        f"hub={origin.hub} "
        f"proposal={origin.proposal} "
        f"decision={origin.decision} "
        f"summary_sha={origin.summary_sha} "
        f"flow={origin.flow}"
        f"{PROPOSAL_ORIGIN_SUFFIX}"
    )


def parse_proposal_origin_marker(body: str) -> tuple[Origin | None, str]:
    """Parse a leading `<!-- garden:proposal-origin v1 ... -->` marker from an Issue body.

    Returns `(origin, body_after_marker)`. The marker MUST be on the first line
    of `body` (§8 step 2); otherwise returns `(None, body)`.
    """
    if not isinstance(body, str):
        return None, ""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines:
        return None, ""

    first_line = lines[0].strip()
    if not (
        first_line.startswith(PROPOSAL_ORIGIN_PREFIX)
        and first_line.endswith(PROPOSAL_ORIGIN_SUFFIX)
    ):
        return None, normalized

    inner = first_line[len(PROPOSAL_ORIGIN_PREFIX) : -len(PROPOSAL_ORIGIN_SUFFIX)].strip()
    if not inner or "-->" in inner or "<!--" in inner:
        return None, normalized

    parsed: dict[str, str] = {}
    for tok in inner.split():
        m = _ORIGIN_TOKEN_RE.match(tok)
        if not m:
            return None, normalized
        k, v = m.group(1), m.group(2)
        if k in parsed or k not in _REQUIRED_ORIGIN_KEYS:
            return None, normalized
        parsed[k] = v

    if any(k not in parsed for k in _REQUIRED_ORIGIN_KEYS):
        return None, normalized
    flow_val = parsed["flow"]
    if flow_val not in _VALID_ORIGIN_FLOWS:
        return None, normalized

    origin = Origin(
        hub=parsed["hub"],
        proposal=parsed["proposal"],
        decision=parsed["decision"],
        summary_sha=parsed["summary_sha"],
        flow="fix" if flow_val == "fix" else "investigate",
    )
    rest = "\n".join(lines[1:])
    return origin, rest


def create_handoff_adapter(cfg: Any) -> HandoffAdapter | None:
    """Instantiate the configured HandoffAdapter for `IntakeConfig`."""
    adapter = getattr(getattr(cfg, "handoff", None), "adapter", "none")
    if adapter == "none":
        return None
    if adapter == "github_issue":
        from garden.control.handoff.github_issue import GitHubIssueHandoffAdapter

        return GitHubIssueHandoffAdapter(cfg)
    raise ValueError(f"unsupported handoff adapter: {adapter!r}")
