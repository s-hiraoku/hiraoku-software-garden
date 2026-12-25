"""Multi-Garden Nursery fleet status dashboard across garden.toml and Nursery self."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import tomllib
from typing import Any

from garden.control.catalog import read_catalog
from garden.core.definition import GARDEN_DEF_REL_PATH, DefinitionError, load_definition
from garden.control.doctor import run_doctor
from garden.core.git_utils import GitError, head_commit, is_dirty, repo_root
from garden.control.hub import read_hub_config, read_worker_config, resolve_garden_layout
from garden.control.metrics import collect_garden_metrics
from garden.control.state_store import (
    StateStoreError,
    get_daily_ledger_entry,
    open_state_store,
    resolve_git_branch_local_path,
)
from garden.core.templates import available_template_versions, default_nursery_root


def inspect_garden_status(
    repo_id: str,
    path: Path,
    *,
    approval_branch: str = "main",
    skip_network: bool = True,
    nursery_root: Path | None = None,
) -> dict[str, Any]:
    """Inspect health, doctor status, template version, and metrics for one Garden repository."""
    n_root = nursery_root or default_nursery_root()
    resolved = path.resolve()
    base: dict[str, Any] = {
        "repo": repo_id,
        "path": str(resolved),
        "garden_configured": False,
        "health": "unavailable",
    }
    if not resolved.is_dir():
        return base | {"detail": "directory does not exist"}

    try:
        root = repo_root(resolved)
    except GitError as exc:
        return base | {"detail": f"not a usable git repository: {exc}"}

    try:
        commit: str | None = head_commit(root)
    except GitError:
        commit = None
    try:
        dirty = is_dirty(root)
    except GitError:
        dirty = False

    def_path = root / GARDEN_DEF_REL_PATH
    if not def_path.is_file():
        return base | {
            "commit": commit,
            "dirty": dirty,
            "health": "unconfigured",
            "detail": f"{GARDEN_DEF_REL_PATH} not found",
        }

    try:
        definition = load_definition(def_path)
    except (DefinitionError, OSError) as exc:
        return base | {
            "commit": commit,
            "dirty": dirty,
            "garden_configured": True,
            "health": "error",
            "detail": f"invalid garden definition: {exc}",
        }

    available_vers = available_template_versions(definition.template.name, n_root)
    latest_ver = available_vers[-1] if available_vers else definition.template.version
    upgrade_available = latest_ver > definition.template.version

    doc_code, doc_items = run_doctor(
        root,
        skip_network=skip_network,
        approval_branch=approval_branch,
    )
    doc_errors = [i.id for i in doc_items if i.status == "error"]
    doc_warnings = [i.id for i in doc_items if i.status == "warn"]

    metrics = collect_garden_metrics(root)
    latest_run = metrics["recent_runs"][0] if metrics["recent_runs"] else None
    latest_verdict = latest_run.get("verdict") if latest_run else None
    open_interventions = int(metrics["interventions"]["open_count"])

    if doc_code != 0 or latest_verdict in ("UNSATISFIED", "NEEDS_HUMAN", "ABORTED"):
        health = "error"
    elif (
        doc_warnings
        or upgrade_available
        or open_interventions > 0
        or latest_verdict == "INCONCLUSIVE"
    ):
        health = "warn"
    else:
        health = "ok"

    return {
        "repo": repo_id,
        "path": str(root),
        "commit": commit,
        "dirty": dirty,
        "garden_configured": True,
        "health": health,
        "template": {
            "name": definition.template.name,
            "version": definition.template.version,
            "latest_version": latest_ver,
            "upgrade_available": upgrade_available,
        },
        "delegation_mode": definition.delegation.mode,
        "doctor": {
            "exit_code": doc_code,
            "errors": doc_errors,
            "warnings": doc_warnings,
        },
        "latest_run": latest_run,
        "metrics_summary": {
            "total_runs": metrics["total_runs_recorded"],
            "satisfied_rate": metrics["rates"]["satisfied"],
            "recurring_failure_criteria": metrics["recurring_failure_criteria"],
            "open_interventions": open_interventions,
            "verified_interventions": int(metrics["interventions"]["verified_count"]),
        },
    }


def inspect_external_garden_status(
    repo_id: str,
    garden_dir: Path,
    *,
    target_path: Path | None = None,
    remote: str | None = None,
    approval_branch: str = "main",
    skip_network: bool = True,
    nursery_root: Path | None = None,
) -> dict[str, Any]:
    """Inspect health, doctor diagnostics, template version, and metrics for an External Control Plane entry."""
    n_root = nursery_root or default_nursery_root()
    resolved_gdir = garden_dir.resolve()
    base: dict[str, Any] = {
        "repo": repo_id,
        "mode": "external",
        "garden_dir": str(resolved_gdir),
        "remote": remote,
        "garden_configured": False,
        "health": "unavailable",
    }
    if target_path is not None:
        base["path"] = str(target_path.resolve())

    def_path = resolved_gdir / "garden.toml"
    if not def_path.is_file():
        return base | {"detail": f"external garden definition not found: {def_path}"}

    try:
        definition = load_definition(def_path)
    except (DefinitionError, OSError) as exc:
        return base | {
            "garden_configured": True,
            "health": "error",
            "detail": f"invalid external garden definition: {exc}",
        }

    try:
        doctor_target = target_path.resolve() if target_path is not None else resolved_gdir
        layout = resolve_garden_layout(doctor_target, garden_dir=resolved_gdir)
    except DefinitionError as exc:
        return base | {
            "garden_configured": True,
            "health": "error",
            "detail": str(exc),
        }

    # Pick the Git repository to pass to run_doctor: local target checkout when usable,
    # otherwise the Control Plane repository itself (pure remote External entry).
    effective_target_root = layout.config_repo_root
    if target_path is not None:
        try:
            effective_target_root = repo_root(target_path.resolve())
        except GitError as exc:
            return base | {
                "garden_configured": True,
                "hub_id": layout.hub_id,
                "health": "unavailable",
                "detail": f"configured external target path is not a usable git repository: {exc}",
            }

    try:
        cp_commit: str | None = head_commit(layout.config_repo_root)
    except GitError:
        cp_commit = None
    try:
        cp_dirty = is_dirty(layout.config_repo_root)
    except GitError:
        cp_dirty = False

    if target_path is not None:
        try:
            commit: str | None = head_commit(effective_target_root)
        except GitError:
            commit = None
        try:
            dirty: bool | None = is_dirty(effective_target_root)
        except GitError:
            dirty = False
    else:
        commit = None
        dirty = None

    available_vers = available_template_versions(definition.template.name, n_root)
    latest_ver = available_vers[-1] if available_vers else definition.template.version
    upgrade_available = latest_ver > definition.template.version

    doc_code, doc_items = run_doctor(
        effective_target_root,
        nursery_root=n_root,
        skip_network=skip_network,
        approval_branch=approval_branch,
        garden_dir=resolved_gdir,
        has_target_checkout=target_path is not None,
    )
    doc_errors = [i.id for i in doc_items if i.status == "error"]
    doc_warnings = [i.id for i in doc_items if i.status == "warn"]

    metrics = collect_garden_metrics(effective_target_root, garden_dir=resolved_gdir)
    latest_run = metrics["recent_runs"][0] if metrics["recent_runs"] else None
    latest_verdict = latest_run.get("verdict") if latest_run else None
    open_interventions = int(metrics["interventions"]["open_count"])

    if doc_code != 0 or latest_verdict in ("UNSATISFIED", "NEEDS_HUMAN", "ABORTED"):
        health = "error"
    elif (
        doc_warnings
        or upgrade_available
        or open_interventions > 0
        or latest_verdict == "INCONCLUSIVE"
    ):
        health = "warn"
    else:
        health = "ok"

    result: dict[str, Any] = {
        "repo": repo_id,
        "mode": "external",
        "garden_dir": str(resolved_gdir),
        "remote": remote,
        "hub_id": layout.hub_id,
        "commit": commit,
        "dirty": dirty,
        "control_plane_commit": cp_commit,
        "control_plane_dirty": cp_dirty,
        "garden_configured": True,
        "health": health,
        "template": {
            "name": definition.template.name,
            "version": definition.template.version,
            "latest_version": latest_ver,
            "upgrade_available": upgrade_available,
        },
        "delegation_mode": definition.delegation.mode,
        "doctor": {
            "exit_code": doc_code,
            "errors": doc_errors,
            "warnings": doc_warnings,
        },
        "latest_run": latest_run,
        "metrics_summary": {
            "total_runs": metrics["total_runs_recorded"],
            "satisfied_rate": metrics["rates"]["satisfied"],
            "recurring_failure_criteria": metrics["recurring_failure_criteria"],
            "open_interventions": open_interventions,
            "verified_interventions": int(metrics["interventions"]["verified_count"]),
        },
    }
    if target_path is not None:
        result["path"] = str(effective_target_root)
    return result


def collect_fleet_status(
    catalog_path: Path,
    workspace: Path,
    *,
    include_self: bool = True,
    approval_branch: str = "main",
    skip_network: bool = True,
    nursery_root: Path | None = None,
) -> dict[str, Any]:
    """Collect status across the Nursery itself (optional) and all catalog-registered Gardens."""
    repositories = read_catalog(catalog_path)
    gardens: list[dict[str, Any]] = []

    nursery_checkout = catalog_path.resolve().parent
    if include_self and (nursery_checkout / GARDEN_DEF_REL_PATH).is_file():
        gardens.append(
            inspect_garden_status(
                "nursery-self",
                nursery_checkout,
                approval_branch=approval_branch,
                skip_network=skip_network,
                nursery_root=nursery_root,
            )
        )

    for repo_id, entry in repositories.items():
        if entry.get("mode") == "external":
            gdir = (catalog_path.resolve().parent / entry["garden_dir"]).resolve()
            tpath = (
                (workspace / entry["path"]).resolve()
                if entry.get("path")
                else None
            )
            gardens.append(
                inspect_external_garden_status(
                    repo_id,
                    gdir,
                    target_path=tpath,
                    remote=entry.get("remote"),
                    approval_branch=approval_branch,
                    skip_network=skip_network,
                    nursery_root=nursery_root,
                )
            )
            continue
        repo_path = (workspace / entry["path"]).resolve()
        gardens.append(
            inspect_garden_status(
                repo_id,
                repo_path,
                approval_branch=approval_branch,
                skip_network=skip_network,
                nursery_root=nursery_root,
            )
        )

    health_counts = Counter(g["health"] for g in gardens)
    has_failure = any(g["health"] in ("error", "unavailable") for g in gardens)
    worker_summary = _collect_worker_status(catalog_path, skip_network=skip_network)
    if isinstance(worker_summary, dict) and worker_summary.get("state_error"):
        has_failure = True
    payload: dict[str, Any] = {
        "schema_version": 1,
        "catalog": str(catalog_path.resolve()),
        "total_gardens": len(gardens),
        "health_counts": dict(health_counts),
        "has_errors": has_failure,
        "gardens": gardens,
    }
    if worker_summary is not None:
        payload["worker"] = worker_summary
    return payload


def _collect_worker_status(
    catalog_path: Path, *, skip_network: bool = True
) -> dict[str, Any] | None:
    """Read cloud worker last_run and daily_ledger when `[worker]` is configured in catalog."""
    resolved = catalog_path.expanduser().resolve()
    if not resolved.is_file():
        return None
    try:
        with resolved.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(raw, dict) or "worker" not in raw:
        return None

    try:
        hub_cfg = read_hub_config(resolved)
        worker_cfg = read_worker_config(resolved)
    except (OSError, ValueError) as error:
        return {
            "hub_id": None,
            "runner_id": None,
            "state_backend": None,
            "last_run": None,
            "daily_ledger": None,
            "state_error": str(error),
        }

    effective_hub_id = hub_cfg.hub_id or worker_cfg.hub_id
    info: dict[str, Any] = {
        "hub_id": effective_hub_id,
        "runner_id": worker_cfg.runner_id,
        "state_backend": worker_cfg.state.backend if worker_cfg.state else None,
        "last_run": None,
        "daily_ledger": None,
        "state_error": None,
    }
    if worker_cfg.state is None:
        return info

    should_read = worker_cfg.state.backend == "directory" or not skip_network
    if (
        worker_cfg.state.backend == "git_branch"
        and worker_cfg.state.repository
        and resolve_git_branch_local_path(
            worker_cfg.state.repository, base_dir=resolved.parent
        )
        is not None
    ):
        should_read = True

    if not should_read:
        info["state_skipped"] = True
        return info

    try:
        store = open_state_store(
            worker_cfg.state, hub_id=effective_hub_id, base_dir=resolved.parent
        )
        snap = store.read()
        info["last_run"] = snap.data.get("last_run")
        info["daily_ledger"] = get_daily_ledger_entry(snap.data)
    except (StateStoreError, ValueError) as error:
        info["state_error"] = str(error)
    return info
