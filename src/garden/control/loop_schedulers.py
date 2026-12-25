"""Register operation loops with their schedulers and check them (operation-loops design §7).

A scheduler only sends the loop's wake-up. Being registered and having run are reported
separately: a line in a settings file is no proof that anything runs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from garden.core.fs_utils import atomic_write_private_bytes
from garden.core.git_utils import GitError, read_file_at, resolve_branch_commit
from garden.control.hub import WorkerConfig, read_hub_config, read_worker_config
from garden.control.loops import (
    SCHEDULER_GITHUB,
    SCHEDULER_LAUNCHD,
    WORKER_WORKFLOW_PATH,
    LoopConfig,
    is_stale,
    loop_crons,
    read_loops,
    replace_worker_blocks,
    scheduled_loops,
    worker_workflow_blocks,
)
from garden.control.state_store import (
    LOOPS_STATE_KEY,
    StateStoreError,
    normalize_loops_section,
    open_state_store,
)
from garden.control.wake import resolve_wake_repository, wake_event_type

EPHEMERAL_ENV = ("CI", "CLAUDE_CODE_REMOTE", "CODESPACES")
FAILING_STATES = ("not_registered", "drifted", "registered", "stale")
NO_MARKERS = (
    f"{WORKER_WORKFLOW_PATH} lacks the garden-loops markers; put the lines from `changes` in by "
    "hand, or generate the file with `garden hub worker-workflow --force`"
)


@dataclass(frozen=True)
class LoopHub:
    """A Control Plane as this machine sees it."""

    root: Path
    hub_id: str
    worker: WorkerConfig
    loops: Mapping[str, LoopConfig]
    approval_branch: str

    def loop(self, name: str) -> LoopConfig:
        if name not in self.loops:
            known = ", ".join(self.loops) or "none"
            raise ValueError(f"no loop named {name!r} in [loops] (defined: {known})")
        return self.loops[name]


def open_loop_hub(hub_root: Path, catalog: Path, *, approval_branch: str = "main") -> LoopHub:
    if not catalog.is_file():
        raise ValueError(f"Control Plane catalog not found: {catalog}")
    worker = read_worker_config(catalog)
    hub_id = read_hub_config(catalog).hub_id or worker.hub_id
    if hub_id is None:
        raise ValueError(f"{catalog}: operation loops require an explicit [hub].id")
    return LoopHub(hub_root, hub_id, worker, read_loops(catalog, worker), approval_branch)


def _call(argv: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(argv, 127, "", str(error))


def _approved_workflow(hub: LoopHub) -> str | None:
    """worker.yml on origin's approval branch as last fetched; None when there is no such branch."""
    try:
        _, sha = resolve_branch_commit(hub.root, hub.approval_branch, prefer_remote=True)
    except GitError:
        return None
    raw = read_file_at(hub.root, sha, WORKER_WORKFLOW_PATH)
    return raw.decode("utf-8", errors="replace") if raw is not None else ""


# --- GitHub Actions: the marked parts of worker.yml ---


def _change_github(
    hub: LoopHub, loop: LoopConfig, *, register: bool, apply: bool
) -> dict[str, Any]:
    path = hub.root / WORKER_WORKFLOW_PATH
    if not path.is_file():
        raise ValueError(f"{WORKER_WORKFLOW_PATH} not found; run `garden hub worker-workflow` first")
    before = path.read_text(encoding="utf-8")
    scheduled = scheduled_loops(before, hub.loops)
    scheduled = scheduled | {loop.name} if register else scheduled - {loop.name}
    triggers, select = worker_workflow_blocks(hub.hub_id, hub.loops, scheduled=scheduled)
    after = replace_worker_blocks(before, triggers, select)
    if after is None:
        return {"applied": False, "changes": triggers + select, "detail": NO_MARKERS, "ok": False}
    changes = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            WORKER_WORKFLOW_PATH,
            WORKER_WORKFLOW_PATH,
        )
    )
    if apply and changes:
        path.write_text(after, encoding="utf-8")
    pending = _approved_workflow(hub) != after
    return {
        "applied": apply,
        "changes": changes,
        "detail": (
            f"takes effect once {WORKER_WORKFLOW_PATH} is merged into {hub.approval_branch}"
            if pending
            else f"already on {hub.approval_branch}"
        ),
        "ok": True,
    }


def _github_state(hub: LoopHub, loop: LoopConfig) -> tuple[str | None, str]:
    """`(state, detail)`; None when the registration is right."""
    approved = _approved_workflow(hub)
    if approved is None:
        return "unknown", f"origin/{hub.approval_branch} is not here; check in a clone of the Control Plane"
    scheduled = scheduled_loops(approved, hub.loops)
    if loop.name not in scheduled:
        path = hub.root / WORKER_WORKFLOW_PATH
        local = path.read_text(encoding="utf-8") if path.is_file() else ""
        if loop.name in scheduled_loops(local, hub.loops):
            return "not_registered", f"waiting for the merge into {hub.approval_branch}"
        return "not_registered", f"no cron line in {WORKER_WORKFLOW_PATH}"
    blocks = worker_workflow_blocks(hub.hub_id, hub.loops, scheduled=scheduled)
    if replace_worker_blocks(approved, *blocks) != approved:
        return "drifted", f"{WORKER_WORKFLOW_PATH} differs from [loops]; register the loop again"
    try:
        owner, repo = resolve_wake_repository(hub.root, None)
    except ValueError:
        return None, ""
    # GitHub turns the schedule of a public repository off after 60 days without activity.
    result = _call(
        ["gh", "api", f"repos/{owner}/{repo}/actions/workflows/worker.yml", "--jq", ".state"]
    )
    enabled = result.stdout.strip()
    if result.returncode == 0 and enabled.startswith("disabled"):
        return "not_registered", f"GitHub reports the workflow as {enabled}"
    return None, ""


# --- launchd: a job on this Mac that sends the wake-up and nothing else ---


def launchd_label(hub_id: str, loop: str) -> str:
    return f"garden-loop.{hub_id}.{loop}"


def _agent_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchd_plist(hub: LoopHub, loop: LoopConfig) -> bytes:
    gh = shutil.which("gh")
    if gh is None:
        raise ValueError("launchd needs the gh CLI, signed in to an account that can wake the worker")
    owner, repo = resolve_wake_repository(hub.root, None)
    label = launchd_label(hub.hub_id, loop.name)
    log = str(Path.home() / "Library" / "Logs" / f"{label}.log")
    return plistlib.dumps(
        {
            "Label": label,
            # Only gh: no agent starts here, and no checkout has to stay up to date.
            "ProgramArguments": [
                gh,
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/dispatches",
                "-f",
                f"event_type={wake_event_type(loop.name)}",
            ],
            "StartInterval": loop.every_min * 60,
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }
    )


def _loaded_job(label: str) -> dict[str, str] | None:
    """What launchd reports about the loaded job, or None when it is not loaded."""
    result = _call(["launchctl", "print", f"{_domain()}/{label}"])
    if result.returncode != 0:
        return None
    return {
        key: value.strip()
        for key, value in re.findall(
            r"^\s*(state|runs|last exit code|run interval) = (.+)$", result.stdout, re.MULTILINE
        )
    }


def _unload(label: str) -> None:
    _call(["launchctl", "bootout", f"{_domain()}/{label}"])


def _load(label: str, plist: bytes) -> str | None:
    """Replace the loaded job; returns what went wrong, or None."""
    path = _agent_path(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private_bytes(path, plist)
    _call(["launchctl", "enable", f"{_domain()}/{label}"])
    _unload(label)
    # bootout returns before launchd has finished, and a bootstrap that comes too early fails.
    for _ in range(10):
        result = _call(["launchctl", "bootstrap", _domain(), str(path)])
        if result.returncode == 0:
            return None
        time.sleep(0.5)
    return f"launchctl bootstrap failed: {result.stderr.strip() or result.returncode}"


def _wait_for(read: Callable[[], bool], *, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not read():
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
    return True


def _fire_once(label: str, interval_sec: int) -> str | None:
    """Read the loaded job back and run it once; returns what went wrong, or None."""
    job = _loaded_job(label)
    if job is None:
        return "launchd does not list the job after loading it"
    if job.get("run interval", f"{interval_sec} seconds") != f"{interval_sec} seconds":
        return f"launchd reports an interval of {job['run interval']}"
    started = _call(["launchctl", "kickstart", f"{_domain()}/{label}"])
    if started.returncode != 0:
        return f"launchctl kickstart failed: {started.stderr.strip()}"

    def _exited() -> bool:
        nonlocal job
        job = _loaded_job(label) or {}
        return re.match(r"-?\d+", job.get("last exit code", "")) is not None

    if not _wait_for(_exited, seconds=60):
        return "the test run did not finish within a minute"
    if job["last exit code"] != "0":
        return f"the test run failed (exit {job['last exit code']}); see ~/Library/Logs/{label}.log"
    return None


def _worker_run_started(hub: LoopHub, since: datetime) -> bool:
    owner, repo = resolve_wake_repository(hub.root, None)
    result = _call(
        [
            "gh",
            "api",
            f"repos/{owner}/{repo}/actions/workflows/worker.yml/runs"
            "?event=repository_dispatch&per_page=10",
            "--jq",
            "[.workflow_runs[].created_at]",
        ]
    )
    try:
        created = json.loads(result.stdout) if result.returncode == 0 else []
        return any(datetime.fromisoformat(at.replace("Z", "+00:00")) >= since for at in created)
    except (ValueError, TypeError, AttributeError):
        return False


def _require_lasting_mac() -> None:
    if sys.platform != "darwin":
        raise ValueError("launchd exists only on macOS; run this on the Mac that should send the wake-ups")
    ephemeral = [name for name in EPHEMERAL_ENV if os.environ.get(name)]
    if ephemeral:
        raise ValueError(f"this machine is temporary ({', '.join(ephemeral)} is set), so a job would be lost")


def _change_launchd(
    hub: LoopHub, loop: LoopConfig, *, register: bool, apply: bool
) -> dict[str, Any]:
    _require_lasting_mac()
    label = launchd_label(hub.hub_id, loop.name)
    path = _agent_path(label)
    previous = path.read_bytes() if path.is_file() else None
    if not register:
        if apply:
            _unload(label)
            path.unlink(missing_ok=True)
            if not _wait_for(lambda: _loaded_job(label) is None, seconds=10):
                raise RuntimeError(f"launchd still lists {label}")
        return {"applied": apply, "changes": f"remove {path}\n", "detail": "", "ok": True}

    plist = _launchd_plist(hub, loop)
    result = {"applied": apply, "changes": plist.decode("utf-8"), "detail": str(path), "ok": True}
    if not apply:
        return result
    event = wake_event_type(loop.name)
    if event not in (_approved_workflow(hub) or ""):
        raise ValueError(
            f"{WORKER_WORKFLOW_PATH} on origin/{hub.approval_branch} does not listen to {event} yet; "
            "merge it first, then `git fetch` and try again"
        )
    since = datetime.now(timezone.utc).replace(microsecond=0)
    problem = _load(label, plist) or _fire_once(label, loop.every_min * 60)
    if problem is not None:
        if previous is None:
            _unload(label)
            path.unlink(missing_ok=True)
            restored = "nothing is registered"
        else:
            failed = _load(label, previous)
            restored = f"restoring the previous job failed too: {failed}" if failed else "the previous job is back"
        raise RuntimeError(f"{problem}; {restored}")
    if not _wait_for(lambda: _worker_run_started(hub, since), seconds=60):
        return result | {
            "ok": False,
            "detail": "registered, and the wake-up was sent, but no worker run appeared within a minute",
        }
    return result | {"detail": "registered; the test wake-up started a worker run"}


def _launchd_state(hub: LoopHub, loop: LoopConfig) -> tuple[str | None, str]:
    if sys.platform != "darwin":
        return "unknown", "check on the Mac that sends the wake-ups"
    label = launchd_label(hub.hub_id, loop.name)
    path = _agent_path(label)
    if not path.is_file():
        return "not_registered", f"no {path}"
    try:
        expected = _launchd_plist(hub, loop)
    except ValueError as error:
        return "unknown", str(error)
    try:
        same = plistlib.loads(path.read_bytes()) == plistlib.loads(expected)
    except (plistlib.InvalidFileException, ValueError, OSError):
        same = False
    if not same:
        return "drifted", f"{path} differs from [loops]; register the loop again"
    job = _loaded_job(label)
    if job is None:
        return "not_registered", "the job file exists, but launchd has not loaded it"
    code = job.get("last exit code", "")
    if re.match(r"-?\d+", code) and code != "0":
        return "stale", f"the last wake-up failed (exit {code}); see ~/Library/Logs/{label}.log"
    return None, ""


_CHANGES = {SCHEDULER_GITHUB: _change_github, SCHEDULER_LAUNCHD: _change_launchd}
_STATES = {SCHEDULER_GITHUB: _github_state, SCHEDULER_LAUNCHD: _launchd_state}


def change_registration(
    hub: LoopHub, name: str, *, register: bool, apply: bool, scheduler: str | None = None
) -> dict[str, Any]:
    """Register a loop with its schedulers, or take it out. Without `apply` nothing changes."""
    loop = hub.loop(name)
    if scheduler is not None and register and scheduler not in loop.schedulers:
        raise ValueError(f"[loops.{name}].schedulers does not list {scheduler}")
    results = []
    for each in [scheduler] if scheduler is not None else loop.schedulers:
        try:
            result = _CHANGES[each](hub, loop, register=register, apply=apply)
        except (OSError, ValueError, RuntimeError) as error:
            result = {"applied": False, "changes": "", "detail": str(error), "ok": False}
        results.append({"scheduler": each, **result})
    return {
        "loop": name,
        "action": "register" if register else "unregister",
        "results": results,
        "exit_code": 0 if all(result["ok"] for result in results) else 1,
    }


def _timestamp(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def loop_report(hub: LoopHub, name: str | None = None) -> dict[str, Any]:
    """Compare definition, registration and runs of every loop (or one)."""
    loops = [hub.loop(name)] if name is not None else list(hub.loops.values())
    records: dict[str, dict[str, Any]] | None = None
    state_error: str | None = None
    if loops:
        assert hub.worker.state is not None  # `read_loops` requires it
        try:
            store = open_state_store(hub.worker.state, hub_id=hub.hub_id, base_dir=hub.root)
            records = normalize_loops_section(store.read().data.get(LOOPS_STATE_KEY))
        except (StateStoreError, OSError, ValueError) as error:
            state_error = str(error)

    crons = loop_crons(hub.loops)
    now = time.time()
    entries = []
    for loop in loops:
        record = (records or {}).get(loop.name, {})
        schedulers = []
        for scheduler in loop.schedulers:
            state, detail = _STATES[scheduler](hub, loop)
            if state is None:
                if records is None:
                    state, detail = "unknown", f"cannot read when it last ran: {state_error}"
                elif record.get("started_ts") is None:
                    state = "registered"
                else:
                    state = "stale" if is_stale(record, loop, now=now) else "running"
            schedulers.append({"scheduler": scheduler, "state": state, "detail": detail})
        entries.append(
            {
                "name": loop.name,
                "run": loop.run,
                "every_min": loop.every_min,
                "cron": crons[loop.name],
                "last_started": _timestamp(record.get("started_ts")),
                "last_started_by": {
                    trigger: _timestamp(at)
                    for trigger, at in sorted((record.get("triggers") or {}).items())
                },
                "last_run": record.get("last_run"),
                "schedulers": schedulers,
            }
        )
    states = [s["state"] for entry in entries for s in entry["schedulers"]]
    if any(state in FAILING_STATES for state in states):
        verdict, exit_code = "failing", 1
    elif "running" in states or not states:
        verdict, exit_code = "ok", 0
    else:
        verdict, exit_code = "unverified", 3
    return {"loops": entries, "verdict": verdict, "exit_code": exit_code}
