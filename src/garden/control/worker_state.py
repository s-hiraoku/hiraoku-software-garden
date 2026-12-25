"""Local worker state persistence helpers: failure backoff, PR care timestamps, and pending usage (Adapter layer)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from garden.core.fs_utils import atomic_write_private_bytes


MAX_FAILURE_RETRY_SEC = 6 * 3600


def _failure_state_path(lock_path: Path) -> Path:
    """Failure backoff state lives next to the lock file so `--once` runs share it."""
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".failures.json")


def _load_failure_state(path: Path, *, now: float) -> dict[str, dict[str, float]]:
    """Load persisted backoff state; missing or unreadable state starts empty.

    Entries whose retry deadline passed long ago are dropped so the file stays small.
    """
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("failures") if isinstance(raw, dict) else None
    state: dict[str, dict[str, float]] = {}
    if not isinstance(entries, dict):
        return state
    for key, entry in entries.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        failures = entry.get("failures")
        retry_at = entry.get("retry_at")
        if (
            isinstance(failures, bool)
            or not isinstance(failures, (int, float))
            or isinstance(retry_at, bool)
            or not isinstance(retry_at, (int, float))
            or failures < 1
        ):
            continue
        if retry_at < now - 2 * MAX_FAILURE_RETRY_SEC:
            continue
        parsed_entry: dict[str, float] = {
            "failures": float(int(failures)),
            "retry_at": float(retry_at),
        }
        raw_ts = entry.get("ts")
        if not isinstance(raw_ts, bool) and isinstance(raw_ts, (int, float)):
            parsed_entry["ts"] = float(raw_ts)
        state[key] = parsed_entry
    return state


def _save_failure_state(path: Path, state: dict[str, dict[str, float]]) -> None:
    """Atomically persist backoff state (0600) for the next worker process."""
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized: dict[str, dict[str, Any]] = {}
    for key, entry in sorted(state.items()):
        rec: dict[str, Any] = {
            "failures": int(entry["failures"]),
            "retry_at": entry["retry_at"],
        }
        if "ts" in entry:
            rec["ts"] = entry["ts"]
        serialized[key] = rec
    payload = json.dumps(
        {
            "schema_version": 1,
            "failures": serialized,
        },
        indent=2,
    )
    atomic_write_private_bytes(path, (payload + "\n").encode("utf-8"))


def _record_launch_outcome(
    failure_state: dict[str, dict[str, float]],
    key: str,
    *,
    failed: bool,
    now: float,
    retry_base_sec: int,
    prior_failures: int = 0,
) -> float | None:
    """Update per-Issue failure backoff. Returns the retry deadline when deferred."""
    if not failed:
        failure_state.pop(key, None)
        return None
    entry = failure_state.setdefault(key, {"failures": 0.0, "retry_at": 0.0, "ts": float(now)})
    base_failures = max(int(entry.get("failures", 0)), int(prior_failures))
    next_failures = base_failures + 1
    delay = min(retry_base_sec * (2 ** (next_failures - 1)), MAX_FAILURE_RETRY_SEC)
    entry["failures"] = float(next_failures)
    entry["retry_at"] = float(now + delay)
    entry["ts"] = float(now)
    return entry["retry_at"]


def _pr_care_state_path(lock_path: Path) -> Path:
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".pr_care.json")


def _load_pr_care_state(path: Path, *, now: float) -> dict[str, float]:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("pr_care") if isinstance(raw, dict) else None
    state: dict[str, float] = {}
    if not isinstance(entries, dict):
        return state
    cutoff = now - 7 * 24 * 3600
    for key, ts_val in entries.items():
        if (
            isinstance(key, str)
            and not isinstance(ts_val, bool)
            and isinstance(ts_val, (int, float))
            and float(ts_val) >= cutoff
        ):
            state[key] = float(ts_val)
    return state


def _save_pr_care_state(path: Path, state: dict[str, float]) -> None:
    payload = json.dumps(
        {"schema_version": 1, "pr_care": dict(sorted(state.items()))},
        indent=2,
    )
    atomic_write_private_bytes(path, (payload + "\n").encode("utf-8"))


def _pending_usage_path(lock_path: Path) -> Path:
    resolved = lock_path.expanduser()
    return resolved.with_name(resolved.name + ".pending_usage.json")


def _load_pending_usage(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise ValueError(f"corrupt pending usage file: {path}")
    return [e for e in raw["entries"] if isinstance(e, dict) and isinstance(e.get("exec_id"), str)]


def _save_pending_usage(path: Path, entries: list[dict[str, Any]]) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink worker state file: {path}")
    if not entries:
        path.unlink(missing_ok=True)
        return
    payload = (json.dumps({"schema_version": 1, "entries": entries}, indent=2) + "\n").encode("utf-8")
    atomic_write_private_bytes(path, payload)
