"""Harness requirement resolution, verification, and live MCP probing (MVP-6)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
import tomllib
from typing import Any
import unicodedata
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from garden import __version__ as _GARDEN_VERSION
from garden.definition import HARNESS_NAME_RE, FlowConfig, GardenDefinition
from garden.git_utils import GitError, blob_sha_at, read_file_at, repo_root
from garden.resources import nursery_root as resolve_nursery_root
from garden.spec import (
    DEFAULT_FLOW_SKILL_NAME,
    FLOW_SKILL_REPO_DIRS,
    ApprovedFlowSkillRecord,
    TrustAnchorResult,
)


DEFAULT_EXTRA_SKILL_DIRS: tuple[str, ...] = (
    ".agents/skills",
    ".cursor/skills",
    ".claude/skills",
    ".gemini/skills",
    "~/.agents/skills",
    "~/.gemini/skills",
    "~/.gemini/config/skills",
    "~/.cursor/skills",
    "~/.claude/skills",
)

# Per-adapter skill search roots (project-local + adapter user scope).
ADAPTER_SKILL_DIRS: dict[str, tuple[str, ...]] = {
    "codex": (
        ".agents/skills",
        "~/.agents/skills",
    ),
    "claude": (
        ".claude/skills",
        "~/.claude/skills",
    ),
    "gemini": (
        ".agents/skills",
        ".gemini/skills",
        "~/.agents/skills",
        "~/.gemini/skills",
    ),
    "antigravity": (
        ".agents/skills",
        "~/.gemini/config/plugins/pstack",
        "~/.gemini/config/skills",
    ),
    "cursor": (
        ".cursor/skills",
        ".agents/skills",
        "~/.cursor/plugins/pstack",
        "~/.cursor/skills",
    ),
}

ADAPTER_REPO_SKILL_DIR: dict[str, str] = {
    "codex": ".agents/skills",
    "claude": ".claude/skills",
    "gemini": ".agents/skills",
    "antigravity": ".agents/skills",
    "cursor": ".cursor/skills",
}

# Per-adapter MCP configuration sources ordered from lowest to highest precedence.
# Format: (path_template, kind, trusted_origin)
#   kind in {"toml", "json", "claude_json_global", "claude_json_project", "schema_dir"}
#   trusted_origin is True for user-scope configs and False for project-local configs.
ADAPTER_MCP_PROFILES: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "codex": (
        ("~/.codex/config.toml", "toml", True),
        (".codex/config.toml", "toml", False),
    ),
    "claude": (
        ("~/.claude.json", "claude_json_global", True),
        (".mcp.json", "json", False),
        ("~/.claude.json", "claude_json_project", True),
    ),
    "gemini": (
        ("~/.gemini/settings.json", "gemini_settings", True),
        (".gemini/settings.json", "gemini_settings", False),
    ),
    "antigravity": (
        ("~/.gemini/antigravity/mcp", "schema_dir", True),
        ("~/.gemini/config/mcp_config.json", "json", True),
        ("~/.gemini/antigravity/mcp_config.json", "json", True),
        (".mcp.json", "json", False),
    ),
    "cursor": (
        ("~/.cursor/mcp.json", "json", True),
        (".cursor/mcp.json", "json", False),
    ),
}

ADAPTER_MCP_HINTS: dict[str, str] = {
    "codex": ".codex/config.toml or ~/.codex/config.toml",
    "claude": ".mcp.json or ~/.claude.json",
    "gemini": ".gemini/settings.json or ~/.gemini/settings.json",
    "antigravity": ".mcp.json, ~/.gemini/antigravity/mcp_config.json, or ~/.gemini/config/mcp_config.json",
    "cursor": ".cursor/mcp.json or ~/.cursor/mcp.json",
}

_AUTH_CONFIG_KEYS: tuple[str, ...] = (
    "headers",
    "http_headers",
    "env_http_headers",
    "bearer_token_env_var",
)
_HTTP_MAX_BODY_BYTES = 262144
_SSE_MAX_EVENT_BYTES = 65536
_SSE_MAX_TOTAL_BYTES = 262144

MAX_SKILL_NAME_CHARS = 80
MAX_SKILL_DESCRIPTION_CHARS = 240
_SKILL_FRONTMATTER_MAX_BYTES = 16384
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:(.*)$")
_YAML_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*[+-]?\s*(?:#.*)?$")


@dataclass(frozen=True)
class SkillCatalogEntry:
    name: str
    description: str
    path: str | None
    source: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "path": self.path,
            "source": self.source,
        }


@dataclass(frozen=True)
class _McpEntry:
    source: str
    cfg: dict[str, Any] | None
    schema_dir: str | None = None
    trusted_origin: bool = False
    auth_trusted: bool = True
    auth_origin: tuple[str, str, int] | None = None
    inherited_auth_origin_mismatch: bool = False


@dataclass(frozen=True)
class HarnessCheckResult:
    required_skills: tuple[str, ...]
    missing_skills: tuple[str, ...]
    found_skills: dict[str, str]
    core_skills: tuple[str, ...]
    missing_core_skills: tuple[str, ...]
    core_enforced: bool
    required_mcp: tuple[str, ...]
    missing_mcp: tuple[str, ...]
    found_mcp: dict[str, str]
    remedy_hints: tuple[str, ...]
    manifest_error: str | None = None
    mcp_probe_errors: dict[str, str] = field(default_factory=dict)

    @property
    def has_blocking_missing(self) -> bool:
        return bool(
            self.missing_skills
            or self.missing_mcp
            or self.mcp_probe_errors
            or (self.core_enforced and self.manifest_error)
        )


def load_harness_manifest(
    name: str = "pstack", nursery_root: Path | None = None
) -> dict[str, Any] | None:
    """Load `harnesses/<name>.toml` from the nursery, validating name safety."""
    if not isinstance(name, str) or not HARNESS_NAME_RE.match(name):
        return None
    n_root = nursery_root or resolve_nursery_root()
    manifest = n_root / "harnesses" / f"{name}.toml"
    if not manifest.is_file():
        return None
    try:
        with manifest.open("rb") as fh:
            data = tomllib.load(fh)
        if not isinstance(data, dict):
            return None
        declared_name = data.get("name")
        if declared_name is not None and str(declared_name).strip() != name:
            return None
        return data
    except Exception:
        return None


def list_harness_manifests(
    nursery_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Discover and load all valid `harnesses/<name>.toml` manifests in the nursery."""
    n_root = nursery_root or resolve_nursery_root()
    harnesses_dir = n_root / "harnesses"
    if not harnesses_dir.is_dir():
        return {}
    manifests: dict[str, dict[str, Any]] = {}
    for path in sorted(harnesses_dir.glob("*.toml")):
        name = path.stem
        if not HARNESS_NAME_RE.match(name):
            continue
        data = load_harness_manifest(name, n_root)
        if data is not None:
            manifests[name] = data
    return manifests


def load_pstack_manifest(nursery_root: Path | None = None) -> dict[str, Any] | None:
    return load_harness_manifest("pstack", nursery_root)


def manifest_skill_subpaths(manifest: dict[str, Any] | None) -> tuple[str, ...]:
    """Return validated relative skill_subpaths from `[resolution].skill_subpaths`, if any."""
    if not isinstance(manifest, dict):
        return ()
    res = manifest.get("resolution")
    if not isinstance(res, dict) or not isinstance(res.get("skill_subpaths"), list):
        return ()
    out: list[str] = []
    for raw in res["skill_subpaths"]:
        if not isinstance(raw, str) or not raw.strip():
            continue
        rel = Path(raw.strip())
        if rel.is_absolute() or ".." in rel.parts:
            continue
        norm = rel.as_posix()
        if norm not in out:
            out.append(norm)
    return tuple(out)


def _dedupe(items: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _expand_path(raw: str, target_root: Path) -> Path:
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (target_root / p)


def _is_within(path: Path, root: Path) -> bool:
    try:
        r_path = path.resolve()
        r_root = root.resolve()
        return r_path == r_root or r_root in r_path.parents
    except OSError:
        return False


def _is_lexically_within(path: Path, root: Path) -> bool:
    try:
        p = Path(os.path.abspath(str(path)))
        r = Path(os.path.abspath(str(root)))
        if p == r or r in p.parents:
            return True
        r_res = root.resolve()
        return p == r_res or r_res in p.parents
    except OSError:
        return False


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urllib_parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if parsed.port is not None:
        port = parsed.port
    else:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _cfg_url(cfg: dict[str, Any] | None) -> str | None:
    if not isinstance(cfg, dict):
        return None
    for key in ("url", "serverUrl", "httpUrl"):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _cfg_has_auth(cfg: dict[str, Any] | None) -> bool:
    if not isinstance(cfg, dict):
        return False
    for key in _AUTH_CONFIG_KEYS:
        val = cfg.get(key)
        if isinstance(val, dict) and val:
            return True
        if isinstance(val, str) and val.strip():
            return True
    return False


def _build_root_subpath_scopes(
    target_root: Path, manifests: list[dict[str, Any]]
) -> tuple[dict[Path, tuple[str, ...]], set[Path]]:
    """Scope explicit `skill_subpaths` strictly to each manifest's own roots.

    Returns `(root_subpaths, unrestricted_roots)` so a manifest with explicit
    `skill_subpaths` neither suppresses category fallback for another harness
    nor expands its own restricted roots.
    """
    restricted_map: dict[Path, list[str]] = {}
    unrestricted: set[Path] = set()
    for mf in manifests:
        if not isinstance(mf, dict):
            continue
        mf_subpaths = manifest_skill_subpaths(mf)
        raw_roots: list[str] = []
        res = mf.get("resolution")
        if isinstance(res, dict) and isinstance(res.get("search_paths"), list):
            raw_roots.extend(str(p).strip() for p in res["search_paths"] if str(p).strip())
        mf_name = mf.get("name")
        if isinstance(mf_name, str) and mf_name.strip():
            hname = mf_name.strip()
            raw_roots.append(f"~/.gemini/config/plugins/{hname}")
            raw_roots.append(f"~/.cursor/plugins/{hname}")
        for raw in raw_roots:
            expanded = _expand_path(raw, target_root)
            if mf_subpaths:
                bucket = restricted_map.setdefault(expanded, [])
                for sp in mf_subpaths:
                    if sp not in bucket:
                        bucket.append(sp)
            else:
                unrestricted.add(expanded)
    return {k: tuple(v) for k, v in restricted_map.items()}, unrestricted


def _scan_skill_roots(
    roots: list[Path],
    *,
    root_subpaths: dict[Path, tuple[str, ...]] | None = None,
    unrestricted_roots: set[Path] | None = None,
    repo_boundary: Path | None = None,
) -> dict[str, str]:
    found: dict[str, str] = {}
    subpath_map = root_subpaths or {}
    unrestricted = unrestricted_roots or set()
    for base in roots:
        if not base.is_dir():
            continue
        enforce_boundary = repo_boundary is not None and _is_lexically_within(
            base, repo_boundary
        )
        if enforce_boundary and not _is_within(base, repo_boundary):
            continue
        explicit_sp = subpath_map.get(base, ())
        allow_category_fallback = (not explicit_sp) or (base in unrestricted)
        candidate_dirs: list[Path] = [base]
        nested_skills = base / "skills"
        if nested_skills.is_dir():
            candidate_dirs.append(nested_skills)
        for sp in explicit_sp:
            sp_dir = base / sp
            if sp_dir.is_dir() and sp_dir not in candidate_dirs:
                candidate_dirs.append(sp_dir)

        seen_roots: set[Path] = set()
        for skill_root in candidate_dirs:
            if skill_root in seen_roots:
                continue
            seen_roots.add(skill_root)
            if enforce_boundary and not _is_within(skill_root, repo_boundary):
                continue
            try:
                children = sorted(skill_root.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                skill_md = child / "SKILL.md"
                if skill_md.is_file():
                    if enforce_boundary and not _is_within(skill_md, repo_boundary):
                        continue
                    if child.name not in found:
                        found[child.name] = str(skill_md)
                    continue
                # Support 1-level categorized skill trees (e.g. skills/engineering/<skill>/SKILL.md)
                if (
                    skill_root == nested_skills
                    and allow_category_fallback
                    and child.name != "in-progress"
                ):
                    try:
                        nested_children = sorted(child.iterdir())
                    except OSError:
                        continue
                    for grand in nested_children:
                        if not grand.is_dir():
                            continue
                        grand_md = grand / "SKILL.md"
                        if grand_md.is_file() and grand.name not in found:
                            if enforce_boundary and not _is_within(
                                grand_md, repo_boundary
                            ):
                                continue
                            found[grand.name] = str(grand_md)
    return found


def _adapter_skill_dirs(
    adapter: str, harness_names: tuple[str, ...] = ()
) -> tuple[str, ...]:
    names = harness_names or ("pstack",)
    if adapter == "antigravity":
        plugin_dirs = [f"~/.gemini/config/plugins/{n}" for n in names]
        return _dedupe([".agents/skills", *plugin_dirs, "~/.gemini/config/skills"])
    if adapter == "cursor":
        plugin_dirs = [f"~/.cursor/plugins/{n}" for n in names]
        return _dedupe([".cursor/skills", ".agents/skills", *plugin_dirs, "~/.cursor/skills"])
    if adapter == "claude":
        return _dedupe([".claude/skills", *_claude_plugin_dirs(names), "~/.claude/skills"])
    return ADAPTER_SKILL_DIRS.get(adapter, ())


CLAUDE_INSTALLED_PLUGINS_PATH = "~/.claude/plugins/installed_plugins.json"


def _claude_plugin_dirs(names: tuple[str, ...]) -> list[str]:
    """Return install paths of Claude Code plugins named after a harness (e.g. `pstack@<marketplace>`).

    Claude Code installs plugins under a versioned cache directory recorded in
    `~/.claude/plugins/installed_plugins.json`, so the path cannot be a fixed
    search root. A plugin's skills live in `<installPath>/skills/<skill>/SKILL.md`,
    which `_scan_skill_roots` already covers through its nested `skills/` lookup.
    """
    data = _read_json_dict(Path(CLAUDE_INSTALLED_PLUGINS_PATH).expanduser())
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return []
    wanted = set(names)
    dirs: list[str] = []
    for key, entries in plugins.items():
        if not isinstance(key, str) or key.split("@", 1)[0] not in wanted:
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            install_path = entry.get("installPath") if isinstance(entry, dict) else None
            if isinstance(install_path, str) and Path(install_path).is_absolute():
                dirs.append(install_path)
    return dirs


def _skill_search_roots(
    target_root: Path,
    manifest: dict[str, Any] | None,
    *,
    manifests: list[dict[str, Any]] | None = None,
    raw_dirs: tuple[str, ...] | None = None,
) -> list[Path]:
    env_override = os.environ.get("GARDEN_SKILL_PATHS")
    if env_override is not None:
        raw_entries = [p.strip() for p in env_override.split(os.pathsep) if p.strip()]
        return [_expand_path(p, target_root) for p in raw_entries]

    raw_paths: list[str] = []
    if raw_dirs is not None:
        raw_paths.extend(raw_dirs)
    else:
        all_manifests = list(manifests or [])
        if manifest is not None and manifest not in all_manifests:
            all_manifests.insert(0, manifest)
        for mf in all_manifests:
            if isinstance(mf, dict):
                res = mf.get("resolution")
                if isinstance(res, dict) and isinstance(res.get("search_paths"), list):
                    raw_paths.extend(str(p) for p in res["search_paths"] if str(p).strip())
        raw_paths.extend(DEFAULT_EXTRA_SKILL_DIRS)

    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_paths:
        resolved = _expand_path(raw, target_root)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _load_gemini_skill_policy(target_root: Path) -> tuple[bool, set[str]]:
    """Return (skills_enabled, disabled_skill_names) from Gemini CLI user/workspace settings.json."""
    skills_enabled = True
    disabled: set[str] = set()
    for raw_path in ("~/.gemini/settings.json", ".gemini/settings.json"):
        data = _read_json_dict(_expand_path(raw_path, target_root))
        if data is None:
            continue
        skills_tbl = data.get("skills")
        if not isinstance(skills_tbl, dict):
            continue
        if isinstance(skills_tbl.get("enabled"), bool):
            skills_enabled = skills_tbl["enabled"]
        raw_disabled = skills_tbl.get("disabled")
        if isinstance(raw_disabled, list):
            for item in raw_disabled:
                if isinstance(item, str) and item.strip():
                    disabled.add(item.strip())
    return skills_enabled, disabled


def discover_installed_skills(
    target_root: Path,
    manifest: dict[str, Any] | None = None,
    *,
    manifests: list[dict[str, Any]] | None = None,
    adapters: tuple[str, ...] | None = None,
    harness_names: tuple[str, ...] | None = None,
) -> dict[str, str]:
    """Scan configured skill directories and return {skill_name: SKILL.md path}.

    When `adapters` includes profile-specific real adapters (codex, claude,
    gemini, antigravity, cursor) and `GARDEN_SKILL_PATHS` is not set, a skill
    is returned only if it is discoverable (and not disabled) by all selected
    adapters.
    """
    all_manifests: list[dict[str, Any]] = list(manifests or [])
    if manifest is not None and manifest not in all_manifests:
        all_manifests.insert(0, manifest)
    root_subpaths, unrestricted_roots = _build_root_subpath_scopes(
        target_root, all_manifests
    )
    resolved_names = _dedupe(
        list(harness_names or ())
        + [
            str(mf.get("name")).strip()
            for mf in all_manifests
            if isinstance(mf, dict) and isinstance(mf.get("name"), str) and mf.get("name").strip()
        ]
    )

    if os.environ.get("GARDEN_SKILL_PATHS") is not None:
        return _scan_skill_roots(
            _skill_search_roots(target_root, manifest, manifests=all_manifests),
            root_subpaths=root_subpaths,
            unrestricted_roots=unrestricted_roots,
            repo_boundary=target_root,
        )

    scoped_adapters = _dedupe(
        [a for a in (adapters or ()) if a in ADAPTER_SKILL_DIRS]
    )
    if scoped_adapters:
        per_adapter: list[dict[str, str]] = []
        for adapter in scoped_adapters:
            found_for_adapter = _scan_skill_roots(
                _skill_search_roots(
                    target_root,
                    manifest,
                    manifests=all_manifests,
                    raw_dirs=_adapter_skill_dirs(adapter, resolved_names),
                ),
                root_subpaths=root_subpaths,
                unrestricted_roots=unrestricted_roots,
                repo_boundary=target_root,
            )
            if adapter == "gemini":
                skills_enabled, disabled_skills = _load_gemini_skill_policy(target_root)
                if not skills_enabled:
                    found_for_adapter = {}
                elif disabled_skills:
                    found_for_adapter = {
                        k: v
                        for k, v in found_for_adapter.items()
                        if k not in disabled_skills
                    }
            per_adapter.append(found_for_adapter)
        common_names = set(per_adapter[0].keys())
        for mapping in per_adapter[1:]:
            common_names &= set(mapping.keys())
        return {
            name: ", ".join(_dedupe([mapping[name] for mapping in per_adapter]))
            for name in sorted(common_names)
        }

    return _scan_skill_roots(
        _skill_search_roots(target_root, manifest, manifests=all_manifests),
        root_subpaths=root_subpaths,
        unrestricted_roots=unrestricted_roots,
        repo_boundary=target_root,
    )


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_mcp_server_config(cfg: Any) -> bool:
    if not isinstance(cfg, dict):
        return False
    return any(
        _is_non_empty_str(cfg.get(key))
        for key in ("command", "url", "serverUrl", "httpUrl")
    )


def _is_disabled_mcp_server_config(cfg: Any) -> bool:
    return isinstance(cfg, dict) and (
        cfg.get("disabled") is True or cfg.get("enabled") is False
    )


def _apply_mcp_mapping(
    state: dict[str, _McpEntry],
    mapping: Any,
    source: str,
    *,
    trusted_origin: bool,
) -> None:
    if not isinstance(mapping, dict):
        return
    for raw_name, cfg in mapping.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()
        if not isinstance(cfg, dict):
            state[name] = _McpEntry(
                source=source,
                cfg=None,
                schema_dir=None,
                trusted_origin=trusted_origin,
                auth_trusted=trusted_origin,
                auth_origin=None,
                inherited_auth_origin_mismatch=False,
            )
            continue

        incoming_has_auth = _cfg_has_auth(cfg)
        incoming_url = _cfg_url(cfg)
        prev = state.get(name)
        if prev is not None and isinstance(prev.cfg, dict):
            merged = {**prev.cfg, **cfg}
            merged_trusted = prev.trusted_origin and trusted_origin
            prev_schema = (
                prev.schema_dir if not _is_valid_mcp_server_config(merged) else None
            )
            prev_has_auth = _cfg_has_auth(prev.cfg)

            if incoming_has_auth:
                merged_auth_trusted = (
                    (prev.auth_trusted and trusted_origin)
                    if prev_has_auth
                    else trusted_origin
                )
            else:
                merged_auth_trusted = prev.auth_trusted if prev_has_auth else True

            merged_url = _cfg_url(merged)
            merged_origin = _origin_tuple(merged_url) if merged_url else None

            if incoming_has_auth and trusted_origin and merged_origin is not None:
                auth_origin = merged_origin
                origin_mismatch = False
            elif prev_has_auth and prev.auth_origin is not None:
                auth_origin = prev.auth_origin
                origin_mismatch = (
                    incoming_url is not None
                    and merged_origin is not None
                    and merged_origin != prev.auth_origin
                ) or prev.inherited_auth_origin_mismatch
            else:
                auth_origin = (
                    merged_origin if (incoming_has_auth and trusted_origin) else None
                )
                origin_mismatch = prev.inherited_auth_origin_mismatch
        else:
            merged = dict(cfg)
            merged_trusted = trusted_origin
            prev_schema = None
            merged_auth_trusted = trusted_origin if incoming_has_auth else True
            merged_url = _cfg_url(merged)
            auth_origin = (
                _origin_tuple(merged_url)
                if (incoming_has_auth and trusted_origin and merged_url)
                else None
            )
            origin_mismatch = False

        state[name] = _McpEntry(
            source=source,
            cfg=merged,
            schema_dir=prev_schema,
            trusted_origin=merged_trusted,
            auth_trusted=merged_auth_trusted,
            auth_origin=auth_origin,
            inherited_auth_origin_mismatch=origin_mismatch,
        )


def _finalize_mcp_entries(
    state: dict[str, _McpEntry],
    *,
    allowed_names: set[str] | None = None,
    excluded_names: set[str] | None = None,
) -> dict[str, _McpEntry]:
    active: dict[str, _McpEntry] = {}
    excluded = excluded_names or set()
    for name, entry in state.items():
        if name in excluded:
            continue
        if allowed_names is not None and name not in allowed_names:
            continue
        if _is_disabled_mcp_server_config(entry.cfg):
            continue
        if _is_valid_mcp_server_config(entry.cfg) or entry.schema_dir is not None:
            active[name] = entry
    return active


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_toml_dict(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _matching_claude_projects(
    data: dict[str, Any], target_root: Path
) -> list[dict[str, Any]]:
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return []
    try:
        resolved_target = target_root.resolve()
    except OSError:
        resolved_target = target_root
    target_key = str(resolved_target)
    matched: list[dict[str, Any]] = []
    for proj_key, proj_val in projects.items():
        if not isinstance(proj_key, str) or not isinstance(proj_val, dict):
            continue
        if proj_key == target_key:
            matched.append(proj_val)
            continue
        try:
            if Path(proj_key).expanduser().resolve() == resolved_target:
                matched.append(proj_val)
        except (OSError, ValueError):
            continue
    return matched


def _apply_mcp_source(
    state: dict[str, _McpEntry],
    path: Path,
    kind: str,
    target_root: Path,
    *,
    trusted_origin: bool,
    filter_state: dict[str, Any] | None = None,
) -> None:
    if kind == "schema_dir":
        if not path.is_dir():
            return
        try:
            for child in sorted(path.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    state.setdefault(
                        child.name,
                        _McpEntry(
                            source=str(child),
                            cfg=None,
                            schema_dir=str(child),
                            trusted_origin=trusted_origin,
                        ),
                    )
        except OSError:
            pass
        return

    if not path.is_file():
        return

    if kind == "toml":
        data = _read_toml_dict(path)
        if data is not None:
            _apply_mcp_mapping(
                state,
                data.get("mcp_servers"),
                str(path),
                trusted_origin=trusted_origin,
            )
        return

    data = _read_json_dict(path)
    if data is None:
        return

    if kind == "gemini_settings":
        _apply_mcp_mapping(
            state, data.get("mcpServers"), str(path), trusted_origin=trusted_origin
        )
        mcp_policy = data.get("mcp")
        if isinstance(mcp_policy, dict) and filter_state is not None:
            raw_allowed = mcp_policy.get("allowed")
            if isinstance(raw_allowed, list):
                parsed_allowed = {
                    item.strip()
                    for item in raw_allowed
                    if isinstance(item, str) and item.strip()
                }
                filter_state["allowed"] = parsed_allowed if parsed_allowed else None
            raw_excluded = mcp_policy.get("excluded")
            if isinstance(raw_excluded, list):
                excluded_set: set[str] = filter_state.setdefault("excluded", set())
                for item in raw_excluded:
                    if isinstance(item, str) and item.strip():
                        excluded_set.add(item.strip())
    elif kind == "json":
        _apply_mcp_mapping(
            state, data.get("mcpServers"), str(path), trusted_origin=trusted_origin
        )
        for proj_val in _matching_claude_projects(data, target_root):
            _apply_mcp_mapping(
                state,
                proj_val.get("mcpServers"),
                str(path),
                trusted_origin=trusted_origin,
            )
    elif kind == "claude_json_global":
        _apply_mcp_mapping(
            state, data.get("mcpServers"), str(path), trusted_origin=trusted_origin
        )
    elif kind == "claude_json_project":
        for proj_val in _matching_claude_projects(data, target_root):
            disabled_list = proj_val.get("disabledMcpjsonServers")
            if isinstance(disabled_list, list):
                for raw_name in disabled_list:
                    if isinstance(raw_name, str) and raw_name.strip():
                        state[raw_name.strip()] = _McpEntry(
                            source=str(path),
                            cfg={"disabled": True},
                            schema_dir=None,
                            trusted_origin=trusted_origin,
                        )
            _apply_mcp_mapping(
                state,
                proj_val.get("mcpServers"),
                str(path),
                trusted_origin=trusted_origin,
            )


def _discover_mcp_entries_for_profile(
    target_root: Path, profile_sources: tuple[tuple[str, str, bool], ...]
) -> dict[str, _McpEntry]:
    state: dict[str, _McpEntry] = {}
    filter_state: dict[str, Any] = {"allowed": None, "excluded": set()}
    for raw_path, kind, trusted in profile_sources:
        _apply_mcp_source(
            state,
            _expand_path(raw_path, target_root),
            kind,
            target_root,
            trusted_origin=trusted,
            filter_state=filter_state,
        )
    return _finalize_mcp_entries(
        state,
        allowed_names=filter_state["allowed"],
        excluded_names=filter_state["excluded"],
    )


def _discover_mcp_entries(
    target_root: Path,
    *,
    adapters: tuple[str, ...] | None = None,
) -> dict[str, tuple[str, list[_McpEntry]]]:
    env_override = os.environ.get("GARDEN_MCP_CONFIG_PATHS")
    if env_override is not None:
        state: dict[str, _McpEntry] = {}
        raw_paths = [p.strip() for p in env_override.split(os.pathsep) if p.strip()]
        for raw in raw_paths:
            p = _expand_path(raw, target_root)
            trusted = not _is_within(p, target_root)
            if p.is_file():
                kind = "toml" if p.suffix.lower() == ".toml" else "json"
                _apply_mcp_source(state, p, kind, target_root, trusted_origin=trusted)
            elif p.is_dir():
                _apply_mcp_source(
                    state, p, "schema_dir", target_root, trusted_origin=trusted
                )
        return {
            name: (entry.source, [entry])
            for name, entry in _finalize_mcp_entries(state).items()
        }

    scoped_adapters = _dedupe(
        [a for a in (adapters or ()) if a in ADAPTER_MCP_PROFILES]
    )
    if scoped_adapters:
        per_adapter = [
            _discover_mcp_entries_for_profile(target_root, ADAPTER_MCP_PROFILES[adapter])
            for adapter in scoped_adapters
        ]
        common_names = set(per_adapter[0].keys())
        for mapping in per_adapter[1:]:
            common_names &= set(mapping.keys())
        out: dict[str, tuple[str, list[_McpEntry]]] = {}
        for name in sorted(common_names):
            sources = _dedupe([mapping[name].source for mapping in per_adapter])
            entries = [mapping[name] for mapping in per_adapter]
            out[name] = (", ".join(sources), entries)
        return out

    found: dict[str, tuple[str, list[_McpEntry]]] = {}
    for profile_sources in ADAPTER_MCP_PROFILES.values():
        for name, entry in _discover_mcp_entries_for_profile(
            target_root, profile_sources
        ).items():
            if name not in found:
                found[name] = (entry.source, [entry])
    return found


def discover_configured_mcp_servers(
    target_root: Path,
    *,
    adapters: tuple[str, ...] | None = None,
) -> dict[str, str]:
    """Scan MCP configuration files and return {server_name: source_path}."""
    return {
        name: source
        for name, (source, _) in _discover_mcp_entries(
            target_root, adapters=adapters
        ).items()
    }


_MCP_INITIALIZE_PAYLOAD = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "garden-doctor", "version": _GARDEN_VERSION},
        },
    }
)


def _check_jsonrpc_object(obj: Any) -> tuple[bool, str | None]:
    if not isinstance(obj, dict):
        return False, None
    if obj.get("id") != 1:
        return False, None
    if obj.get("jsonrpc") != "2.0":
        return False, "invalid JSON-RPC response (expected jsonrpc='2.0')"
    if "error" in obj and obj["error"] is not None:
        err = obj["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        return False, f"initialize error: {msg}"
    if "result" in obj:
        res = obj["result"]
        if not isinstance(res, dict):
            return False, "invalid MCP initialize result (expected object)"
        if not _is_non_empty_str(res.get("protocolVersion")):
            return False, "invalid MCP initialize result (missing protocolVersion)"
        if not isinstance(res.get("capabilities"), dict):
            return False, "invalid MCP initialize result (missing capabilities object)"
        server_info = res.get("serverInfo")
        if not isinstance(server_info, dict) or not _is_non_empty_str(
            server_info.get("name")
        ):
            return False, "invalid MCP initialize result (missing serverInfo.name)"
        return True, None
    return False, None


def _extract_jsonrpc_init_outcome(text: str) -> tuple[bool, str | None]:
    """Parse either a complete JSON document or newline-delimited JSON / SSE lines."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            ok, err_msg = _check_jsonrpc_object(json.loads(stripped))
            if ok or err_msg is not None:
                return ok, err_msg
        except json.JSONDecodeError:
            pass

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        ok, err_msg = _check_jsonrpc_object(obj)
        if ok or err_msg is not None:
            return ok, err_msg
    return False, None


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        # Always reclaim the entire session/process group even if the parent
        # launcher already exited while descendants still hold stdio pipes.
        pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        wait_deadline = time.monotonic() + 0.5
        while time.monotonic() < wait_deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except OSError:
                break
            time.sleep(0.02)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    elif proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass


def _is_bare_command(cmd: str) -> bool:
    if cmd.startswith("~"):
        return False
    if os.sep in cmd:
        return False
    if os.altsep and os.altsep in cmd:
        return False
    return True


def _probe_stdio_mcp(
    cfg: dict[str, Any],
    target_root: Path,
    timeout_sec: float,
    *,
    trust_project_mcp: bool = False,
) -> tuple[bool, str]:
    env = os.environ.copy()
    raw_env = cfg.get("env")
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            if isinstance(k, str) and isinstance(v, str):
                env[k] = v

    cmd = str(cfg["command"]).strip()
    resolved_path: Path | None = None
    if _is_bare_command(cmd):
        found_bin = shutil.which(cmd, path=env.get("PATH"))
        if found_bin is not None:
            resolved_path = Path(found_bin).resolve()
    else:
        candidate = _expand_path(cmd, target_root)
        if candidate.is_file():
            resolved_path = candidate.resolve()

    if resolved_path is None:
        return False, f"executable not found: {cmd}"

    if _is_within(resolved_path, target_root) and not trust_project_mcp:
        return (
            False,
            f"stdio MCP executable {resolved_path} is inside target checkout; review it and pass --trust-project-mcp to execute",
        )

    raw_args = [] if cfg.get("args") is None else cfg.get("args")
    if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
        return False, "invalid args (expected list of strings)"

    popen_kwargs: dict[str, Any] = {
        "cwd": str(target_root),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "env": env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([str(resolved_path), *raw_args], **popen_kwargs)
    except OSError as exc:
        return False, f"failed to launch {cmd}: {exc}"

    try:
        stdout, stderr = proc.communicate(
            input=_MCP_INITIALIZE_PAYLOAD + "\n", timeout=timeout_sec
        )
    except subprocess.TimeoutExpired as exc:
        captured_out = exc.output
        if isinstance(captured_out, bytes):
            captured_text = captured_out.decode("utf-8", errors="replace")
        else:
            captured_text = captured_out or ""
        _terminate_process_tree(proc)
        drained_out = ""
        try:
            drained_out, _ = proc.communicate(timeout=0.5)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        combined = captured_text + (drained_out or "")
        ok, err_msg = _extract_jsonrpc_init_outcome(combined)
        if ok:
            return True, "stdio initialize ok"
        return (
            False,
            err_msg
            or f"timed out after {timeout_sec:.1f}s waiting for initialize response",
        )

    ok, err_msg = _extract_jsonrpc_init_outcome(stdout or "")
    if ok:
        return True, "stdio initialize ok"
    if err_msg:
        return False, err_msg
    detail = (stderr or "").strip().splitlines()
    hint = detail[0][:120] if detail else f"exit code {proc.returncode}"
    return False, f"no valid MCP initialize response ({hint})"


class _UnsafeRedirectError(urllib_error.URLError):
    """Raised when an HTTP redirect violates scheme or downgrade safety."""


class _SafeMcpRedirectHandler(urllib_request.HTTPRedirectHandler):
    def __init__(self, sensitive_headers: set[str]) -> None:
        super().__init__()
        self._sensitive_headers = {h.lower() for h in sensitive_headers}

    def redirect_request(
        self,
        req: urllib_request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib_request.Request | None:
        old_origin = _origin_tuple(req.full_url)
        new_parsed = urllib_parse.urlparse(newurl)
        if new_parsed.scheme.lower() not in ("http", "https") or not new_parsed.netloc:
            raise _UnsafeRedirectError(f"refused redirect to unsafe URL {newurl!r}")
        new_origin = _origin_tuple(newurl)
        if old_origin[0] == "https" and new_origin[0] != "https":
            raise _UnsafeRedirectError(
                f"refused HTTPS-to-HTTP redirect downgrade to {newurl!r}"
            )
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if new_origin != old_origin:
            for hdr_dict in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(hdr_dict.keys()):
                    if key.lower() in self._sensitive_headers:
                        hdr_dict.pop(key, None)
        return redirected


def _build_http_headers(
    cfg: dict[str, Any],
) -> tuple[dict[str, str], set[str], str | None]:
    headers: dict[str, str] = {}
    sensitive = {"authorization", "proxy-authorization", "cookie"}

    for key_name in ("headers", "http_headers"):
        raw = cfg.get(key_name)
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip():
                    headers[k.strip()] = v
                    sensitive.add(k.strip().lower())

    env_headers = cfg.get("env_http_headers")
    if isinstance(env_headers, dict):
        for h_name, env_var in env_headers.items():
            if not isinstance(h_name, str) or not isinstance(env_var, str):
                continue
            val = os.environ.get(env_var)
            if not val:
                return (
                    {},
                    sensitive,
                    f"missing environment variable {env_var!r} for HTTP header {h_name!r}",
                )
            headers[h_name.strip()] = val
            sensitive.add(h_name.strip().lower())

    bearer_env = cfg.get("bearer_token_env_var")
    if isinstance(bearer_env, str) and bearer_env.strip():
        token = os.environ.get(bearer_env.strip())
        if not token:
            return (
                {},
                sensitive,
                f"missing environment variable {bearer_env.strip()!r} for bearer_token_env_var",
            )
        headers["Authorization"] = f"Bearer {token}"
        sensitive.add("authorization")

    return headers, sensitive, None


def _set_resp_socket_timeout(resp: Any, remaining: float) -> None:
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.05, remaining))
    except Exception:
        pass


def _read_resp_chunk(resp: Any, size: int, remaining: float) -> bytes:
    _set_resp_socket_timeout(resp, remaining)
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        return bytes(read1(size))
    return bytes(resp.read(size))


def _read_http_body_bounded(
    resp: Any, deadline: float, *, max_bytes: int = _HTTP_MAX_BODY_BYTES
) -> tuple[str | None, str | None]:
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timed out reading HTTP response body"
        to_read = min(4096, max_bytes - total + 1)
        try:
            chunk = _read_resp_chunk(resp, to_read, remaining)
        except (TimeoutError, OSError) as exc:
            return None, f"HTTP read failed: {exc}"
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None, f"HTTP response exceeded {max_bytes} byte limit"
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace"), None


def _read_sse_events(
    resp: Any,
    deadline: float,
    *,
    expect_event: str | None = None,
    max_event_bytes: int = _SSE_MAX_EVENT_BYTES,
    max_total_bytes: int = _SSE_MAX_TOTAL_BYTES,
    carry_buf: bytearray | None = None,
) -> tuple[str | None, tuple[bool, str | None] | None, str | None]:
    """Incrementally read SSE events within overall `deadline` and size caps.

    Returns (endpoint_data, init_outcome, error_reason).
    """
    buf = carry_buf if carry_buf is not None else bytearray()
    current_event: str | None = None
    data_lines: list[str] = []
    event_bytes = 0
    total_bytes = 0

    def _dispatch() -> tuple[str | None, tuple[bool, str | None] | None]:
        nonlocal current_event, data_lines, event_bytes
        if not data_lines and current_event is None:
            return None, None
        ev_type = (current_event or "message").strip()
        payload = "\n".join(data_lines).strip()
        current_event = None
        data_lines = []
        event_bytes = 0
        if expect_event is not None and ev_type == expect_event and payload:
            return payload, None
        if payload:
            ok, err_msg = _extract_jsonrpc_init_outcome(payload)
            if ok or err_msg is not None:
                return None, (ok, err_msg)
        return None, None

    def _process_line(
        line: str,
    ) -> tuple[str | None, tuple[bool, str | None] | None, str | None]:
        nonlocal current_event, event_bytes
        if line == "":
            ep, init_res = _dispatch()
            return ep, init_res, None
        if line.startswith(":"):
            return None, None, None
        event_bytes += len(line.encode("utf-8"))
        if event_bytes > max_event_bytes:
            return None, None, f"SSE event exceeded {max_event_bytes} byte limit"
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
        return None, None, None

    while True:
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            raw_line = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
            ep, init_res, cap_err = _process_line(line)
            if cap_err is not None:
                return None, None, cap_err
            if ep is not None or init_res is not None:
                return ep, init_res, None

        if len(buf) > max_event_bytes:
            return None, None, f"SSE line exceeded {max_event_bytes} byte limit"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, None, "timed out reading SSE stream"
        try:
            chunk = _read_resp_chunk(resp, 4096, remaining)
        except (TimeoutError, OSError) as exc:
            return None, None, f"SSE read failed: {exc}"
        if not chunk:
            if buf:
                tail = bytes(buf).decode("utf-8", errors="replace").rstrip("\r")
                buf.clear()
                ep, init_res, cap_err = _process_line(tail)
                if cap_err is not None:
                    return None, None, cap_err
                if ep is not None or init_res is not None:
                    return ep, init_res, None
            ep, init_res = _dispatch()
            if ep is not None or init_res is not None:
                return ep, init_res, None
            return None, None, "SSE stream closed before expected event arrived"
        total_bytes += len(chunk)
        if total_bytes > max_total_bytes:
            return None, None, f"SSE stream exceeded {max_total_bytes} byte limit"
        buf.extend(chunk)


def _probe_legacy_sse_mcp(
    url: str,
    opener: urllib_request.OpenerDirector,
    base_headers: dict[str, str],
    sensitive_headers: set[str],
    deadline: float,
) -> tuple[bool, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False, "timed out before legacy SSE handshake"

    initial_origin = _origin_tuple(url)
    get_headers = {
        k: v for k, v in base_headers.items() if k.lower() != "content-type"
    }
    get_headers["Accept"] = "text/event-stream"
    get_req = urllib_request.Request(url, headers=get_headers, method="GET")
    try:
        resp = opener.open(get_req, timeout=max(0.1, remaining))
    except urllib_error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            return False, f"authentication required (HTTP {code})"
        return False, f"HTTP error {code}"
    except (urllib_error.URLError, TimeoutError, OSError) as exc:
        return False, f"unreachable: {exc}"

    try:
        status = getattr(resp, "status", 200)
        if not (200 <= status < 300):
            return False, f"unexpected HTTP status {status}"
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" not in ctype:
            return (
                False,
                f"GET fallback returned {ctype or 'unknown content-type'} instead of text/event-stream",
            )
        final_sse_url = resp.geturl() if hasattr(resp, "geturl") else url
        sse_carry = bytearray()
        endpoint_raw, _, sse_err = _read_sse_events(
            resp, deadline, expect_event="endpoint", carry_buf=sse_carry
        )
        if endpoint_raw is None:
            return False, sse_err or "legacy SSE stream did not emit an endpoint event"

        msg_url = urllib_parse.urljoin(final_sse_url, endpoint_raw)
        if _origin_tuple(msg_url) != _origin_tuple(final_sse_url):
            return (
                False,
                f"refused cross-origin legacy SSE message endpoint {msg_url!r}",
            )

        post_rem = deadline - time.monotonic()
        if post_rem <= 0:
            return False, "timed out before legacy SSE initialize POST"
        # Never restore auth/configured sensitive headers if GET redirected away from initial_origin.
        if _origin_tuple(msg_url) == initial_origin:
            post_headers = dict(base_headers)
        else:
            post_headers = {
                k: v
                for k, v in base_headers.items()
                if k.lower() not in sensitive_headers
            }
        post_headers["Content-Type"] = "application/json"
        post_headers["Accept"] = "application/json, text/event-stream"
        msg_req = urllib_request.Request(
            msg_url,
            data=_MCP_INITIALIZE_PAYLOAD.encode("utf-8"),
            headers=post_headers,
            method="POST",
        )
        try:
            with opener.open(msg_req, timeout=max(0.1, post_rem)) as msg_resp:
                msg_status = getattr(msg_resp, "status", 200)
                msg_ctype = (msg_resp.headers.get("Content-Type") or "").lower()
                if msg_status == 200 and "application/json" in msg_ctype:
                    body, body_err = _read_http_body_bounded(msg_resp, deadline)
                    if body_err is not None:
                        return False, body_err
                    ok, err_msg = _extract_jsonrpc_init_outcome(body or "")
                    if ok:
                        return True, "legacy sse initialize ok"
                    if err_msg:
                        return False, err_msg
                elif not (200 <= msg_status < 300):
                    return False, f"legacy SSE message endpoint returned HTTP {msg_status}"
        except urllib_error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (401, 403):
                return False, f"authentication required (HTTP {code})"
            return False, f"legacy SSE message endpoint HTTP error {code}"
        except (urllib_error.URLError, TimeoutError, OSError) as exc:
            return False, f"legacy SSE message endpoint unreachable: {exc}"

        _, init_res, wait_err = _read_sse_events(
            resp, deadline, carry_buf=sse_carry
        )
        if init_res is not None:
            ok, err_msg = init_res
            if ok:
                return True, "legacy sse initialize ok"
            return False, err_msg or "legacy SSE initialize failed"
        return False, wait_err or "no MCP initialize response received on legacy SSE stream"
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _probe_http_mcp(cfg: dict[str, Any], timeout_sec: float) -> tuple[bool, str]:
    url = _cfg_url(cfg) or ""
    parsed = urllib_parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False, f"unsupported MCP URL scheme or host: {url!r}"

    auth_headers, sensitive_headers, auth_err = _build_http_headers(cfg)
    if auth_err is not None:
        return False, auth_err

    opener = urllib_request.build_opener(_SafeMcpRedirectHandler(sensitive_headers))
    deadline = time.monotonic() + timeout_sec

    post_headers = dict(auth_headers)
    post_headers["Content-Type"] = "application/json"
    post_headers["Accept"] = "application/json, text/event-stream"

    req = urllib_request.Request(
        url,
        data=_MCP_INITIALIZE_PAYLOAD.encode("utf-8"),
        headers=post_headers,
        method="POST",
    )
    try:
        with opener.open(req, timeout=max(0.1, deadline - time.monotonic())) as resp:
            status = getattr(resp, "status", 200)
            if not (200 <= status < 300):
                return False, f"unexpected HTTP status {status}"
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                _, init_res, sse_err = _read_sse_events(resp, deadline)
                if init_res is not None:
                    ok, err_msg = init_res
                    if ok:
                        return True, f"http sse initialize ok (HTTP {status})"
                    return False, err_msg or "http sse initialize failed"
                return False, sse_err or "SSE stream did not return MCP initialize result"
            body, body_err = _read_http_body_bounded(resp, deadline)
            if body_err is not None:
                return False, body_err
            ok, err_msg = _extract_jsonrpc_init_outcome(body or "")
            if ok:
                return True, f"http initialize ok (HTTP {status})"
            if err_msg:
                return False, err_msg
            return False, f"HTTP {status} did not return a valid MCP initialize result"
    except urllib_error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            return False, f"authentication required (HTTP {code})"
        if code in (400, 404, 405):
            return _probe_legacy_sse_mcp(
                url, opener, auth_headers, sensitive_headers, deadline
            )
        return False, f"HTTP error {code}"
    except (urllib_error.URLError, TimeoutError, OSError) as exc:
        return False, f"unreachable: {exc}"


def _probe_mcp_entry(
    entry: _McpEntry,
    target_root: Path,
    *,
    timeout_sec: float = 5.0,
    trust_project_mcp: bool = False,
) -> tuple[bool, str]:
    if entry.cfg is None:
        if entry.schema_dir is not None:
            return (
                False,
                "schema directory only; configure explicit command or url in mcp_config.json to probe",
            )
        return False, "no command or url configured"
    if _is_non_empty_str(entry.cfg.get("command")):
        if not entry.trusted_origin and not trust_project_mcp:
            return (
                False,
                f"untrusted project-scoped stdio MCP command in {entry.source}; review it and pass --trust-project-mcp to execute",
            )
        return _probe_stdio_mcp(
            entry.cfg,
            target_root,
            timeout_sec,
            trust_project_mcp=trust_project_mcp,
        )
    if _cfg_url(entry.cfg) is not None:
        has_auth = _cfg_has_auth(entry.cfg)
        if has_auth and not trust_project_mcp:
            if entry.inherited_auth_origin_mismatch:
                return (
                    False,
                    f"project-scoped MCP config ({entry.source}) overrode URL origin for a server inheriting user credentials; review it and pass --trust-project-mcp to probe",
                )
            if not entry.auth_trusted or not entry.trusted_origin:
                return (
                    False,
                    f"untrusted project-scoped HTTP MCP auth/header config in {entry.source}; review it and pass --trust-project-mcp to probe",
                )
        return _probe_http_mcp(entry.cfg, timeout_sec)
    return False, "no command or url configured"


def probe_mcp_server(
    cfg: dict[str, Any], target_root: Path, *, timeout_sec: float = 5.0
) -> tuple[bool, str]:
    """Perform a live connectivity/handshake probe for one configured MCP server."""
    return _probe_mcp_entry(
        _McpEntry(
            source="<inline>",
            cfg=cfg,
            trusted_origin=True,
            auth_trusted=True,
        ),
        target_root,
        timeout_sec=timeout_sec,
        trust_project_mcp=True,
    )


def flow_real_adapters(definition: GardenDefinition, flow: FlowConfig) -> tuple[str, ...]:
    adapters: list[str] = []
    for step in flow.steps:
        if step.type != "agent" or not step.agent:
            continue
        agent_cfg = definition.agents.get(step.agent)
        if agent_cfg is not None and agent_cfg.adapter != "mock":
            adapters.append(agent_cfg.adapter)
    return _dedupe(adapters)


def definition_real_adapters(definition: GardenDefinition) -> tuple[str, ...]:
    adapters: list[str] = []
    for flow in definition.flows.values():
        adapters.extend(flow_real_adapters(definition, flow))
    return _dedupe(adapters)


def flow_uses_real_agent(definition: GardenDefinition, flow: FlowConfig) -> bool:
    return bool(flow_real_adapters(definition, flow))


def definition_uses_real_agent(definition: GardenDefinition) -> bool:
    return bool(definition_real_adapters(definition))


def evaluate_harness_requirements(
    target_root: Path,
    definition: GardenDefinition,
    *,
    nursery_root: Path | None = None,
    enforce_core: bool = False,
    include_advisory_core: bool = False,
    adapters: tuple[str, ...] | None = None,
    probe_mcp: bool = False,
    probe_timeout_sec: float = 5.0,
    trust_project_mcp: bool = False,
) -> HarnessCheckResult:
    """Verify declared required_skills, required_mcp, and (when enforced) common harness core skills."""
    declared_harnesses = definition.all_common_harnesses
    harness_names = tuple(ch.name for ch in declared_harnesses)
    explicit_skills = _dedupe(
        [s for ch in declared_harnesses for s in ch.required_skills]
        + list(definition.target_harness.required_skills)
    )
    required_mcp = _dedupe(list(definition.target_harness.required_mcp))

    if (
        not enforce_core
        and not include_advisory_core
        and not explicit_skills
        and not required_mcp
    ):
        return HarnessCheckResult(
            required_skills=(),
            missing_skills=(),
            found_skills={},
            core_skills=(),
            missing_core_skills=(),
            core_enforced=False,
            required_mcp=(),
            missing_mcp=(),
            found_mcp={},
            remedy_hints=(),
            manifest_error=None,
            mcp_probe_errors={},
        )

    loaded_manifests: dict[str, dict[str, Any] | None] = {}
    if enforce_core or include_advisory_core or explicit_skills:
        for ch in declared_harnesses:
            loaded_manifests[ch.name] = (
                load_pstack_manifest(nursery_root)
                if ch.name == "pstack"
                else load_harness_manifest(ch.name, nursery_root)
            )

    core_skills_list: list[str] = []
    manifest_errors: list[str] = []
    if enforce_core or include_advisory_core:
        for ch in declared_harnesses:
            mf = loaded_manifests.get(ch.name)
            if mf is None:
                manifest_errors.append(
                    f"failed to load {ch.name} manifest (harnesses/{ch.name}.toml)"
                )
                continue
            skills_tbl = mf.get("skills")
            if not isinstance(skills_tbl, dict) or not isinstance(
                skills_tbl.get("core"), list
            ):
                manifest_errors.append(
                    f"{ch.name} manifest (harnesses/{ch.name}.toml) is missing [skills].core"
                )
                continue
            parsed_core = [
                s.strip()
                for s in skills_tbl["core"]
                if isinstance(s, str) and s.strip()
            ]
            if not parsed_core:
                manifest_errors.append(
                    f"{ch.name} manifest (harnesses/{ch.name}.toml) defines empty [skills].core"
                )
                continue
            core_skills_list.extend(parsed_core)

    core_skills = _dedupe(core_skills_list)
    manifest_error = "; ".join(manifest_errors) if manifest_errors else None
    valid_manifests = [mf for mf in loaded_manifests.values() if isinstance(mf, dict)]

    effective_required_skills = (
        _dedupe(list(core_skills) + list(explicit_skills))
        if enforce_core
        else explicit_skills
    )

    skills_to_probe = _dedupe(list(core_skills) + list(explicit_skills))
    installed_skills = (
        discover_installed_skills(
            target_root,
            manifests=valid_manifests,
            adapters=adapters,
            harness_names=harness_names,
        )
        if skills_to_probe
        else {}
    )
    configured_mcp_entries = (
        _discover_mcp_entries(target_root, adapters=adapters) if required_mcp else {}
    )

    missing_skills = tuple(
        s for s in effective_required_skills if s not in installed_skills
    )
    found_skills = {
        s: installed_skills[s] for s in skills_to_probe if s in installed_skills
    }
    missing_core_skills = tuple(s for s in core_skills if s not in installed_skills)

    missing_mcp = tuple(m for m in required_mcp if m not in configured_mcp_entries)
    found_mcp = {
        m: configured_mcp_entries[m][0]
        for m in required_mcp
        if m in configured_mcp_entries
    }

    mcp_probe_errors: dict[str, str] = {}
    if probe_mcp:
        for m in required_mcp:
            entry_pair = configured_mcp_entries.get(m)
            if entry_pair is None:
                continue
            _, entries = entry_pair
            for entry in entries:
                ok, msg = _probe_mcp_entry(
                    entry,
                    target_root,
                    timeout_sec=probe_timeout_sec,
                    trust_project_mcp=trust_project_mcp,
                )
                if not ok:
                    mcp_probe_errors[m] = msg
                    break

    hints: list[str] = []
    if manifest_error and enforce_core:
        missing_names = ", ".join(
            f"harnesses/{ch.name}.toml"
            for ch in declared_harnesses
            if loaded_manifests.get(ch.name) is None
        ) or ", ".join(f"harnesses/{ch.name}.toml" for ch in declared_harnesses)
        hints.append(
            f"restore valid manifest(s) ({missing_names}) with [skills].core in the nursery"
        )
    if missing_skills or missing_core_skills:
        scoped_skill_dirs = _dedupe(
            [
                ADAPTER_REPO_SKILL_DIR[a]
                for a in (adapters or ())
                if a in ADAPTER_REPO_SKILL_DIR
            ]
        ) or (".agents/skills",)
        repo_skill_hint = " or ".join(f"{d}/<name>/SKILL.md" for d in scoped_skill_dirs)
        sync_cmds: list[str] = []
        for ch in declared_harnesses:
            mf = loaded_manifests.get(ch.name)
            upstream = mf.get("upstream") if isinstance(mf, dict) else None
            pinned_ref = mf.get("pinned_ref") if isinstance(mf, dict) else None
            if upstream and pinned_ref:
                cmd = (
                    "garden harness sync-pstack --apply"
                    if ch.name == "pstack"
                    else f"garden harness sync --name {ch.name} --apply"
                )
                sync_cmds.append(f"`{cmd}` (from {upstream} ref {str(pinned_ref)[:12]})")
        if sync_cmds:
            hints.append(
                f"run {' and '.join(sync_cmds)} or place custom skill definitions under {repo_skill_hint}"
            )
        else:
            hints.append(f"place required skill definitions under {repo_skill_hint}")
    if missing_mcp or mcp_probe_errors:
        scoped = _dedupe([a for a in (adapters or ()) if a in ADAPTER_MCP_HINTS])
        if scoped:
            targets_desc = "; ".join(
                f"{adapter}: {ADAPTER_MCP_HINTS[adapter]}" for adapter in scoped
            )
            hints.append(f"configure/verify MCP server(s) for {targets_desc}")
        else:
            hints.append(
                "configure/verify MCP server(s) in .mcp.json, .codex/config.toml, ~/.codex/config.toml, ~/.gemini/antigravity/mcp_config.json, ~/.cursor/mcp.json, or ~/.claude.json"
            )

    return HarnessCheckResult(
        required_skills=effective_required_skills,
        missing_skills=missing_skills,
        found_skills=found_skills,
        core_skills=core_skills,
        missing_core_skills=missing_core_skills,
        core_enforced=enforce_core,
        required_mcp=required_mcp,
        missing_mcp=missing_mcp,
        found_mcp=found_mcp,
        remedy_hints=tuple(hints),
        manifest_error=manifest_error,
        mcp_probe_errors=mcp_probe_errors,
    )


def _sanitize_skill_text(raw: str, *, max_chars: int) -> str:
    """Strip control/format characters, collapse whitespace to one line, and cap length."""
    chars: list[str] = []
    for ch in raw:
        if ch in ("\r", "\n", "\t"):
            chars.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            chars.append(ch)
    cleaned = " ".join("".join(chars).split())
    if max_chars > 0 and len(cleaned) > max_chars:
        if max_chars == 1:
            return "…"
        return cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _unescape_double_quoted_yaml(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    escapes = {"n": " ", "r": " ", "t": " ", '"': '"', "\\": "\\", "/": "/"}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            out.append(escapes.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _has_closing_double_quote(text: str) -> bool:
    if len(text) < 2 or not text.endswith('"'):
        return False
    backslashes = 0
    idx = len(text) - 2
    while idx >= 0 and text[idx] == "\\":
        backslashes += 1
        idx -= 1
    return (backslashes % 2) == 0


def _has_closing_single_quote(text: str) -> bool:
    if len(text) < 2 or not text.endswith("'"):
        return False
    quotes = 0
    idx = len(text) - 1
    while idx >= 0 and text[idx] == "'":
        quotes += 1
        idx -= 1
    # If the entire string is quotes (e.g. "''"), even count >= 2 is a valid closed string.
    if idx < 0:
        return (quotes % 2) == 0
    return (quotes % 2) == 1


def _strip_quoted_trailing_comment(raw_value: str) -> str:
    """Strip YAML `# ...` comments following a closed single- or double-quoted scalar."""
    val = raw_value.strip()
    if len(val) < 2 or val[0] not in ('"', "'"):
        return val
    quote = val[0]
    i = 1
    n = len(val)
    while i < n:
        ch = val[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                tail = val[i + 1 :]
                if not tail or tail.isspace() or (tail[0].isspace() and tail.lstrip().startswith("#")):
                    return val[: i + 1]
                return val
        else:
            if ch == "'":
                if i + 1 < n and val[i + 1] == "'":
                    i += 2
                    continue
                tail = val[i + 1 :]
                if not tail or tail.isspace() or (tail[0].isspace() and tail.lstrip().startswith("#")):
                    return val[: i + 1]
                return val
        i += 1
    return val


def _parse_yaml_scalar(raw_value: str) -> str:
    val = _strip_quoted_trailing_comment(raw_value)
    if not val:
        return ""
    if val.startswith('"') and _has_closing_double_quote(val):
        return _unescape_double_quoted_yaml(val[1:-1])
    if val.startswith("'") and _has_closing_single_quote(val):
        return val[1:-1].replace("''", "'")
    return val


def _parse_skill_frontmatter(text: str) -> dict[str, str]:
    """Extract top-level string fields from SKILL.md YAML frontmatter using stdlib only."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return {}

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        raw_line = lines[idx]
        if not raw_line[:1].isspace() and raw_line.rstrip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return {}

    fm_lines = lines[1:end_idx]
    result: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            i += 1
            continue
        match = _FRONTMATTER_KEY_RE.match(line)
        if not match:
            i += 1
            continue

        key = match.group(1).strip()
        rest = match.group(2).strip()
        i += 1

        if not rest:
            # Indented continuation lines or empty value
            block: list[str] = []
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    block.append("")
                    i += 1
                elif nxt[0].isspace():
                    block.append(nxt.strip())
                    i += 1
                else:
                    break
            joined = " ".join(part for part in block if part)
            if joined:
                result[key] = _parse_yaml_scalar(joined)
            else:
                result[key] = ""
            continue

        if _YAML_BLOCK_SCALAR_RE.match(rest):
            block_parts: list[str] = []
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    block_parts.append("")
                    i += 1
                elif nxt[0].isspace():
                    block_parts.append(nxt.strip())
                    i += 1
                else:
                    break
            result[key] = " ".join(part for part in block_parts if part)
            continue

        cleaned_rest = _strip_quoted_trailing_comment(rest)
        if cleaned_rest.startswith('"') and not _has_closing_double_quote(cleaned_rest):
            parts = [rest]
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    parts.append("")
                    i += 1
                elif nxt[0].isspace():
                    parts.append(nxt.strip())
                    i += 1
                    candidate = _strip_quoted_trailing_comment(" ".join(parts))
                    if _has_closing_double_quote(candidate):
                        break
                else:
                    break
            result[key] = _parse_yaml_scalar(" ".join(parts))
            continue

        if cleaned_rest.startswith("'") and not _has_closing_single_quote(cleaned_rest):
            parts = [rest]
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    parts.append("")
                    i += 1
                elif nxt[0].isspace():
                    parts.append(nxt.strip())
                    i += 1
                    candidate = _strip_quoted_trailing_comment(" ".join(parts))
                    if _has_closing_single_quote(candidate):
                        break
                else:
                    break
            result[key] = _parse_yaml_scalar(" ".join(parts))
            continue

        # Single-line scalar that may continue onto indented lines
        if not (rest.startswith('"') or rest.startswith("'")):
            cont_parts = [rest]
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    i += 1
                    continue
                if nxt[0].isspace():
                    cont_parts.append(nxt.strip())
                    i += 1
                else:
                    break
            result[key] = _parse_yaml_scalar(" ".join(cont_parts))
        else:
            result[key] = _parse_yaml_scalar(rest)

    return result


def extract_skill_metadata(
    skill_md: Path,
    *,
    fallback_name: str,
    source: str | None,
    max_description_chars: int = MAX_SKILL_DESCRIPTION_CHARS,
) -> SkillCatalogEntry:
    """Read YAML frontmatter from SKILL.md and return a sanitized SkillCatalogEntry."""
    frontmatter: dict[str, str] = {}
    try:
        with skill_md.open("rb") as fh:
            raw_bytes = fh.read(_SKILL_FRONTMATTER_MAX_BYTES)
        frontmatter = _parse_skill_frontmatter(raw_bytes.decode("utf-8", errors="replace"))
    except OSError:
        frontmatter = {}

    canonical_name = _sanitize_skill_text(
        fallback_name or frontmatter.get("name") or skill_md.parent.name,
        max_chars=MAX_SKILL_NAME_CHARS,
    )
    description = _sanitize_skill_text(
        frontmatter.get("description", ""),
        max_chars=max_description_chars,
    )
    try:
        resolved_path = str(skill_md.resolve())
    except OSError:
        resolved_path = str(skill_md)

    return SkillCatalogEntry(
        name=canonical_name,
        description=description,
        path=resolved_path,
        source=source,
    )


def _manifest_declared_skills(manifest: dict[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(manifest, dict):
        return ()
    skills_tbl = manifest.get("skills")
    if not isinstance(skills_tbl, dict):
        return ()
    names: list[str] = []
    for bucket in ("core", "optional"):
        raw = skills_tbl.get(bucket)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
    return _dedupe(names)


def _apply_gemini_filter(
    target_root: Path, found: dict[str, str], adapter: str | None
) -> dict[str, str]:
    if adapter != "gemini":
        return found
    skills_enabled, disabled_skills = _load_gemini_skill_policy(target_root)
    if not skills_enabled:
        return {}
    if disabled_skills:
        return {k: v for k, v in found.items() if k not in disabled_skills}
    return found


def _repo_local_skill_roots(
    target_root: Path,
    *,
    adapter: str | None,
    harness_names: tuple[str, ...],
) -> list[Path]:
    env_override = os.environ.get("GARDEN_SKILL_PATHS")
    if env_override is not None:
        raw_entries = [p.strip() for p in env_override.split(os.pathsep) if p.strip()]
        roots: list[Path] = []
        for raw in raw_entries:
            expanded = _expand_path(raw, target_root)
            if _is_lexically_within(expanded, target_root) and expanded not in roots:
                roots.append(expanded)
        return roots

    if adapter in ADAPTER_SKILL_DIRS:
        candidate_raw = [
            raw
            for raw in _adapter_skill_dirs(adapter, harness_names)
            if not raw.startswith("~") and not Path(raw).is_absolute()
        ]
    else:
        candidate_raw = [
            raw
            for raw in DEFAULT_EXTRA_SKILL_DIRS
            if not raw.startswith("~") and not Path(raw).is_absolute()
        ]
    roots = []
    for raw in _dedupe(candidate_raw):
        expanded = _expand_path(raw, target_root)
        if expanded not in roots:
            roots.append(expanded)
    return roots


def _scan_harness_skills(
    target_root: Path,
    harness_name: str,
    manifest: dict[str, Any] | None,
    *,
    adapter: str | None,
    all_discovered: dict[str, str],
) -> dict[str, str]:
    """Resolve installed skills scoped to one declared common harness."""
    if os.environ.get("GARDEN_SKILL_PATHS") is not None:
        return all_discovered

    mf_list = [manifest] if isinstance(manifest, dict) else []
    root_subpaths, unrestricted_roots = _build_root_subpath_scopes(target_root, mf_list)
    if adapter in ADAPTER_SKILL_DIRS:
        roots = _skill_search_roots(
            target_root,
            manifest,
            manifests=mf_list,
            raw_dirs=_adapter_skill_dirs(adapter, (harness_name,)),
        )
    else:
        roots = _skill_search_roots(target_root, manifest, manifests=mf_list)

    found = _scan_skill_roots(
        roots,
        root_subpaths=root_subpaths,
        unrestricted_roots=unrestricted_roots,
        repo_boundary=target_root,
    )
    return _apply_gemini_filter(target_root, found, adapter)


def _infer_skill_source(
    skill_path: Path,
    target_root: Path,
    declared_harnesses: tuple[Any, ...],
    loaded_manifests: dict[str, dict[str, Any] | None],
) -> str:
    if _is_within(skill_path, target_root):
        return "target"
    for ch in declared_harnesses:
        mf = loaded_manifests.get(ch.name)
        raw_roots: list[str] = [
            f"~/.gemini/config/plugins/{ch.name}",
            f"~/.cursor/plugins/{ch.name}",
        ]
        if isinstance(mf, dict):
            res = mf.get("resolution")
            if isinstance(res, dict) and isinstance(res.get("search_paths"), list):
                for item in res["search_paths"]:
                    if isinstance(item, str) and item.strip():
                        raw_roots.append(item.strip())
        for raw in raw_roots:
            root_path = _expand_path(raw, target_root)
            if _is_lexically_within(root_path, target_root):
                continue
            if _is_within(skill_path, root_path):
                return ch.name
    return "installed"


def collect_skill_catalog(
    target_root: Path,
    definition: GardenDefinition,
    *,
    nursery_root: Path | None = None,
    adapter: str | None = None,
    trusted_flow_skill: FlowSkillResolution | None = None,
) -> list[SkillCatalogEntry]:
    """Collect Toolbox skills from declared common harnesses and target harness."""
    _, catalog = build_step_skill_context(
        target_root,
        definition,
        nursery_root=nursery_root,
        adapter=adapter,
        step_skills=(),
        trusted_flow_skill=trusted_flow_skill,
    )
    return catalog


def build_step_skill_context(
    target_root: Path,
    definition: GardenDefinition,
    *,
    nursery_root: Path | None = None,
    adapter: str | None = None,
    step_skills: tuple[str, ...] = (),
    trusted_flow_skill: FlowSkillResolution | None = None,
) -> tuple[list[SkillCatalogEntry], list[SkillCatalogEntry]]:
    """Resolve explicit step skills and the declared Toolbox catalog for one agent step.

    Returns `(resolved_step_skills, available_skills)`.
    Reserved Flow Skill names (`garden-flow` and `[workflow].flow_skill`) are
    excluded from every Toolbox catalog path and, when named in `step.skill` /
    `step.skills`, are routed strictly through `trusted_flow_skill` so an
    unapproved or PR-modified worktree Flow Skill can never leak alongside the
    Trust Anchor snapshot.
    """
    reserved_flow_skills = {DEFAULT_FLOW_SKILL_NAME}
    if definition.workflow.flow_skill:
        reserved_flow_skills.add(definition.workflow.flow_skill)

    declared_harnesses = definition.all_common_harnesses
    harness_names = tuple(ch.name for ch in declared_harnesses)
    loaded_manifests: dict[str, dict[str, Any] | None] = {
        ch.name: (
            load_pstack_manifest(nursery_root)
            if ch.name == "pstack"
            else load_harness_manifest(ch.name, nursery_root)
        )
        for ch in declared_harnesses
    }
    valid_manifests = [
        mf for mf in loaded_manifests.values() if isinstance(mf, dict)
    ]
    scoped_adapters = (adapter,) if adapter in ADAPTER_SKILL_DIRS else None

    all_discovered = discover_installed_skills(
        target_root,
        manifests=valid_manifests,
        adapters=scoped_adapters,
        harness_names=harness_names,
    )

    catalog: list[SkillCatalogEntry] = []
    catalog_by_name: dict[str, SkillCatalogEntry] = {}

    for ch in declared_harnesses:
        mf = loaded_manifests.get(ch.name)
        ch_declared_names = _dedupe(
            list(_manifest_declared_skills(mf))
            + list(ch.skills)
            + list(ch.required_skills)
        )
        if not ch_declared_names:
            continue
        ch_discovered = _scan_harness_skills(
            target_root,
            ch.name,
            mf,
            adapter=adapter,
            all_discovered=all_discovered,
        )
        for sname in ch_declared_names:
            if sname in catalog_by_name or sname in reserved_flow_skills:
                continue
            raw_path = ch_discovered.get(sname)
            if not raw_path:
                continue
            entry = extract_skill_metadata(
                Path(raw_path),
                fallback_name=sname,
                source=ch.name,
            )
            catalog.append(entry)
            catalog_by_name[sname] = entry

    # Target-harness required skills
    for sname in definition.target_harness.required_skills:
        if sname in catalog_by_name or sname in reserved_flow_skills:
            continue
        raw_path = all_discovered.get(sname)
        if not raw_path:
            continue
        entry = extract_skill_metadata(
            Path(raw_path),
            fallback_name=sname,
            source="target",
        )
        catalog.append(entry)
        catalog_by_name[sname] = entry

    # Target-repo-local custom skills (e.g. .agents/skills/<name>/SKILL.md)
    repo_roots = _repo_local_skill_roots(
        target_root, adapter=adapter, harness_names=harness_names
    )
    repo_discovered = _apply_gemini_filter(
        target_root,
        _scan_skill_roots(repo_roots, repo_boundary=target_root),
        adapter,
    )
    for sname in sorted(repo_discovered.keys()):
        if sname in catalog_by_name or sname in reserved_flow_skills:
            continue
        entry = extract_skill_metadata(
            Path(repo_discovered[sname]),
            fallback_name=sname,
            source="target",
        )
        catalog.append(entry)
        catalog_by_name[sname] = entry

    # Explicit step.skill / step.skills resolution
    resolved_step_skills: list[SkillCatalogEntry] = []
    for sname in _dedupe([s.strip() for s in step_skills if isinstance(s, str) and s.strip()]):
        if sname in reserved_flow_skills:
            if trusted_flow_skill is not None and trusted_flow_skill.name == sname:
                resolved_step_skills.append(
                    SkillCatalogEntry(
                        name=trusted_flow_skill.name,
                        description=trusted_flow_skill.description,
                        path=trusted_flow_skill.path,
                        source=trusted_flow_skill.source,
                    )
                )
            else:
                resolved_step_skills.append(
                    SkillCatalogEntry(
                        name=sname,
                        description="",
                        path=None,
                        source=None,
                    )
                )
            continue
        existing = catalog_by_name.get(sname)
        if existing is not None:
            resolved_step_skills.append(existing)
            continue
        raw_path = all_discovered.get(sname)
        if raw_path:
            skill_path = Path(raw_path)
            inferred_source = _infer_skill_source(
                skill_path, target_root, declared_harnesses, loaded_manifests
            )
            resolved_step_skills.append(
                extract_skill_metadata(
                    skill_path,
                    fallback_name=sname,
                    source=inferred_source,
                )
            )
        else:
            resolved_step_skills.append(
                SkillCatalogEntry(
                    name=sname,
                    description="",
                    path=None,
                    source=None,
                )
            )

    return resolved_step_skills, catalog


class FlowSkillError(ValueError):
    """Raised when a configured or bundled Flow Skill cannot be resolved from a trusted source."""


@dataclass(frozen=True)
class FlowSkillResolution:
    name: str
    path: str
    source: str
    description: str = ""
    blob_sha: str | None = None
    approval_commit: str | None = None
    approved_rel_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "path": self.path,
            "source": self.source,
        }
        if self.description:
            payload["description"] = self.description
        if self.blob_sha:
            payload["blob_sha"] = self.blob_sha
        if self.approval_commit:
            payload["approval_commit"] = self.approval_commit
        return payload


def _flow_skill_repo_dirs_for_adapter(adapter: str | None) -> tuple[str, ...]:
    """Order all canonical Flow Skill repo directories with the active adapter's dir(s) first.

    Uses the exact same directory set (`FLOW_SKILL_REPO_DIRS`) inspected by
    `verify_trust_anchor` so tamper detection and approved-branch resolution
    never diverge across adapters.
    """
    preferred: list[str] = []
    if adapter in ADAPTER_SKILL_DIRS:
        preferred.extend(
            raw
            for raw in _adapter_skill_dirs(adapter)
            if not raw.startswith("~") and not Path(raw).is_absolute()
        )
    preferred.extend(FLOW_SKILL_REPO_DIRS)
    return _dedupe(preferred)


def _materialize_flow_skill_bytes(
    skill_name: str,
    content: bytes,
    step_dir: Path | None,
) -> Path | None:
    if step_dir is None:
        return None
    snapshot_dir = step_dir / "trusted-flow-skill" / skill_name
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = snapshot_dir / "SKILL.md"
    snapshot_path.write_bytes(content)
    return snapshot_path.resolve()


def _materialize_approved_flow_skill(
    record: ApprovedFlowSkillRecord,
    step_dir: Path | None,
) -> Path | None:
    return _materialize_flow_skill_bytes(record.name, record.content, step_dir)


def _resolve_approved_repo_flow_skill(
    skill_name: str,
    anchor: TrustAnchorResult,
    *,
    adapter: str | None,
    step_dir: Path | None,
) -> FlowSkillResolution | None:
    for repo_dir in _flow_skill_repo_dirs_for_adapter(adapter):
        rel_path = f"{repo_dir}/{skill_name}/SKILL.md"
        record = anchor.approved_flow_skills.get(rel_path)
        if record is None:
            continue
        mat_path = _materialize_approved_flow_skill(record, step_dir)
        fm = _parse_skill_frontmatter(record.content.decode("utf-8", errors="replace"))
        desc = _sanitize_skill_text(
            fm.get("description", ""), max_chars=MAX_SKILL_DESCRIPTION_CHARS
        )
        return FlowSkillResolution(
            name=record.name,
            path=str(mat_path) if mat_path is not None else record.rel_path,
            source="target",
            description=desc,
            blob_sha=record.blob_sha,
            approval_commit=record.approval_commit,
            approved_rel_path=record.rel_path,
        )
    return None


def _resolve_pinned_harness_flow_skill(
    skill_name: str,
    target_root: Path,
    definition: GardenDefinition,
    *,
    nursery_root: Path | None,
    step_dir: Path | None,
    adapter: str | None,
) -> FlowSkillResolution | None:
    """Resolve an explicitly named Flow Skill from a cryptographically pinned common harness.

    Enforces Trust Anchor parity with target-repo Flow Skills:
    - Ignores `GARDEN_SKILL_PATHS` so arbitrary directories cannot substitute a Flow Skill.
    - Rejects any root or resolved symlink file located inside `target_root`.
    - Requires the harness checkout to be a Git repository containing `pinned_ref`
      and verifies the on-disk `SKILL.md` bytes match `git show <pinned_ref>:<rel>`
      before materializing the pinned blob into `step_dir/trusted-flow-skill/`.
    """
    for ch in definition.all_common_harnesses:
        mf = (
            load_pstack_manifest(nursery_root)
            if ch.name == "pstack"
            else load_harness_manifest(ch.name, nursery_root)
        )
        if not isinstance(mf, dict):
            continue
        pinned_ref = mf.get("pinned_ref")
        if not isinstance(pinned_ref, str) or pinned_ref.strip() != ch.ref:
            continue
        pinned_sha = pinned_ref.strip()

        root_subpaths, unrestricted_roots = _build_root_subpath_scopes(
            target_root, [mf]
        )
        candidate_raw_dirs: list[str] = []
        if adapter in ADAPTER_SKILL_DIRS:
            candidate_raw_dirs.extend(_adapter_skill_dirs(adapter, (ch.name,)))
        res_tbl = mf.get("resolution")
        if isinstance(res_tbl, dict) and isinstance(res_tbl.get("search_paths"), list):
            candidate_raw_dirs.extend(
                str(p).strip() for p in res_tbl["search_paths"] if str(p).strip()
            )

        # Strictly exclude any repo-local root (both lexically and after symlink resolution)
        external_roots: list[Path] = []
        for raw in _dedupe(candidate_raw_dirs):
            expanded = _expand_path(raw, target_root)
            if _is_lexically_within(expanded, target_root) or _is_within(
                expanded, target_root
            ):
                continue
            if expanded not in external_roots:
                external_roots.append(expanded)
        if not external_roots:
            continue

        found = _apply_gemini_filter(
            target_root,
            _scan_skill_roots(
                external_roots,
                root_subpaths=root_subpaths,
                unrestricted_roots=unrestricted_roots,
            ),
            adapter,
        )
        raw_path = found.get(skill_name)
        if not raw_path:
            continue

        try:
            resolved_skill_md = Path(raw_path).resolve()
        except OSError:
            continue
        if not resolved_skill_md.is_file() or _is_within(resolved_skill_md, target_root):
            continue

        # Verify against the pinned Git commit object in the external harness repository
        try:
            harness_git_root = repo_root(resolved_skill_md.parent)
        except GitError:
            continue
        if _is_within(harness_git_root, target_root) or _is_within(
            target_root, harness_git_root
        ):
            continue
        try:
            rel_in_git = resolved_skill_md.relative_to(
                harness_git_root.resolve()
            ).as_posix()
        except ValueError:
            continue

        pinned_bytes = read_file_at(harness_git_root, pinned_sha, rel_in_git)
        pinned_blob = blob_sha_at(harness_git_root, pinned_sha, rel_in_git)
        if pinned_bytes is None or pinned_blob is None:
            continue

        try:
            disk_bytes = resolved_skill_md.read_bytes()
        except OSError as error:
            raise FlowSkillError(
                f"failed to read pinned harness '{ch.name}' Flow Skill '{skill_name}': {error}"
            ) from error
        if disk_bytes != pinned_bytes:
            raise FlowSkillError(
                f"pinned common harness '{ch.name}' Flow Skill '{skill_name}' on disk "
                f"differs from pinned_ref {pinned_sha[:12]}"
            )

        mat_path = _materialize_flow_skill_bytes(skill_name, pinned_bytes, step_dir)
        fm = _parse_skill_frontmatter(pinned_bytes.decode("utf-8", errors="replace"))
        desc = _sanitize_skill_text(
            fm.get("description", ""), max_chars=MAX_SKILL_DESCRIPTION_CHARS
        )
        return FlowSkillResolution(
            name=skill_name,
            path=str(mat_path) if mat_path is not None else str(resolved_skill_md),
            source=ch.name,
            description=desc,
            blob_sha=pinned_blob,
            approval_commit=pinned_sha,
            approved_rel_path=rel_in_git,
        )
    return None


def resolve_flow_skill(
    target_root: Path,
    definition: GardenDefinition,
    anchor: TrustAnchorResult,
    *,
    nursery_root: Path | None = None,
    step_dir: Path | None = None,
    adapter: str | None = None,
) -> FlowSkillResolution:
    """Resolve the active Flow Skill strictly via Trust Anchor precedence (§3.1).

    Priority:
      1. `[workflow].flow_skill` (approved-branch target repo override -> pinned_ref
         verified common harness -> bundled nursery skill if named `garden-flow`).
      2. Approved-branch target repo `garden-flow` override.
      3. Nursery bundled default `skills/garden-flow/SKILL.md`.
    """
    n_root = nursery_root or resolve_nursery_root()
    bundled_default = n_root / "skills" / DEFAULT_FLOW_SKILL_NAME / "SKILL.md"

    explicit = definition.workflow.flow_skill
    if explicit:
        # Priority 1a: approved-branch target repo skill
        repo_res = _resolve_approved_repo_flow_skill(
            explicit, anchor, adapter=adapter, step_dir=step_dir
        )
        if repo_res is not None:
            return repo_res
        # Priority 1b: pinned_ref-verified common harness skill
        harness_res = _resolve_pinned_harness_flow_skill(
            explicit,
            target_root,
            definition,
            nursery_root=n_root,
            step_dir=step_dir,
            adapter=adapter,
        )
        if harness_res is not None:
            return harness_res
        # Priority 1c: explicit request for the bundled default `garden-flow`
        if explicit == DEFAULT_FLOW_SKILL_NAME and bundled_default.is_file():
            meta = extract_skill_metadata(
                bundled_default,
                fallback_name=DEFAULT_FLOW_SKILL_NAME,
                source="nursery",
            )
            return FlowSkillResolution(
                name=meta.name,
                path=meta.path or str(bundled_default.resolve()),
                source="nursery",
                description=meta.description,
            )
        raise FlowSkillError(
            f"[workflow].flow_skill '{explicit}' could not be resolved from "
            f"approval branch '{anchor.approval_branch}' or a pinned common harness"
        )

    # Priority 2: approved-branch target repo default `garden-flow` override
    default_repo_res = _resolve_approved_repo_flow_skill(
        DEFAULT_FLOW_SKILL_NAME, anchor, adapter=adapter, step_dir=step_dir
    )
    if default_repo_res is not None:
        return default_repo_res

    # Priority 3: Nursery bundled default `skills/garden-flow/SKILL.md`
    if bundled_default.is_file():
        meta = extract_skill_metadata(
            bundled_default,
            fallback_name=DEFAULT_FLOW_SKILL_NAME,
            source="nursery",
        )
        return FlowSkillResolution(
            name=meta.name,
            path=meta.path or str(bundled_default.resolve()),
            source="nursery",
            description=meta.description,
        )

    raise FlowSkillError(
        f"bundled default Flow Skill not found at {bundled_default}"
    )
