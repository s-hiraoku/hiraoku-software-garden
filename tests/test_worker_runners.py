"""`[worker.runners]`: which runner implements a garden's Issues (cloud-worker design §6.5)."""

from pathlib import Path
import tempfile
import unittest

from garden.hub import read_worker_config
from tests.test_operation_loops import _LoopsFixture
from tests.test_worker_schedule import _issue

MAC = '[worker.runners.mac]\nrepos = ["lib"]\ndefault_agent = "local-agent"\n'


class _RunnersFixture(_LoopsFixture):
    runners = MAC

    def write_lanes_catalog(self, **settings) -> None:
        super().write_lanes_catalog(**settings)
        with self.catalog.open("a", encoding="utf-8") as fh:
            fh.write("\n" + self.runners)

    def set_runners(self, text: str) -> None:
        self.runners = text
        self.write_lanes_catalog()


class RunnerAssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _RunnersFixture(Path(tmp.name))
        self.fx.issues, self.fx.lib_issues = [_issue(1)], [_issue(3)]

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for text, message in (
            (MAC.replace("runners.mac", "runners.cloud-ci"), "must differ"),
            (MAC.replace('"lib"', '"nope"'), "unknown garden: nope"),
            (MAC.replace('["lib"]', "[]"), "at least one garden"),
            (MAC.replace('default_agent = "local-agent"\n', ""), "default_agent"),
            (MAC + 'ready_label = "x"\n', "unknown"),
            (MAC.replace("runners.mac", 'runners."m c"'), "must match"),
            (MAC + MAC.replace("runners.mac", "runners.nas"), "both runner mac and runner nas"),
        ):
            with self.subTest(message=message):
                self.fx.set_runners(text)
                with self.assertRaisesRegex(ValueError, message):
                    read_worker_config(self.fx.catalog)

    def test_each_issue_has_exactly_one_runner(self) -> None:
        plan = self.fx.run_loop("implement")
        self.assertEqual([lane["repo"] for lane in plan["lanes"]], ["app"])
        self.assertIn(
            {"repo": "lib", "reason": "assigned_to_runner:mac"}, plan["skipped_targets"]
        )

        mac = self.fx._run("mac", runner_id="mac")
        self.assertEqual((mac["targets_checked"], self.fx.started()), (["lib"], [3]))
        work = self.fx.work.call_args.kwargs
        self.assertEqual((work["worker_default_agent"], work["watch"]), ("local-agent", False))
        self.assertEqual(self.fx.claim.call_args.kwargs["runner_id"], "mac")

    def test_reassigning_moves_the_same_issue_without_relabelling(self) -> None:
        self.fx.set_runners("")
        plan = self.fx.run_loop("implement")
        self.assertEqual({lane["repo"] for lane in plan["lanes"]}, {"app", "lib"})

    def test_the_base_runner_still_cares_for_the_prs(self) -> None:
        self.fx.open_prs, self.fx.pr_states = {"lib": [71]}, {71: "needs_fix"}
        plan = self.fx.run_loop("pr-care")
        self.assertEqual([lane["repo"] for lane in plan["lanes"]], ["lib"])
        mac = self.fx._run("mac", runner_id="mac")
        self.assertEqual((mac.get("pr_care"), self.fx.fixes), (None, []))

    def test_an_assigned_runner_leaves_the_shared_state_alone(self) -> None:
        self.fx.run_loop("implement")
        before = self.fx.store().read().data
        self.assertEqual(self.fx._run("mac", runner_id="mac")["exit_code"], 0)
        self.assertEqual(self.fx.store().read().data, before)

    def test_requests_outside_the_assignment_are_refused(self) -> None:
        for kwargs, message in (
            ({"runner_id": "mca"}, "neither"),
            ({"runner_id": "mac", "repo_ids": ["app"]}, "assigned none"),
            ({"runner_id": "mac", "plan_only": True}, "require a runner ID"),
            ({"runner_id": "mac", "loop": "implement"}, "no such loop"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.fx._run("x", **kwargs)


if __name__ == "__main__":
    unittest.main()
