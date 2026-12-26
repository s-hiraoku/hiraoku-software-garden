"""Strict allowlist-based environment sanitization for untrusted agent and check subprocesses (§9.1 / §9.4)."""

from __future__ import annotations

import os
import re
from typing import Iterable, Mapping


ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Non-secret baseline variables required by POSIX shells, locales, TLS trust stores,
# and common polyglot toolchains (Python / Node / Go / Rust / Nix / Volta).
BASE_ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "LC_NUMERIC",
        "LC_TIME",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        "PWD",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "DISPLAY",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONUNBUFFERED",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
        "UV_CACHE_DIR",
        "PIP_CACHE_DIR",
        "NODE_PATH",
        "NODE_OPTIONS",
        "VOLTA_HOME",
        "NVM_DIR",
        "FNM_DIR",
        "PNPM_HOME",
        "GOPATH",
        "GOROOT",
        "GOMODCACHE",
        "GOCACHE",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "NIX_PROFILES",
        "NIX_SSL_CERT_FILE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "CI",
        "NO_COLOR",
        "FORCE_COLOR",
        "COLORTERM",
        "EDITOR",
        "VISUAL",
        "NO_PROXY",
        "no_proxy",
    }
)

# The addresses and keys of `[hooks]` all start with this, so that none can reach an agent.
HOOK_ENV_PREFIX = "GARDEN_HOOK_"

# Target-write, state-store, and git/ssh credential variables that must NEVER be passed
# to agent or check subprocesses, even if mistakenly listed in `env_allow`.
FORBIDDEN_ENV_ALLOW_KEYS: frozenset[str] = frozenset(
    {
        "GH_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_PAT",
        "GARDEN_TARGET_TOKEN",
        "GARDEN_STATE_TOKEN",
        "GARDEN_CONTROL_PLANE_TOKEN",
        "GIT_ASKPASS",
        "GIT_HTTP_EXTRAHEADER",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CREDENTIAL_HELPER",
        "SSH_ASKPASS",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "ACTIONS_RUNTIME_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    }
)

# Keys and switches that bill per use. Agents run on a subscription only, so none of these ever
# reaches a subprocess, even when it is still set in the environment or listed in `env_allow`.
PAY_PER_USE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_VERTEX",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "OPENAI_API_KEY",
    }
)

# Backwards-compatible default agent provider auth keys used ONLY when an `[agents.<name>]`
# definition omits `env_allow` completely. Never applied to `[checks.*]`.
DEFAULT_ADAPTER_ALLOWED_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "claude": (
        # Long-lived subscription token from `claude setup-token` (Pro/Max plans).
        "CLAUDE_CODE_OAUTH_TOKEN",
    ),
    "gemini": ("GOOGLE_CLOUD_PROJECT",),
    "codex": (),
    "antigravity": (),
    "custom": (),
    "mock": (),
}

# Agent provider auth/endpoint keys must NEVER be granted to untrusted `[checks.*]` subprocesses (§9.1).
FORBIDDEN_CHECK_ENV_ALLOW_KEYS: frozenset[str] = (
    FORBIDDEN_ENV_ALLOW_KEYS
    | PAY_PER_USE_ENV_KEYS
    | {key.upper() for keys in DEFAULT_ADAPTER_ALLOWED_ENV_KEYS.values() for key in keys}
)


def build_allowed_env(
    *,
    kind: str,
    adapter: str | None = None,
    env_allow: Iterable[str] = (),
    env_allow_declared: bool = False,
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a sanitized environment dictionary using a strict allowlist.

    - Always includes `BASE_ALLOWED_ENV_KEYS` present in `source_env`.
    - For `kind == "check"`: adds ONLY keys explicitly declared in `env_allow`.
    - For `kind == "agent"`: adds keys declared in `env_allow`; when `env_allow` was not
      declared on the agent config (backwards compatibility), falls back to
      `DEFAULT_ADAPTER_ALLOWED_ENV_KEYS.get(adapter, ())`.
    - Keys in `FORBIDDEN_ENV_ALLOW_KEYS` and `PAY_PER_USE_ENV_KEYS`, and keys that start with
      `HOOK_ENV_PREFIX` (case-insensitive) are unconditionally excluded.
    """
    if kind not in ("agent", "check"):
        raise ValueError(f"unsupported env sanitization kind: {kind!r}")
    env_src = os.environ if source_env is None else source_env

    allowed: set[str] = set(BASE_ALLOWED_ENV_KEYS)
    explicit = [k.strip() for k in env_allow if isinstance(k, str) and k.strip()]
    if kind == "agent":
        if env_allow_declared or explicit:
            allowed.update(explicit)
        elif adapter:
            allowed.update(DEFAULT_ADAPTER_ALLOWED_ENV_KEYS.get(adapter, ()))
    else:
        allowed.update(explicit)

    forbidden = (
        FORBIDDEN_CHECK_ENV_ALLOW_KEYS
        if kind == "check"
        else FORBIDDEN_ENV_ALLOW_KEYS | PAY_PER_USE_ENV_KEYS
    )
    result: dict[str, str] = {}
    for key, val in env_src.items():
        if key.upper() in forbidden or key.upper().startswith(HOOK_ENV_PREFIX):
            continue
        if key in allowed:
            result[key] = val
    return result
