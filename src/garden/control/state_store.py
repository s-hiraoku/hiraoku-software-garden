"""Pluggable durable state store (`git_branch`, `directory`, `command`) and daily cost/run ledger (MVP-11 Step 2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from garden.core.fs_utils import atomic_write_private_bytes, is_finite_number, is_strict_int
from garden.control.hub import WorkerStateConfig
from garden.control.issues import parse_github_owner_repo


STATE_SCHEMA_VERSION = 1
STATE_FILENAME = "state.json"
# Mirrored Proposal Store bundle (MVP-11 Step 3); validated by garden.control.proposal_store_sync.
PROPOSAL_STORE_STATE_KEY = "proposal_store"
# Latest execution plan (worker-schedule design §6.1). Unlike the ledger it can be rebuilt.
SCHEDULE_STATE_KEY = "schedule"
SCHEDULE_STATE_SCHEMA = "garden-schedule/1"
MAX_ACCURACY_RECORDS = 50
# When each operation loop last ran (operation-loops design §5.4). It limits nothing.
LOOPS_STATE_KEY = "loops"
# Lanes of one run write the store at the same time, so conflicts are expected (§8).
CAS_ATTEMPTS = 16
_GH_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class StateStoreError(RuntimeError):
    """Raised when the worker state store cannot be read or written."""


class StateStoreConflictError(StateStoreError):
    """Raised when an optimistic CAS write detects a concurrent modification."""


@dataclass(frozen=True)
class StateSnapshot:
    data: dict[str, Any]
    version: str | None


def empty_worker_state(*, hub_id: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "hub_id": hub_id,
        "ledger": {},
        "recorded_executions": {},
        "in_flight_reservations": {},
        "pr_care": {},
        "last_run": None,
    }


def _usable_analysis_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("digest"), str)
        and isinstance(entry.get("base_sha"), str)
        and isinstance(entry.get("paths"), list)
        and all(isinstance(p, str) for p in entry["paths"])
        and isinstance(entry.get("depends_on"), list)
        and all(is_strict_int(d) and d > 0 for d in entry["depends_on"])
    )


def normalize_schedule_section(raw: Any) -> dict[str, Any]:
    """Return a usable `schedule` section; anything malformed becomes an empty one.

    Losing it never loosens a limit, so a broken section must not block the ledger (§6.1).
    """
    section: dict[str, Any] = {
        "schema": SCHEDULE_STATE_SCHEMA,
        "plan": None,
        "analysis": {},
        "analysis_retry": {},
        "replan": {"count": 0, "deferred": []},
        "accuracy": [],
    }
    if isinstance(raw, dict) and raw.get("schema") == SCHEDULE_STATE_SCHEMA:
        plan = raw.get("plan")
        if (
            isinstance(plan, dict)
            and isinstance(plan.get("plan_id"), str)
            and isinstance(plan.get("lanes"), list)
            and isinstance(plan.get("waiting"), list)
        ):
            section["plan"] = dict(plan)
        analysis = raw.get("analysis")
        if isinstance(analysis, dict):
            section["analysis"] = {
                k: dict(v) for k, v in analysis.items() if _usable_analysis_entry(v)
            }
        retry = raw.get("analysis_retry")
        if isinstance(retry, dict):
            section["analysis_retry"] = {
                k: {"failures": v["failures"], "retry_at": v["retry_at"]}
                for k, v in retry.items()
                if isinstance(v, dict)
                and is_strict_int(v.get("failures"))
                and is_finite_number(v.get("retry_at"))
            }
        replan = raw.get("replan")
        if isinstance(replan, dict) and is_strict_int(replan.get("count")):
            deferred = replan.get("deferred")
            section["replan"] = {
                "count": max(replan["count"], 0),
                "deferred": [
                    {"repo": d["repo"], "issue": d["issue"]}
                    for d in (deferred if isinstance(deferred, list) else [])
                    if isinstance(d, dict)
                    and isinstance(d.get("repo"), str)
                    and is_strict_int(d.get("issue"))
                ],
            }
        accuracy = raw.get("accuracy")
        if isinstance(accuracy, list):
            section["accuracy"] = [
                dict(a)
                for a in accuracy
                if isinstance(a, dict)
                and all(is_strict_int(a.get(k)) for k in ("pr", "changed", "foreseen", "predicted"))
            ][-MAX_ACCURACY_RECORDS:]
    return section


def normalize_loops_section(raw: Any) -> dict[str, dict[str, Any]]:
    """Return one record per operation loop; anything malformed is dropped.

    Losing it never loosens a limit: the next run writes it again.
    """
    section: dict[str, dict[str, Any]] = {}
    for name, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        record: dict[str, Any] = {}
        if is_finite_number(entry.get("started_ts")):
            record["started_ts"] = float(entry["started_ts"])
        triggers = entry.get("triggers")
        record["triggers"] = {
            k: float(v)
            for k, v in (triggers.items() if isinstance(triggers, dict) else ())
            if isinstance(k, str) and is_finite_number(v)
        }
        lanes = entry.get("lanes")
        if isinstance(entry.get("plan_id"), str) and isinstance(lanes, list):
            record["plan_id"] = entry["plan_id"]
            record["lanes"] = [lane for lane in lanes if isinstance(lane, str)]
        if isinstance(entry.get("last_run"), dict):
            record["last_run"] = dict(entry["last_run"])
        told = entry.get("stale_told")  # hook name -> the stop it was told about
        if isinstance(told, dict):
            record["stale_told"] = {
                k: v for k, v in told.items() if isinstance(k, str) and isinstance(v, str)
            }
        section[name] = record
    return section


def _normalize_state_payload(raw: Any, *, hub_id: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise StateStoreError("state store payload must be a JSON object")
    version = raw.get("schema_version")
    if isinstance(version, bool) or version != STATE_SCHEMA_VERSION:
        raise StateStoreError(f"unsupported state store schema_version: {version!r}")
    base = empty_worker_state(hub_id=hub_id)
    raw_hub = raw.get("hub_id")
    if raw_hub is not None:
        if not isinstance(raw_hub, str) or not raw_hub.strip():
            raise StateStoreError("state store 'hub_id' must be a non-empty string or null")
        cleaned_hub = raw_hub.strip()
        if hub_id is not None and cleaned_hub != hub_id:
            raise StateStoreError(
                f"state store hub_id mismatch: expected {hub_id!r}, found {cleaned_hub!r}"
            )
        base["hub_id"] = cleaned_hub

    raw_ledger = raw.get("ledger", {})
    if not isinstance(raw_ledger, dict):
        raise StateStoreError("state store 'ledger' must be a JSON object")
    ledger: dict[str, dict[str, Any]] = {}
    for day, rec in raw_ledger.items():
        if not isinstance(day, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            raise StateStoreError(f"state store ledger has invalid date key: {day!r}")
        if not isinstance(rec, dict):
            raise StateStoreError(f"state store ledger entry for {day!r} must be an object")
        cost = rec.get("cost_usd", 0.0)
        runs = rec.get("runs", 0)
        unk = rec.get("unknown_cost_runs", 0)
        unbounded_unk = rec.get("unbounded_unknown_cost", False)
        if (
            isinstance(cost, bool)
            or not isinstance(cost, (int, float))
            or not math.isfinite(float(cost))
            or float(cost) < 0.0
        ):
            raise StateStoreError(f"state store ledger[{day!r}].cost_usd invalid: {cost!r}")
        if isinstance(runs, bool) or not isinstance(runs, int) or runs < 0:
            raise StateStoreError(f"state store ledger[{day!r}].runs invalid: {runs!r}")
        if isinstance(unk, bool) or not isinstance(unk, int) or unk < 0:
            raise StateStoreError(
                f"state store ledger[{day!r}].unknown_cost_runs invalid: {unk!r}"
            )
        if not isinstance(unbounded_unk, bool):
            raise StateStoreError(
                f"state store ledger[{day!r}].unbounded_unknown_cost must be boolean"
            )
        ledger[day] = {
            "cost_usd": round(float(cost), 6),
            "runs": int(runs),
            "unknown_cost_runs": int(unk),
            "unbounded_unknown_cost": unbounded_unk,
        }
        loop_runs = rec.get("loop_runs")
        if loop_runs is not None:
            if not isinstance(loop_runs, dict) or not all(
                is_strict_int(count) and count >= 0 for count in loop_runs.values()
            ):
                raise StateStoreError(
                    f"state store ledger[{day!r}].loop_runs invalid: {loop_runs!r}"
                )
            ledger[day]["loop_runs"] = dict(loop_runs)
    base["ledger"] = ledger

    raw_recorded = raw.get("recorded_executions", {})
    if not isinstance(raw_recorded, dict):
        raise StateStoreError("state store 'recorded_executions' must be a JSON object")
    recorded_executions: dict[str, str] = {}
    for exec_id, day_val in raw_recorded.items():
        if not isinstance(exec_id, str) or not exec_id.strip() or not isinstance(day_val, str):
            raise StateStoreError(
                f"state store recorded_executions[{exec_id!r}] invalid: {day_val!r}"
            )
        recorded_executions[exec_id.strip()] = day_val
    base["recorded_executions"] = recorded_executions

    raw_in_flight = raw.get("in_flight_reservations", {})
    if not isinstance(raw_in_flight, dict):
        raise StateStoreError("state store 'in_flight_reservations' must be a JSON object")
    in_flight: dict[str, dict[str, Any]] = {}
    for res_id, res_rec in raw_in_flight.items():
        if not isinstance(res_id, str) or not res_id.strip() or not isinstance(res_rec, dict):
            raise StateStoreError(
                f"state store in_flight_reservations[{res_id!r}] invalid: {res_rec!r}"
            )
        r_date = res_rec.get("date")
        r_cost = res_rec.get("cost_usd", 0.0)
        r_exp = res_rec.get("expires_at", 0.0)
        if (
            not isinstance(r_date, str)
            or not re.match(r"^\d{4}-\d{2}-\d{2}$", r_date)
            or isinstance(r_cost, bool)
            or not isinstance(r_cost, (int, float))
            or not math.isfinite(float(r_cost))
            or float(r_cost) < 0.0
            or isinstance(r_exp, bool)
            or not isinstance(r_exp, (int, float))
            or not math.isfinite(float(r_exp))
        ):
            raise StateStoreError(
                f"state store in_flight_reservations[{res_id!r}] malformed: {res_rec!r}"
            )
        in_flight[res_id.strip()] = {
            "date": r_date,
            "cost_usd": round(float(r_cost), 6),
            "expires_at": float(r_exp),
        }
    base["in_flight_reservations"] = in_flight

    raw_pr_care = raw.get("pr_care", {})
    if not isinstance(raw_pr_care, dict):
        raise StateStoreError("state store 'pr_care' must be a JSON object")
    pr_care: dict[str, float] = {}
    for k, v in raw_pr_care.items():
        if (
            not isinstance(k, str)
            or isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(float(v))
        ):
            raise StateStoreError(f"state store pr_care[{k!r}] invalid: {v!r}")
        pr_care[k] = float(v)
    base["pr_care"] = pr_care

    raw_last_run = raw.get("last_run")
    if raw_last_run is not None:
        if not isinstance(raw_last_run, dict):
            raise StateStoreError("state store 'last_run' must be an object or null")
        base["last_run"] = dict(raw_last_run)

    raw_proposal_store = raw.get(PROPOSAL_STORE_STATE_KEY)
    if raw_proposal_store is not None:
        if not isinstance(raw_proposal_store, dict):
            raise StateStoreError(
                f"state store '{PROPOSAL_STORE_STATE_KEY}' must be an object or absent"
            )
        base[PROPOSAL_STORE_STATE_KEY] = dict(raw_proposal_store)

    if raw.get(SCHEDULE_STATE_KEY) is not None:
        base[SCHEDULE_STATE_KEY] = normalize_schedule_section(raw[SCHEDULE_STATE_KEY])
    if raw.get(LOOPS_STATE_KEY) is not None:
        base[LOOPS_STATE_KEY] = normalize_loops_section(raw[LOOPS_STATE_KEY])
    return base


def _utc_date_str(ts: float | None = None) -> str:
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.strftime("%Y-%m-%d")


def get_daily_ledger_entry(
    state_data: dict[str, Any], *, date_str: str | None = None
) -> dict[str, Any]:
    day = date_str or _utc_date_str()
    ledger = state_data.get("ledger")
    if isinstance(ledger, dict) and isinstance(ledger.get(day), dict):
        rec = ledger[day]
        return {
            "date": day,
            "cost_usd": round(float(rec.get("cost_usd", 0.0)), 6),
            "runs": int(rec.get("runs", 0)),
            "unknown_cost_runs": int(rec.get("unknown_cost_runs", 0)),
            "unbounded_unknown_cost": bool(rec.get("unbounded_unknown_cost", False)),
        }
    return {
        "date": day,
        "cost_usd": 0.0,
        "runs": 0,
        "unknown_cost_runs": 0,
        "unbounded_unknown_cost": False,
    }


def get_loop_runs(state_data: dict[str, Any], loop: str, *, date_str: str | None = None) -> int:
    """Agent runs that one operation loop reserved on that day."""
    rec = (state_data.get("ledger") or {}).get(date_str or _utc_date_str()) or {}
    return int((rec.get("loop_runs") or {}).get(loop, 0))


def _active_in_flight_cost(
    state_data: dict[str, Any], *, date_str: str, now_ts: float
) -> float:
    in_flight = state_data.get("in_flight_reservations")
    if not isinstance(in_flight, dict):
        return 0.0
    total = 0.0
    for rec in in_flight.values():
        if (
            isinstance(rec, dict)
            and rec.get("date") == date_str
            and float(rec.get("expires_at", 0.0)) > now_ts
        ):
            total += max(0.0, float(rec.get("cost_usd", 0.0)))
    return round(total, 6)


def check_daily_budget(
    state_data: dict[str, Any],
    *,
    daily_cost_usd: float | None,
    daily_max_runs: int | None,
    date_str: str | None = None,
    now_ts: float | None = None,
    loop_share: tuple[str, int] | None = None,
) -> tuple[bool, str | None]:
    """Return `(within_budget, exceeded_reason)` against `daily_cost_usd` and `daily_max_runs`.

    `loop_share` is an operation loop and its own part of `daily_max_runs`.
    """
    day = date_str or _utc_date_str()
    entry = get_daily_ledger_entry(state_data, date_str=day)
    if daily_cost_usd is not None and entry.get("unbounded_unknown_cost"):
        return (
            False,
            f"daily_cost_limit_unbounded_unknown_cost:{entry['unknown_cost_runs']}",
        )
    effective_now = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    in_flight_cost = _active_in_flight_cost(state_data, date_str=day, now_ts=effective_now)
    effective_cost = round(entry["cost_usd"] + in_flight_cost, 6)
    if daily_cost_usd is not None and effective_cost >= daily_cost_usd:
        return (
            False,
            f"daily_cost_limit_reached:{effective_cost:.4f}/{daily_cost_usd:.4f}",
        )
    if daily_max_runs is not None and entry["runs"] >= daily_max_runs:
        return (
            False,
            f"daily_max_runs_reached:{entry['runs']}/{daily_max_runs}",
        )
    if loop_share is not None:
        loop, share = loop_share
        used = get_loop_runs(state_data, loop, date_str=day)
        if used >= share:
            return False, f"daily_max_runs_reached:{loop}:{used}/{share}"
    return True, None


def record_ledger_usage(
    state_data: dict[str, Any],
    *,
    cost_usd: float | None,
    cost_unknown: bool,
    fallback_max_cost_usd: float | None,
    runs_delta: int = 1,
    date_str: str | None = None,
    exec_id: str | None = None,
) -> dict[str, Any]:
    """Add an agent execution's cost and run count to the daily ledger (§9.3).

    When `cost_unknown` is True (or `cost_usd` is None), conservatively charges
    `fallback_max_cost_usd` (if positive) so unknown costs never undercount spend.
    If no positive `fallback_max_cost_usd` is available, marks `unbounded_unknown_cost=True`
    so `check_daily_budget` fails closed whenever `daily_cost_usd` is configured.
    When `exec_id` is provided, duplicate calls with the same `exec_id` are ignored
    (idempotent replay).
    """
    day = date_str or _utc_date_str()
    recorded = state_data.setdefault("recorded_executions", {})
    if exec_id is not None:
        if exec_id in recorded:
            existing = get_daily_ledger_entry(state_data, date_str=day)
            return existing | {"charged_usd": 0.0, "duplicate_exec_id": True}
        recorded[exec_id] = day
        if len(recorded) > 500:
            # The store is saved with sorted keys, so age is only visible in the day. Entries of
            # the newest day stay: a lane's usage may still be replayed (worker-schedule design §8).
            newest = max(recorded.values())
            oldest_first = sorted((k for k in recorded if recorded[k] < newest), key=lambda k: recorded[k])
            for old_key in oldest_first[: len(recorded) - 500]:
                recorded.pop(old_key, None)

    ledger = state_data.setdefault("ledger", {})
    rec = ledger.setdefault(
        day,
        {
            "cost_usd": 0.0,
            "runs": 0,
            "unknown_cost_runs": 0,
            "unbounded_unknown_cost": False,
        },
    )
    charged = 0.0
    effective_runs = max(int(runs_delta), 0)
    if cost_unknown or cost_usd is None or not math.isfinite(float(cost_usd)):
        rec["unknown_cost_runs"] = int(rec.get("unknown_cost_runs", 0)) + max(effective_runs, 1)
        if (
            fallback_max_cost_usd is not None
            and not isinstance(fallback_max_cost_usd, bool)
            and math.isfinite(float(fallback_max_cost_usd))
            and float(fallback_max_cost_usd) > 0
        ):
            charged = float(fallback_max_cost_usd)
        else:
            rec["unbounded_unknown_cost"] = True
    else:
        charged = max(0.0, float(cost_usd))
    rec["cost_usd"] = round(float(rec.get("cost_usd", 0.0)) + charged, 6)
    rec["runs"] = int(rec.get("runs", 0)) + effective_runs
    # Keep at most the most recent 60 UTC days to prevent unbounded growth.
    if len(ledger) > 60:
        for old_day in sorted(ledger.keys())[:-60]:
            ledger.pop(old_day, None)
    return {
        "date": day,
        "charged_usd": round(charged, 6),
        "cost_usd": rec["cost_usd"],
        "runs": rec["runs"],
        "unknown_cost_runs": rec["unknown_cost_runs"],
        "unbounded_unknown_cost": bool(rec.get("unbounded_unknown_cost", False)),
    }


def _resolve_git_remote_url(repository: str) -> str:
    raw = repository.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.username is not None or parsed.password is not None:
            raise StateStoreError(
                "state store repository URL must not embed credentials; use GARDEN_STATE_TOKEN"
            )
        return raw
    if Path(raw).exists() or ":" in raw:
        return raw
    if _GH_SLUG_RE.match(raw):
        return f"https://github.com/{raw}.git"
    return raw


_STRIPPED_STATE_GIT_ENV_KEYS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GIT_HTTP_EXTRAHEADER",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CREDENTIAL_HELPER",
        "GIT_ASKPASS",
    }
)


def _git_state_env(token_env_key: str = "GARDEN_STATE_TOKEN") -> tuple[dict[str, str], Path | None]:
    """Prepare isolated subprocess env for `git_branch` state store.

    Clears inherited GitHub/Git credential env vars and disables global/system git
    config (`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`) so `gh auth setup-git`
    credential helpers never override `GARDEN_STATE_TOKEN`.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _STRIPPED_STATE_GIT_ENV_KEYS and not k.startswith("GIT_CONFIG_KEY_") and not k.startswith("GIT_CONFIG_VALUE_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    token = (os.environ.get(token_env_key) or "").strip()
    if not token:
        return env, None
    # Pass token via a 0700 ephemeral GIT_ASKPASS helper script reading an internal env var
    # so the token never appears in argv, remote URLs, or `.git/config`.
    env["_GARDEN_STATE_ASKPASS_TOKEN"] = token
    fd, script_name = tempfile.mkstemp(prefix="garden-askpass-", suffix=".sh")
    script_path = Path(script_name)
    try:
        os.fchmod(fd, 0o700)
        os.write(
            fd,
            (
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
                "  *) printf '%s\\n' \"${_GARDEN_STATE_ASKPASS_TOKEN}\" ;;\n"
                "esac\n"
            ).encode("utf-8"),
        )
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        script_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    env["GIT_ASKPASS"] = str(script_path)
    return env, script_path


class DirectoryStateStore:
    """Local filesystem state store with exclusive fcntl lock and SHA-256 CAS check."""

    def __init__(self, directory: Path, *, hub_id: str | None = None) -> None:
        self.directory = directory.expanduser().resolve()
        self.hub_id = hub_id
        self.state_file = self.directory / STATE_FILENAME
        self.lock_file = self.directory / ".state.lock"

    def _file_version(self) -> tuple[bytes | None, str | None]:
        if self.state_file.is_symlink():
            raise StateStoreError(f"refusing symlink state file: {self.state_file}")
        if not self.state_file.exists():
            return None, None
        if not self.state_file.is_file():
            raise StateStoreError(f"state file is not a regular file: {self.state_file}")
        raw_bytes = self.state_file.read_bytes()
        return raw_bytes, hashlib.sha256(raw_bytes).hexdigest()

    def read(self) -> StateSnapshot:
        try:
            raw_bytes, version = self._file_version()
        except OSError as error:
            raise StateStoreError(f"failed to read directory state store: {error}") from error
        if raw_bytes is None:
            return StateSnapshot(data=empty_worker_state(hub_id=self.hub_id), version=None)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise StateStoreError(f"corrupt state file {self.state_file}: {error}") from error
        return StateSnapshot(
            data=_normalize_state_payload(parsed, hub_id=self.hub_id),
            version=version,
        )

    def write(self, data: dict[str, Any], *, expected_version: str | None) -> str:
        normalized = _normalize_state_payload(data, hub_id=self.hub_id)
        payload = (json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.lock_file.is_symlink():
            raise StateStoreError(f"refusing symlink state lock: {self.lock_file}")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        lock_fd = os.open(str(self.lock_file), flags, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            _, current_version = self._file_version()
            if current_version != expected_version:
                raise StateStoreConflictError(
                    f"directory state version mismatch: expected {expected_version!r}, found {current_version!r}"
                )
            atomic_write_private_bytes(self.state_file, payload)
            return hashlib.sha256(payload).hexdigest()
        except (OSError, ValueError) as error:
            raise StateStoreError(f"failed to write directory state store: {error}") from error
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(lock_fd)


class GitBranchStateStore:
    """Private Git branch state store with optimistic CAS (`expected_version == remote SHA`, non-force push)."""

    def __init__(
        self,
        repository: str,
        branch: str,
        *,
        hub_id: str | None = None,
    ) -> None:
        self.repository = repository.strip()
        self.remote_url = _resolve_git_remote_url(self.repository)
        self.branch = branch.strip()
        self.hub_id = hub_id

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise StateStoreError(f"git {' '.join(args)} failed: {error}") from error

    def _remote_branch_sha(self, *, cwd: Path, env: dict[str, str]) -> str | None:
        proc = self._run_git(
            ["ls-remote", "--heads", "--", self.remote_url, self.branch],
            cwd=cwd,
            env=env,
        )
        if proc.returncode != 0:
            raise StateStoreError(
                f"git ls-remote failed for {self.repository} ({self.branch}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        ref_target = f"refs/heads/{self.branch}"
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == ref_target:
                return parts[0]
        return None

    def read(self) -> StateSnapshot:
        env, askpass_path = _git_state_env()
        try:
            with tempfile.TemporaryDirectory(prefix="garden-state-read-") as tmp:
                tmp_path = Path(tmp)
                remote_sha = self._remote_branch_sha(cwd=tmp_path, env=env)
                if remote_sha is None:
                    return StateSnapshot(
                        data=empty_worker_state(hub_id=self.hub_id),
                        version=None,
                    )
                clone_dir = tmp_path / "repo"
                clone_proc = self._run_git(
                    [
                        "clone",
                        "-c",
                        "core.symlinks=false",
                        "--depth",
                        "1",
                        "--branch",
                        self.branch,
                        "--single-branch",
                        "--",
                        self.remote_url,
                        str(clone_dir),
                    ],
                    cwd=tmp_path,
                    env=env,
                    timeout=60,
                )
                if clone_proc.returncode != 0:
                    raise StateStoreError(
                        f"git clone failed for state store {self.repository}:{self.branch}: "
                        f"{clone_proc.stderr.strip() or clone_proc.stdout.strip()}"
                    )
                head_proc = self._run_git(["rev-parse", "HEAD"], cwd=clone_dir, env=env)
                if head_proc.returncode != 0 or not head_proc.stdout.strip():
                    raise StateStoreError("failed to resolve HEAD in state store clone")
                actual_sha = head_proc.stdout.strip()
                state_file = clone_dir / STATE_FILENAME
                if state_file.is_symlink():
                    raise StateStoreError(
                        f"refusing symlink {STATE_FILENAME} on {self.repository}:{self.branch}"
                    )
                if not state_file.exists():
                    return StateSnapshot(
                        data=empty_worker_state(hub_id=self.hub_id),
                        version=actual_sha,
                    )
                if not state_file.is_file():
                    raise StateStoreError(
                        f"state entry {STATE_FILENAME} on {self.repository}:{self.branch} is not a regular file"
                    )
                try:
                    parsed = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as error:
                    raise StateStoreError(
                        f"corrupt {STATE_FILENAME} on {self.repository}:{self.branch}: {error}"
                    ) from error
                return StateSnapshot(
                    data=_normalize_state_payload(parsed, hub_id=self.hub_id),
                    version=actual_sha,
                )
        finally:
            if askpass_path is not None:
                try:
                    askpass_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def write(self, data: dict[str, Any], *, expected_version: str | None) -> str:
        normalized = _normalize_state_payload(data, hub_id=self.hub_id)
        payload_text = json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        env, askpass_path = _git_state_env()
        try:
            with tempfile.TemporaryDirectory(prefix="garden-state-write-") as tmp:
                tmp_path = Path(tmp)
                current_remote_sha = self._remote_branch_sha(cwd=tmp_path, env=env)
                if current_remote_sha != expected_version:
                    raise StateStoreConflictError(
                        f"git_branch state version mismatch on {self.repository}:{self.branch}: "
                        f"expected {expected_version!r}, remote is {current_remote_sha!r}"
                    )
                work_dir = tmp_path / "repo"
                if current_remote_sha is None:
                    work_dir.mkdir(parents=True, exist_ok=True)
                    init_proc = self._run_git(["init", "-b", self.branch], cwd=work_dir, env=env)
                    if init_proc.returncode != 0:
                        raise StateStoreError(
                            f"git init failed for state store: {init_proc.stderr.strip()}"
                        )
                    add_rem = self._run_git(
                        ["remote", "add", "origin", "--", self.remote_url],
                        cwd=work_dir,
                        env=env,
                    )
                    if add_rem.returncode != 0:
                        raise StateStoreError(
                            f"git remote add failed for state store: {add_rem.stderr.strip()}"
                        )
                else:
                    clone_proc = self._run_git(
                        [
                            "clone",
                            "-c",
                            "core.symlinks=false",
                            "--depth",
                            "1",
                            "--branch",
                            self.branch,
                            "--single-branch",
                            "--",
                            self.remote_url,
                            str(work_dir),
                        ],
                        cwd=tmp_path,
                        env=env,
                        timeout=60,
                    )
                    if clone_proc.returncode != 0:
                        raise StateStoreError(
                            f"git clone failed for state store write: "
                            f"{clone_proc.stderr.strip() or clone_proc.stdout.strip()}"
                        )
                    head_proc = self._run_git(["rev-parse", "HEAD"], cwd=work_dir, env=env)
                    if head_proc.returncode != 0 or head_proc.stdout.strip() != expected_version:
                        raise StateStoreConflictError(
                            f"git_branch state moved during clone: expected {expected_version!r}, "
                            f"got {head_proc.stdout.strip()!r}"
                        )

                state_file = work_dir / STATE_FILENAME
                if state_file.is_symlink():
                    raise StateStoreError(
                        f"refusing symlink {STATE_FILENAME} on {self.repository}:{self.branch}"
                    )
                if state_file.exists() and not state_file.is_file():
                    raise StateStoreError(
                        f"state entry {STATE_FILENAME} on {self.repository}:{self.branch} is not a regular file"
                    )
                state_file.write_text(payload_text, encoding="utf-8")
                add_proc = self._run_git(["add", STATE_FILENAME], cwd=work_dir, env=env)
                if add_proc.returncode != 0:
                    raise StateStoreError(f"git add failed: {add_proc.stderr.strip()}")
                diff_chk = self._run_git(["diff", "--cached", "--quiet"], cwd=work_dir, env=env)
                if diff_chk.returncode == 0 and current_remote_sha is not None:
                    rechecked = self._remote_branch_sha(cwd=tmp_path, env=env)
                    if rechecked != current_remote_sha:
                        raise StateStoreConflictError(
                            f"git_branch state moved during no-op write: expected {current_remote_sha!r}, "
                            f"remote is {rechecked!r}"
                        )
                    return current_remote_sha

                commit_proc = self._run_git(
                    [
                        "-c",
                        "commit.gpgsign=false",
                        "-c",
                        "user.name=Software Garden",
                        "-c",
                        "user.email=garden@local.invalid",
                        "commit",
                        "-m",
                        f"chore(garden-state): update worker state ({self.hub_id or 'default'})",
                    ],
                    cwd=work_dir,
                    env=env,
                )
                if commit_proc.returncode != 0:
                    raise StateStoreError(
                        f"git commit failed: {commit_proc.stderr.strip() or commit_proc.stdout.strip()}"
                    )
                new_sha_proc = self._run_git(["rev-parse", "HEAD"], cwd=work_dir, env=env)
                new_sha = new_sha_proc.stdout.strip()

                # Strict non-force push enforces remote CAS even under concurrent writers.
                push_proc = self._run_git(
                    ["push", "origin", f"HEAD:refs/heads/{self.branch}"],
                    cwd=work_dir,
                    env=env,
                    timeout=60,
                )
                if push_proc.returncode != 0:
                    detail = push_proc.stderr.strip() or push_proc.stdout.strip()
                    if "non-fast-forward" in detail or "fetch first" in detail or "rejected" in detail:
                        raise StateStoreConflictError(
                            f"concurrent state store write conflict on {self.repository}:{self.branch}: {detail}"
                        )
                    raise StateStoreError(
                        f"git push failed for state store {self.repository}:{self.branch}: {detail}"
                    )
                return new_sha
        finally:
            if askpass_path is not None:
                try:
                    askpass_path.unlink(missing_ok=True)
                except OSError:
                    pass


class CommandStateStore:
    """User-supplied command state store (`read_command` / `write_command`) with CAS."""

    def __init__(
        self,
        read_command: tuple[str, ...],
        write_command: tuple[str, ...],
        *,
        hub_id: str | None = None,
    ) -> None:
        self.read_command = tuple(read_command)
        self.write_command = tuple(write_command)
        self.hub_id = hub_id

    def read(self) -> StateSnapshot:
        try:
            proc = subprocess.run(
                list(self.read_command),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise StateStoreError(f"state store read_command failed: {error}") from error
        if proc.returncode != 0:
            raise StateStoreError(
                f"state store read_command exited {proc.returncode}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        raw_out = proc.stdout.strip()
        if not raw_out:
            raise StateStoreError(
                'state store read_command returned blank output; expected JSON object (use {"version": null, "data": null} for empty state)'
            )
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError as error:
            raise StateStoreError(f"state store read_command invalid JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise StateStoreError("state store read_command must return a JSON object")
        version = parsed.get("version")
        if version is not None and not isinstance(version, str):
            raise StateStoreError("state store read_command 'version' must be string or null")
        raw_data = parsed.get("data")
        if raw_data is None:
            return StateSnapshot(data=empty_worker_state(hub_id=self.hub_id), version=version)
        return StateSnapshot(
            data=_normalize_state_payload(raw_data, hub_id=self.hub_id),
            version=version,
        )

    def write(self, data: dict[str, Any], *, expected_version: str | None) -> str:
        normalized = _normalize_state_payload(data, hub_id=self.hub_id)
        stdin_payload = json.dumps(
            {"expected_version": expected_version, "data": normalized},
            ensure_ascii=False,
            sort_keys=True,
        )
        try:
            proc = subprocess.run(
                list(self.write_command),
                input=stdin_payload,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise StateStoreError(f"state store write_command failed: {error}") from error
        if proc.returncode != 0:
            if proc.returncode == 75 or "conflict" in (proc.stderr or "").lower():
                raise StateStoreConflictError(
                    f"state store write_command conflict: {proc.stderr.strip() or proc.stdout.strip()}"
                )
            raise StateStoreError(
                f"state store write_command exited {proc.returncode}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout.strip() or hashlib.sha256(stdin_payload.encode("utf-8")).hexdigest()


def resolve_git_branch_local_path(repository: str, *, base_dir: Path | None = None) -> Path | None:
    """Return resolved local filesystem path if `repository` points to a local Git repo, else None."""
    repo_str = repository.strip()
    if "://" in repo_str or repo_str.startswith("git@"):
        return None
    raw_path = Path(repo_str).expanduser()
    if raw_path.is_absolute():
        return raw_path if raw_path.exists() else None
    if base_dir is not None:
        candidate = (base_dir / raw_path).resolve()
        if candidate.exists():
            return candidate
    if (
        repo_str.startswith(".")
        or repo_str.endswith(".git")
        or not _GH_SLUG_RE.match(repo_str)
    ) and raw_path.exists():
        return raw_path.resolve()
    return None


def open_state_store(
    state_cfg: WorkerStateConfig,
    *,
    hub_id: str | None = None,
    base_dir: Path | None = None,
) -> DirectoryStateStore | GitBranchStateStore | CommandStateStore:
    if state_cfg.backend == "directory":
        assert state_cfg.path is not None
        raw_path = Path(state_cfg.path).expanduser()
        if not raw_path.is_absolute() and base_dir is not None:
            raw_path = (base_dir / raw_path).resolve()
        return DirectoryStateStore(raw_path, hub_id=hub_id)
    if state_cfg.backend == "git_branch":
        assert state_cfg.repository is not None and state_cfg.branch is not None
        repo_str = state_cfg.repository.strip()
        local_repo = resolve_git_branch_local_path(repo_str, base_dir=base_dir)
        if local_repo is not None:
            repo_str = str(local_repo)
        return GitBranchStateStore(repo_str, state_cfg.branch, hub_id=hub_id)
    if state_cfg.backend == "command":
        return CommandStateStore(
            state_cfg.read_command,
            state_cfg.write_command,
            hub_id=hub_id,
        )
    raise StateStoreError(f"unsupported state store backend: {state_cfg.backend!r}")


def _apply_usage_entries(state_data: dict[str, Any], entries: list[dict[str, Any]]) -> bool:
    mutated = False
    in_flight = state_data.setdefault("in_flight_reservations", {})
    for item in entries:
        exec_id = item.get("exec_id")
        if not isinstance(exec_id, str) or not exec_id.strip():
            continue
        settle_id = item.get("settle_reservation_id")
        if isinstance(settle_id, str) and settle_id in in_flight:
            in_flight.pop(settle_id, None)
            mutated = True
        if exec_id in (state_data.get("recorded_executions") or {}):
            continue
        record_ledger_usage(
            state_data,
            cost_usd=item.get("cost_usd"),
            cost_unknown=bool(item.get("cost_unknown", False)),
            fallback_max_cost_usd=item.get("fallback_max_cost_usd"),
            runs_delta=int(item.get("runs_delta", 0)),
            date_str=str(item.get("date") or _utc_date_str()),
            exec_id=exec_id,
        )
        mutated = True
    return mutated


def _wait_before_retry(attempt: int) -> None:
    """Spread out writers that just conflicted; the first attempt does not wait."""
    if attempt:
        time.sleep(random.uniform(0.05, min(0.25 * 2**attempt, 10.0)))


def reserve_state_store_run(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    *,
    daily_cost_usd: float | None,
    daily_max_runs: int | None,
    date_str: str,
    reservation_id: str,
    reserved_cost_usd: float = 0.0,
    runs_delta: int = 1,
    lease_ttl_sec: int = 3600,
    pending_entries: list[dict[str, Any]] | None = None,
    now_ts: float | None = None,
    max_retries: int = CAS_ATTEMPTS,
    loop: str | None = None,
    loop_max_runs: int | None = None,
) -> tuple[bool, str | None, StateSnapshot]:
    """Atomically reconcile pending usage and reserve one run slot + in-flight cost via CAS.

    Prevents concurrent runners on separate hosts (and multi-step or nested flows) from
    exceeding `daily_max_runs` or `daily_cost_usd`. Returns `(reserved, blocked_reason,
    latest_snapshot)`. Raises `StateStoreError` if the store cannot be read or written.
    """
    last_conflict: StateStoreConflictError | None = None
    eff_now = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    safe_reserved_cost = (
        round(float(reserved_cost_usd), 6)
        if (
            not isinstance(reserved_cost_usd, bool)
            and isinstance(reserved_cost_usd, (int, float))
            and math.isfinite(float(reserved_cost_usd))
            and float(reserved_cost_usd) > 0.0
        )
        else 0.0
    )
    eff_runs_delta = max(int(runs_delta), 0)
    for attempt in range(max(max_retries, 1)):
        _wait_before_retry(attempt)
        snap = store.read()
        in_flight = snap.data.setdefault("in_flight_reservations", {})
        for old_id in [
            k for k, v in in_flight.items() if float(v.get("expires_at", 0.0)) <= eff_now
        ]:
            in_flight.pop(old_id, None)
        reconciled = bool(pending_entries and _apply_usage_entries(snap.data, pending_entries))
        within, reason = check_daily_budget(
            snap.data,
            daily_cost_usd=daily_cost_usd,
            daily_max_runs=daily_max_runs if eff_runs_delta > 0 else None,
            date_str=date_str,
            now_ts=eff_now,
            loop_share=(
                (loop, loop_max_runs)
                if loop is not None and loop_max_runs is not None and eff_runs_delta > 0
                else None
            ),
        )
        if within and daily_cost_usd is not None and safe_reserved_cost > 0.0:
            cur_entry = get_daily_ledger_entry(snap.data, date_str=date_str)
            cur_in_flight = _active_in_flight_cost(snap.data, date_str=date_str, now_ts=eff_now)
            projected_cost = round(cur_entry["cost_usd"] + cur_in_flight + safe_reserved_cost, 6)
            if projected_cost > daily_cost_usd:
                within = False
                reason = (
                    f"daily_cost_limit_would_exceed:{projected_cost:.4f}/{daily_cost_usd:.4f}"
                )
        if not within:
            if reconciled:
                try:
                    new_ver = store.write(snap.data, expected_version=snap.version)
                    snap = StateSnapshot(data=snap.data, version=new_ver)
                except StateStoreConflictError:
                    continue
            return False, reason, snap
        if eff_runs_delta > 0:
            record_ledger_usage(
                snap.data,
                cost_usd=0.0,
                cost_unknown=False,
                fallback_max_cost_usd=None,
                runs_delta=eff_runs_delta,
                date_str=date_str,
                exec_id=reservation_id,
            )
            if loop is not None:
                loop_runs = snap.data["ledger"][date_str].setdefault("loop_runs", {})
                loop_runs[loop] = loop_runs.get(loop, 0) + eff_runs_delta
        if safe_reserved_cost > 0.0:
            # Retries can take longer than a short lease, so it starts at this write, not before them.
            lease_start = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
            in_flight[reservation_id] = {
                "date": date_str,
                "cost_usd": safe_reserved_cost,
                "expires_at": float(lease_start + max(int(lease_ttl_sec), 60)),
            }
        try:
            new_ver = store.write(snap.data, expected_version=snap.version)
            return True, None, StateSnapshot(data=snap.data, version=new_ver)
        except StateStoreConflictError as err:
            last_conflict = err
            continue
    assert last_conflict is not None
    raise last_conflict


def reconcile_state_store_usage(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    entries: list[dict[str, Any]],
    *,
    pr_care_updates: dict[str, float] | None = None,
    last_run: dict[str, Any] | None = None,
    loop: str | None = None,
    max_retries: int = CAS_ATTEMPTS,
) -> StateSnapshot:
    """Idempotently replay usage entries (keyed by `exec_id`), settle reservations, and save metadata via CAS."""
    last_conflict: StateStoreConflictError | None = None
    eff_now = datetime.now(timezone.utc).timestamp()
    for attempt in range(max(max_retries, 1)):
        _wait_before_retry(attempt)
        snap = store.read()
        mutated = _apply_usage_entries(snap.data, entries)
        in_flight = snap.data.setdefault("in_flight_reservations", {})
        for old_id in [
            k for k, v in in_flight.items() if float(v.get("expires_at", 0.0)) <= eff_now
        ]:
            in_flight.pop(old_id, None)
            mutated = True
        if pr_care_updates:
            cur_care = snap.data.setdefault("pr_care", {})
            for k, v in pr_care_updates.items():
                if float(v) > float(cur_care.get(k, 0.0)):
                    cur_care[k] = float(v)
                    mutated = True
        if last_run is not None:
            snap.data["last_run"] = dict(last_run)
            if loop is not None:
                loops = snap.data.setdefault(LOOPS_STATE_KEY, {})
                loops.setdefault(loop, {})["last_run"] = dict(last_run)
            mutated = True
        if not mutated:
            return snap
        try:
            new_ver = store.write(snap.data, expected_version=snap.version)
            return StateSnapshot(data=snap.data, version=new_ver)
        except StateStoreConflictError as err:
            last_conflict = err
            continue
    assert last_conflict is not None
    raise last_conflict


def update_schedule_section(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    change: Callable[[dict[str, Any]], None],
    *,
    max_retries: int = CAS_ATTEMPTS,
) -> StateSnapshot:
    """Apply `change` to the `schedule` section via CAS, leaving every other section untouched.

    `change` runs again on the fresh section after a conflict.
    """
    return _update_section(
        store, SCHEDULE_STATE_KEY, normalize_schedule_section, change, max_retries=max_retries
    )


def update_loop_record(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    loop: str,
    change: Callable[[dict[str, Any]], None],
) -> StateSnapshot:
    """Apply `change` to one operation loop's record via CAS."""
    return _update_section(
        store,
        LOOPS_STATE_KEY,
        normalize_loops_section,
        lambda section: change(section.setdefault(loop, {"triggers": {}})),
    )


def _update_section(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    key: str,
    normalize: Callable[[Any], dict[str, Any]],
    change: Callable[[dict[str, Any]], None],
    *,
    max_retries: int = CAS_ATTEMPTS,
) -> StateSnapshot:
    last_conflict: StateStoreConflictError | None = None
    for attempt in range(max(max_retries, 1)):
        _wait_before_retry(attempt)
        snap = store.read()
        section = normalize(snap.data.get(key))
        change(section)
        snap.data[key] = section
        try:
            new_ver = store.write(snap.data, expected_version=snap.version)
            return StateSnapshot(data=snap.data, version=new_ver)
        except StateStoreConflictError as err:
            last_conflict = err
    assert last_conflict is not None
    raise last_conflict


def save_schedule_plan(
    store: DirectoryStateStore | GitBranchStateStore | CommandStateStore,
    plan: dict[str, Any],
) -> StateSnapshot:
    """Replace the stored execution plan."""
    return update_schedule_section(store, lambda section: section.update(plan=dict(plan)))


def check_git_branch_repo_private(owner: str, repo: str, *, cwd: Path) -> tuple[bool | None, str]:
    gh_path = shutil.which("gh")
    if not gh_path:
        return None, "gh CLI not installed; cannot verify state repository visibility"
    env = os.environ.copy()
    state_token = (env.get("GARDEN_STATE_TOKEN") or "").strip()
    if state_token:
        env["GH_TOKEN"] = state_token
    try:
        proc = subprocess.run(
            [gh_path, "api", f"repos/{owner}/{repo}"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f"failed to query repos/{owner}/{repo}: {error}"
    if proc.returncode != 0:
        return None, proc.stderr.strip() or proc.stdout.strip() or f"gh api repos/{owner}/{repo} failed"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return None, f"invalid JSON from repos/{owner}/{repo}: {error}"
    if not isinstance(payload, dict):
        return None, f"unexpected response for repos/{owner}/{repo}"
    is_private = payload.get("private")
    if is_private is False:
        return False, f"{owner}/{repo} is PUBLIC; git_branch state store must use a private repository (§7.3)"
    if is_private is not True:
        return None, f"unexpected .private value for {owner}/{repo}: {is_private!r}"
    perms = payload.get("permissions")
    if isinstance(perms, dict) and perms.get("push") is False:
        return (
            False,
            f"state token lacks push permission on private state repository {owner}/{repo}",
        )
    return True, f"{owner}/{repo} is private and writable"


def ensure_state_store_private(state_cfg: WorkerStateConfig, *, base_dir: Path | None = None) -> None:
    """Refuse to write private data unless the state store is known to be private (§7.3).

    `directory` and `command` stores and a local Git path are the operator's own; a
    GitHub `git_branch` repository must report `private: true`; any other remote is refused.
    """
    if state_cfg.backend != "git_branch" or not state_cfg.repository:
        return
    if resolve_git_branch_local_path(state_cfg.repository, base_dir=base_dir) is not None:
        return
    owner_repo = parse_github_owner_repo(state_cfg.repository)
    if owner_repo is None:
        raise StateStoreError(
            f"cannot verify that git_branch state repository {state_cfg.repository!r} is private"
        )
    is_private, detail = check_git_branch_repo_private(
        owner_repo[0], owner_repo[1], cwd=base_dir or Path.cwd()
    )
    if is_private is not True:
        raise StateStoreError(f"refusing to write private data: {detail}")
