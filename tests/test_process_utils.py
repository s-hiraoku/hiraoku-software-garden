"""A timed-out command must not leave browsers, dev servers or other children running."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from garden.core.checks import run_check
from garden.core.definition import CheckConfig
from garden.core import process_utils
from garden.core.process_utils import run_captured

# Writes its pid to argv[1], then keeps running. With argv[2] == "ignore" it survives SIGTERM; with
# "move" it also moves to a session of its own on SIGTERM; otherwise it records a clean stop
# next to the pid file.
_SERVER = """
import os, pathlib, signal, sys, time
pid_file = pathlib.Path(sys.argv[1])
def stop(*_):
    pid_file.with_suffix(".stopped").write_text("clean")
    sys.exit(0)
def move(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.setsid()
handlers = {"ignore": signal.SIG_IGN, "move": move}
signal.signal(signal.SIGTERM, handlers.get(sys.argv[2], stop))
partial = pid_file.with_suffix(".partial")
partial.write_text(str(os.getpid()))
partial.rename(pid_file)
time.sleep(60)
"""

# Starts the server in a session of its own, as Playwright does with browsers and web servers.
_PARENT = """
import subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], *sys.argv[2:]],
    start_new_session=sys.argv[3] != "move",
)
print("started", flush=True)
time.sleep(60)
"""


def _is_running(pid: int) -> bool:
    proc = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return bool(proc.stdout.strip()) and not proc.stdout.strip().startswith("Z")


@unittest.skipUnless(os.name == "posix", "process groups are POSIX only")
class ProcessTreeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pid_file = self.dir / "server.pid"
        self.addCleanup(self._kill_leftover)
        # Most of these commands ignore SIGTERM, so every test waits for the whole period.
        grace = mock.patch.object(process_utils, "_GRACE_SEC", 1.0)
        grace.start()
        self.addCleanup(grace.stop)

    def _kill_leftover(self) -> None:
        if self.pid_file.exists() and _is_running(int(self.pid_file.read_text())):
            os.kill(int(self.pid_file.read_text()), signal.SIGKILL)

    def _command(self, on_sigterm: str) -> list[str]:
        return [sys.executable, "-c", _PARENT, _SERVER, str(self.pid_file), on_sigterm]

    def _run(self, command: list[str], timeout: float = 2.0):
        return run_captured(command, cwd=self.dir, env=dict(os.environ), timeout=timeout)

    def test_check_timeout_stops_a_server_in_another_session(self) -> None:
        check = CheckConfig(
            name="ui",
            kind="check",
            command=tuple(self._command("ignore")),
            timeout_sec=2,
        )
        result = run_check(
            check,
            worktree=self.dir,
            run_id="run",
            step_id="step",
            step_dir=self.dir / "step",
            env_override=dict(os.environ),
        )
        self.assertEqual((result.status, result.reason), ("inconclusive", "timeout"))
        self.assertEqual(Path(result.stdout_path).read_text(), "started\n")
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_output_that_is_not_valid_text_does_not_hide_the_result(self) -> None:
        write = "import sys, time; sys.stdout.buffer.write(b'ok \\xff'); sys.stdout.flush(); "
        for ending, expected in (
            ("time.sleep(60)", ("inconclusive", "timeout")),
            ("sys.exit(0)", ("passed", "ok")),
        ):
            with self.subTest(ending):
                result = run_check(
                    CheckConfig(
                        name="bytes",
                        kind="check",
                        command=(sys.executable, "-c", write + ending),
                        timeout_sec=2,
                    ),
                    worktree=self.dir,
                    run_id="run",
                    step_id="step",
                    step_dir=self.dir / "step",
                    env_override=dict(os.environ),
                )
                self.assertEqual((result.status, result.reason), expected)
                self.assertTrue(Path(result.stdout_path).read_text().startswith("ok "))

    def test_children_get_a_chance_to_stop_cleanly(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run(self._command("clean"))
        self.assertEqual(self.pid_file.with_suffix(".stopped").read_text(), "clean")
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_a_child_that_changes_its_group_is_still_stopped(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run(self._command("move"))
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_known_children_are_stopped_when_listing_fails_later(self) -> None:
        first = [True]
        real = process_utils._list_processes

        def only_once():
            return real() if first and first.pop() else None

        with mock.patch.object(process_utils, "_list_processes", only_once):
            with self.assertRaises(subprocess.TimeoutExpired):
                self._run(self._command("ignore"))
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_command_can_stop_cleanly_without_ps(self) -> None:
        # Slower than an immediate SIGKILL would allow.
        server = _SERVER.replace("def stop(*_):", "def stop(*_):\n    time.sleep(0.5)")
        with mock.patch.object(process_utils, "_list_processes", return_value=None):
            with self.assertRaises(subprocess.TimeoutExpired):
                self._run([sys.executable, "-c", server, str(self.pid_file), "clean"])
        self.assertEqual(self.pid_file.with_suffix(".stopped").read_text(), "clean")

    def test_a_reused_pid_is_not_taken_for_the_command(self) -> None:
        process = process_utils._Process
        old = {20: process(10, 20, "09:00:00")}
        table = {
            10: process(1, 5, "09:00:09"),  # the root's pid, now in an unrelated group
            20: process(1, 6, "09:00:09"),  # a known child's pid, now something else
            30: process(1, 10, "09:00:00"),  # still in the root's group
        }
        self.assertEqual(set(process_utils._family(table, 10, old)), {30})
        moved = {20: process(1, 21, "09:00:00")}  # the known child, in a new group
        self.assertEqual(set(process_utils._family(moved, 10, old)), {20})

    def test_unrelated_processes_keep_running(self) -> None:
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run(self._command("ignore"))
        self.assertIsNone(other.poll())

    def test_interrupt_stops_the_command_too(self) -> None:
        real_communicate = subprocess.Popen.communicate

        def interrupted(proc, *args, **kwargs):
            if "-c" not in proc.args:  # `ps`
                return real_communicate(proc, *args, **kwargs)
            deadline = time.monotonic() + 10
            while not self.pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise KeyboardInterrupt

        with mock.patch.object(subprocess.Popen, "communicate", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self._run(self._command("ignore"))
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_successful_agent_return_cleans_up_its_background_process_group(self) -> None:
        start_child = (
            "import pathlib, subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], 'clean'], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
            "print('done')\n"
        )
        done = run_captured(
            [sys.executable, "-c", start_child, _SERVER, str(self.pid_file)],
            cwd=self.dir, env=dict(os.environ), timeout=3, cleanup_on_success=True,
        )
        self.assertEqual((done.returncode, done.stdout), (0, "done\n"))
        self.assertFalse(_is_running(int(self.pid_file.read_text())))

    def test_finished_command_returns_its_output_and_exit_code(self) -> None:
        done = self._run(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
        )
        self.assertEqual((done.returncode, done.stdout, done.stderr), (3, "out\n", "err\n"))


if __name__ == "__main__":
    unittest.main()
