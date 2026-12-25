"""Operational health metrics across .garden/runs/ and .garden/interventions/ (Design §5),
and intake metrics from the Proposal Store (external-agent-detailed §10)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from garden.core.feedback import summarize_interventions
from garden.control.hub import read_intake_config
from garden.control.work_metrics import collect_work_metrics
from garden.control.proposal_store_sync import synced_proposal_store
from garden.control.proposal_store import REJECTED_INPUT_RETENTION_DAYS, ProposalStore, parse_iso_utc


def _load_runs(
    target_root: Path, *, garden_dir: Path | None = None
) -> list[dict[str, Any]]:
    runs_dir = (
        garden_dir.resolve() / "runs"
        if garden_dir is not None
        else target_root / ".garden" / "runs"
    )
    if not runs_dir.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for run_json in sorted(runs_dir.glob("*/run.json")):
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("schema_version") == 1:
            runs.append(data)
    # Sort oldest -> newest by started_at / run_id
    runs.sort(key=lambda r: (str(r.get("started_at") or ""), str(r.get("run_id") or "")))
    return runs


def _scheduled_rechecks(runs: list[dict[str, Any]]) -> dict[str, Any]:
    previous = {}
    same_commit = previously_satisfied = 0
    duration = 0.0
    regressions = []
    for run in runs:
        trigger = run.get("trigger") or {}
        if trigger.get("event") != "schedule":
            continue
        target = run.get("target") or {}
        key = (target.get("remote"), run.get("flow"), trigger.get("id"))
        if not key[0] or not key[1]:
            continue
        prior = previous.get(key)
        previous[key] = run
        if not prior or not target.get("commit") or target["commit"] != prior["target"].get("commit"):
            continue
        same_commit += 1
        if prior.get("verdict") != "SATISFIED":
            continue
        previously_satisfied += 1
        if run.get("verdict") == "SATISFIED":
            duration += float(run.get("duration_sec") or 0)
        else:
            regressions.append({
                "previous_run_id": prior.get("run_id"),
                "run_id": run.get("run_id"),
                "verdict": run.get("verdict"),
                "versions_changed": prior.get("versions") != run.get("versions"),
            })
    return {
        "same_commit": same_commit,
        "previously_satisfied": previously_satisfied,
        "still_satisfied_duration_sec": round(duration, 3),
        "regressions": regressions,
    }


def collect_garden_metrics(
    target_root: Path,
    *,
    limit: int | None = None,
    work_items: Path | None = None,
    garden_dir: Path | None = None,
) -> dict[str, Any]:
    """Aggregate run verdicts, retries, recurring failures, and intervention closure metrics."""
    if limit is not None and limit <= 0:
        raise ValueError("limit must be a positive integer")

    all_runs = _load_runs(target_root, garden_dir=garden_dir)
    window_runs = all_runs[-limit:] if limit is not None else all_runs

    verdict_counts: Counter[str] = Counter()
    escalation_reasons: Counter[str] = Counter()
    criteria_non_satisfied: Counter[str] = Counter()
    criterion_verdicts: dict[str, Counter[str]] = defaultdict(Counter)
    unevaluated = {reason: Counter() for reason in ("outside_scope", "halted", "unknown")}
    legacy_reasons = {
        "outside flow scope (flow_checks)": "outside_scope",
        "not executed because an earlier step halted the flow": "halted",
    }
    total_retries = 0
    total_duration = 0.0
    total_cost = 0.0
    unknown_cost_runs = 0

    for run in window_runs:
        verdict = str(run.get("verdict") or "UNKNOWN")
        verdict_counts[verdict] += 1
        total_retries += int(run.get("retries_used") or 0)
        total_duration += float(run.get("duration_sec") or 0.0)
        usage = run.get("usage") or {}
        if usage.get("cost_unknown") or ("cost_usd" in usage and usage.get("cost_usd") is None):
            unknown_cost_runs += 1
            if usage.get("cost_known_usd") is not None:
                total_cost += float(usage.get("cost_known_usd") or 0.0)
        else:
            total_cost += float(usage.get("cost_usd") or 0.0)

        esc = run.get("escalation")
        if isinstance(esc, dict) and esc.get("reason"):
            escalation_reasons[str(esc["reason"])] += 1

        criteria = run.get("criteria_results") or {}
        if isinstance(criteria, dict):
            for cid, info in criteria.items():
                if not isinstance(info, dict):
                    continue
                outcome = str(info.get("verdict") or "unknown")
                criterion_verdicts[cid][outcome] += 1
                if outcome == "not_evaluated":
                    reason = info.get("reason") or legacy_reasons.get(info.get("note"))
                    unevaluated.get(reason, unevaluated["unknown"])[cid] += 1
                elif outcome in ("unsatisfied", "inconclusive"):
                    criteria_non_satisfied[str(cid)] += 1

    n = len(window_runs)

    def _rate(count: int) -> float:
        return round(count / n, 4) if n else 0.0

    window_ids = {r["run_id"] for r in window_runs if r.get("run_id")}
    interventions_raw = summarize_interventions(
        target_root, garden_dir=garden_dir, run_ids=window_ids if limit is not None else None
    )
    int_total = int(interventions_raw["total"])
    by_status = interventions_raw["by_status"]
    verified_count = int(by_status.get("verified", 0))
    open_count = int(by_status.get("open", 0))
    implemented_count = int(by_status.get("implemented", 0))

    recent_runs = [
        {
            "run_id": r.get("run_id"),
            "flow": r.get("flow"),
            "commit": (r.get("target") or {}).get("commit", "")[:7],
            "verdict": r.get("verdict"),
            "duration_sec": r.get("duration_sec"),
            "retries_used": r.get("retries_used", 0),
            "started_at": r.get("started_at"),
        }
        for r in reversed(window_runs[-20:])
    ]

    result: dict[str, Any] = {
        "schema_version": 1,
        "target": str(target_root.resolve()),
        "window_size": n,
        "total_runs_recorded": len(all_runs),
        "verdict_counts": dict(verdict_counts),
        "rates": {
            "satisfied": _rate(verdict_counts.get("SATISFIED", 0)),
            "unsatisfied": _rate(verdict_counts.get("UNSATISFIED", 0)),
            "inconclusive": _rate(verdict_counts.get("INCONCLUSIVE", 0)),
            "needs_human": _rate(verdict_counts.get("NEEDS_HUMAN", 0)),
            "aborted": _rate(verdict_counts.get("ABORTED", 0)),
        },
        "total_retries": total_retries,
        "avg_duration_sec": round(total_duration / n, 3) if n else 0.0,
        "total_cost_usd": round(total_cost, 4),
        "unknown_cost_runs": unknown_cost_runs,
        "escalation_reasons": dict(escalation_reasons),
        "scheduled_rechecks": _scheduled_rechecks(window_runs),
        "criteria_verdict_counts": dict(criterion_verdicts),
        "criteria_not_evaluated_counts": unevaluated,
        "criteria_non_satisfied_counts": dict(criteria_non_satisfied),
        "recurring_failure_criteria": sorted(
            cid for cid, cnt in criteria_non_satisfied.items() if cnt >= 2
        ),
        "interventions": {
            "scope": "window_runs" if limit is not None else "all",
            "total": int_total,
            "by_category": interventions_raw["by_category"],
            "by_status": by_status,
            "open_count": open_count,
            "implemented_count": implemented_count,
            "verified_count": verified_count,
            "verified_rate": round(verified_count / int_total, 4) if int_total else 0.0,
        },
        "recent_runs": recent_runs,
    }
    if work_items is not None:
        result["work_items"] = collect_work_metrics(work_items, all_runs, interventions_raw["records"])
    if garden_dir is not None:
        result["garden_dir"] = str(garden_dir.resolve())
    return result


_REJECT_REASONS = ("noise", "duplicate", "out_of_scope", "wont_fix")


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _median_seconds(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[mid], 3)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 3)


def _new_sender_counts() -> dict[str, Any]:
    return {
        "receipts": 0,
        "new_proposals": 0,
        "appends": 0,
        "digested": 0,
        "adopted": 0,
        "rejected": 0,
        "reject_reasons": Counter(),
        "reopened": 0,
        "resolved_completed": 0,
        "resolved_dropped": 0,
        "decision_seconds": [],
        "window_receipts": 0,
        "window_rejected_inputs": 0,
        "window_input_reasons": Counter(),
    }


def _finish_sender_counts(c: dict[str, Any]) -> dict[str, Any]:
    decided = c["adopted"] + c["rejected"]
    window_placed = c["window_receipts"] + c["window_rejected_inputs"]
    return {
        "receipts": c["receipts"],
        "new_proposals": c["new_proposals"],
        "appends": c["appends"],
        "digested": c["digested"],
        "duplicate_rate": _ratio(c["appends"], c["receipts"]),
        "adopted": c["adopted"],
        "rejected": c["rejected"],
        "adoption_rate": _ratio(c["adopted"], decided),
        "reject_reasons": {r: int(c["reject_reasons"].get(r, 0)) for r in _REJECT_REASONS},
        "reopened": c["reopened"],
        "median_decision_seconds": _median_seconds(c["decision_seconds"]),
        "resolved_completed": c["resolved_completed"],
        "resolved_dropped": c["resolved_dropped"],
        "completion_rate": _ratio(c["resolved_completed"], c["adopted"]),
        "input_errors": {
            "placed_files": window_placed,
            "rejected_inputs": c["window_rejected_inputs"],
            "rate": _ratio(c["window_rejected_inputs"], window_placed),
            "by_reason": dict(sorted(c["window_input_reasons"].items())),
        },
    }


def collect_proposal_metrics(
    store_root: Path,
    *,
    sender: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate intake metrics per sender from the Proposal Store (external-agent-detailed §10).

    Everything except the input-error rate is computed from each proposal's
    ``events.jsonl`` over its whole history. Rejected inputs are kept only for
    ``REJECTED_INPUT_RETENTION_DAYS``, so the input-error rate compares them with
    the files received in that same window.
    """
    store = ProposalStore(store_root)
    ref_now = now or datetime.now(timezone.utc)
    window_start = ref_now - timedelta(days=REJECTED_INPUT_RETENTION_DAYS)

    with store.lock(blocking=True, shared=True) as locked:
        if locked:
            snapshots = store.list_proposals(sender=sender)
            rejected_inputs = store.list_rejected_inputs(sender=sender)
        else:
            snapshots, rejected_inputs = [], []

    per_sender: dict[str, dict[str, Any]] = {}

    def counts_for(sid: str) -> dict[str, Any]:
        return per_sender.setdefault(sid, _new_sender_counts())

    def in_window(raw: Any) -> bool:
        at = parse_iso_utc(raw if isinstance(raw, str) else None)
        return at is not None and window_start <= at <= ref_now

    for snap in snapshots:
        c = counts_for(snap.sender)
        opened_at: datetime | None = None
        for ev in snap.events:
            ev_type = ev.get("type")
            ev_at = ev.get("at")
            if ev_type == "received":
                opened_at = parse_iso_utc(ev_at)
                if ev.get("file"):
                    # A digest proposal is created without a file; its files arrive as signals.
                    c["receipts"] += 1
                    c["new_proposals"] += 1
                    if in_window(ev_at):
                        c["window_receipts"] += 1
            elif ev_type == "signal":
                c["receipts"] += 1
                if ev.get("receipt_state") == "digested":
                    c["digested"] += 1
                else:
                    c["appends"] += 1
                if in_window(ev_at):
                    c["window_receipts"] += 1
                if bool(ev.get("reopen")):
                    c["reopened"] += 1
                    opened_at = parse_iso_utc(ev_at)
            elif ev_type == "reopened":
                c["reopened"] += 1
                opened_at = parse_iso_utc(ev_at)
            elif ev_type in ("adopted", "rejected"):
                if ev_type == "adopted":
                    c["adopted"] += 1
                else:
                    c["rejected"] += 1
                    c["reject_reasons"][str(ev.get("reason") or "")] += 1
                decided_at = parse_iso_utc(ev_at)
                if opened_at is not None and decided_at is not None:
                    c["decision_seconds"].append(
                        max(0.0, (decided_at - opened_at).total_seconds())
                    )
                    # Measure only the first decision after each opening.
                    opened_at = None
            elif ev_type == "resolved":
                if str(ev.get("outcome") or "completed") == "dropped":
                    c["resolved_dropped"] += 1
                else:
                    c["resolved_completed"] += 1

    for rec in rejected_inputs:
        if not in_window(rec.get("at")):
            continue
        c = counts_for(str(rec.get("sender") or ""))
        c["window_rejected_inputs"] += 1
        c["window_input_reasons"][str(rec.get("reason") or "")] += 1

    total = _new_sender_counts()
    for c in per_sender.values():
        for key, value in c.items():
            if isinstance(value, Counter):
                total[key].update(value)
            elif isinstance(value, list):
                total[key].extend(value)
            else:
                total[key] += value

    return {
        "schema_version": 1,
        "store": str(store_root.resolve()),
        "input_error_window_days": REJECTED_INPUT_RETENTION_DAYS,
        "total": _finish_sender_counts(total),
        "senders": {
            sid: _finish_sender_counts(per_sender[sid]) for sid in sorted(per_sender)
        },
    }


def collect_hub_proposal_metrics(
    catalog_path: Path,
    *,
    approval_branch: str = "main",
    sender: str | None = None,
) -> dict[str, Any]:
    """`garden metrics --proposals`: read `[intake]` from the approval branch, then aggregate its store."""
    cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    with synced_proposal_store(cfg, write=False):
        out = collect_proposal_metrics(cfg.store_path, sender=sender)
    out["hub_id"] = cfg.effective_hub_id
    return out
