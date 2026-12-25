"""Target-repository vs External Control Plane layout resolution (Core layer)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import tomllib

from garden.core.definition import GARDEN_DEF_REL_PATH, DefinitionError
from garden.core.git_utils import GitError, repo_root


HUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}\Z")


@dataclass(frozen=True)
class GardenLayout:
    mode: str  # "in_repo" | "external"
    target_root: Path
    config_repo_root: Path
    garden_dir: Path
    definition_rel_path: str
    spec_base_rel_dir: str
    runs_root: Path
    worktrees_root: Path
    interventions_root: Path
    hub_id: str | None = None


def read_explicit_hub_id(catalog_path: Path) -> str | None:
    """Read an optional explicit `[hub].id` (or legacy top-level `hub_id`) from `garden.toml`."""
    resolved = catalog_path.resolve()
    if not resolved.is_file():
        return None
    with resolved.open("rb") as fh:
        data = tomllib.load(fh)
    hub_tbl = data.get("hub")
    if hub_tbl is not None:
        if not isinstance(hub_tbl, dict):
            raise ValueError(f"{resolved}: [hub] must be a table")
        raw_id = hub_tbl.get("id")
        if raw_id is not None:
            if not isinstance(raw_id, str) or not HUB_ID_RE.match(raw_id.strip()):
                raise ValueError(
                    f"{resolved}: [hub].id ({raw_id!r}) must match {HUB_ID_RE.pattern}"
                )
            return raw_id.strip()
        return None
    if "hub_id" in data:
        raw_id = data.get("hub_id")
        if not isinstance(raw_id, str) or not HUB_ID_RE.match(raw_id.strip()):
            raise ValueError(
                f"{resolved}: hub_id ({raw_id!r}) must match {HUB_ID_RE.pattern}"
            )
        return raw_id.strip()
    return None


def _find_hub_id_for_config_repo(config_repo_root: Path) -> str | None:
    catalog_file = config_repo_root / "garden.toml"
    if not catalog_file.is_file():
        return None
    try:
        return read_explicit_hub_id(catalog_file)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None


def resolve_garden_layout(
    target_root: Path,
    *,
    garden_dir: Path | None = None,
) -> GardenLayout:
    """Resolve In-repo vs External Control Plane paths for a target repository.

    - In-repo mode (`garden_dir is None`): preserves 100% existing `.garden/` layout inside `target_root`.
    - External mode (`garden_dir is not None`): reads `garden.toml` and specs from the Control Plane
      Git repository containing `garden_dir`, storing runs and worktrees inside the Control Plane
      so `target_root` remains completely unpolluted.
    """
    resolved_target = target_root.resolve()
    if garden_dir is None:
        gdir = resolved_target / ".garden"
        return GardenLayout(
            mode="in_repo",
            target_root=resolved_target,
            config_repo_root=resolved_target,
            garden_dir=gdir,
            definition_rel_path=GARDEN_DEF_REL_PATH,
            spec_base_rel_dir="",
            runs_root=gdir / "runs",
            worktrees_root=gdir / "worktrees",
            interventions_root=gdir / "interventions",
            hub_id=None,
        )

    resolved_gdir = garden_dir.resolve()
    if not resolved_gdir.is_dir():
        raise DefinitionError(f"external garden_dir does not exist: {resolved_gdir}")
    def_file = resolved_gdir / "garden.toml"
    if not def_file.is_file():
        raise DefinitionError(f"external garden definition not found: {def_file}")

    try:
        config_root = repo_root(resolved_gdir).resolve()
    except GitError as error:
        raise DefinitionError(
            f"external garden_dir must reside inside a Git Control Plane repository: {error}"
        ) from error

    try:
        rel_gdir = resolved_gdir.relative_to(config_root).as_posix()
    except ValueError as error:
        raise DefinitionError(
            f"external garden_dir {resolved_gdir} is outside Control Plane repo {config_root}"
        ) from error

    if rel_gdir in ("", "."):
        def_rel = "garden.toml"
        spec_base = ""
    else:
        def_rel = f"{rel_gdir}/garden.toml"
        spec_base = rel_gdir

    return GardenLayout(
        mode="external",
        target_root=resolved_target,
        config_repo_root=config_root,
        garden_dir=resolved_gdir,
        definition_rel_path=def_rel,
        spec_base_rel_dir=spec_base,
        runs_root=resolved_gdir / "runs",
        worktrees_root=config_root / ".garden" / "worktrees",
        interventions_root=resolved_gdir / "interventions",
        hub_id=_find_hub_id_for_config_repo(config_root),
    )


def resolve_spec_rel_path(spec_base_rel_dir: str, spec_path: str) -> str:
    """Resolve a spec path inside `config_repo_root`, rejecting `..` escape outside repo root."""
    raw = PurePosixPath(spec_path)
    if raw.is_absolute() or ".." in raw.parts:
        raise DefinitionError(f"spec path must be a relative path without '..': {spec_path!r}")
    if not spec_base_rel_dir:
        return raw.as_posix()
    base = PurePosixPath(spec_base_rel_dir)
    if base.is_absolute() or ".." in base.parts:
        raise DefinitionError(f"invalid spec_base_rel_dir: {spec_base_rel_dir!r}")
    return (base / raw).as_posix()
