"""Environment, definition, trust-anchor, pstack, and branch-protection diagnostics."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from garden.adapters import resolve_agent_candidates
from garden.catalog import read_catalog
from garden.resources import nursery_root as _resolve_nursery_root
from garden.definition import (
    AgentConfig,
    GARDEN_DEF_REL_PATH,
    DefinitionError,
    GardenDefinition,
    VERIFICATION_KINDS,
    load_definition,
)
from garden.env_sanitize import DEFAULT_ADAPTER_ALLOWED_ENV_KEYS, build_allowed_env
from garden.git_utils import GitError, list_remotes, repo_root
from garden.hub import (
    RUNNER_ID_RE,
    WorkerConfig,
    read_hub_config,
    read_optional_intake_config,
    read_worker_config,
    resolve_garden_layout,
)
from garden.harness import (
    FlowSkillError,
    definition_real_adapters,
    evaluate_harness_requirements,
    load_harness_manifest,
    resolve_flow_skill,
)
from garden.issues import (
    fetch_authenticated_gh_login,
    parse_github_owner_repo,
    parse_repo_identity,
)
from garden.pr_watch import _bwrap_usable
from garden.spec import verify_trust_anchor
from garden.state_store import (
    check_git_branch_repo_private as _check_git_branch_repo_private,
    StateStoreError,
    open_state_store,
    resolve_git_branch_local_path,
)


_GH_VERSION_RE = re.compile(r"gh version (\d+)\.(\d+)\.(\d+)")
MIN_GH_VERSION = (2, 48, 0)
_REQUIRED_ADAPTER_AUTH_ENV_ANY: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
    "codex": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}
_OPTIONAL_ENV_ALLOW_SUFFIXES: tuple[str, ...] = (
    "_BASE_URL",
    "_ENDPOINT",
    "_HOST",
    "_URL",
    "_ORG",
    "_ORG_ID",
    "_ORGANIZATION",
    "_PROJECT",
    "_PROJECT_ID",
    "_REGION",
)


@dataclass(frozen=True)
class DiagnosticItem:
    id: str
    status: str  # ok | warn | error
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "status": self.status, "detail": self.detail}


def _nursery_root() -> Path:
    return _resolve_nursery_root()


def _check_branch_protection(
    remotes: dict[str, str], branch: str, *, skip_network: bool = False
) -> DiagnosticItem:
    if skip_network:
        return DiagnosticItem(
            id="branch_protection",
            status="warn",
            detail=f"skipped remote branch protection check for '{branch}'",
        )
    gh_path = shutil.which("gh")
    if not gh_path:
        return DiagnosticItem(
            id="branch_protection",
            status="warn",
            detail=f"gh CLI not installed; could not verify protection on '{branch}'",
        )
    owner_repo: tuple[str, str] | None = None
    for url in remotes.values():
        ident = parse_repo_identity(url)
        if ident is not None:
            host, owner, repo = ident.split("/", 2)
            if host == "github.com":
                owner_repo = (owner, repo)
                break
    if owner_repo is None:
        return DiagnosticItem(
            id="branch_protection",
            status="warn",
            detail=f"no GitHub remote found; could not verify protection on '{branch}'",
        )

    owner, repo = owner_repo
    proc = subprocess.run(
        [gh_path, "api", f"repos/{owner}/{repo}/branches/{branch}/protection"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode == 0:
        return DiagnosticItem(
            id="branch_protection",
            status="ok",
            detail=f"branch protection enabled on {owner}/{repo}:{branch}",
        )
    return DiagnosticItem(
        id="branch_protection",
        status="warn",
        detail=f"branch protection not confirmed on {owner}/{repo}:{branch}",
    )


def _verification_coverage_item(definition: GardenDefinition) -> DiagnosticItem:
    """Report which kinds of verification no active check declares. Advisory: verdicts never read it."""
    config = definition.verification
    expected = [
        kind
        for kind in VERIFICATION_KINDS
        if kind not in config.not_applicable and (kind != "ui" or config.has_ui)
    ]
    declared = {
        kind
        for check in definition.checks.values()
        if check.status == "active"
        for kind in check.verifies
    }
    missing = [kind for kind in expected if kind not in declared]
    if missing:
        return DiagnosticItem(
            id="verification_coverage",
            status="warn",
            detail=(
                f"no active check declares: {', '.join(missing)}. Add a check, or declare what an existing one "
                "covers with `verifies` (docs/guides/harness-setup.md section 6). Verdicts are not affected."
            ),
        )
    return DiagnosticItem(
        id="verification_coverage", status="ok", detail=f"declared: {', '.join(expected) or 'none expected'}"
    )


def run_doctor(
    target: Path,
    *,
    nursery_root: Path | None = None,
    skip_network: bool = False,
    approval_branch: str = "main",
    strict_harness: bool = False,
    probe_mcp: bool = False,
    trust_project_mcp: bool = False,
    garden_dir: Path | None = None,
    has_target_checkout: bool = True,
) -> tuple[int, list[DiagnosticItem]]:
    """Run all diagnostic checks. Returns (exit_code, items)."""
    items: list[DiagnosticItem] = []
    n_root = nursery_root or _nursery_root()

    # 1. Git repository & remote check
    try:
        root = repo_root(target)
        remotes = list_remotes(root)
        if remotes:
            items.append(
                DiagnosticItem(
                    id="git_repo",
                    status="ok",
                    detail=f"git root {root} ({len(remotes)} remote(s))",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="git_repo",
                    status="warn",
                    detail=f"git root {root} has no configured remotes",
                )
            )
    except GitError as error:
        items.append(DiagnosticItem(id="git_repo", status="error", detail=str(error)))
        return 2, items

    # 2. Garden definition (In-repo .garden/garden.toml or External --garden-dir)
    try:
        layout = resolve_garden_layout(root, garden_dir=garden_dir)
    except DefinitionError as error:
        items.append(
            DiagnosticItem(id="garden_definition", status="error", detail=str(error))
        )
        return 2, items

    if layout.mode == "external":
        hub_label = f"hub_id={layout.hub_id}" if layout.hub_id else "hub_id=(unset)"
        items.append(
            DiagnosticItem(
                id="control_plane",
                status="ok",
                detail=(
                    f"external mode ({hub_label}, config_repo={layout.config_repo_root}, "
                    f"garden_dir={layout.garden_dir})"
                ),
            )
        )

    def_path = layout.garden_dir / "garden.toml"
    try:
        definition = load_definition(def_path)
        flow_names = ",".join(definition.flows.keys())
        synth_note = " (synthesized)" if definition.flows_synthesized else ""
        trig_note = ", triggers=synthesized" if definition.triggers_synthesized else ""
        items.append(
            DiagnosticItem(
                id="garden_definition",
                status="ok",
                detail=(
                    f"{layout.definition_rel_path} valid "
                    f"(template={definition.template.name}@v{definition.template.version}, "
                    f"flows={flow_names}{synth_note}{trig_note})"
                ),
            )
        )
    except DefinitionError as error:
        items.append(
            DiagnosticItem(id="garden_definition", status="error", detail=str(error))
        )
        return 2, items

    # 3. Specs & approval branch trust anchor
    anchor = None
    try:
        if layout.mode == "external":
            anchor = verify_trust_anchor(
                layout.config_repo_root,
                layout.definition_rel_path,
                approval_branch=approval_branch,
                spec_base_rel_dir=layout.spec_base_rel_dir,
            )
        else:
            anchor = verify_trust_anchor(root, approval_branch=approval_branch)
        if anchor.specs_approved and not anchor.evaluation_criteria_changed:
            items.append(
                DiagnosticItem(
                    id="specs_and_trust",
                    status="ok",
                    detail=f"{len(anchor.specs)} approved spec(s) verified on '{anchor.approval_branch}'",
                )
            )
        elif anchor.specs_approved:
            items.append(
                DiagnosticItem(
                    id="specs_and_trust",
                    status="warn",
                    detail=f"specs approved, but evaluation criteria changed: {', '.join(anchor.evaluation_change_reasons)}",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="specs_and_trust",
                    status="error",
                    detail=anchor.spec_failure_reason or "specs not approved",
                )
            )
    except DefinitionError as error:
        items.append(
            DiagnosticItem(id="specs_and_trust", status="error", detail=str(error))
        )

    # 4. Check command executables exist
    missing_bins: list[str] = []
    unverified_target_bins: list[str] = []
    for check in definition.checks.values():
        exe = check.command[0]
        if (
            shutil.which(exe) is None
            and not (layout.garden_dir / exe).exists()
            and not (has_target_checkout and (root / exe).exists())
        ):
            if not has_target_checkout:
                unverified_target_bins.append(f"{check.name}({exe})")
            else:
                missing_bins.append(f"{check.name}({exe})")
    if missing_bins:
        items.append(
            DiagnosticItem(
                id="check_commands",
                status="error",
                detail=f"executable(s) not found: {', '.join(missing_bins)}",
            )
        )
    elif unverified_target_bins:
        items.append(
            DiagnosticItem(
                id="check_commands",
                status="warn",
                detail=(
                    "target checkout not present locally; target-relative check executable(s) "
                    f"unverified: {', '.join(unverified_target_bins)}"
                ),
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="check_commands",
                status="ok",
                detail=f"all {len(definition.checks)} check executable(s) resolvable",
            )
        )

    items.append(_verification_coverage_item(definition))

    # 5. Common harness manifest(s) & environment check
    declared_harnesses = definition.all_common_harnesses
    ch_warnings: list[str] = []
    ch_detected: list[str] = []
    for ch in declared_harnesses:
        manifest = load_harness_manifest(ch.name, nursery_root)
        search_paths = (
            (manifest.get("resolution") or {}).get("search_paths", [])
            if isinstance(manifest, dict)
            else []
        )
        pinned_ref = manifest.get("pinned_ref") if isinstance(manifest, dict) else None
        found_paths: list[str] = []
        for raw_p in search_paths:
            p = Path(raw_p).expanduser()
            if not p.is_absolute():
                p = root / p
            if p.exists():
                found_paths.append(str(p))

        if manifest is None:
            ch_warnings.append(
                f"{ch.name} manifest not found in nursery (harnesses/{ch.name}.toml)"
            )
        elif pinned_ref and ch.ref != pinned_ref:
            ch_warnings.append(
                f"{ch.name} ref {ch.ref[:12]} differs from nursery pinned_ref {pinned_ref[:12]}"
            )
        elif found_paths:
            ch_detected.append(f"{ch.name} detected at {found_paths[0]}")
        else:
            upstream = manifest.get("upstream") if isinstance(manifest, dict) else None
            default_hint_path = f"~/.gemini/config/plugins/{ch.name}"
            hint = (
                f" (install from {upstream} ref {pinned_ref[:12]} into {default_hint_path} or .agents/skills)"
                if upstream and pinned_ref
                else ""
            )
            ch_warnings.append(f"{ch.name} not found in default search paths{hint}")

    if ch_warnings:
        items.append(
            DiagnosticItem(
                id="common_harness",
                status="warn",
                detail="; ".join(ch_warnings),
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="common_harness",
                status="ok",
                detail="; ".join(ch_detected),
            )
        )

    # 5b. Required skills & MCP servers verification (MVP-6)
    real_adapters = definition_real_adapters(definition)
    enforce_core = strict_harness or bool(real_adapters)
    harness_eval = evaluate_harness_requirements(
        root,
        definition,
        nursery_root=nursery_root,
        enforce_core=enforce_core,
        include_advisory_core=True,
        adapters=real_adapters,
        probe_mcp=probe_mcp,
        trust_project_mcp=trust_project_mcp,
    )
    hint_suffix = (
        f" ({'; '.join(harness_eval.remedy_hints)})"
        if harness_eval.remedy_hints
        else ""
    )
    if (harness_eval.core_enforced and harness_eval.manifest_error) or harness_eval.missing_skills:
        skill_problems: list[str] = []
        if harness_eval.core_enforced and harness_eval.manifest_error:
            skill_problems.append(harness_eval.manifest_error)
        if harness_eval.missing_skills:
            skill_problems.append(
                f"missing required skill(s): {', '.join(harness_eval.missing_skills)}"
            )
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="error",
                detail=f"{'; '.join(skill_problems)}{hint_suffix}",
            )
        )
    elif harness_eval.manifest_error:
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="warn",
                detail=f"{harness_eval.manifest_error} (advisory in observe_only mode)",
            )
        )
    elif harness_eval.required_skills:
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="ok",
                detail=f"all {len(harness_eval.required_skills)} required skill(s) verified",
            )
        )
    elif harness_eval.missing_core_skills:
        ch_label = (
            "pstack"
            if len(declared_harnesses) == 1 and declared_harnesses[0].name == "pstack"
            else "common harness"
        )
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="warn",
                detail=f"{ch_label} core skill(s) not detected in observe_only mode: {', '.join(harness_eval.missing_core_skills)}{hint_suffix}",
            )
        )
    elif harness_eval.core_skills:
        ch_label = (
            "pstack"
            if len(declared_harnesses) == 1 and declared_harnesses[0].name == "pstack"
            else "common harness"
        )
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="ok",
                detail=f"all {len(harness_eval.core_skills)} {ch_label} core skill(s) verified",
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="required_skills",
                status="ok",
                detail="no required skills declared",
            )
        )

    if harness_eval.missing_mcp or harness_eval.mcp_probe_errors:
        mcp_problems: list[str] = []
        if harness_eval.missing_mcp:
            mcp_problems.append(
                f"missing required MCP server(s): {', '.join(harness_eval.missing_mcp)}"
            )
        if harness_eval.mcp_probe_errors:
            probe_desc = ", ".join(
                f"{name} ({reason})"
                for name, reason in sorted(harness_eval.mcp_probe_errors.items())
            )
            mcp_problems.append(f"MCP probe failed: {probe_desc}")
        items.append(
            DiagnosticItem(
                id="required_mcp",
                status="error",
                detail=f"{'; '.join(mcp_problems)}{hint_suffix}",
            )
        )
    elif harness_eval.required_mcp:
        mode_note = " and probed" if probe_mcp else " (config check)"
        items.append(
            DiagnosticItem(
                id="required_mcp",
                status="ok",
                detail=f"all {len(harness_eval.required_mcp)} required MCP server(s) configured{mode_note}",
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="required_mcp",
                status="ok",
                detail="no required MCP servers declared",
            )
        )

    # 5b-2. Agents that may write need permission to edit without a person there
    if definition.delegation.mode != "observe_only":
        unpermitted = _claude_agents_without_permissions(definition.agents.values())
        if unpermitted:
            items.append(_agent_permissions_item(unpermitted))

    # 5c. Flow Skill resolution check (Step 2/3)
    if anchor is not None:
        flow_adapter = real_adapters[0] if real_adapters else None
        flow_skill_enforced = bool(
            enforce_core or anchor.active_definition.workflow.flow_skill
        )
        try:
            fs_res = resolve_flow_skill(
                layout.config_repo_root,
                anchor.active_definition,
                anchor,
                nursery_root=n_root,
                step_dir=None,
                adapter=flow_adapter,
            )
            items.append(
                DiagnosticItem(
                    id="flow_skill",
                    status="ok",
                    detail=f"Flow Skill '{fs_res.name}' resolved from {fs_res.source} ({fs_res.path})",
                )
            )
        except FlowSkillError as error:
            items.append(
                DiagnosticItem(
                    id="flow_skill",
                    status="error" if flow_skill_enforced else "warn",
                    detail=(
                        str(error)
                        if flow_skill_enforced
                        else f"{error} (advisory in observe_only mode)"
                    ),
                )
            )

    # 6. .gitignore check (In-repo: target/.garden/.gitignore; External: control_plane/.gitignore)
    if layout.mode == "external":
        gi_path = layout.config_repo_root / ".gitignore"
        if gi_path.is_file():
            gi_lines = {line.strip() for line in gi_path.read_text(encoding="utf-8").splitlines()}
            has_runs = bool(gi_lines & {".garden/runs/", "runs/", "gardens/*/runs/"})
            has_wt = bool(gi_lines & {".garden/worktrees/", "worktrees/"})
            if has_runs and has_wt:
                items.append(
                    DiagnosticItem(
                        id="garden_gitignore",
                        status="ok",
                        detail="control plane .gitignore excludes runs and worktrees",
                    )
                )
            else:
                items.append(
                    DiagnosticItem(
                        id="garden_gitignore",
                        status="warn",
                        detail="control plane .gitignore should exclude runs and worktrees",
                    )
                )
        else:
            items.append(
                DiagnosticItem(
                    id="garden_gitignore",
                    status="warn",
                    detail="control plane .gitignore not found",
                )
            )
    else:
        gi_path = root / ".garden" / ".gitignore"
        if gi_path.is_file():
            gi_lines = {line.strip() for line in gi_path.read_text(encoding="utf-8").splitlines()}
            required_ignores = {"runs/", "worktrees/"}
            missing_ignores = sorted(required_ignores - gi_lines)
            if not missing_ignores:
                items.append(
                    DiagnosticItem(
                        id="garden_gitignore",
                        status="ok",
                        detail=".garden/.gitignore excludes runs/ and worktrees/",
                    )
                )
            else:
                items.append(
                    DiagnosticItem(
                        id="garden_gitignore",
                        status="warn",
                        detail=f".garden/.gitignore missing: {', '.join(missing_ignores)}",
                    )
                )
        else:
            items.append(
                DiagnosticItem(
                    id="garden_gitignore",
                    status="warn",
                    detail=".garden/.gitignore not found",
                )
            )

    # 7. Approval branch protection check (always uses trusted --approval-branch on config_repo_root)
    if definition.spec.approval_branch != approval_branch:
        items.append(
            DiagnosticItem(
                id="approval_branch_alignment",
                status="warn",
                detail=(
                    f"[spec].approval_branch='{definition.spec.approval_branch}' differs "
                    f"from trusted --approval-branch='{approval_branch}'"
                ),
            )
        )
    anchor_remotes = (
        list_remotes(layout.config_repo_root) if layout.mode == "external" else remotes
    )
    items.append(
        _check_branch_protection(
            anchor_remotes, approval_branch, skip_network=skip_network
        )
    )

    has_error = any(item.status == "error" for item in items)
    return (1 if has_error else 0), items


def _parse_github_owner_repo(
    repository: str, *, base_dir: Path | None = None
) -> tuple[str, str] | None:
    raw = repository.strip()
    if resolve_git_branch_local_path(raw, base_dir=base_dir) is not None:
        return None
    return parse_github_owner_repo(raw)


# Any of these lets `claude -p` edit files with nobody there to approve (or names a file that may).
_CLAUDE_PERMISSION_FLAGS = (
    "--permission-mode",
    "--allowedTools",
    "--allowed-tools",
    "--dangerously-skip-permissions",
    "--settings",
)


def _claude_agents_without_permissions(agents: Iterable[AgentConfig]) -> list[str]:
    """Names of `claude` agents whose command gives no permission to edit files.

    `claude -p` denies every call that needs approval, so such an agent ends without a change.
    """
    return sorted(
        agent.name
        for agent in agents
        if agent.adapter == "claude"
        and not any(
            arg == flag or arg.startswith(f"{flag}=")
            for arg in agent.command
            for flag in _CLAUDE_PERMISSION_FLAGS
        )
    )


def _agent_permissions_item(agent_labels: list[str]) -> DiagnosticItem:
    return DiagnosticItem(
        id="agent_permissions",
        status="warn",
        detail=(
            f"{', '.join(agent_labels)}: `claude -p` runs without permission flags, so edits are denied "
            'unless a Claude Code settings file allows them. Add "--permission-mode", "acceptEdits" and '
            '"--allowedTools" to the agent command (docs/guides/quickstart.md step 4)'
        ),
    )


def _check_gh_version() -> tuple[bool, str]:
    gh_path = shutil.which("gh")
    if not gh_path:
        return False, "gh CLI not found in PATH (requires >= 2.48.0)"
    try:
        proc = subprocess.run(
            [gh_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"failed to run gh --version: {error}"
    if proc.returncode != 0:
        return False, proc.stderr.strip() or proc.stdout.strip() or "gh --version failed"
    match = _GH_VERSION_RE.search(proc.stdout)
    if not match:
        return False, f"unable to parse gh version from: {proc.stdout.strip()!r}"
    ver = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if ver < MIN_GH_VERSION:
        return (
            False,
            f"gh version {ver[0]}.{ver[1]}.{ver[2]} is below minimum "
            f"{MIN_GH_VERSION[0]}.{MIN_GH_VERSION[1]}.{MIN_GH_VERSION[2]}",
        )
    return True, f"gh {ver[0]}.{ver[1]}.{ver[2]}"


def _check_cloud_machine_identity(cwd: Path) -> tuple[str | None, str | None]:
    return fetch_authenticated_gh_login(cwd)


def _check_parallel_schedule(catalog_dir: Path, worker_cfg: WorkerConfig) -> str | None:
    """Why parallel lanes would not happen although the settings ask for them, else None."""
    schedule = worker_cfg.schedule
    if schedule.mode != "on" or schedule.max_parallel < 2:
        return None
    workflow = catalog_dir / ".github" / "workflows" / "worker.yml"
    try:
        lines = workflow.read_text(encoding="utf-8").splitlines()
        has_lanes = any("--lane" in line.partition("#")[0] for line in lines)
    except OSError:
        return None  # not a CI worker
    if not has_lanes:
        return (
            "worker.yml has no plan / lane / finish jobs, so Issues run one after another; "
            "see docs/guides/worker-cloud.md §3.2"
        )
    if (worker_cfg.max_issues_per_run or 1) < 2:
        return (
            f"max_parallel = {schedule.max_parallel} has no effect on Issues while "
            "max_issues_per_run is below 2"
        )
    return None


def _has_gemini_oauth_credentials() -> bool:
    """Return True when Gemini CLI OAuth subscription credentials exist at ~/.gemini/oauth_creds.json."""
    creds_path = Path.home() / ".gemini" / "oauth_creds.json"
    if creds_path.is_symlink() or not creds_path.is_file():
        return False
    try:
        data = json.loads(creds_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return any(
        isinstance(data.get(key), str) and bool(data[key].strip())
        for key in ("refresh_token", "access_token")
    )


def _has_antigravity_login(executable: str, agent_cfg: AgentConfig) -> bool:
    """Return True when `<executable> login --status` exits with 0.

    The probe gets the same sanitized environment as a real agent run. Only the exit code
    is read, so output is discarded: no pipes to wait on and nothing to decode.
    """
    try:
        proc = subprocess.run(
            [executable, "login", "--status"],
            env=build_allowed_env(
                kind="agent",
                adapter=agent_cfg.adapter,
                env_allow=agent_cfg.env_allow,
                env_allow_declared=agent_cfg.env_allow_declared,
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def required_auth_keys(agent_cfg: AgentConfig) -> tuple[str, ...]:
    """Environment keys of which the agent needs any one to sign in. Empty when none is known."""
    required_any = _REQUIRED_ADAPTER_AUTH_ENV_ANY.get(agent_cfg.adapter, ())
    if not agent_cfg.env_allow_declared:
        return required_any
    declared_keys = tuple(agent_cfg.env_allow)
    overlap_auth = tuple(k for k in required_any if k in declared_keys)
    return overlap_auth or tuple(
        k for k in declared_keys if not k.upper().endswith(_OPTIONAL_ENV_ALLOW_SUFFIXES)
    )


def _check_single_agent_availability(
    repo_id: str, agent_cfg: AgentConfig
) -> list[str]:
    issues: list[str] = []
    if agent_cfg.adapter == "mock":
        return issues
    cli_path = shutil.which(agent_cfg.command[0]) if agent_cfg.command else None
    if agent_cfg.command and cli_path is None:
        issues.append(f"{repo_id}.{agent_cfg.name} CLI not found: {agent_cfg.command[0]}")
    required_candidates = required_auth_keys(agent_cfg)
    allow_gemini_oauth_file = agent_cfg.adapter == "gemini" and (
        not agent_cfg.env_allow_declared or not required_candidates
    )
    # `agy login` works whatever env_allow declares, so it covers any unset key.
    allow_antigravity_login = agent_cfg.adapter == "antigravity"

    has_env_auth = bool(required_candidates) and any(
        (os.environ.get(k) or "").strip() for k in required_candidates
    )
    has_oauth_file = allow_gemini_oauth_file and _has_gemini_oauth_credentials()
    has_agy_login = (
        allow_antigravity_login
        and not has_env_auth
        and cli_path is not None
        and _has_antigravity_login(cli_path, agent_cfg)
    )
    if (
        required_candidates or allow_gemini_oauth_file or allow_antigravity_login
    ) and not (has_env_auth or has_oauth_file or has_agy_login):
        if allow_gemini_oauth_file:
            opts = [*required_candidates, "~/.gemini/oauth_creds.json"]
            issues.append(
                f"{repo_id}.{agent_cfg.name} missing required auth "
                f"(any of: {', '.join(opts)})"
            )
        elif allow_antigravity_login:
            if required_candidates:
                issues.append(
                    f"{repo_id}.{agent_cfg.name} missing required auth "
                    f"(any of: {', '.join(required_candidates)}, or run `agy login`)"
                )
            else:
                issues.append(
                    f"{repo_id}.{agent_cfg.name} missing required auth "
                    "(run `agy login`)"
                )
        else:
            issues.append(
                f"{repo_id}.{agent_cfg.name} missing required auth env "
                f"(any of: {', '.join(required_candidates)})"
            )
    return issues


def run_cloud_worker_doctor(
    catalog_path: Path,
    *,
    skip_network: bool = False,
    workspace: Path | None = None,
    repo_ids: tuple[str, ...] = (),
    approval_branch: str = "main",
    agent_name: str | None = None,
    fallback_agents: tuple[str, ...] = (),
) -> tuple[int, list[DiagnosticItem]]:
    """Run cloud worker preflight diagnostics against a Control Plane catalog (§11.2).

    `repo_ids` limits the per-target agent checks to the targets this run will process.
    """
    items: list[DiagnosticItem] = []
    resolved_catalog = catalog_path.expanduser().resolve()
    catalog_dir = resolved_catalog.parent
    ws_root = (workspace or catalog_dir.parent).expanduser().resolve()

    # 1. Runtime versions (Python >= 3.11, git, gh >= 2.48.0)
    py_ok = sys.version_info >= (3, 11)
    git_ok = shutil.which("git") is not None
    gh_ok, gh_detail = _check_gh_version()
    py_ver = f"python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if py_ok and git_ok and gh_ok:
        items.append(
            DiagnosticItem(
                id="runtime_versions",
                status="ok",
                detail=f"{py_ver}, git available, {gh_detail}",
            )
        )
    else:
        problems = []
        if not py_ok:
            problems.append(f"{py_ver} is below minimum 3.11")
        if not git_ok:
            problems.append("git CLI not found in PATH")
        if not gh_ok:
            problems.append(gh_detail)
        items.append(
            DiagnosticItem(
                id="runtime_versions",
                status="error",
                detail="; ".join(problems),
            )
        )

    # 2. Control Plane & [worker] config validation
    if not resolved_catalog.is_file():
        items.append(
            DiagnosticItem(
                id="worker_config",
                status="error",
                detail=f"catalog not found: {resolved_catalog}",
            )
        )
        return 1, items

    try:
        hub_cfg = read_hub_config(resolved_catalog)
        worker_cfg = read_worker_config(resolved_catalog)
        repositories = read_catalog(resolved_catalog)
    except (OSError, ValueError) as error:
        items.append(
            DiagnosticItem(
                id="worker_config",
                status="error",
                detail=str(error),
            )
        )
        return 1, items

    effective_hub_id = hub_cfg.hub_id or worker_cfg.hub_id
    env_runner = (os.environ.get("GARDEN_RUNNER_ID") or "").strip() or None
    effective_runner_id = env_runner or worker_cfg.runner_id
    cfg_errors: list[str] = []
    if not effective_hub_id:
        cfg_errors.append("explicit hub_id missing in [hub].id or [worker].hub_id")
    if not effective_runner_id:
        cfg_errors.append("runner_id missing in [worker].runner_id and GARDEN_RUNNER_ID")
    elif not RUNNER_ID_RE.match(effective_runner_id):
        cfg_errors.append(
            f"invalid runner_id {effective_runner_id!r}: must match {RUNNER_ID_RE.pattern}"
        )
    needs_state_for_budget = (
        worker_cfg.daily_cost_usd is not None or worker_cfg.daily_max_runs is not None
    )
    if needs_state_for_budget and worker_cfg.state is None:
        cfg_errors.append(
            "daily_cost_usd / daily_max_runs require [worker.state] in cloud mode"
        )
    if cfg_errors:
        items.append(
            DiagnosticItem(
                id="worker_config",
                status="error",
                detail="; ".join(cfg_errors),
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="worker_config",
                status="ok",
                detail=(
                    f"hub_id={effective_hub_id}, runner_id={effective_runner_id}, "
                    f"targets={len(repositories)}, claim_ttl={worker_cfg.effective_claim_ttl_sec}s"
                    + "".join(
                        f"; {name} implements {', '.join(runner.repos)} with {runner.default_agent}"
                        for name, runner in worker_cfg.runners.items()
                    )
                ),
            )
        )

    schedule_problem = _check_parallel_schedule(catalog_dir, worker_cfg)
    if schedule_problem is not None:
        items.append(
            DiagnosticItem(id="worker_schedule", status="warn", detail=schedule_problem)
        )

    # 3. State store privacy & read probe
    if worker_cfg.state is None:
        items.append(
            DiagnosticItem(
                id="state_store",
                status="error" if needs_state_for_budget else "warn",
                detail=(
                    "[worker.state] is required when daily_cost_usd or daily_max_runs is set"
                    if needs_state_for_budget
                    else "[worker.state] not configured; daily ledger and remote state disabled"
                ),
            )
        )
    else:
        state_cfg = worker_cfg.state
        state_err: str | None = None
        state_notes: list[str] = [f"backend={state_cfg.backend}"]
        should_probe = state_cfg.backend == "directory" or not skip_network
        if state_cfg.backend == "git_branch" and state_cfg.repository:
            local_state_repo = resolve_git_branch_local_path(
                state_cfg.repository, base_dir=catalog_dir
            )
            if local_state_repo is not None:
                should_probe = True
                state_notes.append(f"local_repo={local_state_repo}")
            else:
                gh_owner_repo = _parse_github_owner_repo(
                    state_cfg.repository, base_dir=catalog_dir
                )
                if gh_owner_repo is not None:
                    # Reject storing state on the Control Plane's own approval branch (§7.3)
                    try:
                        cp_remotes = list_remotes(repo_root(catalog_dir))
                    except GitError:
                        cp_remotes = {}
                    for rem_url in cp_remotes.values():
                        rem_or = _parse_github_owner_repo(rem_url)
                        if (
                            rem_or is not None
                            and rem_or[0].lower() == gh_owner_repo[0].lower()
                            and rem_or[1].lower() == gh_owner_repo[1].lower()
                            and state_cfg.branch in ("main", "master")
                        ):
                            state_err = (
                                f"git_branch state branch {state_cfg.branch!r} collides with "
                                f"approval branch on Control Plane repo {gh_owner_repo[0]}/{gh_owner_repo[1]} (§7.3)"
                            )
                            break
                    if state_err is None:
                        if skip_network:
                            state_notes.append("privacy check skipped (--skip-network)")
                        else:
                            is_priv, priv_msg = _check_git_branch_repo_private(
                                gh_owner_repo[0], gh_owner_repo[1], cwd=catalog_dir
                            )
                            if is_priv is True:
                                state_notes.append(priv_msg)
                            else:
                                state_err = priv_msg
                elif not skip_network:
                    state_err = (
                        f"unable to verify privacy of non-GitHub git_branch state repository "
                        f"{state_cfg.repository!r} (§7.3)"
                    )
        if state_err is None and should_probe:
            try:
                store = open_state_store(
                    state_cfg, hub_id=effective_hub_id, base_dir=catalog_dir
                )
                snap = store.read()
                state_notes.append(
                    f"readable (version={(snap.version or 'empty')[:12]})"
                )
            except (StateStoreError, ValueError) as error:
                state_err = f"state store read probe failed: {error}"
        elif state_err is None:
            state_notes.append("remote read probe skipped (--skip-network)")

        if state_err is not None:
            items.append(
                DiagnosticItem(
                    id="state_store",
                    status="error",
                    detail=state_err,
                )
            )
        elif skip_network and not should_probe:
            items.append(
                DiagnosticItem(
                    id="state_store",
                    status="warn",
                    detail="; ".join(state_notes),
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="state_store",
                    status="ok",
                    detail="; ".join(state_notes),
                )
            )

    # 3b. External-agent Proposal Store must survive disposable runners (§7.3, MVP-11 Step 3)
    try:
        intake_cfg = read_optional_intake_config(
            resolved_catalog, approval_branch=approval_branch
        )
    except (OSError, ValueError, GitError) as error:
        items.append(
            DiagnosticItem(id="proposal_store", status="error", detail=str(error))
        )
    else:
        if intake_cfg is None:
            pass
        elif intake_cfg.store_backend != "state_store":
            items.append(
                DiagnosticItem(
                    id="proposal_store",
                    status="error",
                    detail=(
                        "[intake] is configured but the Proposal Store is local; a disposable cloud "
                        "runner loses it. Set [intake].store_backend = \"state_store\" (with a private "
                        "[worker.state]) or remove [intake] from the cloud worker's Control Plane"
                    ),
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="proposal_store",
                    status="ok",
                    detail=f"mirrored in the [worker.state] store (backend={intake_cfg.store_state.backend if intake_cfg.store_state else '-'})",
                )
            )

    # 4. Machine identity authentication
    if skip_network:
        items.append(
            DiagnosticItem(
                id="machine_identity",
                status="warn",
                detail="skipped gh authentication check (--skip-network)",
            )
        )
    else:
        login, auth_err = _check_cloud_machine_identity(catalog_dir)
        if login is None:
            items.append(
                DiagnosticItem(
                    id="machine_identity",
                    status="error",
                    detail=f"gh not authenticated for machine identity: {auth_err}",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="machine_identity",
                    status="ok",
                    detail=f"authenticated as {login}",
                )
            )

    # 5. OS Sandbox availability
    if sys.platform == "darwin":
        sb_path = shutil.which("sandbox-exec")
        if sb_path:
            items.append(
                DiagnosticItem(
                    id="sandbox",
                    status="ok",
                    detail=f"macOS sandbox-exec available ({sb_path})",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="sandbox",
                    status="warn",
                    detail="sandbox-exec not found; configure --sandbox-cmd or isolated VM boundary",
                )
            )
    elif sys.platform.startswith("linux"):
        if _bwrap_usable(allow_network=False) and _bwrap_usable(allow_network=True):
            items.append(
                DiagnosticItem(
                    id="sandbox",
                    status="ok",
                    detail="Linux bubblewrap (bwrap) usable",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id="sandbox",
                    status="warn",
                    detail=(
                        "Linux bwrap unavailable or restricted by kernel/AppArmor; "
                        "configure --sandbox-cmd or use a disposable VM boundary with --trust-pr-code (§9.4)"
                    ),
                )
            )
    else:
        items.append(
            DiagnosticItem(
                id="sandbox",
                status="warn",
                detail=f"no built-in OS sandbox on {sys.platform}; configure --sandbox-cmd",
            )
        )

    # 6. Registered targets' agent env_allow & CLI executable availability
    blocking_agent_notes: list[str] = []
    degraded_agent_notes: list[str] = []
    def_error_notes: list[str] = []
    unpermitted_agents: list[str] = []
    checked_agents = 0
    cli_agent = agent_name.strip() if isinstance(agent_name, str) and agent_name.strip() else None
    env_agent = (os.environ.get("GARDEN_WORKER_AGENT") or "").strip() or None
    effective_agent_override = cli_agent or env_agent
    cli_fallbacks = tuple(
        item.strip() for item in fallback_agents if isinstance(item, str) and item.strip()
    )
    env_fallbacks_raw = (os.environ.get("GARDEN_WORKER_FALLBACK_AGENTS") or "").strip()
    env_fallbacks = (
        tuple(tok for tok in env_fallbacks_raw.split() if tok) if env_fallbacks_raw else ()
    )
    effective_fallbacks = cli_fallbacks or env_fallbacks or worker_cfg.fallback_agents
    effective_fallbacks_strict = bool(cli_fallbacks)

    unknown_repo_ids = sorted(set(repo_ids) - set(repositories))
    if unknown_repo_ids:
        def_error_notes.append(f"unknown repository ID(s): {', '.join(unknown_repo_ids)}")
    for repo_id, entry in repositories.items():
        if repo_ids and repo_id not in repo_ids:
            continue
        def_path: Path | None = None
        if entry.get("mode") == "external" and entry.get("garden_dir"):
            def_path = (catalog_dir / entry["garden_dir"]).resolve() / "garden.toml"
        elif entry.get("path"):
            cand_ws = (ws_root / entry["path"]).resolve() / GARDEN_DEF_REL_PATH
            cand_cat = (catalog_dir.parent / entry["path"]).resolve() / GARDEN_DEF_REL_PATH
            def_path = cand_ws if cand_ws.is_file() else cand_cat
        if def_path is None or not def_path.is_file():
            continue
        try:
            definition = load_definition(def_path)
        except (DefinitionError, OSError) as error:
            def_error_notes.append(f"{repo_id}: {error}")
            continue

        if not definition.agents:
            if effective_agent_override:
                def_error_notes.append(
                    f"{repo_id}: unknown agent '{effective_agent_override}'; available: (none)"
                )
            continue

        # Collect distinct candidate chains that flows or PR care will actually run;
        # spare `[agents.*]` entries not referenced by any chain do not block preflight.
        step_agent_names: list[str | None] = []
        for flow in definition.flows.values():
            for step in flow.steps:
                if step.type == "agent" and step.agent and step.agent not in step_agent_names:
                    step_agent_names.append(step.agent)
        # Also include the PR-care fallback selection (flow without explicit agent step).
        step_agent_names.append(None)

        seen_chains: set[tuple[str, ...]] = set()
        chains: list[tuple[AgentConfig, ...]] = []
        chain_err = False
        for sa in step_agent_names:
            try:
                chain = resolve_agent_candidates(
                    definition,
                    primary_ref=effective_agent_override,
                    step_agent=sa,
                    worker_default_agent=worker_cfg.default_agent,
                    fallback_refs=effective_fallbacks,
                    strict_primary=bool(effective_agent_override),
                    strict_fallbacks=effective_fallbacks_strict,
                )
            except ValueError as error:
                def_error_notes.append(f"{repo_id}: {error}")
                chain_err = True
                break
            chain_key = tuple(c.name for c in chain)
            if chain and chain_key not in seen_chains:
                seen_chains.add(chain_key)
                chains.append(chain)
        if chain_err:
            continue

        if definition.delegation.mode != "observe_only":
            unpermitted_agents.extend(
                f"{repo_id}.{name}"
                for name in _claude_agents_without_permissions(
                    {cfg.name: cfg for chain in chains for cfg in chain}.values()
                )
            )

        seen_agent_names: set[str] = set()
        agent_issues: dict[str, list[str]] = {}
        for chain in chains:
            for cfg in chain:
                if cfg.name not in agent_issues:
                    agent_issues[cfg.name] = _check_single_agent_availability(repo_id, cfg)
                if cfg.adapter != "mock" and cfg.name not in seen_agent_names:
                    seen_agent_names.add(cfg.name)
                    checked_agents += 1

            ready_in_chain = [cfg.name for cfg in chain if not agent_issues[cfg.name]]
            unready_notes: list[str] = []
            for cfg in chain:
                unready_notes.extend(agent_issues[cfg.name])
            if not ready_in_chain:
                for note in unready_notes:
                    if note not in blocking_agent_notes:
                        blocking_agent_notes.append(note)
            elif unready_notes:
                ready_desc = ", ".join(ready_in_chain)
                note = (
                    f"{'; '.join(unready_notes)} "
                    f"(fallback/alternate agent ready: {ready_desc})"
                )
                if note not in degraded_agent_notes:
                    degraded_agent_notes.append(note)

    if def_error_notes:
        items.append(
            DiagnosticItem(
                id="agent_env_allow",
                status="error",
                detail=f"invalid target garden definition(s): {'; '.join(def_error_notes)}",
            )
        )
    elif blocking_agent_notes:
        details = [*blocking_agent_notes, *degraded_agent_notes]
        items.append(
            DiagnosticItem(
                id="agent_env_allow",
                status="warn" if skip_network else "error",
                detail="; ".join(details),
            )
        )
    elif degraded_agent_notes:
        items.append(
            DiagnosticItem(
                id="agent_env_allow",
                status="warn",
                detail="; ".join(degraded_agent_notes),
            )
        )
    else:
        items.append(
            DiagnosticItem(
                id="agent_env_allow",
                status="ok",
                detail=(
                    f"all {checked_agents} configured real agent CLI(s) and env_allow key(s) present"
                    if checked_agents
                    else "no real agents with missing env_allow keys detected"
                ),
            )
        )

    if unpermitted_agents:
        items.append(_agent_permissions_item(unpermitted_agents))

    has_error = any(item.status == "error" for item in items)
    return (1 if has_error else 0), items
