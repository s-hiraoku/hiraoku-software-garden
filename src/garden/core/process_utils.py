"""Run commands and clean up their process groups and discoverable descendants."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Callable, NamedTuple

_GRACE_SEC = 2.0
_POLL_SEC = 0.05


class _Process(NamedTuple):
    ppid: int
    pgid: int
    started: str


_Table = dict[int, _Process]


def _list_processes() -> _Table | None:
    """Map each live pid to its process, or return None if ``ps`` could not list them."""
    try:
        proc = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    table: _Table = {}
    for line in proc.stdout.splitlines():
        fields = line.split(None, 4)
        if len(fields) == 5 and not fields[3].startswith("Z"):
            table[int(fields[0])] = _Process(int(fields[1]), int(fields[2]), fields[4])
    # `ps` always lists at least itself, so an empty table is a failure too.
    return table if proc.returncode == 0 and table else None


def _is_same(process: _Process, known: _Process | None) -> bool:
    """Tell a process seen before from an unrelated one that was given the same pid.

    A process may move to another group, so its start time also identifies it.
    """
    return known is not None and (
        process.pgid == known.pgid or process.started == known.started
    )


def _family(table: _Table, root: int, known: _Table) -> _Table:
    """Return the root's group, the known processes still alive, and all their descendants."""
    found = {
        pid: process
        for pid, process in table.items()
        if process.pgid == root or _is_same(process, known.get(pid))
    }
    grew = True
    while grew:
        children = {
            pid: process
            for pid, process in table.items()
            if process.ppid in found and pid not in found
        }
        found.update(children)
        grew = bool(children)
    return found


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop ``proc`` (started with ``start_new_session=True``) and its descendants.

    Killing the process group alone is not enough: browsers and dev servers are
    often started in groups of their own, and would keep running and hold ports.
    """
    if os.name == "posix":
        root = proc.pid
        family = _family(_list_processes() or {}, root, {})
        if proc.returncode is not None and not family:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            # The group signal also covers a system without `ps`. Until `proc` is reaped
            # (at the end), its pid and group id cannot be given to another process.
            if proc.returncode is None:
                _send(os.killpg, root, sig)
            for pid in family:
                _send(os.kill, pid, sig)
            deadline = time.monotonic() + _GRACE_SEC
            while True:
                table = _list_processes()
                if table is not None:
                    family = _family(table, root, family)
                    if not family:
                        break
                # Without a list, keep what is known and allow the whole grace period.
                if time.monotonic() >= deadline:
                    break
                time.sleep(_POLL_SEC)
    elif proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=_GRACE_SEC)
    except subprocess.TimeoutExpired:
        pass


def terminate_children() -> None:
    """Stop every current descendant of this process, whatever session it is in."""
    table = _list_processes() or {}
    me = os.getpid()
    # Not by group: a shell may have put other commands into the group of this process.
    known = {me: table[me]} if me in table else {}
    children = _family(table, -1, known)
    children.pop(me, None)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in children:
            _send(os.kill, pid, sig)
        deadline = time.monotonic() + _GRACE_SEC
        while children and time.monotonic() < deadline:
            time.sleep(_POLL_SEC)
            table = _list_processes()
            if table is not None:
                children = {p: c for p, c in children.items() if p in table and _is_same(table[p], c)}


def _send(kill: Callable[[int, int], None], target: int, sig: signal.Signals) -> None:
    try:
        kill(target, sig)
    except OSError:
        pass


def run_captured(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    input: str | None = None,
    cleanup_on_success: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Capture command output and clean up discoverable processes on timeout or request."""
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=None if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",  # a check may print any bytes, or be cut off inside a character
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = proc.communicate(input=input, timeout=timeout)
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
    else:
        if cleanup_on_success:
            terminate_process_tree(proc)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
