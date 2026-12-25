"""`garden schedule` and `[worker.schedule] mode = "shadow"` with a fake `gh` (Issue #116)."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.cli import main as cli_main
from garden.control.hub import read_worker_config
from garden.control.planner import render_work_marker
from garden.control.state_store import (
    DirectoryStateStore,
    StateStoreError,
    get_daily_ledger_entry,
    normalize_schedule_section,
    save_schedule_plan,
)
from garden.control.worker import WorkerTarget, run_worker
from tests.helpers import commit_all, init_target_repo

READ_ERROR = object()


def _issue(number: int, *, body: str = "", created: str | None = None) -> dict:
    return {
        "number": number,
        "title": f"Issue {number}",
        "body": body,
        "url": f"https://github.com/org/app/issues/{number}",
        "createdAt": created or f"2026-12-08T11:{number:02d}:00Z",
        "state": "OPEN",
        "labels": [{"name": "garden:ready"}],
    }


def _dep(number: int, *, state: str = "open", reason: str | None = None, repo: str = "org/app") -> dict:
    return {
        "number": number,
        "state": state,
        "state_reason": reason,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "labels": [],
    }


def _pr(number: int, ref: str, *, repo: str | None = "org/app", body: str = "") -> dict:
    return {
        "number": number,
        "body": body,
        "head": {"ref": ref, "repo": {"full_name": repo} if repo else None},
    }


def _work_marker(*depends_on: int) -> str:
    return render_work_marker(
        spec_id="s", spec_version=1, criteria=("c1",), depends_on=depends_on
    )


class _Fixture:
    """A control plane with one garden, one fake GitHub, and a directory state store."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_dir = root / "state"
        self.catalog = root / "hub" / "garden.toml"
        self.catalog.parent.mkdir()
        repo = init_target_repo(root / "app", remote="https://github.com/org/app.git")
        (repo / "README.md").write_text("a\n", encoding="utf-8")
        commit_all(repo, "init")
        self.issues: list[dict] = []
        self.blocked_by: dict[int, object] = {}
        self.prs: list[dict] = []
        self.pr_files: dict[int, object] = {}
        self.gh_calls: list[tuple[str, ...]] = []
        self.schedule_calls: list[tuple[str, ...]] = []
        self.work_deps: dict[int, dict] = {}
        self.on_schedule_call = None

    def store(self) -> DirectoryStateStore:
        return DirectoryStateStore(self.state_dir, hub_id="cloud-hub")

    def write_catalog(self, schedule: str = "") -> None:
        self.catalog.write_text(
            '[hub]\nid = "cloud-hub"\n\n'
            '[worker]\nrunner_id = "cloud-ci"\ndaily_max_runs = 5\ndaily_cost_usd = 10.0\n'
            "max_issues_per_run = 2\n\n"
            f'[worker.state]\nbackend = "directory"\npath = {json.dumps(str(self.state_dir))}\n\n'
            f"{schedule}\n"
            '[repositories.app]\nmode = "in_repo"\npath = "app"\ndescription = "Test app"\n'
            'check = ["true"]\nremote = "https://github.com/org/app.git"\n',
            encoding="utf-8",
        )

    def _ready_issues(self, target, **_kwargs):
        return self.issues, True, None

    def _worker_gh(self, args, **_kwargs):
        self.gh_calls.append(tuple(args))
        return subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")

    def _schedule_gh(self, args, **_kwargs):
        self.schedule_calls.append(tuple(args))
        path = args[1].removeprefix("repos/org/app/").partition("?")[0]
        if self.on_schedule_call is not None:
            self.on_schedule_call(path)
        if path.count("/") == 1 and path.startswith("issues/"):
            number = int(path.split("/")[1])
            dep = self.work_deps.get(number) or next(i for i in self.issues if i["number"] == number)
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(dep), "")
        if path == "pulls":
            payload: object = self.prs
        elif path.startswith("pulls/"):
            payload = self.pr_files.get(int(path.split("/")[1]), [])
        else:
            payload = self.blocked_by.get(int(path.split("/")[1]), [])
        if payload is READ_ERROR:
            return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 500")
        return subprocess.CompletedProcess(["gh"], 0, json.dumps([payload]), "")

    @contextlib.contextmanager
    def github(self):
        self.gh_calls, self.schedule_calls = [], []
        outcome = {
            "verdict": "SATISFIED",
            "pr_number": 70,
            "pr_url": "https://github.com/org/app/pull/70",
            "skipped_duplicate": False,
            "agent_steps_executed": 1,
            "usage": {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.5, "cost_unknown": False},
            "max_cost_usd": 1.0,
            "exit_code": 0,
        }
        with (
            mock.patch("garden.control.worker._fetch_authenticated_gh_login", return_value="garden-bot"),
            mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
            mock.patch(
                "garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)
            ),
            mock.patch(
                "garden.control.worker._fetch_ready_issues", side_effect=self._ready_issues
            ),
            mock.patch(
                "garden.control.worker._verify_ready_label_authorized",
                return_value=(True, "authorized:owner", False),
            ),
            mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
            mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
            mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)) as claim,
            mock.patch("garden.control.worker._remove_ready_label", return_value=None) as unlabel,
            mock.patch("garden.control.worker._run_gh", side_effect=self._worker_gh),
            mock.patch("garden.control.schedule_inputs._run_gh", side_effect=self._schedule_gh),
            mock.patch("garden.control.worker.work_issue", return_value=outcome) as work,
        ):
            self.claim, self.unlabel, self.work = claim, unlabel, work
            yield

    def run_worker(self) -> dict:
        with self.github():
            return self.call_worker()

    def call_worker(self) -> dict:
        return run_worker(
            catalog_path=self.catalog,
            workspace=self.root,
            once=True,
            lock_file=self.root / "worker.lock",
        )

    def started(self) -> list[int]:
        return [call.kwargs["issue_number"] for call in self.work.call_args_list]

    def turn_on(self) -> None:
        self.write_catalog('[worker.schedule]\nmode = "on"\n')

    def run_schedule(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with self.github(), contextlib.redirect_stdout(out):
            code = cli_main(
                ["--catalog", str(self.catalog), "--workspace", str(self.root), "schedule", *args]
            )
        return code, out.getvalue()


class WorkerScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _Fixture(Path(tmp.name))
        self.fx.write_catalog()

    def _plan(self) -> dict:
        _, out = self.fx.run_schedule("--json")
        return json.loads(out)["schedule"]

    def _reasons(self) -> dict[int, list[str]]:
        return {w["issue"]: w["reasons"] for w in self._plan()["waiting"]}

    def test_shadow_saves_a_plan_and_starts_the_same_issues_as_off(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.blocked_by = {1: [_dep(9)]}

        off = self.fx.run_worker()
        off_calls, off_started = self.fx.gh_calls, self.fx.started()
        self.assertEqual(self.fx.schedule_calls, [])
        self.assertNotIn("schedule", off)
        self.assertIsNone(normalize_schedule_section(self.fx.store().read().data.get("schedule"))["plan"])

        self.fx.write_catalog('[worker.schedule]\nmode = "shadow"\n')
        shadow = self.fx.run_worker()
        self.assertEqual(off_started, [1, 2])
        self.assertEqual(self.fx.started(), off_started)
        self.assertEqual(self.fx.gh_calls, off_calls)
        self.assertEqual(
            [p["issue_number"] for p in shadow["processed"]],
            [p["issue_number"] for p in off["processed"]],
        )

        data = self.fx.store().read().data
        plan = data["schedule"]["plan"]
        self.assertEqual(plan, shadow["schedule"])
        self.assertEqual(plan["mode"], "shadow")
        self.assertEqual([lane["issues"] for lane in plan["lanes"]], [[2]])
        self.assertEqual(plan["waiting"][0]["reasons"], ["waiting_dependency:#9"])
        # Both runs are in the ledger, so saving the plan did not drop it.
        self.assertEqual(get_daily_ledger_entry(data)["runs"], 4)

    def test_shadow_still_works_issues_when_the_plan_cannot_be_built_or_saved(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.write_catalog('[worker.schedule]\nmode = "shadow"\n')
        self.fx.prs = READ_ERROR
        result = self.fx.run_worker()
        self.assertIn("schedule_inputs_failed", result["schedule"]["error"])
        self.assertEqual(self.fx.started(), [1])

        self.fx.prs = []
        with mock.patch("garden.control.worker.save_schedule_plan", side_effect=StateStoreError("down")):
            result = self.fx.run_worker()
        self.assertEqual(result["schedule"]["error"], "schedule_save_failed: down")
        self.assertEqual(self.fx.started(), [1])

    def test_dependencies_wait_until_completed(self) -> None:
        self.fx.issues = [_issue(n) for n in range(1, 6)]
        self.fx.blocked_by = {
            1: READ_ERROR,
            2: [_dep(20, state="closed", reason="not_planned")],
            3: [_dep(30, state="closed", reason="completed")],
            4: [_dep(40, repo="Other/Lib")],
            5: [{"number": 50}],
        }
        plan = self._plan()
        self.assertEqual([lane["issues"] for lane in plan["lanes"]], [[3]])
        reasons = {w["issue"]: w["reasons"][0] for w in plan["waiting"]}
        self.assertEqual(
            reasons,
            {
                1: "dependencies_unreadable",
                2: "waiting_dependency:#20",
                4: "waiting_dependency:other/lib#40",
                5: "dependencies_unreadable",
            },
        )

    def test_only_worker_prs_hold_issues_back(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.prs = [_pr(10, "feature/x"), _pr(11, "garden/fork", repo="someone/app"), _pr(12, "garden/y", repo=None)]
        self.assertEqual(self._reasons(), {})
        self.fx.prs.append(_pr(13, "garden/20261223T000000Z-aaaaaaaa"))
        self.assertEqual(self._reasons(), {1: ["waiting_merge:#13"]})

    def test_worker_pr_with_unreadable_files_still_holds_issues_back(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.prs = [_pr(13, "garden/a")]
        self.fx.pr_files = {13: READ_ERROR}
        self.assertEqual(self._reasons(), {1: ["waiting_merge:#13"]})

    def test_work_marker_dependency_waits_and_is_not_listed_twice(self) -> None:
        self.fx.issues = [_issue(2)]
        marker = {"depends_on": (1,)}
        with (
            mock.patch("garden.control.worker.parse_work_marker", return_value=marker),
            mock.patch(
                "garden.control.worker._inspect_work_issue_gates", return_value=(set(), {1}, [])
            ),
        ):
            code, out = self.fx.run_schedule("--json")
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["schedule"]["waiting"][0]["reasons"], ["waiting_dependency:#1"])
        self.assertEqual(payload["excluded"], [])

    def test_schedule_command_writes_nothing(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        for schedule in ("", '[worker.schedule]\nmode = "shadow"\n'):
            with self.subTest(schedule=schedule):
                self.fx.write_catalog(schedule)
                code, out = self.fx.run_schedule()
                self.assertEqual(code, 0)
                self.assertEqual(
                    out.splitlines(),
                    [
                        "start=1 waiting=1",
                        "  - start [app] #1",
                        "  - wait [app] #2 overlaps_selected:#1",
                    ],
                )
                for patched in (self.fx.claim, self.fx.unlabel, self.fx.work):
                    patched.assert_not_called()
                for call in self.fx.gh_calls + self.fx.schedule_calls:
                    self.assertFalse(
                        {"-X", "--method", "-f", "-F", "--input", "comment", "edit"} & set(call), call
                    )
                self.assertFalse(list(self.fx.state_dir.rglob("*.json")))

    def test_schedule_command_fails_when_open_prs_are_unreadable(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.prs = READ_ERROR
        code, out = self.fx.run_schedule()
        self.assertEqual(code, 1)
        self.assertIn("schedule_inputs_failed", out)

    def test_broken_section_is_rebuilt_without_losing_the_ledger(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.run_worker()
        store = self.fx.store()
        state_file = next(self.fx.state_dir.rglob("*.json"))
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        ledger = raw["ledger"]
        plan = {"plan_id": "p", "lanes": [], "waiting": []}
        for broken in ("text", [], {"schema": "other/9"}, {"schema": "garden-schedule/1", "plan": 3}):
            with self.subTest(broken=broken):
                state_file.write_text(json.dumps(raw | {"schedule": broken}), encoding="utf-8")
                save_schedule_plan(store, plan)
                data = store.read().data
                self.assertEqual(data["schedule"]["plan"], plan)
                self.assertEqual(data["ledger"], ledger)


class ScheduledLaunchTests(unittest.TestCase):
    """`mode = "on"` (Issue #117)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _Fixture(Path(tmp.name))
        self.fx.turn_on()

    def _skipped(self, result: dict) -> dict[int, str]:
        return {s["number"]: s["reason"] for s in result["skipped_issues"]}

    def test_overlapping_issue_waits_until_the_worker_pr_is_gone(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [1])
        self.assertEqual(result["schedule"]["waiting"][0]["reasons"], ["overlaps_selected:#1"])

        self.fx.issues = [_issue(2)]
        self.fx.prs = [_pr(70, "garden/a", body="Closes #1\n")]
        result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.assertEqual(
            result["schedule"]["after_merge"],
            [{"repo": "app", "pr": 70, "issues": [{"repo": "app", "issue": 2}]}],
        )

        self.fx.prs = []
        self.fx.run_worker()
        self.assertEqual(self.fx.started(), [2])

    def test_after_merge_counts_the_issue_the_pr_closes_as_completed(self) -> None:
        self.fx.issues = [_issue(2), _issue(3)]
        self.fx.blocked_by = {2: [_dep(1)], 3: [_dep(9)]}
        self.fx.prs = [_pr(70, "garden/a", body="Closes #1\n\nCloses #9 is quoted text")]
        result = self.fx.run_worker()
        self.assertEqual(
            result["schedule"]["after_merge"][0]["issues"], [{"repo": "app", "issue": 2}]
        )

    def test_dependency_reopened_after_planning_stops_the_launch(self) -> None:
        self.fx.issues = [_issue(1)]
        self.fx.blocked_by = {1: [_dep(9, state="closed", reason="completed")]}
        seen = []

        def reopen(path: str) -> None:
            seen.append(path)
            if seen.count("issues/1/dependencies/blocked_by") == 2:
                self.fx.blocked_by = {1: [_dep(9)]}

        self.fx.on_schedule_call = reopen
        result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.fx.claim.assert_not_called()
        self.assertEqual(self._skipped(result), {1: "schedule_recheck:waiting_dependency:#9"})
        self.assertEqual(result["exit_code"], 0)

    def test_work_marker_dependency_is_read_again(self) -> None:
        self.fx.issues = [_issue(2, body=_work_marker(1))]
        with mock.patch(
            "garden.control.worker._inspect_work_issue_gates", return_value=(set(), set(), [])
        ):
            self.fx.work_deps = {1: _dep(1)}
            result = self.fx.run_worker()
            self.assertEqual(self._skipped(result), {2: "schedule_recheck:waiting_dependency:#1"})
            self.fx.work_deps = {1: _dep(1, state="closed", reason="completed")}
            self.fx.run_worker()
            self.assertEqual(self.fx.started(), [2])

    def test_work_dependency_added_after_planning_stops_the_launch(self) -> None:
        self.fx.issues = [_issue(2, body=_work_marker())]
        self.fx.work_deps = {1: _dep(1)}

        def add_dependency(path: str) -> None:
            if path == "issues/2":
                self.fx.issues = [_issue(2, body=_work_marker(1))]

        self.fx.on_schedule_call = add_dependency
        result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.assertEqual(self._skipped(result), {2: "schedule_recheck:waiting_dependency:#1"})

    def test_label_removed_or_stop_requested_during_the_recheck_stops_the_launch(self) -> None:
        self.fx.issues = [_issue(1)]
        admitted = {"now": True}

        def remove_label(item, **_kwargs):
            admitted["now"] = False
            return ()

        with (
            self.fx.github(),
            mock.patch("garden.control.worker.recheck_before_launch", side_effect=remove_label),
            mock.patch(
                "garden.control.worker._admit_issue_for_launch",
                side_effect=lambda *a, **k: (admitted["now"], "pre_exec_missing_ready_label", False),
            ),
        ):
            result = self.fx.call_worker()
            self.assertEqual(self.fx.started(), [])
        self.assertEqual(self._skipped(result), {1: "pre_exec_missing_ready_label"})

        def request_stop(item, **_kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            return ()

        with (
            self.fx.github(),
            mock.patch("garden.control.worker.recheck_before_launch", side_effect=request_stop),
        ):
            result = self.fx.call_worker()
            self.assertEqual(self.fx.started(), [])
        self.assertEqual(self._skipped(result), {1: "stop_requested"})

    def test_new_worker_pr_or_failed_lookup_after_planning_stops_the_launch(self) -> None:
        self.fx.issues = [_issue(1)]
        for prs, expected, exit_code in (
            ([_pr(70, "garden/a")], "schedule_recheck:waiting_merge:#70", 0),
            (READ_ERROR, "schedule_recheck_failed: repos/org/app/pulls", 1),
        ):
            with self.subTest(expected=expected):
                self.fx.prs = []
                seen = []

                def change(path: str) -> None:
                    seen.append(path)
                    if seen.count("pulls") == 2:
                        self.fx.prs = prs

                self.fx.on_schedule_call = change
                result = self.fx.run_worker()
                self.assertEqual(self.fx.started(), [])
                self.assertTrue(self._skipped(result)[1].startswith(expected), result)
                self.assertEqual(result["exit_code"], exit_code)

    def test_superseded_plan_starts_nothing(self) -> None:
        self.fx.issues = [_issue(1)]

        def save_then_replace(store, plan):
            save_schedule_plan(store, plan)
            save_schedule_plan(store, plan | {"plan_id": "newer"})

        with mock.patch("garden.control.worker.save_schedule_plan", side_effect=save_then_replace):
            result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.assertEqual(self._skipped(result), {1: "schedule_superseded"})

    def test_plan_does_not_authorize_an_unauthorized_label(self) -> None:
        self.fx.issues = [_issue(1)]
        with self.fx.github(), mock.patch(
            "garden.control.worker._admit_issue_for_launch",
            return_value=(False, "pre_exec_unauthorized_labeler", False),
        ):
            result = self.fx.call_worker()
            self.assertEqual(self.fx.started(), [])
        self.assertEqual([lane["issues"] for lane in result["schedule"]["lanes"]], [[1]])
        self.assertEqual(self._skipped(result), {1: "pre_exec_unauthorized_labeler"})

    def test_short_remaining_time_stops_the_next_launch(self) -> None:
        self.fx.issues = [_issue(1)]
        text = self.fx.catalog.read_text(encoding="utf-8")
        self.fx.catalog.write_text(
            text.replace("[worker]\n", "[worker]\nmax_runtime_sec = 3600\n"), encoding="utf-8"
        )
        for needed, started in ((3600, []), (1200, [1]), (None, [1])):
            with (
                self.subTest(needed=needed),
                mock.patch("garden.control.worker._garden_max_duration_sec", return_value=needed),
            ):
                result = self.fx.run_worker()
                self.assertEqual(self.fx.started(), started)
                if not started:
                    self.assertEqual(self._skipped(result), {1: "schedule_time_limit"})

    def test_unsaved_or_unreadable_state_starts_nothing(self) -> None:
        self.fx.issues = [_issue(1)]
        with mock.patch("garden.control.worker.save_schedule_plan", side_effect=StateStoreError("down")):
            result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.assertEqual(result["exit_code"], 1)

        with mock.patch.object(DirectoryStateStore, "read", side_effect=StateStoreError("down")):
            result = self.fx.run_worker()
        self.assertEqual(self.fx.started(), [])
        self.assertEqual(result["exit_code"], 1)

    def test_run_summary_leads_with_the_merge_that_unblocks_work(self) -> None:
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.prs = [_pr(70, "garden/a")]
        summary = self.fx.root / "summary.md"
        with (
            self.fx.github(),
            mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cli_main(
                [
                    "--catalog", str(self.fx.catalog), "--workspace", str(self.fx.root),
                    "worker", "--once", "--lock-file", str(self.fx.root / "worker.lock"),
                ]
            )
        lines = summary.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines[2], "- **app の PR #70 をマージすると、次の 1 件が動く**: #1"
        )
        self.assertIn("| app | #1 | 待ち: `waiting_merge:#70` |", lines)


class SecondLaunchRefreshTests(unittest.TestCase):
    def test_external_clone_is_refreshed_before_the_second_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            fx.turn_on()
            text = fx.catalog.read_text(encoding="utf-8")
            external = ""
            targets = []
            for name in ("one", "two"):
                garden_dir = fx.catalog.parent / "gardens" / name
                garden_dir.mkdir(parents=True)
                (garden_dir / "garden.toml").write_text("", encoding="utf-8")
                external += (
                    f'[repositories.{name}]\nmode = "external"\ndescription = "{name}"\n'
                    f'garden_dir = "gardens/{name}"\nremote = "https://github.com/org/app.git"\n'
                )
                targets.append(
                    WorkerTarget(
                        repo_id=name,
                        root=fx.root / "app",
                        repo_identity="github.com/org/app",
                        gh_repo="org/app",
                        garden_dir=garden_dir,
                        hub_id="cloud-hub",
                    )
                )
            fx.catalog.write_text(text.split("[repositories.app]")[0] + external, encoding="utf-8")
            fx.issues = [_issue(1)]
            with (
                fx.github(),
                mock.patch("garden.control.worker.resolve_worker_targets", return_value=(targets, [])),
                mock.patch("garden.control.worker._check_worker_target_flow_ready", return_value=None),
                mock.patch("garden.control.worker.sync_clean_clone") as sync,
            ):
                run_worker(
                    catalog_path=fx.catalog,
                    workspace=fx.root,
                    once=True,
                    clean_clone_cache=fx.root / "clones",
                    lock_file=fx.root / "worker.lock",
                )
                self.assertEqual(len(fx.started()), 2)
            self.assertEqual([call.args[2] for call in sync.call_args_list], ["two"])


class WorkerScheduleConfigTests(unittest.TestCase):
    def test_config_defaults_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            fx.write_catalog()
            self.assertEqual(read_worker_config(fx.catalog).schedule.mode, "off")
            fx.write_catalog(
                '[worker.schedule]\nmode = "shadow"\nanalysis = "none"\noverlap_ignore = ["docs/"]\n'
            )
            schedule = read_worker_config(fx.catalog).schedule
            self.assertEqual(schedule.overlap_ignore, ("docs/",))
            self.assertEqual((schedule.max_parallel, schedule.max_parallel_per_garden), (2, 1))
            fx.write_catalog("[worker.schedule]\nmax_parallel = 25\nmax_parallel_per_garden = 5\n")
            schedule = read_worker_config(fx.catalog).schedule
            self.assertEqual((schedule.max_parallel, schedule.max_parallel_per_garden), (25, 5))
            for bad in (
                'mode = "auto"',
                'analysis = "auto"',
                "analysis_max_issues = 0",
                "max_parallel = 0",
                "max_parallel = true",
                "max_parallel = 26",
                "max_parallel_per_garden = 6",
                'overlap_ignore = ["src/*.py"]',
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    fx.write_catalog(f"[worker.schedule]\n{bad}\n")
                    read_worker_config(fx.catalog)
            fx.catalog.write_text(
                '[hub]\nid = "h"\n\n[worker.schedule]\nmode = "shadow"\n', encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, r"requires \[worker\.state\]"):
                read_worker_config(fx.catalog)


if __name__ == "__main__":
    unittest.main()
