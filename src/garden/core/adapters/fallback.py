"""Agent fallback classification and candidate chain resolution."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from pathlib import Path
import re
from typing import Any

from garden.core.adapters.base import AgentResponse
from garden.core.definition import AGENT_ADAPTERS, AgentConfig, GardenDefinition
from garden.core.fs_utils import read_regular_file_bytes


MAX_PROVIDER_ERROR_EXCERPT_CHARS = 400
# The stop reason of a run whose subscription ran out. The next start simply tries again.
USAGE_LIMIT_REASON = "usage_limit"
_MAX_LOG_READ_BYTES = 65536

_NON_FALLBACK_SUMMARY_SUBSTRINGS = (
    "refusing ",
    "malformed usage statistics",
    "missing question.prompt",
    "must be a JSON object",
)

_NO_GARDEN_JSON_SUMMARY_MARKERS = (
    "did not emit a valid Garden JSON response",
    "did not produce response file",
    "invalid adapter response JSON",
    "adapter response missing schema_version=1",
    "adapter response invalid outcome",
)

_RATE_LIMIT_RE = re.compile(
    r"(?:"
    r"\brate[ _-]?limit(?:ed|s|ing)?\b"
    r"|\btoo many requests\b"
    r"|\b(?:http(?:[/\s]?\d(?:\.\d)?)?|status(?:\s+code)?|api\s+error|error|code)[\"']?\s*[:=\s]\s*429\b"
    r"|\busage limit\b"
    r"|\bhit your (?:[^.\n]{0,40} )?limit\b"
    r"|\breached your [^.\n]{0,40}limit\b"
    r"|\blimit reached\b"
    r"|\bout of extra usage\b"
    r"|\bquota(?:[ _-]?exceeded|[ _-]?limit|\s+exhausted)\b"
    r"|\bexceeded your current quota\b"
    r"|\bterminalquotaerror\b"
    r"|\bretryablequotaerror\b"
    r"|\bratelimitexceeded\b"
    r"|\bresource[ _-]?exhausted\b"
    r"|\bmodel_capacity_exhausted\b"
    r"|\bexhausted your capacity\b"
    r"|\bcredit balance(?: is)? too low\b"
    r"|\binsufficient (?:credits|quota|balance)\b"
    r"|\bspending cap\b"
    r"|\bbilling limit\b"
    r")",
    re.IGNORECASE,
)

_OVERLOADED_RE = re.compile(
    r"(?:"
    r"\boverloaded(?:_error)?\b"
    r"|\b(?:http(?:[/\s]?\d(?:\.\d)?)?|status(?:\s+code)?|api\s+error|error|code)[\"']?\s*[:=\s]\s*(?:503|529)\b"
    r"|\bservice unavailable\b"
    r"|\btemporarily unavailable\b"
    r"|\bno capacity available\b"
    r")",
    re.IGNORECASE,
)

_AUTH_ERROR_RE = re.compile(
    r"(?:"
    r"\bauthentication_error\b"
    r"|\binvalid[_ ]api[_ ]key\b"
    r"|\bapi key (?:not valid|invalid|missing|expired)\b"
    r"|\boauth token (?:has )?(?:expired|revoked|invalid)\b"
    r"|\binvalid[_ ]oauth\b"
    r"|\binvalid_grant\b"
    r"|\btoken has been expired or revoked\b"
    r"|\bfailed to refresh (?:access )?token\b"
    r"|\bfailed to login\b"
    r"|\bplease set an auth method\b"
    r"|\brequires setting the google_cloud_project\b"
    r"|\bconsumer_invalid\b"
    r"|\bnot logged in\b"
    r"|\bplease run /login\b"
    r"|\bunauthenticated\b"
    r"|\bunauthorized\b"
    r"|\b(?:http(?:[/\s]?\d(?:\.\d)?)?|status(?:\s+code)?|api\s+error|error|code)[\"']?\s*[:=\s]\s*401\b"
    r"|\b(?:anthropic_api_key|claude_code_oauth_token|gemini_api_key|google_api_key|openai_api_key)\b"
    r"[^\n]{0,60}\b(?:not set|missing|invalid|required|expired)\b"
    r")",
    re.IGNORECASE,
)


def _collapse_excerpt(text: str, *, max_chars: int = MAX_PROVIDER_ERROR_EXCERPT_CHARS) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) > max_chars:
        return clean[: max_chars - 1].rstrip() + "…"
    return clean


def _stringify_error_field(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts: list[str] = []
        for key in ("status", "type", "code", "message"):
            item = value.get(key)
            if item is not None and str(item).strip():
                parts.append(str(item).strip())
        if parts:
            return " ".join(parts)
        return json.dumps(value, ensure_ascii=False)
    return ""


def extract_provider_error_text(adapter: str, stdout: str, stderr: str = "") -> str:
    """Extract a concise provider-level error string from CLI JSON envelope or stderr."""
    parts: list[str] = []
    stripped = (stdout or "").strip()
    if stripped:
        try:
            envelope = json.loads(stripped)
        except json.JSONDecodeError:
            envelope = None
        if isinstance(envelope, dict):
            if adapter == "claude" and (
                envelope.get("is_error") is True
                or envelope.get("type") == "error"
                or envelope.get("subtype") == "error_during_execution"
            ):
                res_val = envelope.get("result")
                if isinstance(res_val, str) and res_val.strip():
                    parts.append(res_val.strip())
            if "error" in envelope and envelope["error"] is not None:
                err_str = _stringify_error_field(envelope["error"])
                if err_str:
                    parts.append(err_str)
            if adapter == "gemini" and envelope.get("is_error") is True:
                resp_val = envelope.get("response")
                if isinstance(resp_val, str) and resp_val.strip():
                    parts.append(resp_val.strip())
    if stderr and stderr.strip():
        parts.append(stderr.strip())
    if not parts:
        return ""
    return _collapse_excerpt(" | ".join(parts))


def _read_bounded_log(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        raw = read_regular_file_bytes(path)
    except (OSError, ValueError):
        return ""
    if len(raw) > _MAX_LOG_READ_BYTES:
        raw = raw[-_MAX_LOG_READ_BYTES:]
    return raw.decode("utf-8", errors="replace")


def classify_agent_fallback_reason(
    *,
    adapter: str,
    response: AgentResponse,
    exit_code: int | None,
    stdout: str = "",
    stderr: str = "",
    step_dir: Path | None = None,
) -> str | None:
    """Return a fallback reason string when a failed agent attempt should fall back, else None.

    Only provider/runtime availability failures (CLI missing, rate limit/quota,
    service overloaded, auth failure, clean timeout) are eligible. Task-level
    failures with a valid Garden JSON payload, `needs_spec_decision`, `blocked`,
    and security/integrity errors never trigger fallback.
    """
    if response.outcome != "failed":
        return None

    summary = response.summary or ""
    if any(token in summary for token in _NON_FALLBACK_SUMMARY_SUBSTRINGS):
        return None

    if exit_code is None:
        if "agent command unavailable:" in summary:
            return "agent_unavailable"
        if "agent command timed out" in summary:
            return "timeout"

    if step_dir is not None:
        if not stdout:
            stdout = _read_bounded_log(step_dir / "stdout.log")
        if not stderr:
            stderr = _read_bounded_log(step_dir / "stderr.log")

    envelope_err = extract_provider_error_text(adapter, stdout, "")
    no_garden_json = any(marker in summary for marker in _NO_GARDEN_JSON_SUMMARY_MARKERS)

    # If the agent emitted a structured Garden JSON response (not an envelope error),
    # treat it as an intentional task-level failure rather than a provider outage.
    if not no_garden_json and not envelope_err and exit_code is not None:
        return None

    probe_parts = [summary, envelope_err, stderr]
    if no_garden_json and stdout:
        probe_parts.append(stdout[-8000:])
    haystack = "\n".join(p for p in probe_parts if p)

    if _RATE_LIMIT_RE.search(haystack):
        return "rate_limit"
    if _OVERLOADED_RE.search(haystack):
        return "service_overloaded"
    if _AUTH_ERROR_RE.search(haystack):
        return "auth_error"
    return None


def resolve_agent_ref(
    agents: Mapping[str, AgentConfig], ref: str
) -> AgentConfig | None:
    """Resolve an agent reference by exact name first, then by matching adapter name."""
    cleaned = ref.strip()
    if not cleaned:
        return None
    if cleaned in agents:
        return agents[cleaned]
    if cleaned in AGENT_ADAPTERS:
        for cfg in agents.values():
            if cfg.adapter == cleaned:
                return cfg
    return None


def resolve_agent_candidates(
    definition: GardenDefinition,
    *,
    primary_ref: str | None = None,
    step_agent: str | None = None,
    worker_default_agent: str | None = None,
    fallback_refs: Iterable[str] = (),
    strict_primary: bool = True,
    strict_fallbacks: bool = False,
) -> tuple[AgentConfig, ...]:
    """Build the ordered, deduplicated candidate AgentConfig chain for an execution.

    Precedence for the primary agent:
      1. Explicit `primary_ref` (CLI `--agent`; strict by default)
      2. `worker_default_agent` (`[worker].default_agent`, if present in target's `[agents.*]`)
      3. `step_agent` (flow step's declared agent)
      4. `definition.workflow.default_agent`
      5. First agent by sorted name (if any)

    Fallback agents are appended in order without duplicates:
      1. `fallback_refs` (CLI `--fallback-agent` or `[worker].fallback_agents`)
      2. `definition.workflow.fallback_agents`
    """
    available_desc = ", ".join(sorted(definition.agents)) or "(none)"
    candidates: list[AgentConfig] = []
    seen_names: set[str] = set()

    def _add(cfg: AgentConfig | None) -> None:
        if cfg is not None and cfg.name not in seen_names:
            seen_names.add(cfg.name)
            candidates.append(cfg)

    if primary_ref is not None and primary_ref.strip():
        resolved = resolve_agent_ref(definition.agents, primary_ref)
        if resolved is None:
            if strict_primary:
                raise ValueError(
                    f"unknown agent '{primary_ref.strip()}'; available: {available_desc}"
                )
        else:
            _add(resolved)

    if not candidates and worker_default_agent is not None and worker_default_agent.strip():
        _add(resolve_agent_ref(definition.agents, worker_default_agent))

    if not candidates and step_agent is not None and step_agent in definition.agents:
        _add(definition.agents[step_agent])

    if (
        not candidates
        and definition.workflow.default_agent
        and definition.workflow.default_agent in definition.agents
    ):
        _add(definition.agents[definition.workflow.default_agent])

    if not candidates and definition.agents:
        _add(definition.agents[sorted(definition.agents)[0]])

    for raw_fb in fallback_refs:
        if not isinstance(raw_fb, str) or not raw_fb.strip():
            continue
        resolved_fb = resolve_agent_ref(definition.agents, raw_fb)
        if resolved_fb is None:
            if strict_fallbacks:
                raise ValueError(
                    f"unknown fallback agent '{raw_fb.strip()}'; available: {available_desc}"
                )
            continue
        _add(resolved_fb)

    for wf_fb in definition.workflow.fallback_agents:
        if wf_fb in definition.agents:
            _add(definition.agents[wf_fb])

    return tuple(candidates)
