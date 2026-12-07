"""Environment, definition, trust-anchor, pstack, and branch-protection diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from garden.resources import nursery_root as _resolve_nursery_root
from garden.definition import GARDEN_DEF_REL_PATH, DefinitionError, load_definition
from garden.git_utils import GitError, list_remotes, repo_root
from garden.hub import resolve_garden_layout
from garden.harness import (
    FlowSkillError,
    definition_real_adapters,
    evaluate_harness_requirements,
    load_harness_manifest,
    resolve_flow_skill,
)
from garden.spec import verify_trust_anchor


GITHUB_REMOTE_RE = re.compile(
    r"(?:https?://github\.com/|git@github\.com:)([^/]+)/([^/.]+?)(?:\.git)?$"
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
        match = GITHUB_REMOTE_RE.match(url.strip())
        if match:
            owner_repo = (match.group(1), match.group(2))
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
