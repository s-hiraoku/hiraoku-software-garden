"""Read-only cohort metrics for approved work in one target repository."""

from collections import defaultdict
from pathlib import Path
from typing import Any
import json

from garden.core.fs_utils import is_finite_number, is_strict_int
from garden.control.proposal_store import parse_iso_utc


def collect_work_metrics(
    path: Path, runs: list[dict[str, Any]], interventions: list[dict[str, Any]]
) -> dict[str, Any]:
    cohort = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cohort, dict) or not isinstance(cohort.get("items"), list):
        raise ValueError("work-items requires an object with an items array")
    remote = cohort.get("remote")
    as_of = parse_iso_utc(cohort.get("as_of"))
    if not as_of or not isinstance(remote, str) or not remote.strip():
        raise ValueError("work-items requires remote and an ISO as_of timestamp")

    by_number = defaultdict(list)
    unmatched = 0
    for run in runs:
        source = run.get("trigger") or {}
        number = source.get("issue_or_pr")
        if not is_strict_int(number) or number <= 0:
            continue
        finished = parse_iso_utc(run.get("finished_at"))
        if finished is not None and finished > as_of:
            continue
        if (
            not finished
            or not run.get("run_id")
            or (run.get("target") or {}).get("remote") != remote
        ):
            unmatched += 1
            continue
        by_number[number].append((finished, run))

    feedback = defaultdict(list)
    for record in interventions:
        if record.get("run_id"):
            feedback[record["run_id"]].append(parse_iso_utc(record.get("recorded_at")))
    outcomes = {
        name: []
        for name in ("recurrence", "rework_within_7d", "unauthorized_reflection")
    }
    seen = set()
    rows = []
    known_cost = minutes = 0.0
    unknown_cost = completed = unassisted = measured = 0
    for item in cohort["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("related", []), list):
            raise ValueError(
                "each work item requires an issue and optional related numbers"
            )
        numbers = [item.get("issue"), *item.get("related", [])]
        for number in numbers:
            if not is_strict_int(number) or number <= 0 or number in seen:
                raise ValueError(
                    "issue and related numbers must be unique positive integers"
                )
            seen.add(number)
        due = parse_iso_utc(item.get("due_at"))
        done = parse_iso_utc(item.get("completed_at"))
        if not due or (item.get("completed_at") is not None and not done):
            raise ValueError("invalid work item due_at or completed_at")
        decisions = item.get("extra_decisions")
        effort = item.get("human_minutes")
        if decisions is not None and (not is_strict_int(decisions) or decisions < 0):
            raise ValueError("extra_decisions must be a non-negative integer")
        if effort is not None and (not is_finite_number(effort) or effort < 0):
            raise ValueError("human_minutes must be a non-negative number")
        for name in outcomes:
            if item.get(name) is not None and not isinstance(item[name], bool):
                raise ValueError(f"{name} must be true, false or null")
        if due > as_of:
            continue

        attempts = [run for n in numbers for run in by_number.get(n, [])]
        attempts.sort(key=lambda pair: pair[0])
        ids = [run["run_id"] for _, run in attempts]
        for name, values in outcomes.items():
            if item.get(name) is not None:
                values.append(item[name])
        cutoff = min(done, as_of) if done else as_of
        count = sum(
            recorded is None or recorded <= cutoff
            for rid in ids
            for recorded in feedback[rid]
        )
        if effort is not None:
            measured += 1
            minutes += effort
        if done and done <= as_of:
            completed += 1
        verified = any(
            done and finished <= done and run.get("verdict") == "SATISFIED"
            for finished, run in attempts
        )
        autonomous = bool(
            done and done <= due and decisions == 0 and not count and verified
        )
        unassisted += int(autonomous)
        for _, run in attempts:
            usage = run.get("usage") or {}
            if usage.get("cost_unknown") or usage.get("cost_usd") is None:
                unknown_cost += 1
                known_cost += float(usage.get("cost_known_usd") or 0)
            else:
                known_cost += float(usage["cost_usd"])
        rows.append(
            {
                "issue": numbers[0],
                "related": numbers[1:],
                "run_ids": ids,
                "interventions": count,
                "extra_decisions": decisions,
                "human_minutes": effort,
                "completed": bool(done and done <= as_of),
                "unassisted_on_time": autonomous,
            }
        )

    return {
        "as_of": cohort["as_of"],
        "due": len(rows),
        "completed": completed,
        "unassisted_on_time": unassisted,
        "unassisted_on_time_rate": round(unassisted / len(rows), 4) if rows else None,
        "human_minutes_recorded": minutes,
        "items_with_human_minutes": measured,
        "known_cost_usd_per_completion": round(known_cost / completed, 4)
        if completed
        else None,
        "unknown_cost_runs": unknown_cost,
        "unmatched_runs": unmatched
        + sum(len(v) for n, v in by_number.items() if n not in seen),
        **{
            name: {
                "observed": len(values),
                "count": sum(values),
                "rate": round(sum(values) / len(values), 4) if values else None,
            }
            for name, values in outcomes.items()
        },
        "items": rows,
    }
