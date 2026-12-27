"""Cancelled checks are neither a failure nor a pass (`gh` is faked)."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.control.pr_watch import watch_pr
from garden.control.wake import render_wake_sender_workflow
from tests.helpers import init_target_repo


def _run(name, conclusion, *, workflow="CI", started="2026-12-22T10:00:00Z"):
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED",
        "conclusion": conclusion,
        "startedAt": started,
        "detailsUrl": "",
    }


def _wake(conclusion):
    return _run("wake", conclusion, workflow="Garden Wake")


class CancelledCheckTests(unittest.TestCase):
    def _watch(self, rollup, *, merge_state="UNSTABLE"):
        """Run one `watch_pr --once` pass; return (result, fix round mock, added labels)."""
        pr = {
            "number": 7,
            "url": "https://github.com/o/r/pull/7",
            "state": "OPEN",
            "isDraft": False,
            "isCrossRepository": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": merge_state,
            "reviewDecision": "",
            "headRefName": "feature/x",
            "baseRefName": "main",
            "headRefOid": "a" * 40,
            "statusCheckRollup": rollup,
            "comments": [],
            "commits": [],
        }
        empty = {"pageInfo": {"hasNextPage": False}, "nodes": []}
        graphql = {
            "data": {
                "repository": {
                    "pullRequest": {"reviewThreads": empty, "comments": empty, "reviews": empty}
                }
            }
        }
        added: list[str] = []

        def fake_gh(args, *, cwd, gh_repo=None, timeout=30):
            out = ""
            if args[:2] == ["pr", "view"]:
                out = json.dumps(pr)
            elif args[:2] == ["api", "graphql"]:
                out = json.dumps(graphql)
            elif args[:2] == ["issue", "view"]:
                out = json.dumps({"labels": []})
            elif args[:2] == ["issue", "edit"] and "--add-label" in args:
                added.append(args[args.index("--add-label") + 1])
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "repo", remote="https://github.com/o/r.git")
            with (
                patch("garden.control.pr_watch._run_gh", side_effect=fake_gh),
                patch(
                    "garden.control.pr_watch._run_pr_fix_round",
                    return_value={"outcome": "waiting", "cost_usd": 0.0},
                ) as fix_round,
            ):
                result = watch_pr(repo, 7, once=True, claim_trusted_bots=frozenset({"bot"}))
        return result, fix_round, added

    def test_cancelled_only_waits_without_agent_or_pr_ready(self):
        for merge_state in ("UNSTABLE", "BLOCKED", "CLEAN"):
            with self.subTest(merge_state=merge_state):
                result, fix_round, added = self._watch(
                    [_run("lint", "SUCCESS"), _run("test", "CANCELLED")],
                    merge_state=merge_state,
                )
                self.assertEqual(result["status"], "waiting")
                self.assertEqual(result["reasons"], ["cancelled_checks:test"])
                self.assertEqual(result["rounds_used"], 0)
                fix_round.assert_not_called()
                self.assertEqual(added, ["garden:ci-pending"])

    def test_later_success_of_same_check_supersedes_cancellation(self):
        older = _run("test", "CANCELLED")
        newer = _run("test", "SUCCESS", started="2026-12-22T10:05:00Z")
        for rollup in ([older, newer], [newer, older]):
            result, fix_round, added = self._watch(rollup)
            self.assertEqual(result["status"], "merge_ready")
            self.assertEqual(added, ["garden:pr-ready"])
            fix_round.assert_not_called()

    def test_later_cancellation_supersedes_success(self):
        result, _, added = self._watch(
            [
                _run("test", "SUCCESS"),
                _run("test", "CANCELLED", started="2026-12-22T10:05:00Z"),
            ]
        )
        self.assertEqual(result["status"], "waiting")
        self.assertEqual(added, ["garden:ci-pending"])

    def test_success_in_another_workflow_does_not_supersede(self):
        result, _, _ = self._watch(
            [
                _run("test", "CANCELLED"),
                _run("test", "SUCCESS", workflow="Other", started="2026-12-22T10:05:00Z"),
            ]
        )
        self.assertEqual(result["status"], "waiting")

    def test_real_failure_is_fixed_without_cancelled_checks(self):
        result, fix_round, added = self._watch(
            [_run("lint", "FAILURE"), _run("test", "CANCELLED")]
        )
        self.assertEqual(added, ["garden:fixing"])
        fix_round.assert_called_once()
        snapshot = fix_round.call_args.args[1]
        self.assertEqual([c.name for c in snapshot.checks if c.status == "failed"], ["lint"])
        self.assertEqual(result["rounds_used"], 1)

    def test_cancelled_wake_does_not_stop_pr_care(self):
        for merge_state in ("UNSTABLE", "CLEAN"):
            with self.subTest(merge_state=merge_state):
                result, fix_round, added = self._watch(
                    [_run("test", "SUCCESS"), _wake("CANCELLED")], merge_state=merge_state
                )
                self.assertEqual(result["status"], "merge_ready")
                self.assertEqual(added, ["garden:pr-ready"])
                fix_round.assert_not_called()

    def test_check_named_wake_in_another_workflow_still_counts(self):
        result, _, added = self._watch([_run("wake", "CANCELLED")])
        self.assertEqual(result["reasons"], ["cancelled_checks:wake"])
        self.assertEqual(added, ["garden:ci-pending"])

    def test_unstable_without_ignored_checks_still_needs_human(self):
        result, _, _ = self._watch([_run("test", "SUCCESS")])
        self.assertEqual(result["status"], "needs_human")

    def test_generated_sender_workflow_uses_the_ignored_names(self):
        content = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["CI"])
        self.assertIn("name: Garden Wake\n", content)
        self.assertIn("\n  wake:\n", content)


if __name__ == "__main__":
    unittest.main()
