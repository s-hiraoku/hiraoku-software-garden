"""Agent adapter implementations."""

from garden.core.adapters.base import AgentRequest, AgentResponse, AgentUsage, load_agent_response
from garden.core.adapters.command import run_command_adapter
from garden.core.adapters.fallback import (
    USAGE_LIMIT_REASON,
    classify_agent_fallback_reason,
    extract_provider_error_text,
    resolve_agent_candidates,
    resolve_agent_ref,
)
from garden.core.adapters.mock import run_mock_adapter
from garden.core.adapters.providers import (
    build_agent_prompt,
    parse_provider_stdout,
    prepare_provider_command,
)

__all__ = [
    "AgentRequest",
    "AgentResponse",
    "AgentUsage",
    "build_agent_prompt",
    "USAGE_LIMIT_REASON",
    "classify_agent_fallback_reason",
    "extract_provider_error_text",
    "load_agent_response",
    "parse_provider_stdout",
    "prepare_provider_command",
    "resolve_agent_candidates",
    "resolve_agent_ref",
    "run_command_adapter",
    "run_mock_adapter",
]
