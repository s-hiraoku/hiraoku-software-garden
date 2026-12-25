"""Operation loops: `[loops]`, `worker --loop`, wake-ups and `garden loop` (operation-loops design)."""

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from garden.control import loop_schedulers
from garden.cli import main as cli_main
from garden.control.hub import _render_hub_worker_workflow, read_worker_config, write_worker_workflow
from garden.control.loops import LoopConfig, loop_crons, loops_for_target, read_loops, scheduled_loops
from garden.control.schedule_lanes import finish_worker_run
from garden.control.state_store import (
    get_daily_ledger_entry,
    get_loop_runs,
    normalize_loops_section,
    normalize_schedule_section,
    reserve_state_store_run,
    update_loop_record,
)
from garden.control.wake import render_wake_sender_workflow
from garden.control.worker import run_worker
from tests.helpers import git
from tests.test_worker_lanes import _LanesFixture
from tests.test_worker_schedule import _issue

CARE = '[loops.pr-care]\nrun = "pr_care"\nevery = "15m"\nschedulers = ["github_actions", "launchd"]\nruns_on = "github_actions"\n'
IMPLEMENT = '[loops.implement]\nrun = "implement"\nevery = "30m"\nschedulers = ["github_actions"]\nruns_on = "github_actions"\n'


class _LoopsFixture(_LanesFixture):
    """The two gardens of the lane tests, with loops and open worker PRs."""

    def __init__(self, root: Path) -> None:
        self.loops = CARE + IMPLEMENT
        super().__init__(root)
        self.open_prs: dict[str, list[int]] = {}
        self.pr_states: dict[int, str] = {}
        self.fixes: list[int] = []

    def write_lanes_catalog(self, **settings) -> None:
        super().write_lanes_catalog(**settings)
        with self.catalog.open("a", encoding="utf-8") as fh:
            fh.write("\n" + self.loops)

    def set_loops(self, text: str) -> None:
        self.loops = text
        self.write_lanes_catalog()

    def _prs_for_care(self, target):
        return (
            [
                {
                    "number": n,
                    "labels": [],
                    "author": {"login": "garden-bot"},
                    "linked_issues": [n + 100],
                    "url": f"https://github.com/org/{target.repo_id}/pull/{n}",
                    "created_at": "2026-12-08T11:00:00Z",
                }
                for n in self.open_prs.get(target.repo_id, [])
            ],
            True,
            None,
        )

    def _watch(self, _root, number, *, dry_run, can_run_agent_fix=None, **_kwargs):
        """Like `watch_pr`: an agent is asked for only when there is something to fix."""
        status = self.pr_states.get(number, "waiting")
        if status == "needs_fix" and not dry_run:
            allowed = can_run_agent_fix(0.5) if can_run_agent_fix is not None else (False, "deferred")
            if allowed[0]:
                self.fixes.append(number)
                status = "fix_pushed"
            else:
                status = "waiting"
        return {"status": status, "reasons": ["x"], "exit_code": 0, "cost_usd": 0.0}

    @contextlib.contextmanager
    def github(self):
        with (
            super().github(),
            mock.patch("garden.control.worker._fetch_open_prs_for_care", side_effect=self._prs_for_care),
            mock.patch("garden.control.worker._issue_has_trusted_work_pr_marker", return_value=True),
            mock.patch("garden.control.worker._verify_pr_still_care_eligible", return_value=(True, None, False)),
            mock.patch("garden.control.worker._fetch_authenticated_gh_login", return_value="garden-bot"),
            mock.patch("garden.control.worker.watch_pr", side_effect=self._watch),
        ):
            yield

    def run_loop(self, loop: str | None, name: str = "plan", **kwargs) -> dict:
        return self._run(name, loop=loop, plan_only=True, **kwargs)

    def care_lane(self, lane: str, plan_id: str) -> dict:
        return self._run(
            f"care-{lane}",
            loop="pr-care",
            lane=lane,
            plan_id=plan_id,
            result_file=self.results_dir / lane / "lane.json",
        )

    def finish_loop(self, loop: str, plan_id: str) -> dict:
        with mock.patch("garden.control.schedule_lanes.send_wake", return_value={"sent": True}) as self.wake:
            return finish_worker_run(
                self.catalog,
                read_worker_config(self.catalog),
                hub_id="cloud-hub",
                plan_id=plan_id,
                results_dir=self.results_dir,
                runner_id="cloud-ci",
                loop=loop,
            )

    def record(self, loop: str) -> dict:
        return normalize_loops_section(self.store().read().data.get("loops")).get(loop, {})


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _LoopsFixture(Path(tmp.name))


class ConfigTests(_Case):
    def test_defaults(self) -> None:
        loops = read_loops(self.fx.catalog)
        self.assertEqual(loops["pr-care"].stale_after_min, 45)
        self.assertEqual(loops["implement"].every_min, 30)
        self.assertTrue(loops["pr-care"].covers("lib"))

    def test_settings_that_cannot_work_are_refused(self) -> None:
        second = CARE.replace("pr-care", "more-care")
        for text, message in (
            (CARE, "exactly one loop"),
            (CARE + IMPLEMENT + IMPLEMENT.replace("implement]", "again]"), "exactly one loop"),
            (CARE + second + IMPLEMENT, "belongs to both"),
            (CARE + 'repos = ["nope"]\n' + IMPLEMENT, "nope"),
            (CARE.replace("15m", "7m") + IMPLEMENT, "divide an hour"),
            (CARE.replace("15m", "90m") + IMPLEMENT, "divide an hour"),
            (CARE.replace("15m", "1m") + IMPLEMENT, "at least 5m"),
            (CARE.replace("15m", "often") + IMPLEMENT, "must look like"),
            (CARE + 'stale_after = "10m"\n' + IMPLEMENT, "longer than every"),
            (CARE + "daily_max_runs = 13\n" + IMPLEMENT, "must not exceed"),
            (CARE + "daily_max_runs = true\n" + IMPLEMENT, "positive integer"),
            (CARE.replace('"launchd"', '"cron"') + IMPLEMENT, "got cron"),
            (CARE.replace('"pr_care"', '"prompt"') + IMPLEMENT, "run must be one of"),
            (CARE.replace('runs_on = "github_actions"', 'runs_on = "local"') + IMPLEMENT, "runs_on"),
            (CARE + "agent = 'x'\n" + IMPLEMENT, "unknown"),
        ):
            with self.subTest(message=message):
                self.fx.set_loops(text)
                with self.assertRaisesRegex(ValueError, message):
                    read_loops(self.fx.catalog)

    def test_care_may_be_split_between_gardens(self) -> None:
        self.fx.set_loops(
            CARE + 'repos = ["app"]\n' + CARE.replace("pr-care", "lib-care") + 'repos = ["lib"]\n' + IMPLEMENT
        )
        self.assertEqual(len(read_loops(self.fx.catalog)), 3)

    def test_every_loop_gets_its_own_cron_line_off_the_hour(self) -> None:
        for every in (5, 10, 15, 30, 60, 120, 1440):
            loops = {n: LoopConfig(n, "pr_care", every, ("github_actions",), every * 3) for n in "abcd"}
            crons = loop_crons(loops)
            self.assertEqual(len(set(crons.values())), 4)
            for cron in crons.values():
                self.assertNotIn("0", cron.split()[0].split(","))
        with self.assertRaisesRegex(ValueError, "too many"):
            loop_crons({n: LoopConfig(n, "pr_care", 5, ("github_actions",), 15) for n in "abcde"})


class PrCareLoopTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.fx.write_lanes_catalog(analysis="agent", max_parallel_per_garden=2)
        # Two Issues that the implement loop would ask an agent about.
        self.fx.issues = [_issue(1), _issue(2)]
        self.fx.agent_says({1: ["src/a.py"], 2: ["src/b.py"]})

    def _runs(self) -> int:
        return get_daily_ledger_entry(self.fx.store().read().data)["runs"]

    def test_a_patrol_with_nothing_to_fix_starts_no_agent_and_no_lane(self) -> None:
        self.fx.open_prs = {"app": [70], "lib": [71]}  # both wait for CI
        for _ in range(3):
            result = self.fx.run_loop("pr-care")
            self.assertEqual((result["lanes"], result["exit_code"]), ([], 0))
        self.assertEqual(self.fx.agent_calls(), [])
        self.assertEqual((self.fx.fixes, self.fx.started(), self._runs()), ([], [], 0))

    def test_care_fixes_the_pr_and_touches_no_issue_or_stored_plan(self) -> None:
        implement_plan = self.fx.run_loop("implement")
        before = normalize_schedule_section(self.fx.store().read().data["schedule"])["plan"]
        calls = len(self.fx.agent_calls())

        self.fx.open_prs = {"app": [70], "lib": [71]}
        self.fx.pr_states = {70: "needs_fix"}
        plan = self.fx.run_loop("pr-care")
        self.assertEqual(plan["lanes"], [{"id": "app-1", "repo": "app"}])
        lane = self.fx.care_lane("app-1", plan["plan_id"])
        self.assertEqual([p["pr_number"] for p in lane["pr_care"]["processed"]], [70])
        self.assertEqual((self.fx.fixes, lane["processed"], self.fx.started()), ([70], [], []))
        self.assertEqual(len(self.fx.agent_calls()), calls)
        after = normalize_schedule_section(self.fx.store().read().data["schedule"])["plan"]
        self.assertEqual(after, before)

        done = self.fx.finish_loop("pr-care", plan["plan_id"])
        self.assertEqual((done["exit_code"], done["lost_lanes"], done["stale_loops"]), (0, [], []))
        self.assertEqual(self.fx.record("pr-care")["last_run"]["prs_cared"], 1)
        # The running implement lanes still have their plan.
        self.assertEqual(
            self.fx.lane(implement_plan["lanes"][0]["id"], implement_plan["plan_id"])["exit_code"], 0
        )

    def test_a_lost_care_lane_is_reported(self) -> None:
        self.fx.open_prs, self.fx.pr_states = {"app": [70]}, {70: "needs_fix"}
        plan = self.fx.run_loop("pr-care")
        done = self.fx.finish_loop("pr-care", plan["plan_id"])
        self.assertEqual([lost["lane"] for lost in done["lost_lanes"]], ["app-1"])
        self.assertEqual(done["exit_code"], 1)

    def test_implement_leaves_the_prs_to_their_owner(self) -> None:
        self.fx.open_prs = {"app": [70], "lib": [71]}
        self.fx.pr_states = {70: "needs_fix", 71: "needs_fix"}
        for loop in ("implement", None):  # an old wake-up names no loop
            result = self.fx.run_loop(loop)
            self.assertEqual(result["pr_care"]["selected"], [])
            self.assertEqual(result["loop"], "implement")
        self.fx.set_loops(CARE + 'repos = ["app"]\n' + IMPLEMENT)
        result = self.fx.run_loop("implement")
        self.assertEqual([p["repo"] for p in result["pr_care"]["selected"]], ["lib"])
        care = self.fx.run_loop("pr-care")
        self.assertEqual([p["repo"] for p in care["pr_care"]["selected"]], ["app"])

    def test_care_works_while_the_schedule_is_off(self) -> None:
        self.fx.write_lanes_catalog(mode="off", analysis="none")
        self.fx.open_prs, self.fx.pr_states = {"app": [70]}, {70: "needs_fix"}
        plan = self.fx.run_loop("pr-care")
        self.fx.care_lane("app-1", plan["plan_id"])
        self.assertEqual(self.fx.fixes, [70])
        self.assertEqual(self.fx.finish_loop("pr-care", plan["plan_id"])["exit_code"], 0)

    def test_dry_run_records_nothing(self) -> None:
        self.fx.open_prs, self.fx.pr_states = {"app": [70]}, {70: "needs_fix"}
        result = self.fx.run_loop("pr-care", dry_run=True)
        self.assertEqual(result["lanes"], [])
        self.assertEqual([p["pr_number"] for p in result["pr_care"]["selected"]], [70])
        self.assertEqual(self.fx.record("pr-care"), {})

    def test_unknown_loops_and_mixed_jobs_are_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "no such loop"):
            self.fx.run_loop("nope")
        with self.assertRaisesRegex(ValueError, "--intake"):
            self.fx.run_loop("pr-care", intake_enabled=True)
        with self.assertRaisesRegex(ValueError, "no such loop"):
            self.fx.finish_loop("nope", "p")
        self.fx.set_loops("")
        with self.assertRaisesRegex(ValueError, "no such loop"):
            self.fx.run_loop("pr-care")

    def test_without_loops_one_run_does_both_jobs(self) -> None:
        self.fx.set_loops("")
        self.fx.open_prs, self.fx.pr_states = {"lib": [71]}, {71: "needs_fix"}
        result = self.fx.run_loop(None)
        self.assertEqual([p["pr_number"] for p in result["pr_care"]["selected"]], [71])
        self.assertEqual({lane["repo"] for lane in result["lanes"]}, {"app", "lib"})
        self.assertNotIn("loop", result)
        self.assertNotIn("loops", self.fx.store().read().data)


class LimitTests(_Case):
    def test_all_loops_count_toward_the_total_and_a_share_stops_one_loop(self) -> None:
        store = self.fx.store()

        def reserve(loop: str, share: int | None) -> tuple[bool, str | None]:
            return reserve_state_store_run(
                store,
                daily_cost_usd=None,
                daily_max_runs=4,
                date_str="2026-12-25",
                reservation_id=f"r-{time.monotonic_ns()}",
                loop=loop,
                loop_max_runs=share,
            )[:2]

        self.assertEqual([reserve("implement", 2)[0] for _ in range(3)], [True, True, False])
        self.assertIn("implement:2/2", reserve("implement", 2)[1])
        self.assertEqual([reserve("pr-care", None)[0] for _ in range(3)], [True, True, False])
        data = store.read().data
        self.assertEqual(get_daily_ledger_entry(data, date_str="2026-12-25")["runs"], 4)
        self.assertEqual(get_loop_runs(data, "pr-care", date_str="2026-12-25"), 2)

    def test_a_used_up_share_keeps_care_from_starting_an_agent(self) -> None:
        self.fx.set_loops(CARE + "daily_max_runs = 1\n" + IMPLEMENT)
        self.fx.open_prs = {"app": [70, 72]}
        self.fx.pr_states = {70: "needs_fix", 72: "needs_fix"}
        plan = self.fx.run_loop("pr-care")
        self.fx.care_lane("app-1", plan["plan_id"])
        self.assertEqual(len(self.fx.fixes), 1)

    def test_a_used_up_share_leaves_issues_waiting(self) -> None:
        self.fx.set_loops(CARE + IMPLEMENT + "daily_max_runs = 1\n")
        self.fx.issues, self.fx.lib_issues = [_issue(1)], [_issue(3)]
        plan = self.fx.run_loop("implement")
        self.assertEqual(len(plan["lanes"]), 1)


class StaleLoopTests(_Case):
    def _started(self, loop: str, minutes_ago: float) -> None:
        at = time.time() - minutes_ago * 60
        update_loop_record(self.fx.store(), loop, lambda record: record.update(started_ts=at))

    def test_a_loop_that_stopped_is_woken_by_the_other(self) -> None:
        self._started("implement", 91)
        result = self.fx.run_loop("pr-care")
        self.assertEqual(result["stale_loops"], ["implement"])
        done = self.fx.finish_loop("pr-care", result["plan_id"])
        self.assertEqual(done["stale_loops"], ["implement"])
        self.assertEqual(self.fx.wake.call_args.kwargs, {"loop": "implement"})

    def test_a_loop_that_runs_is_left_alone(self) -> None:
        self._started("implement", 89)
        result = self.fx.run_loop("pr-care")
        self.assertEqual(result["stale_loops"], [])
        self.fx.finish_loop("pr-care", result["plan_id"])
        self.fx.wake.assert_not_called()

    def test_stopped_loops_reach_the_job_outputs_and_the_run_page(self) -> None:
        output, summary = self.fx.root / "out", self.fx.root / "summary.md"
        env = {
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "GARDEN_LOOP_TRIGGER": "repository_dispatch",
        }
        with self.fx.github(), mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                ["--catalog", str(self.fx.catalog), "--workspace", str(self.fx.root), "worker", "--once"]
                + ["--plan", "--loop", "pr-care", "--lock-file", str(self.fx.root / "cli.lock")]
            )
        self.assertEqual(code, 0)
        self.assertIn("has_lanes=false", output.read_text())
        self.assertIn("needs_finish=true", output.read_text())
        self.assertIn("`implement` がしばらく動いていません", summary.read_text(encoding="utf-8"))
        self.assertIn("エージェントは起動していません", summary.read_text(encoding="utf-8"))
        self.assertIn("repository_dispatch", self.fx.record("pr-care")["triggers"])


class WorkflowTests(_Case):
    def test_each_event_type_and_cron_line_leads_to_its_loop(self) -> None:
        loops = read_loops(self.fx.catalog)
        text = _render_hub_worker_workflow(hub_id="h", nursery_ref="v9.9.9", loops=loops)
        crons = loop_crons(loops)
        self.assertIn("types: [garden-wake, garden-wake-pr-care, garden-wake-implement]", text)
        for name, cron in crons.items():
            self.assertIn(f"- cron: '{cron}'  # {name}", text)
        chosen = (
            "inputs.loop || (github.event.action == 'garden-wake-pr-care'"
            f" || github.event.schedule == '{crons['pr-care']}') && 'pr-care' || 'implement'"
        )
        self.assertIn(f"  GARDEN_LOOP: ${{{{ {chosen} }}}}", text)
        self.assertIn(f"  group: garden-worker-h-${{{{ {chosen} }}}}", text)
        self.assertEqual(text.count('ARGS+=("--loop=$GARDEN_LOOP")'), 3)

    def test_without_loops_there_is_one_job_for_everything(self) -> None:
        text = _render_hub_worker_workflow(hub_id="h", nursery_ref="v9.9.9")
        self.assertIn("    - cron: '*/30 * * * *'\n", text)
        self.assertIn("    types: [garden-wake]\n", text)
        self.assertIn("  group: garden-worker-h\n", text)

    def test_target_events_wake_the_loop_they_belong_to(self) -> None:
        text = render_wake_sender_workflow(
            control_plane="o/cp", ci_workflows=["CI"], loops=("implement", "pr-care")
        )
        event_types = (
            "${{ github.event_name == 'issues' && 'garden-wake-implement'"
            " || github.event.action == 'closed' && 'garden-wake-implement garden-wake-pr-care'"
            " || 'garden-wake-pr-care' }}"
        )
        self.assertIn(f"EVENT_TYPES: {event_types}", text)
        self.assertIn(f"group: garden-wake-{event_types}", text)
        self.assertNotIn("client_payload", text)
        same = render_wake_sender_workflow(
            control_plane="o/cp", ci_workflows=[], loops=("implement", "implement")
        )
        self.assertNotIn("garden-wake-implement garden-wake-implement", same)

    def test_a_failed_wake_does_not_hold_back_the_other_loop(self) -> None:
        text = render_wake_sender_workflow(
            control_plane="o/cp", ci_workflows=[], loops=("implement", "pr-care")
        )
        script = textwrap.dedent(text.split("        run: |\n", 1)[1])
        bin_dir = self.fx.root / "bin"
        bin_dir.mkdir()
        log = self.fx.root / "sent.log"
        gh = bin_dir / "gh"
        gh.write_text(
            f'#!/bin/sh\necho "$*" >> "{log}"\ncase "$*" in *-implement) exit 1;; esac\n',
            encoding="utf-8",
        )
        gh.chmod(0o755)
        done = subprocess.run(
            ["bash", "-e", "-c", script],
            env={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GH_TOKEN": "t",
                "CONTROL_PLANE": "o/cp",
                "EVENT_TYPES": "garden-wake-implement garden-wake-pr-care",
            },
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(done.returncode, 1)
        self.assertEqual(
            [line.rpartition("=")[2] for line in log.read_text(encoding="utf-8").splitlines()],
            ["garden-wake-implement", "garden-wake-pr-care"],
        )

    def test_target_is_recognized_by_its_remote(self) -> None:
        self.fx.set_loops(CARE + 'repos = ["app"]\n' + IMPLEMENT)
        self.assertEqual(
            loops_for_target(self.fx.catalog, self.fx.root / "app"), ("implement", "pr-care")
        )
        self.assertEqual(
            loops_for_target(self.fx.catalog, self.fx.root / "lib"), ("implement", "implement")
        )
        with self.assertRaisesRegex(ValueError, "matches no garden"):
            loops_for_target(self.fx.catalog, self.fx.catalog.parent)
        self.fx.set_loops("")
        self.assertIsNone(loops_for_target(self.fx.catalog, self.fx.root / "app"))


class _FakeMac:
    """launchctl and gh as `garden loop` uses them."""

    def __init__(self) -> None:
        self.loaded: dict[str, dict] = {}
        self.exit_code = 0
        self.run_appears = True
        self.workflow_state = "active"

    def __call__(self, argv, *, timeout=30):
        code, out = 0, ""
        name = argv[-1].rpartition("/")[2]
        if argv[:2] == ["launchctl", "bootstrap"]:
            plist = plistlib.loads(Path(argv[-1]).read_bytes())
            self.loaded[plist["Label"]] = plist | {"exit": "(never exited)"}
        elif argv[:2] == ["launchctl", "bootout"]:
            self.loaded.pop(name, None)
        elif argv[:2] == ["launchctl", "kickstart"]:
            self.loaded[name]["exit"] = str(self.exit_code)
        elif argv[:2] == ["launchctl", "print"]:
            job = self.loaded.get(name)
            code = 0 if job else 113
            if job:
                out = (
                    "\tstate = not running\n"
                    f"\trun interval = {job['StartInterval']} seconds\n"
                    f"\tlast exit code = {job['exit']}\n"
                )
        elif argv[:2] == ["gh", "api"]:
            if "/runs?" in argv[2]:
                out = '["2999-01-01T00:00:00Z"]' if self.run_appears else "[]"
            else:
                out = self.workflow_state + "\n"
        return subprocess.CompletedProcess(argv, code, out, "")


class RegistrationTests(_Case):
    LABEL = "garden-loop.cloud-hub.pr-care"

    def setUp(self) -> None:
        super().setUp()
        self.root = self.fx.catalog.parent
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "remote", "add", "origin", "https://github.com/org/cp.git")
        loops, self.fx.loops = self.fx.loops, ""
        self.fx.write_lanes_catalog()
        write_worker_workflow(self.root, nursery_ref="main")
        self.fx.set_loops(loops)
        self.workflow = self.root / ".github" / "workflows" / "worker.yml"
        self.workflow.write_text(self.workflow.read_text() + "# my own line\n")
        self.publish()
        self.mac = _FakeMac()
        self.home = self.fx.root / "home"
        self.home.mkdir()
        self.agent = self.home / "Library" / "LaunchAgents" / f"{self.LABEL}.plist"
        clean = {k: v for k, v in os.environ.items() if k not in loop_schedulers.EPHEMERAL_ENV}
        for patcher in (
            mock.patch.object(loop_schedulers, "_call", self.mac),
            mock.patch.object(loop_schedulers.sys, "platform", "darwin"),
            mock.patch.object(loop_schedulers.shutil, "which", return_value="/opt/bin/gh"),
            mock.patch.object(loop_schedulers.time, "sleep"),
            mock.patch.object(loop_schedulers.time, "monotonic", side_effect=range(0, 10**6, 20)),
            mock.patch.object(loop_schedulers.Path, "home", return_value=self.home),
            mock.patch.dict(os.environ, clean, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def publish(self) -> None:
        """What a merge into main and a fetch leave behind."""
        git(self.root, "add", "-A")
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")

    def hub(self) -> loop_schedulers.LoopHub:
        return loop_schedulers.open_loop_hub(self.root, self.fx.catalog)

    def change(self, name: str = "pr-care", *, register: bool = True, **kwargs) -> dict:
        return loop_schedulers.change_registration(self.hub(), name, register=register, **kwargs)

    def states(self) -> dict[tuple[str, str], str]:
        report = loop_schedulers.loop_report(self.hub())
        self.verdict = (report["verdict"], report["exit_code"])
        return {(e["name"], s["scheduler"]): s["state"] for e in report["loops"] for s in e["schedulers"]}

    def ran(self, minutes_ago: float = 0) -> None:
        for loop in ("pr-care", "implement"):
            at = time.time() - minutes_ago * 60
            update_loop_record(self.fx.store(), loop, lambda record: record.update(started_ts=at))

    def register_everything(self) -> None:
        for name in ("pr-care", "implement"):
            self.assertEqual(self.change(name, apply=True, scheduler="github_actions")["exit_code"], 0)
        self.publish()
        result = self.change(apply=True, scheduler="launchd")
        self.assertEqual(result["exit_code"], 0, result)

    def test_github_registration_rewrites_only_the_marked_parts(self) -> None:
        before = self.workflow.read_text()
        preview = self.change(apply=False, scheduler="github_actions")
        self.assertIn("# pr-care", preview["results"][0]["changes"])
        self.assertEqual(self.workflow.read_text(), before)

        result = self.change(apply=True, scheduler="github_actions")
        text = self.workflow.read_text()
        self.assertEqual(scheduled_loops(text, self.hub().loops), {"pr-care"})
        self.assertTrue(text.endswith("# my own line\n"))
        self.assertIn("once .github/workflows/worker.yml is merged", result["results"][0]["detail"])
        # In the file is not yet registered.
        self.assertEqual(self.states()[("pr-care", "github_actions")], "not_registered")
        self.publish()
        self.assertEqual(self.states()[("pr-care", "github_actions")], "registered")

        self.change(register=False, apply=True, scheduler="github_actions")
        self.assertNotIn("schedule:\n", self.workflow.read_text())

    def test_a_file_without_markers_is_not_touched(self) -> None:
        self.workflow.write_text("name: mine\n")
        result = self.change(apply=True, scheduler="github_actions")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("GARDEN_LOOP:", result["results"][0]["changes"])
        self.assertEqual(self.workflow.read_text(), "name: mine\n")

    def test_the_mac_only_sends_the_wake_up(self) -> None:
        self.register_everything()
        job = plistlib.loads(self.agent.read_bytes())
        self.assertEqual(
            job["ProgramArguments"],
            ["/opt/bin/gh", "api", "-X", "POST", "repos/org/cp/dispatches", "-f"]
            + ["event_type=garden-wake-pr-care"],
        )
        self.assertEqual(job["StartInterval"], 900)

    def test_states_follow_the_runs_the_settings_and_the_job(self) -> None:
        key = ("pr-care", "launchd")
        self.assertEqual(self.states()[key], "not_registered")
        self.register_everything()
        self.assertEqual(self.states()[key], "registered")
        self.assertEqual(self.verdict, ("failing", 1))
        self.ran()
        self.assertEqual(set(self.states().values()), {"running"})
        self.assertEqual(self.verdict, ("ok", 0))
        self.ran(minutes_ago=46)
        self.assertEqual(self.states()[key], "stale")
        self.ran()
        self.mac.workflow_state = "disabled_inactivity"
        self.assertEqual(self.states()[("pr-care", "github_actions")], "not_registered")
        self.mac.workflow_state = "active"
        self.fx.set_loops(self.fx.loops.replace("15m", "20m"))
        self.assertEqual(self.states()[key], "drifted")
        self.assertEqual(self.states()[("pr-care", "github_actions")], "drifted")
        self.fx.set_loops(self.fx.loops.replace("20m", "15m"))
        self.change(register=False, apply=True, scheduler="launchd")
        self.assertFalse(self.agent.exists())
        self.assertEqual(self.states()[key], "not_registered")

    def test_another_machine_cannot_tell(self) -> None:
        self.register_everything()
        self.ran()
        with mock.patch.object(loop_schedulers.sys, "platform", "linux"):
            self.assertEqual(self.states()[("pr-care", "launchd")], "unknown")
            self.assertEqual(self.verdict, ("ok", 0))
            result = self.change(apply=True, scheduler="launchd")
        self.assertIn("macOS", result["results"][0]["detail"])
        with mock.patch.dict(os.environ, {"CI": "true"}):
            result = self.change(apply=True, scheduler="launchd")
        self.assertIn("temporary", result["results"][0]["detail"])
        git(self.root, "update-ref", "-d", "refs/remotes/origin/main")
        with mock.patch.object(loop_schedulers.sys, "platform", "linux"):
            self.assertEqual(set(self.states().values()), {"unknown"})
        self.assertEqual(self.verdict, ("unverified", 3))

    def test_a_failed_test_run_brings_the_previous_job_back(self) -> None:
        self.register_everything()
        before = self.agent.read_bytes()
        self.fx.set_loops(self.fx.loops.replace("15m", "20m"))
        self.mac.exit_code = 1
        result = self.change(apply=True, scheduler="launchd")
        self.assertIn("the previous job is back", result["results"][0]["detail"])
        self.assertEqual(self.agent.read_bytes(), before)
        self.assertEqual(self.mac.loaded[self.LABEL]["StartInterval"], 900)

        self.change(register=False, apply=True, scheduler="launchd")
        result = self.change(apply=True, scheduler="launchd")
        self.assertIn("nothing is registered", result["results"][0]["detail"])
        self.assertFalse(self.agent.exists() or self.mac.loaded)

    def test_the_mac_waits_for_a_worker_that_knows_the_loop(self) -> None:
        result = self.change(apply=True, scheduler="launchd")
        self.assertIn("does not listen to garden-wake-pr-care", result["results"][0]["detail"])
        self.assertFalse(self.agent.exists())

    def test_a_wake_up_without_a_worker_run_is_not_called_a_success(self) -> None:
        self.mac.run_appears = False
        self.change(apply=True, scheduler="github_actions")
        self.publish()
        result = self.change(apply=True, scheduler="launchd")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("no worker run appeared", result["results"][0]["detail"])

    def test_command_line(self) -> None:
        def run(*argv: str) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = cli_main(["loop", *argv, "--hub", str(self.root)])
            return code, out.getvalue()

        self.assertEqual(run("list")[0], 0)
        code, out = run("check", "pr-care", "--json")
        self.assertEqual((code, json.loads(out)["verdict"]), (1, "failing"))
        code, out = run("register", "implement")
        self.assertEqual(code, 0)
        self.assertIn("register implement [github_actions] preview", out)
        self.assertEqual(run("register", "nope")[0], 2)
        self.assertEqual(run("register", "implement", "--scheduler", "launchd")[0], 2)


if __name__ == "__main__":
    unittest.main()
