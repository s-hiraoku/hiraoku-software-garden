"""Scheduled / on-demand Control Plane fleet watch (`garden hub watch`, MVP-9)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from garden.control.catalog import read_catalog
from garden.core.definition import DefinitionError
from garden.core.engine import EngineRunResult, run_flow
from garden.core.git_utils import GitError
from garden.control.hub import (
    default_plane_hub_watch_clone_cache,
    default_plane_hub_watch_lock_file,
    read_hub_config,
    sync_clean_clone,
)
from garden.control.report import post_github_commit_status
from garden.control.worker import _acquire_worker_lock


def _failure_diagnostic(run: EngineRunResult) -> dict[str, Any]:
    data = run.run_data
    reason = (data.get("escalation") or {}).get("reason")
    diagnostic = {
        "reason": reason or run.verdict,
        "artifacts_url": data.get("artifacts_url"),
    }
    steps = data.get("steps")
    if not steps or run.run_dir is None or not isinstance(steps[-1], str):
        return diagnostic

    try:
        root = run.run_dir.resolve()
        path = (root / steps[-1]).resolve()
        relative = path.relative_to(root)
        if path.name != "step.json" or not path.is_file():
            return diagnostic
        step = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return diagnostic
    if not isinstance(step, dict):
        return diagnostic

    diagnostic.update(step_id=step.get("step_id"), step_path=str(relative))
    if step.get("type") == "check" and step.get("status") in ("failed", "inconclusive"):
        diagnostic.update(check=step.get("check"), exit_code=step.get("exit_code"))
    elif step.get("type") == "gate" and isinstance(step.get("checks"), dict):
        for name, result in step["checks"].items():
            if (
                isinstance(result, dict)
                and result.get("status") in ("failed", "inconclusive")
                and result.get("reason") == reason
            ):
                diagnostic["check"] = name
                break
    return diagnostic


def watch_hub(
    catalog_path: Path,
    *,
    workspace: Path | None = None,
    repo_ids: list[str] | None = None,
    flow_name: str = "verify",
    approval_branch: str = "main",
    base_branch: str | None = None,
    clean_clone_cache: Path | None = None,
    lock_file: Path | None = None,
    post_commit_status: bool = False,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Synchronize and verify all (or selected) Control Plane targets in clean isolated clones.

    - Acquires a per-Control-Plane exclusive lock BEFORE mutating the clean clone cache.
    - Keeps every External target repository completely unpolluted (runs & worktrees live in the hub).
    - Optionally writes back GitHub Commit Statuses (`garden/<hub_id>/<flow>`) using `target.remote`
      recorded in each `run.json`.
    - Isolates failures per target so one broken repository never blocks the rest of the fleet.
    """
    resolved_catalog = catalog_path.parent.resolve() / catalog_path.name
    if not resolved_catalog.is_file():
        raise ValueError(f"Control Plane catalog not found: {resolved_catalog}")
    if not flow_name or not flow_name.strip():
        raise ValueError("flow_name must be a non-empty string")
    clean_flow = flow_name.strip()

    hub_cfg = read_hub_config(resolved_catalog)
    repositories = read_catalog(resolved_catalog)

    selected_ids: list[str]
    if repo_ids:
        unknown = [rid for rid in repo_ids if rid not in repositories]
        if unknown:
            raise ValueError(
                f"unknown repository id(s) in {resolved_catalog}: {', '.join(unknown)}"
            )
        selected_ids = list(dict.fromkeys(repo_ids))
    else:
        selected_ids = list(repositories.keys())

    effective_lock = (
        lock_file.expanduser().resolve()
        if lock_file is not None
        else default_plane_hub_watch_lock_file(resolved_catalog)
    )
    effective_cache = (
        clean_clone_cache.expanduser().resolve()
        if clean_clone_cache is not None
        else default_plane_hub_watch_clone_cache(resolved_catalog)
    )
    hub_root = resolved_catalog.parent
    eff_workspace = (workspace or hub_root.parent).resolve()

    with _acquire_worker_lock(effective_lock) as acquired:
        if not acquired:
            return {
                "schema_version": 1,
                "status": "locked",
                "detail": f"another garden hub watch holds {effective_lock}",
                "catalog": str(resolved_catalog),
                "hub_id": hub_cfg.hub_id,
                "flow": clean_flow,
                "clean_clone_cache": str(effective_cache),
                "total_targets": len(selected_ids),
                "results": [],
                "skipped": [],
                "has_errors": False,
                "exit_code": 0,
            }

        if not selected_ids:
            return {
                "schema_version": 1,
                "status": "no_targets",
                "catalog": str(resolved_catalog),
                "hub_id": hub_cfg.hub_id,
                "flow": clean_flow,
                "clean_clone_cache": str(effective_cache),
                "total_targets": 0,
                "results": [],
                "skipped": [],
                "has_errors": False,
                "exit_code": 0,
            }

        results: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for repo_id in selected_ids:
            entry = repositories[repo_id]
            mode = str(entry.get("mode") or "in_repo")

            if mode == "external":
                gdir = (hub_root / entry["garden_dir"]).resolve()
                remote = str(entry.get("remote") or "").strip()
                raw_path = entry.get("path")
                if not remote and not raw_path:
                    skipped.append(
                        {"repo": repo_id, "mode": mode, "reason": "external_missing_remote_and_path"}
                    )
                    continue

                if dry_run:
                    results.append(
                        {
                            "repo": repo_id,
                            "mode": "external",
                            "garden_dir": str(gdir),
                            "remote": remote or None,
                            "flow": clean_flow,
                            "status": "dry_run",
                            "would_post_commit_status": post_commit_status,
                            "exit_code": 0,
                        }
                    )
                    continue

                try:
                    if remote:
                        target_root = sync_clean_clone(
                            remote,
                            effective_cache,
                            repo_id,
                            branch=base_branch,
                        )
                    else:
                        target_root = (eff_workspace / str(raw_path)).resolve()

                    run_res = run_flow(
                        target_root,
                        clean_flow,
                        approval_branch=approval_branch,
                        trigger_event="schedule",
                        trigger_id=f"hub-watch-{repo_id}",
                        force=force,
                        garden_dir=gdir,
                    )
                    item: dict[str, Any] = {
                        "repo": repo_id,
                        "mode": "external",
                        "garden_dir": str(gdir),
                        "remote": remote or None,
                        "flow": str(run_res.run_data.get("flow") or clean_flow),
                        "run_id": run_res.run_id,
                        "run_dir": str(run_res.run_dir) if run_res.run_dir else None,
                        "verdict": run_res.verdict,
                        "skipped_duplicate": run_res.skipped_duplicate,
                        "exit_code": run_res.exit_code,
                        "commit_status": None,
                        "commit_status_error": None,
                    }
                    if run_res.verdict != "SATISFIED":
                        item["diagnostic"] = _failure_diagnostic(run_res)
                    if post_commit_status and run_res.run_dir is not None and (
                        force or not run_res.skipped_duplicate
                    ):
                        try:
                            item["commit_status"] = post_github_commit_status(
                                run_res.run_dir,
                                dry_run=False,
                            )
                        except (ValueError, RuntimeError, OSError) as status_err:
                            item["commit_status_error"] = str(status_err)
                    results.append(item)
                except Exception as exc:  # noqa: BLE001 — isolate per-target failures
                    results.append(
                        {
                            "repo": repo_id,
                            "mode": "external",
                            "garden_dir": str(gdir),
                            "remote": remote or None,
                            "flow": clean_flow,
                            "verdict": "ERROR",
                            "error": f"{type(exc).__name__}: {exc}",
                            "exit_code": 1,
                        }
                    )
                continue

            # In-repo mode entry
            raw_path = entry.get("path")
            if not raw_path:
                skipped.append({"repo": repo_id, "mode": mode, "reason": "in_repo_missing_path"})
                continue
            repo_path = (eff_workspace / str(raw_path)).resolve()
            if not repo_path.is_dir():
                skipped.append(
                    {
                        "repo": repo_id,
                        "mode": "in_repo",
                        "path": str(repo_path),
                        "reason": "in_repo_checkout_not_found",
                    }
                )
                continue
            if dry_run:
                results.append(
                    {
                        "repo": repo_id,
                        "mode": "in_repo",
                        "path": str(repo_path),
                        "flow": clean_flow,
                        "status": "dry_run",
                        "would_post_commit_status": post_commit_status,
                        "exit_code": 0,
                    }
                )
                continue

            try:
                run_res = run_flow(
                    repo_path,
                    clean_flow,
                    approval_branch=approval_branch,
                    trigger_event="schedule",
                    trigger_id=f"hub-watch-{repo_id}",
                    force=force,
                )
                item = {
                    "repo": repo_id,
                    "mode": "in_repo",
                    "path": str(repo_path),
                    "flow": str(run_res.run_data.get("flow") or clean_flow),
                    "run_id": run_res.run_id,
                    "run_dir": str(run_res.run_dir) if run_res.run_dir else None,
                    "verdict": run_res.verdict,
                    "skipped_duplicate": run_res.skipped_duplicate,
                    "exit_code": run_res.exit_code,
                    "commit_status": None,
                    "commit_status_error": None,
                }
                if run_res.verdict != "SATISFIED":
                    item["diagnostic"] = _failure_diagnostic(run_res)
                if post_commit_status and run_res.run_dir is not None and (
                    force or not run_res.skipped_duplicate
                ):
                    try:
                        item["commit_status"] = post_github_commit_status(
                            run_res.run_dir,
                            cwd=repo_path,
                            dry_run=False,
                        )
                    except (ValueError, RuntimeError, OSError) as status_err:
                        item["commit_status_error"] = str(status_err)
                results.append(item)
            except Exception as exc:  # noqa: BLE001 — isolate per-target failures
                results.append(
                    {
                        "repo": repo_id,
                        "mode": "in_repo",
                        "path": str(repo_path),
                        "flow": clean_flow,
                        "verdict": "ERROR",
                        "error": f"{type(exc).__name__}: {exc}",
                        "exit_code": 1,
                    }
                )

        has_errors = any(
            int(r.get("exit_code", 0)) != 0 or bool(r.get("commit_status_error"))
            for r in results
        )
        return {
            "schema_version": 1,
            "status": "dry_run" if dry_run else "completed",
            "catalog": str(resolved_catalog),
            "hub_id": hub_cfg.hub_id,
            "flow": clean_flow,
            "clean_clone_cache": str(effective_cache),
            "total_targets": len(selected_ids),
            "results": results,
            "skipped": skipped,
            "has_errors": has_errors,
            "exit_code": 1 if has_errors else 0,
        }
