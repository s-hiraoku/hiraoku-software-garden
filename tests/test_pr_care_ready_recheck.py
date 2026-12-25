"""PR care re-reads PRs already labeled `garden:pr-ready` (Issue #101)."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from garden.control import worker

LOGIN = "garden-runner"


def _pr(number: int, *labels: str, author: str = LOGIN) -> dict:
    return {
        "number": number,
        "url": f"https://github.com/o/app/pull/{number}",
        "created_at": f"2026-12-01T00:{number:02d}:00Z",
        "author": {"login": author, "__typename": "User"},
        "labels": labels,
        "linked_issues": [number + 100],
    }


class ReadyRecheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.target = worker.WorkerTarget(
            repo_id="app",
            root=Path("/nonexistent"),
            repo_identity="github.com/o/app",
            gh_repo="o/app",
            hub_id="hub",
        )
        self.labels: dict[int, set[str]] = {}
        self.states: dict[int, tuple[str, list[str]]] = {}
        self.remove_fails = False
        self.added_after_check: set[str] = set()
        self.added_after_removal: set[str] = set()
        self.checked: list[int] = []
        self.watched: list[int] = []

    def _gh(self, args, **_kwargs):
        if args[:2] == ["pr", "view"]:
            payload = {
                "state": "OPEN",
                "labels": [{"name": name} for name in self.labels[int(args[2])]],
            }
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(payload), "")
        self.assertEqual(args[:2] + args[3:], ["issue", "edit", "--remove-label", "garden:pr-ready"])
        if self.remove_fails:
            return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
        self.labels[int(args[2])].discard("garden:pr-ready")
        self.labels[int(args[2])] |= self.added_after_removal
        return subprocess.CompletedProcess(["gh"], 0, "", "")

    def _watch(self, _root, number, *, dry_run, **_kwargs):
        (self.checked if dry_run else self.watched).append(number)
        if dry_run:
            self.labels[number] |= self.added_after_check
        status, reasons = self.states.get(number, ("merge_ready", []))
        if status == "error":
            raise RuntimeError("HTTP 500")
        return {"status": status, "reasons": reasons, "exit_code": 0}

    def _care(self, prs: list[dict], *, dry_run: bool = False, cap: int = 5) -> dict:
        self.labels = {pr["number"]: set(pr["labels"]) for pr in prs}
        with (
            patch("garden.control.worker._fetch_open_prs_for_care", return_value=(prs, True, None)),
            patch("garden.control.worker._issue_has_trusted_work_pr_marker", return_value=True),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
            patch("garden.control.worker._run_gh", side_effect=self._gh),
            patch("garden.control.worker.watch_pr", side_effect=self._watch),
        ):
            return worker.poll_worker_once(
                [self.target],
                runner_id="cloud-ci",
                dry_run=dry_run,
                max_prs_per_run=cap,
                own_pr_authors=frozenset({LOGIN}),
                claim_trusted_bots=frozenset({LOGIN}),
            )

    def _skipped(self, result: dict) -> dict[int, str]:
        return {s["pr_number"]: s["reason"] for s in result["pr_care"]["skipped"]}

    def test_stale_ready_pr_loses_the_label_and_is_cared_for_in_the_same_run(self) -> None:
        for reason in ("unresolved_reviews:1", "failed_checks:2", "merge_conflict"):
            with self.subTest(reason=reason):
                self.watched = []
                self.states = {1: ("needs_fix", [reason, "behind_base_branch"])}
                result = self._care([_pr(1, "garden:pr-ready", "bug")])
                self.assertEqual(self.watched, [1])
                self.assertEqual(self.labels[1], {"bug"})
                self.assertEqual(result["pr_care"]["processed"][0]["pr_ready_removed"], [reason])

    def test_ready_pr_without_findings_is_skipped(self) -> None:
        for state in (
            ("merge_ready", []),
            ("waiting", ["pending_checks:1"]),
            ("needs_fix", ["behind_base_branch"]),
        ):
            with self.subTest(state=state):
                self.states = {1: state}
                result = self._care([_pr(1, "garden:pr-ready")])
                self.assertEqual(self.watched, [])
                self.assertEqual(self.labels[1], {"garden:pr-ready"})
                self.assertEqual(
                    self._skipped(result), {1: "pr_blocked_by_labels:garden:pr-ready"}
                )

    def test_other_blocking_labels_and_foreign_prs_are_not_even_checked(self) -> None:
        self._care(
            [
                _pr(1, "garden:needs-human"),
                _pr(2, "garden:pr-ready", "garden:needs-human"),
                _pr(3, "garden:pr-ready", "garden:running"),
                _pr(4, "garden:pr-ready", author="someone"),
            ]
        )
        self.assertEqual((self.checked, self.watched), ([], []))

    def test_only_prs_in_the_pass_count_toward_the_limit(self) -> None:
        self.states = {3: ("needs_fix", ["merge_conflict"]), 4: ("needs_fix", ["merge_conflict"])}
        result = self._care([_pr(n, "garden:pr-ready") for n in (1, 2, 3, 4)], cap=1)
        self.assertEqual(self.checked, [1, 2, 3, 4])
        self.assertEqual(self.watched, [3])
        # Over the limit, the label still comes off: the PR is not ready to merge.
        self.assertEqual(self.labels[4], set())
        self.assertEqual(self._skipped(result)[4], "max_prs_per_run_reached")

    def test_label_stays_when_a_person_takes_the_pr_during_the_check(self) -> None:
        self.states = {1: ("needs_fix", ["merge_conflict"])}
        self.added_after_check = {"garden:needs-human"}
        result = self._care([_pr(1, "garden:pr-ready")])
        self.assertEqual(self.labels[1], {"garden:pr-ready", "garden:needs-human"})
        self.assertEqual(self.watched, [])
        self.assertEqual(
            self._skipped(result), {1: "pr_pre_exec_blocked_by_labels:garden:needs-human"}
        )

    def test_removal_reason_is_kept_when_the_pr_is_skipped_afterwards(self) -> None:
        self.states = {1: ("needs_fix", ["merge_conflict"])}
        self.added_after_removal = {"garden:needs-human"}
        result = self._care([_pr(1, "garden:pr-ready")])
        self.assertEqual(self.watched, [])
        self.assertEqual(
            result["pr_care"]["skipped"][0]["pr_ready_removed"], ["merge_conflict"]
        )

    def test_dry_run_reports_but_keeps_the_label(self) -> None:
        self.states = {1: ("needs_fix", ["merge_conflict"])}
        result = self._care([_pr(1, "garden:pr-ready")], dry_run=True)
        self.assertEqual(self.labels[1], {"garden:pr-ready"})
        self.assertEqual(self.watched, [])
        self.assertEqual(
            result["pr_care"]["selected"][0]["pr_ready_removed"], ["merge_conflict"]
        )

    def test_failed_check_or_label_removal_is_reported_and_the_pr_is_left_alone(self) -> None:
        for state, remove_fails in ((("error", []), False), (("needs_fix", ["merge_conflict"]), True)):
            with self.subTest(state=state):
                self.states, self.remove_fails = {1: state}, remove_fails
                result = self._care([_pr(1, "garden:pr-ready")])
                self.assertEqual(self.watched, [])
                self.assertEqual(self.labels[1], {"garden:pr-ready"})
                self.assertTrue(self._skipped(result)[1].startswith("pr_ready_check_failed: "))
                self.assertEqual(result["exit_code"], 1)


if __name__ == "__main__":
    unittest.main()
