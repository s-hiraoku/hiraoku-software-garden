"""Run the lanes of one plan as separate CI jobs (worker-schedule design §7).

`garden worker --plan` saves a plan and names its lanes, `garden worker --lane` works one lane,
and `garden worker --finish` merges what the lanes left behind and decides whether to wake the
worker again. The lanes share nothing but GitHub and the state store.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import uuid

from garden.core.fs_utils import atomic_write_private_bytes, is_finite_number, is_strict_int
from garden.control.hooks import notify
from garden.control.hub import RUNNER_ID_RE, WorkerConfig
from garden.control.loops import RUN_PR_CARE, implement_loop, is_stale, read_loops
from garden.control.schedule import IssueRef, startable_after_run, summarize_lanes
from garden.control.schedule_analysis import summarize_accuracy
from garden.control.state_store import (
    LOOPS_STATE_KEY,
    SCHEDULE_STATE_KEY,
    StateStoreError,
    check_daily_budget,
    get_daily_ledger_entry,
    normalize_loops_section,
    normalize_schedule_section,
    open_state_store,
    reconcile_state_store_usage,
    update_schedule_section,
)
from garden.control.wake import send_wake

LANE_RESULT_SCHEMA = "garden-lane-result/1"
# The one "lane" of a run without a plan to follow (`mode` is not "on"): an ordinary worker run.
UNPLANNED_LANE = "all"
# Stands for a lane ID in what `--plan` leaves for `--finish`: the usage of its estimates.
PLAN_RESULT = "plan"
MAX_IDLE_REPLANS = 2
_LANE_ID_RE = re.compile(r"^(?P<repo>[A-Za-z0-9][A-Za-z0-9._-]*)-(?P<index>[1-9]\d?)$")
_RUNNER_ID_MAX = 63


def split_lane_id(lane_id: str) -> tuple[str, int]:
    match = _LANE_ID_RE.match(lane_id)
    if match is None:
        raise ValueError(f"invalid lane ID {lane_id!r}")
    return match["repo"], int(match["index"])


def lane_runner_id(runner_id: str, lane_id: str) -> str:
    """The lane's fixed runner ID. Claims tell lanes apart by it, so it must differ per lane."""
    name = f"{runner_id}-{lane_id}"
    if RUNNER_ID_RE.match(name):
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    head = re.sub(r"[^a-z0-9_-]", "-", name.lower())[: _RUNNER_ID_MAX - 13]
    return f"{head}-{digest}"


def lane_matrix(plan: Mapping[str, Any]) -> list[dict[str, str]]:
    return [{"id": lane["id"], "repo": lane["repo"]} for lane in plan.get("lanes") or []]


def write_lane_result(
    path: Path,
    *,
    lane_id: str,
    plan_id: str | None,
    result: Mapping[str, Any],
    usage_entries: list[dict[str, Any]],
) -> None:
    """Leave the lane's outcome and every usage entry for `--finish`.

    Entries already in the ledger are included: they are matched by `exec_id`, so replaying
    them changes nothing, and none is lost when the lane could not write the store.
    """
    payload = {
        "schema": LANE_RESULT_SCHEMA,
        "lane": lane_id,
        "plan_id": plan_id,
        # Names this run where no plan does, so a finish that runs twice gives the same event IDs.
        "run_id": uuid.uuid4().hex,
        "result": {
            key: result.get(key)
            for key in (
                "status",
                "exit_code",
                "processed",
                "skipped_issues",
                "repo_errors",
                "pr_care",
                "budget_exhausted",
            )
        },
        "usage_entries": usage_entries,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private_bytes(
        path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _usable_usage(entry: dict[str, Any]) -> bool:
    """The file comes from a job that ran an agent, so its numbers are checked before use."""
    return (
        isinstance(entry.get("exec_id"), str)
        and isinstance(entry.get("date"), str)
        and re.match(r"^\d{4}-\d{2}-\d{2}$", entry["date"]) is not None
        and is_strict_int(entry.get("runs_delta"))
        and entry["runs_delta"] >= 0
        and all(
            entry.get(key) is None or (is_finite_number(entry[key]) and entry[key] >= 0)
            for key in ("cost_usd", "fallback_max_cost_usd")
        )
    )


def _read_lane_results(
    directory: Path, plan_id: str | None
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for path in sorted(directory.rglob("*.json")) if directory.is_dir() else []:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            errors.append(f"{path.name}: {error}")
            continue
        if (
            not isinstance(raw, dict)
            or raw.get("schema") != LANE_RESULT_SCHEMA
            or not isinstance(raw.get("lane"), str)
            or not isinstance(raw.get("result"), dict)
        ):
            errors.append(f"{path.name}: not a lane result")
        elif raw["lane"] == PLAN_RESULT:
            results[PLAN_RESULT] = raw  # usage counts whether or not its plan was saved
        elif raw.get("plan_id") != plan_id:
            errors.append(f"{path.name}: belongs to plan {raw.get('plan_id')}")
        else:
            results[raw["lane"]] = raw
    return results, errors


def finish_worker_run(
    catalog_path: Path,
    worker_cfg: WorkerConfig,
    *,
    hub_id: str | None,
    plan_id: str,
    results_dir: Path,
    runner_id: str | None,
    loop: str | None = None,
) -> dict[str, Any]:
    """Record the lanes' usage and results, and wake the worker when more can start (§7.4).

    With `[loops]`, also wake every other loop that has not started for its `stale_after`.
    With `[hooks]`, tell the personal agents what the lanes changed.
    """
    loops = read_loops(catalog_path, worker_cfg)
    if loop is not None and loop not in loops:
        raise ValueError(f"--loop {loop}: no such loop")
    loop_cfg = loops[loop] if loop is not None else implement_loop(loops)
    care_only = loop_cfg is not None and loop_cfg.run == RUN_PR_CARE
    # Without a state store there is no plan and no ledger, only the outcome to report.
    store = (
        open_state_store(worker_cfg.state, hub_id=hub_id, base_dir=catalog_path.resolve().parent)
        if worker_cfg.state is not None
        else None
    )
    # An empty plan ID: the plan could not be saved, and only its usage is left to record.
    planned = (care_only or worker_cfg.schedule.mode == "on") and plan_id not in (
        "",
        UNPLANNED_LANE,
    )
    lanes, errors = _read_lane_results(results_dir, plan_id if planned else None)
    usage = [
        entry
        for lane in lanes.values()
        for entry in _dicts(lane.get("usage_entries"))
        if _usable_usage(entry)
    ]

    lanes.pop(PLAN_RESULT, None)
    run_id = plan_id if planned else lanes.get(UNPLANNED_LANE, {}).get("run_id")
    merged = summarize_lanes([lane["result"] for lane in lanes.values()])

    snapshot = store.read() if store is not None else None
    section = normalize_schedule_section(
        snapshot.data.get(SCHEDULE_STATE_KEY) if snapshot is not None else None
    )
    plan = section["plan"] if planned and not care_only else None
    if plan is not None and plan.get("plan_id") != plan_id:
        errors.append(f"the stored plan is {plan.get('plan_id')}, not {plan_id}")
        plan = None
    wanted = [lane["id"] for lane in plan["lanes"]] if plan is not None else []
    if plan_id == UNPLANNED_LANE:
        wanted = [UNPLANNED_LANE]
    records = normalize_loops_section(
        snapshot.data.get(LOOPS_STATE_KEY) if snapshot is not None else None
    )
    if care_only and planned:
        assert loop_cfg is not None
        record = records.get(loop_cfg.name, {})
        if record.get("plan_id") == plan_id:
            wanted = record["lanes"]
        else:
            errors.append(f"the stored plan of {loop_cfg.name} is {record.get('plan_id')}, not {plan_id}")
    lost = [lane_id for lane_id in wanted if lane_id not in lanes]
    lane_summaries = []
    for lane_id in wanted:
        outcome = lanes[lane_id]["result"] if lane_id in lanes else {"status": "lost"}
        code = outcome.get("exit_code")
        lane_summaries.append(
            {
                "id": lane_id,
                "status": outcome.get("status"),
                "exit_code": code if is_strict_int(code) else 1,
                "issues_processed": len(_dicts(outcome.get("processed"))),
            }
        )
    exit_code = max(
        [1 if errors or lost or not plan_id else 0, *(lane["exit_code"] for lane in lane_summaries)]
    )
    worked = bool(merged["processed"] or merged["pr_care"]["processed"])
    if store is not None:
        snapshot = reconcile_state_store_usage(
            store,
            usage,
            last_run={
                "runner_id": runner_id,
                "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "processed" if worked else "idle",
                "exit_code": exit_code,
                "issues_processed": len(merged["processed"]),
                "prs_cared": len(merged["pr_care"]["processed"]),
                "lanes": lane_summaries,
            },
            loop=loop_cfg.name if loop_cfg is not None else None,
        )

    result: dict[str, Any] = {
        "status": "finished",
        "plan_id": plan_id,
        **merged,
        "lost_lanes": [
            {"lane": lane_id, "repo": lane_id.rpartition("-")[0] or "*"} for lane_id in lost
        ],
        "finish_errors": errors,
        "daily_ledger": get_daily_ledger_entry(snapshot.data) if snapshot is not None else None,
        "wake": {"sent": False, "reason": "no_plan"},
        "exit_code": exit_code,
    }
    if plan is not None and snapshot is not None:
        result["schedule"] = plan
        accuracy = summarize_accuracy(
            normalize_schedule_section(snapshot.data.get(SCHEDULE_STATE_KEY))["accuracy"]
        )
        if accuracy is not None:
            result["schedule_accuracy"] = accuracy
        within, blocked = check_daily_budget(
            snapshot.data,
            daily_cost_usd=worker_cfg.daily_cost_usd,
            daily_max_runs=worker_cfg.daily_max_runs,
            loop_share=(
                (loop_cfg.name, loop_cfg.daily_max_runs)
                if loop_cfg is not None and loop_cfg.daily_max_runs is not None
                else None
            ),
        )
        result["wake"] = _continue_run(
            catalog_path,
            store,
            plan,
            merged,
            blocked if not within else None,
            loop=loop_cfg.name if loop_cfg is not None else None,
        )
        if "error" in result["wake"]:
            result["exit_code"] = 1
    if loop_cfg is not None:
        now = datetime.now(timezone.utc).timestamp()
        result["loop"] = loop_cfg.name
        result["stale_loops"] = [
            other.name
            for other in loops.values()
            if other.name != loop_cfg.name and is_stale(records.get(other.name), other, now=now)
        ]
        for name in result["stale_loops"]:
            try:
                send_wake(catalog_path.resolve().parent, loop=name)
            except (RuntimeError, ValueError) as error:
                errors.append(f"could not wake the loop {name}: {error}")
                result["exit_code"] = 1
    # Last, when everything is recorded: a hook that fails or hangs can no longer lose anything.
    result["hooks"] = notify(
        catalog_path,
        result,
        hub_id=hub_id,
        # The same run gives the same event IDs, so a finish that runs twice is recognized.
        run_key=run_id if isinstance(run_id, str) and run_id else uuid.uuid4().hex,
        store=store,
        loop_records=records,
    )
    return result


def _continue_run(
    catalog_path: Path,
    store: Any,
    plan: Mapping[str, Any],
    merged: Mapping[str, Any],
    budget_blocked: str | None,
    *,
    loop: str | None,
) -> dict[str, Any]:
    """Send one more wake when an Issue can still start; never loops without starting one."""
    assigned = {IssueRef(lane["repo"], n) for lane in plan["lanes"] for n in lane["issues"]}
    launched = {
        IssueRef(p["repo"], p["issue_number"]): p.get("pr_number") is not None
        for p in merged["processed"]
        if isinstance(p.get("repo"), str) and is_strict_int(p.get("issue_number"))
    }
    # A stop or a used-up budget is not a reason to try another plan now.
    passed_over = {
        ref
        for s in merged["skipped_issues"]
        for ref in [IssueRef(str(s.get("repo")), s.get("number") or 0)]
        if ref in assigned
        and ref not in launched
        and not str(s.get("reason")).startswith(("stop_requested", "daily_", "state_store_"))
    }
    startable = startable_after_run(plan, launched=launched, passed_over=passed_over)

    refused: list[str] = []

    def _record(section: dict[str, Any]) -> None:
        refused.clear()
        if launched:
            section["replan"] = {"count": 0, "deferred": []}
        elif passed_over:
            before = section["replan"]
            if before["count"] >= MAX_IDLE_REPLANS:
                refused.append("idle_replan_limit")
                return
            deferred = {IssueRef(d["repo"], d["issue"]) for d in before["deferred"]} | passed_over
            section["replan"] = {
                "count": before["count"] + 1,
                "deferred": [{"repo": r.repo, "issue": r.number} for r in sorted(deferred)],
            }

    if not launched and not passed_over:
        return {"sent": False, "reason": "nothing_started"}
    if not launched and budget_blocked is not None:
        return {"sent": False, "reason": budget_blocked}
    try:
        update_schedule_section(store, _record)
    except StateStoreError as error:
        return {"sent": False, "reason": "replan_not_saved", "error": str(error)}
    if refused:
        return {"sent": False, "reason": refused[0]}
    if not startable:
        return {"sent": False, "reason": "nothing_startable"}
    if budget_blocked is not None:
        return {"sent": False, "reason": budget_blocked}
    try:
        sent = send_wake(catalog_path.resolve().parent, loop=loop)
    except (RuntimeError, ValueError) as error:
        return {"sent": False, "reason": "wake_failed", "error": str(error)}
    return {
        "sent": bool(sent["sent"]),
        "reason": "issues_startable",
        "issues": [{"repo": ref.repo, "issue": ref.number} for ref in startable],
    }
