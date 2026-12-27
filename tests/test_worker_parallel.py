"""A worker without lanes works several Issues at the same time (worker-schedule design §7.6)."""

import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from garden.control.launch_pool import LaunchPool, LaunchReport
from garden.control.schedule import IssueRef
from garden.control.worker import run_worker
from tests.test_worker_lanes import _LanesFixture
from tests.test_worker_schedule import _dep, _issue, _pr

WAIT_SEC = 10


class _LocalFixture(_LanesFixture):
    """The same catalog without a runner ID, and Issues that end when the test says so."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.max_issues = None
        self.write_lanes_catalog(analysis="agent", max_parallel=4, max_parallel_per_garden=2)
        self.begun: list[int] = []
        self.active = 0
        self.most_active = 0
        self.outcomes: dict[int, object] = {}
        self.on_work = lambda number: None
        self._lock = threading.Lock()

    def write_catalog(self, schedule: str = "") -> None:
        super().write_catalog(schedule)
        text = self.catalog.read_text(encoding="utf-8")
        self.catalog.write_text(text.replace('[worker]\nrunner_id = "cloud-ci"\n', ""), "utf-8")

    def _work(self, _root, *, issue_number: int, **_kwargs) -> dict:
        with self._lock:
            self.begun.append(issue_number)
            self.active += 1
            self.most_active = max(self.most_active, self.active)
        try:
            self.on_work(issue_number)
            outcome = self.outcomes.get(issue_number, {})
            if isinstance(outcome, BaseException):
                raise outcome
            number = 70 + issue_number
            with self._lock:
                if not outcome:
                    self.issues = [i for i in self.issues if i["number"] != issue_number]
                    self.prs = [*self.prs, _pr(number, "garden/x", body=f"Closes #{issue_number}")]
            return {"verdict": "SATISFIED", "pr_number": number, "exit_code": 0} | outcome
        finally:
            with self._lock:
                self.active -= 1

    @contextlib.contextmanager
    def github(self):
        with super().github():
            self.work.side_effect = self._work
            yield

    def run(self) -> dict:
        with self.github():
            return run_worker(
                catalog_path=self.catalog,
                workspace=self.root,
                once=True,
                max_issues=self.max_issues,
                interval_sec=1,
                lock_file=self.root / "worker.lock",
            )


class LocalParallelTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _LocalFixture(Path(tmp.name))
        self.fx.pr_files = {70 + n: [{"filename": f"src/{n}.py"}] for n in range(1, 9)}

    def _done(self, result: dict) -> list[int]:
        return sorted(p["issue_number"] for p in result["processed"])

    def test_a_free_slot_is_filled_while_another_issue_is_still_running(self) -> None:
        self.fx.issues = [_issue(1), _issue(2), _issue(3)]
        self.fx.agent_says({n: [f"src/{n}.py"] for n in (1, 2, 3)})
        third_began = threading.Event()

        def work(number: int) -> None:
            if number == 3:
                third_began.set()
            elif number == 1:  # ends only once #3 has taken the slot of #2
                self.assertTrue(third_began.wait(WAIT_SEC))

        self.fx.on_work = work
        result = self.fx.run()
        self.assertEqual(self._done(result), [1, 2, 3])
        self.assertEqual(self.fx.most_active, 2)
        self.assertEqual((result["status"], result["exit_code"]), ("processed", 0))
        self.assertEqual(result["repo_errors"], [])

    def test_issue_that_overlaps_a_running_one_waits(self) -> None:
        self.fx.issues = [_issue(1), _issue(2), _issue(3)]
        self.fx.agent_says({1: ["src/1.py"], 2: ["src/2.py"], 3: ["src/1.py"]})
        polled = threading.Event()

        def seen(path: str) -> None:
            if path == "pulls" and self.fx.begun and len(self.fx.prs) == 1:
                polled.set()

        self.fx.on_schedule_call = seen
        self.fx.on_work = lambda n: n == 1 and self.assertTrue(polled.wait(WAIT_SEC))
        result = self.fx.run()
        reasons = {w["issue"]: w["reasons"] for w in result["schedule"]["waiting"]}
        self.assertEqual(self._done(result), [1, 2])
        self.assertEqual(reasons, {3: ["waiting_merge:#71"]})

    def test_merge_during_the_run_starts_the_next_issue(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.blocked_by = {2: [_dep(9)]}
        self.fx.agent_says({1: ["src/1.py"], 2: ["src/2.py"]})
        began = threading.Event()

        def work(number: int) -> None:
            if number == 2:
                began.set()
                return
            self.fx.blocked_by = {2: [_dep(9, state="closed", reason="completed")]}
            self.assertTrue(began.wait(WAIT_SEC))

        self.fx.on_work = work
        self.assertEqual(self._done(self.fx.run()), [1, 2])

    def test_failed_launch_leaves_the_others_alone(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.agent_says({1: ["src/1.py"], 2: ["src/2.py"]})
        self.fx.outcomes = {1: ValueError("broken"), 2: {}}
        result = self.fx.run()
        by_number = {p["issue_number"]: p for p in result["processed"]}
        self.assertEqual(by_number[1]["error"], "broken")
        self.assertEqual(by_number[2]["pr_number"], 72)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(sorted(self.fx.begun), [1, 2])  # #1 waits for its backoff

    def test_usage_limit_and_max_issues_end_the_refill(self) -> None:
        numbers = (1, 2, 3, 4)
        self.fx.agent_says({n: [f"src/{n}.py"] for n in numbers})
        limited = {"verdict": "INCONCLUSIVE", "pr_number": None, "usage_limited": True, "exit_code": 3}
        for outcomes, max_issues, begun in (({1: limited, 2: limited}, None, 2), ({}, 3, 3)):
            with self.subTest(max_issues=max_issues):
                both = threading.Barrier(2)
                self.fx.issues, self.fx.prs = [_issue(n) for n in numbers], []
                self.fx.begun, self.fx.outcomes, self.fx.max_issues = [], outcomes, max_issues
                self.fx.on_work = lambda n: n in (1, 2) and both.wait(WAIT_SEC)
                (self.fx.root / "worker.lock.failures.json").unlink(missing_ok=True)
                self.fx.run()
                self.assertEqual(len(self.fx.begun), begun)

    def test_first_stop_signal_finishes_the_running_issues_only(self) -> None:
        self.fx.issues = [_issue(1), _issue(2), _issue(3)]
        self.fx.agent_says({n: [f"src/{n}.py"] for n in (1, 2, 3)})
        both = threading.Barrier(2)

        def work(number: int) -> None:
            both.wait(WAIT_SEC)
            if number == 1:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.2)

        self.fx.on_work = work
        self.assertEqual(self._done(self.fx.run()), [1, 2])

    def test_run_ends_when_the_settings_break_meanwhile(self) -> None:
        self.fx.issues = [_issue(1)]

        def read(*_args, **_kwargs):
            if self.fx.begun:
                raise ValueError("bad [intake]")

        with mock.patch("garden.control.worker.read_optional_intake_config", side_effect=read):
            result = self.fx.run()
        self.assertEqual(self._done(result), [1])
        self.assertIn("intake_config_reload_failed", result["repo_errors"][0]["error"])

    def test_one_issue_at_a_time_without_a_parallel_setting(self) -> None:
        self.fx.write_lanes_catalog(max_parallel_per_garden=1)
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.agent_says({1: ["src/1.py"], 2: ["src/2.py"]})
        self.assertEqual(self._done(self.fx.run()), [1, 2])
        self.assertEqual(self.fx.most_active, 1)


class LaunchPoolTests(unittest.TestCase):
    def test_finished_launch_counts_as_running_until_it_is_collected(self) -> None:
        with LaunchPool(max_parallel=2, max_parallel_per_garden=1) as pool:
            pool.start(IssueRef("app", 1), None, lambda report: report.processed.append({"n": 1}))
            pool.wait()
            self.assertFalse(pool.has_room("app"))
            self.assertTrue(pool.has_room("lib"))
            self.assertEqual(pool.collect(), LaunchReport(processed=[{"n": 1}]))
            self.assertTrue(pool.has_room("app"))

    def test_unexpected_error_is_reported(self) -> None:
        with LaunchPool(max_parallel=1, max_parallel_per_garden=1) as pool:
            pool.start(IssueRef("app", 1), (), mock.Mock(side_effect=KeyError("x")))
            pool.wait()
            self.assertIn("issue #1 launch_failed", pool.collect().repo_errors[0]["error"])

    def test_interrupt_stops_agents_in_their_own_sessions(self) -> None:
        stubborn = "import signal, time; signal.signal(15, signal.SIG_IGN); print(flush=True); time.sleep(60)"
        child = subprocess.Popen(
            [sys.executable, "-c", stubborn], start_new_session=True, stdout=subprocess.PIPE
        )
        self.addCleanup(child.kill)
        self.addCleanup(child.stdout.close)
        child.stdout.readline()  # it ignores SIGTERM from here on
        with self.assertRaises(KeyboardInterrupt):
            with LaunchPool(max_parallel=1, max_parallel_per_garden=1) as pool:
                pool.start(IssueRef("app", 1), (), lambda report: child.wait(WAIT_SEC))
                raise KeyboardInterrupt
        self.assertEqual(child.poll(), -signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
