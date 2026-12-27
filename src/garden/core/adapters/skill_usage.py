"""Find which skills an agent opened, from the conversation log its CLI keeps on disk."""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
import re
from typing import Any

from garden.core.definition import AgentConfig
from garden.core.env_sanitize import build_allowed_env


_SKILL_PATH_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)/SKILL\.md\b")
_SHELL_READ_RE = re.compile(r"\s*(?:cat|head|sed\s+-n)\s")
_PROMPT_SEARCH_LINES = 20  # The prompt comes first; later lines may quote another run's prompt.


def _conversation_logs(agent: AgentConfig) -> Iterator[Path]:
    # The agent's own environment decides where its CLI writes.
    env = build_allowed_env(
        kind="agent",
        adapter=agent.adapter,
        env_allow=agent.env_allow,
        env_allow_declared=agent.env_allow_declared,
    )
    home = Path(env.get("HOME") or Path.home())
    if agent.adapter == "claude":
        root = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        yield from root.glob("projects/*/*.jsonl")
    elif agent.adapter == "antigravity":
        yield from home.glob(
            ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl"
        )


def _entries(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue  # A stopped CLI can leave a half-written last line.
            if isinstance(entry, dict):
                yield entry


def _started_by(path: Path, run_id: str, step_id: str) -> bool:
    for index, entry in enumerate(_entries(path)):
        if index >= _PROMPT_SEARCH_LINES:
            return False
        message = entry.get("message")
        prompt = message.get("content") if isinstance(message, dict) else entry.get("content")
        if (
            isinstance(prompt, str)
            and f"- Run ID: `{run_id}`" in prompt
            and f"- Step ID: `{step_id}`" in prompt
        ):
            return True
    return False


def _tool_calls(entry: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    calls = content if isinstance(content, list) else entry.get("tool_calls")
    for call in calls if isinstance(calls, list) else ():
        if isinstance(call, dict):
            args = call.get("input", call.get("args"))
            if isinstance(args, dict):
                yield str(call.get("name")), args


def _opened_skills(name: str, args: dict[str, Any]) -> list[str]:
    if name == "Skill":
        return [str(args.get("skill") or "").rsplit(":", 1)[-1]]
    if name in ("Read", "read_file"):
        return _SKILL_PATH_RE.findall(str(args.get("file_path") or args.get("Path") or ""))
    if name in ("Bash", "run_command"):
        command = str(args.get("command") or args.get("CommandLine") or "")
        return [
            skill
            for part in re.split(r"[|;&\n]+", command)
            if _SHELL_READ_RE.match(part)
            for skill in _SKILL_PATH_RE.findall(part)
        ]
    return []


def find_opened_skills(
    agent: AgentConfig, *, run_id: str, step_id: str, since: float
) -> list[str] | None:
    """Names of the skills the agent opened, in order. None when no log of this step was found."""
    found = False
    skills: dict[str, None] = {}
    try:
        for log in _conversation_logs(agent):
            if log.stat().st_mtime < since or not _started_by(log, run_id, step_id):
                continue
            found = True
            # Claude keeps its subagents' logs next to the main one.
            for path in (log, *sorted(log.with_suffix("").glob("subagents/*.jsonl"))):
                for entry in _entries(path):
                    for name, args in _tool_calls(entry):
                        skills.update(dict.fromkeys(filter(None, _opened_skills(name, args))))
    except OSError:
        return None
    return list(skills) if found else None
