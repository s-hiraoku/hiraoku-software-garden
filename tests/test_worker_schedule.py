"""`garden schedule` and `[worker.schedule] mode = "shadow"` with a fake `gh` (Issue #116)."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.cli import main as cli_main
from garden.hub import read_worker_config
from garden.state_store import (
    DirectoryStateStore,
    StateStoreError,
    get_daily_ledger_entry,
    normalize_schedule_section,
    save_schedule_plan,
)
from garden.worker import run_worker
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


def _pr(number: int, ref: str, *, repo: str | None = "org/app") -> dict:
    return {
        "number": number,
        "head": {"ref": ref, "repo": {"full_name": repo} if repo else None},
    }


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

    def _worker_gh(self, args, **_kwargs):
        self.gh_calls.append(tuple(args))
        return subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")

    def _schedule_gh(self, args, **_kwargs):
        self.schedule_calls.append(tuple(args))
        path = args[1].removeprefix("repos/org/app/").partition("?")[0]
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
            mock.patch("garden.worker._fetch_authenticated_gh_login", return_value="garden-bot"),
            mock.patch("garden.worker._fetch_open_prs_for_care", return_value=([], True, None)),
            mock.patch(
                "garden.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)
            ),
            mock.patch(
                "garden.worker._fetch_ready_issues", side_effect=lambda *a, **k: (self.issues, True, None)
            ),
            mock.patch(
                "garden.worker._verify_ready_label_authorized",
                return_value=(True, "authorized:owner", False),
            ),
            mock.patch("garden.worker._fetch_issue_claim_comments", return_value=[]),
            mock.patch("garden.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
            mock.patch("garden.worker.post_github_claim_marker", return_value=("url", 1796731200)) as claim,
            mock.patch("garden.worker._remove_ready_label", return_value=None) as unlabel,
            mock.patch("garden.worker._run_gh", side_effect=self._worker_gh),
            mock.patch("garden.schedule_inputs._run_gh", side_effect=self._schedule_gh),
            mock.patch("garden.worker.work_issue", return_value=outcome) as work,
        ):
            self.claim, self.unlabel, self.work = claim, unlabel, work
            yield

    def run_worker(self) -> dict:
        with self.github():
            return run_worker(
                catalog_path=self.catalog,
                workspace=self.root,
                once=True,
                lock_file=self.root / "worker.lock",
            )

    def started(self) -> list[int]:
        return [call.kwargs["issue_number"] for call in self.work.call_args_list]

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
        with mock.patch("garden.worker.save_schedule_plan", side_effect=StateStoreError("down")):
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
            mock.patch("garden.worker.parse_work_marker", return_value=marker),
            mock.patch(
                "garden.worker._inspect_work_issue_gates", return_value=(set(), {1}, [])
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


class WorkerScheduleConfigTests(unittest.TestCase):
    def test_config_defaults_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            fx.write_catalog()
            self.assertEqual(read_worker_config(fx.catalog).schedule.mode, "off")
            fx.write_catalog(
                '[worker.schedule]\nmode = "shadow"\nanalysis = "none"\noverlap_ignore = ["docs/"]\n'
            )
            self.assertEqual(read_worker_config(fx.catalog).schedule.overlap_ignore, ("docs/",))
            for bad in (
                'mode = "on"',
                'analysis = "agent"',
                "max_parallel = 2",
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
