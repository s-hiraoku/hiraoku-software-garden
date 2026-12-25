"""Run a command so that a timeout stops everything it started, not only itself."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import time

_GRACE_SEC = 2.0
_POLL_SEC = 0.05


def _list_processes() -> dict[int, tuple[int, int]]:
    """Map each live pid to its (parent pid, process group); empty if ``ps`` is unavailable."""
    try:
        proc = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    table: dict[int, tuple[int, int]] = {}
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) == 4 and not fields[3].startswith("Z"):
            table[int(fields[0])] = (int(fields[1]), int(fields[2]))
    return table


def _family(
    table: dict[int, tuple[int, int]], root: int, known: dict[int, int]
) -> dict[int, int]:
    """Return {pid: pgid} for the root's group, still-live known pids and all their descendants."""
    found = {
        pid: pgid
        for pid, (_, pgid) in table.items()
        # A pid that now has another group was reused by an unrelated process.
        if pid == root or pgid == root or known.get(pid) == pgid
    }
    grew = True
    while grew:
        children = {
            pid: pgid
            for pid, (ppid, pgid) in table.items()
            if ppid in found and pid not in found
        }
        found.update(children)
        grew = bool(children)
    return found


def _signal_all(pids: dict[int, int], sig: signal.Signals) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop ``proc`` (started with ``start_new_session=True``) and its descendants.

    Killing the process group alone is not enough: browsers and dev servers are
    often started in groups of their own, and would keep running and hold ports.
    """
    if os.name == "posix":
        root = proc.pid
        family = _family(_list_processes(), root, {})
        for sig in (signal.SIGTERM, signal.SIGKILL):
            # The group signal also covers a system without `ps`.
            try:
                os.killpg(root, sig)
            except OSError:
                pass
            _signal_all(family, sig)
            deadline = time.monotonic() + _GRACE_SEC
            while True:
                proc.poll()
                family = _family(_list_processes(), root, family)
                if not family or time.monotonic() >= deadline:
                    break
                time.sleep(_POLL_SEC)
    elif proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=_GRACE_SEC)
    except subprocess.TimeoutExpired:
        pass


def run_captured(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Like ``subprocess.run(capture_output=True)``, but leave no process behind on a timeout."""
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",  # a check may print any bytes, or be cut off inside a character
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        terminate_process_tree(proc)
        try:
            error.stdout, error.stderr = proc.communicate(timeout=_GRACE_SEC)
        except subprocess.TimeoutExpired as undrained:
            error.stdout, error.stderr = undrained.stdout, undrained.stderr
        raise
    except BaseException:
        # The new session keeps Ctrl-C from reaching the command by itself.
        terminate_process_tree(proc)
        raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
