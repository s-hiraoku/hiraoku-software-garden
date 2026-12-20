"""External CLI adapter implementing the file-based and provider-stdout JSON agent protocol."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

from garden.adapters.base import AgentRequest, AgentResponse, AgentUsage, load_agent_response
from garden.adapters.providers import (
    build_agent_prompt,
    extract_provider_usage,
    merge_authoritative_usage,
    parse_provider_stdout,
    prepare_provider_command,
)
from garden.definition import AgentConfig
from garden.env_sanitize import FORBIDDEN_ENV_ALLOW_KEYS, build_allowed_env
from garden.fs_utils import atomic_write_private_bytes, ensure_no_symlink_subpath


PROVIDER_ADAPTERS = ("codex", "claude", "gemini", "antigravity")


def _safe_write_step_file(step_dir: Path, path: Path, content: bytes) -> str | None:
    """Write a step artifact without following symlinks; returns an error string on symlink/dir tamper."""
    try:
        ensure_no_symlink_subpath(step_dir, path.name)
        atomic_write_private_bytes(path, content)
    except (ValueError, OSError) as err:
        return str(err)
    return None


def run_command_adapter(
    agent: AgentConfig,
    request: AgentRequest,
    *,
    worktree: Path,
    step_dir: Path,
    env_override: dict[str, str] | None = None,
    command_prefix: tuple[str, ...] = (),
) -> tuple[AgentResponse, int | None]:
    step_dir.mkdir(parents=True, exist_ok=True)
    req_path = step_dir / "request.json"
    res_path = step_dir / "response.json"
    prompt_path = step_dir / "prompt.md"
    stdout_file = step_dir / "stdout.log"
    stderr_file = step_dir / "stderr.log"

    init_err = _safe_write_step_file(
        step_dir,
        req_path,
        json.dumps(request.to_dict(), ensure_ascii=False, indent=2).encode("utf-8"),
    )
    prompt_text = build_agent_prompt(request)
    if init_err is None:
        init_err = _safe_write_step_file(
            step_dir, prompt_path, prompt_text.encode("utf-8")
        )
    if init_err is not None:
        return (
            AgentResponse(
                outcome="failed",
                summary=f"refusing tampered agent step input artifact: {init_err}",
                usage=AgentUsage(cost_usd=None),
            ),
            None,
        )

    env = (
        {
            k: v
            for k, v in env_override.items()
            if k.upper() not in FORBIDDEN_ENV_ALLOW_KEYS
        }
        if env_override is not None
        else build_allowed_env(
            kind="agent",
            adapter=agent.adapter,
            env_allow=agent.env_allow,
            env_allow_declared=agent.env_allow_declared,
        )
    )
    env["GARDEN_AGENT_REQUEST"] = str(req_path.resolve())
    env["GARDEN_AGENT_RESPONSE"] = str(res_path.resolve())
    env["GARDEN_AGENT_PROMPT"] = str(prompt_path.resolve())
    env["GARDEN_WORKTREE"] = str(worktree.resolve())

    argv, stdin_text = prepare_provider_command(agent.adapter, agent.command, prompt_text)

    try:
        proc = subprocess.run(
            [*command_prefix, *argv],
            cwd=worktree,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=agent.timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        out_bytes = (
            error.stdout
            if isinstance(error.stdout, bytes)
            else (error.stdout or "").encode("utf-8", errors="replace")
        )
        err_bytes = (
            error.stderr
            if isinstance(error.stderr, bytes)
            else (error.stderr or "").encode("utf-8", errors="replace")
        )
        _safe_write_step_file(step_dir, stdout_file, out_bytes)
        _safe_write_step_file(step_dir, stderr_file, err_bytes)
        return (
            AgentResponse(
                outcome="failed",
                summary=f"agent command timed out after {agent.timeout_sec}s",
            ),
            None,
        )
    except OSError as error:
        _safe_write_step_file(step_dir, stdout_file, b"")
        _safe_write_step_file(
            step_dir, stderr_file, str(error).encode("utf-8", errors="replace")
        )
        return (
            AgentResponse(
                outcome="failed",
                summary=f"agent command unavailable: {error}",
            ),
            None,
        )

    # Guard against a sandboxed agent swapping step_dir artifacts for symlinks
    # targeting outside step_dir before the unsandboxed parent reads/writes them (H4).
    tamper_err = (
        _safe_write_step_file(
            step_dir, stdout_file, proc.stdout.encode("utf-8", errors="replace")
        )
        or _safe_write_step_file(
            step_dir, stderr_file, proc.stderr.encode("utf-8", errors="replace")
        )
    )
    if tamper_err is not None:
        return (
            AgentResponse(
                outcome="failed",
                summary=f"refusing symlinked agent step artifact: {tamper_err}",
                usage=AgentUsage(cost_usd=None),
            ),
            proc.returncode,
        )

    try:
        ensure_no_symlink_subpath(step_dir, res_path.name)
    except ValueError as err:
        return (
            AgentResponse(
                outcome="failed",
                summary=f"refusing symlinked agent response file: {err}",
                usage=AgentUsage(cost_usd=None),
            ),
            proc.returncode,
        )

    if res_path.is_file():
        response = load_agent_response(res_path)
        if agent.adapter in PROVIDER_ADAPTERS:
            cli_usage, usage_err = extract_provider_usage(agent.adapter, proc.stdout)
            if usage_err is not None:
                response = AgentResponse(
                    outcome="failed",
                    summary=f"{agent.adapter} adapter emitted malformed usage statistics: {usage_err}",
                    usage=AgentUsage(cost_usd=None),
                )
            elif cli_usage is not None:
                response = AgentResponse(
                    outcome=response.outcome,
                    summary=response.summary,
                    changed_files=response.changed_files,
                    question=response.question,
                    usage=merge_authoritative_usage(response.usage, cli_usage),
                )
                write_err = _safe_write_step_file(
                    step_dir,
                    res_path,
                    (json.dumps(response.to_dict(), ensure_ascii=False, indent=2) + "\n").encode(
                        "utf-8"
                    ),
                )
                if write_err is not None:
                    return (
                        AgentResponse(
                            outcome="failed",
                            summary=f"refusing tampered agent response file: {write_err}",
                            usage=AgentUsage(cost_usd=None),
                        ),
                        proc.returncode,
                    )
    elif res_path.exists() or res_path.is_symlink():
        return (
            AgentResponse(
                outcome="failed",
                summary=f"refusing non-regular agent response file: {res_path.name}",
                usage=AgentUsage(cost_usd=None),
            ),
            proc.returncode,
        )
    elif agent.adapter in PROVIDER_ADAPTERS:
        response = parse_provider_stdout(agent.adapter, proc.stdout, proc.returncode)
        write_err = _safe_write_step_file(
            step_dir,
            res_path,
            (json.dumps(response.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        if write_err is not None:
            return (
                AgentResponse(
                    outcome="failed",
                    summary=f"refusing tampered agent response file: {write_err}",
                    usage=AgentUsage(cost_usd=None),
                ),
                proc.returncode,
            )
    else:
        response = load_agent_response(res_path)

    if proc.returncode != 0 and response.outcome == "completed":
        response = AgentResponse(
            outcome="failed",
            summary=f"agent exited with code {proc.returncode}: {response.summary}",
            changed_files=response.changed_files,
            question=response.question,
            usage=response.usage,
        )
    return response, proc.returncode
