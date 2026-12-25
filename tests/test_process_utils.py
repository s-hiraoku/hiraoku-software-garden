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

from garden.checks import run_check
from garden.definition import CheckConfig
from garden.process_utils import run_captured

# Writes its pid to argv[1], then keeps running. With argv[2] == "ignore" it survives SIGTERM;
# otherwise it records a clean stop next to the pid file.
_SERVER = """
import os, pathlib, signal, sys, time
pid_file = pathlib.Path(sys.argv[1])
def stop(*_):
    pid_file.with_suffix(".stopped").write_text("clean")
    sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN if sys.argv[2] == "ignore" else stop)
partial = pid_file.with_suffix(".partial")
partial.write_text(str(os.getpid()))
partial.rename(pid_file)
time.sleep(60)
"""

# Starts the server in a session of its own, as Playwright does with browsers and web servers.
_PARENT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], *sys.argv[2:]], start_new_session=True)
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

    def _kill_leftover(self) -> None:
        if self.pid_file.exists() and _is_running(int(self.pid_file.read_text())):
            os.kill(int(self.pid_file.read_text()), signal.SIGKILL)

    def _command(self, on_sigterm: str) -> list[str]:
        return [sys.executable, "-c", _PARENT, _SERVER, str(self.pid_file), on_sigterm]

    def _run(self, command: list[str], timeout: float = 3.0):
        return run_captured(command, cwd=self.dir, env=dict(os.environ), timeout=timeout)

    def test_check_timeout_stops_a_server_in_another_session(self) -> None:
        check = CheckConfig(
            name="ui",
            kind="check",
            command=tuple(self._command("ignore")),
            timeout_sec=3,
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

    def test_finished_command_returns_its_output_and_exit_code(self) -> None:
        done = self._run(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
        )
        self.assertEqual((done.returncode, done.stdout, done.stderr), (3, "out\n", "err\n"))


if __name__ == "__main__":
    unittest.main()
