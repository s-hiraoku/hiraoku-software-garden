"""Progress labels on GitHub's Issue and PR lists (#182; `gh` is faked)."""

import contextlib
import io
import json
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from garden import cli
from garden.cli_parser import build_parser
from garden.control import report
from tests.helpers import commit_all, init_target_repo

PROGRESS = {
    "garden:running",
    "garden:needs-human",
    "garden:pr-open",
    "garden:waiting",
    "garden:fixing",
    "garden:ci-pending",
    "garden:review-pending",
    "garden:criteria-pending",
    "garden:pr-ready",
}


def _done(out: str = "", code: int = 0, err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["gh"], code, out, err)


class _GitHub:
    """Open Issues and PRs with their labels, comments and label times."""

    def __init__(self) -> None:
        self.labels: dict[int, set[str]] = {}
        self.comments: dict[int, list[str]] = {}
        self.labeled_at: dict[int, float] = {}
        self.linked: set[int] = set()
        self.fail_edits = False
        self.fail_views = False

    def issue(self, number: int, *labels: str) -> None:
        self.labels[number] = set(labels)
        self.comments.setdefault(number, [])

    def shown(self, number: int) -> set[str]:
        return self.labels[number] & PROGRESS

    def claim(self, number: int, *, hub: str = "cloud-hub", status: str = "active", ts: int, **kw):
        self.comments[number].append(
            report.render_claim_marker(
                hub_id=hub, issue_number=number, status=status, ts=ts, runner_id="cloud-ci", **kw
            )
        )

    def fetch_labeled(self, _target, *, ready_label):
        items = [
            {
                "number": number,
                "state": "OPEN",
                "title": "t",
                "body": "",
                "labels": [{"name": name} for name in sorted(labels)],
            }
            for number, labels in self.labels.items()
            if ready_label in labels
        ]
        return items, True, None

    def run(self, args, **_kwargs):
        if args[:2] == ["label", "create"]:
            return _done()
        number = int(args[2])
        if args[:2] == ["issue", "view"]:
            if self.fail_views:
                return _done(code=1, err="HTTP 500")
            payload = {
                "labels": [{"name": name} for name in self.labels[number]],
                "comments": [
                    {
                        "author": {"login": "owner", "__typename": "User"},
                        "authorAssociation": "OWNER",
                        "body": body,
                    }
                    for body in self.comments[number]
                ],
            }
            return _done(json.dumps(payload))
        if args[:2] == ["issue", "comment"]:
            self.comments[number].append(args[args.index("--body") + 1])
            return _done()
        if self.fail_edits:
            return _done(code=1, err="HTTP 502")
        for flag, value in zip(args, args[1:]):
            if flag == "--add-label":
                self.labels[number].add(value)
            elif flag == "--remove-label":
                self.labels[number].discard(value)
        return _done()


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        repo = init_target_repo(self.root / "app", remote="https://github.com/org/app.git")
        (repo / "README.md").write_text("a\n", encoding="utf-8")
        commit_all(repo, "init")
        self.catalog = self.root / "hub" / "garden.toml"
        self.catalog.parent.mkdir()
        self.write_catalog()
        self.gh = _GitHub()

    def write_catalog(self, extra: str = "") -> None:
        if 'mode = "on"' in extra:
            state = json.dumps(str(self.root / "state"))
            extra += f'[worker.state]\nbackend = "directory"\npath = {state}\n\n'
        self.catalog.write_text(
            f'[hub]\nid = "cloud-hub"\n\n{extra}'
            '[repositories.app]\nmode = "in_repo"\npath = "app"\ndescription = "App"\n'
            'check = ["true"]\nremote = "https://github.com/org/app.git"\n',
            encoding="utf-8",
        )

    def publish(self, result: dict | None = None, *extra: str) -> str:
        args = build_parser().parse_args(
            ["--catalog", str(self.catalog), "--workspace", str(self.root), "worker", "--once"]
            + ["--lock-file", str(self.root / "worker.lock"), *extra]
        )
        err = io.StringIO()
        with (
            patch("garden.control.worker._fetch_ready_issues", side_effect=self.gh.fetch_labeled),
            patch(
                "garden.control.worker._fetch_open_linked_issue_numbers",
                side_effect=lambda _t: (set(self.gh.linked), True, None),
            ),
            patch("garden.control.worker._fetch_authenticated_gh_login", return_value="owner"),
            patch(
                "garden.control.worker._fetch_ready_label_timestamp",
                side_effect=lambda _t, n, **_k: self.gh.labeled_at.get(n),
            ),
            patch("garden.control.worker._run_gh", side_effect=self.gh.run),
            patch("garden.control.pr_watch._run_gh", side_effect=self.gh.run),
            contextlib.redirect_stderr(err),
        ):
            cli._publish_progress_labels(args, self.catalog, result or {})
        return err.getvalue()

    def report_side(self, function, *args, **kwargs):
        """The `report` helpers call `gh` through `subprocess.run`."""
        with patch(
            "garden.control.report.subprocess.run",
            side_effect=lambda cmd, **_k: self.gh.run(cmd[1:]),
        ):
            return function(*args, **kwargs)


def _waiting(issue: int, *reasons: str) -> dict:
    return {"schedule": {"waiting": [{"repo": "app", "issue": issue, "reasons": list(reasons)}]}}


class IssueLabelTests(_Case):
    def test_waits_for_the_earlier_pr_then_runs_then_needs_a_person(self) -> None:
        """#178 is waiting for its merge; #179 goes waiting, queued, running, needs-human."""
        self.write_catalog('[worker.schedule]\nmode = "on"\n\n')
        self.gh.issue(178, "garden:ready")
        self.gh.linked = {178}
        self.gh.issue(179, "garden:ready")
        plan = _waiting(179, "waiting_merge:#180")

        self.publish(plan)
        self.assertEqual(self.gh.shown(178), {"garden:pr-open"})
        self.assertEqual(self.gh.shown(179), {"garden:waiting"})
        self.publish(plan)
        self.assertEqual(len(self.gh.comments[179]), 1, "one comment for one wait")
        self.assertIn("waiting_merge:#180", self.gh.comments[179][0])

        self.gh.linked = set()
        self.publish({"schedule": {"waiting": []}})
        self.assertEqual(self.gh.shown(179), set())
        self.assertIn("garden:ready", self.gh.labels[179])

        self.gh.labels[179].add("garden:waiting")
        self.report_side(report.mark_github_running, 179)
        self.assertEqual(self.gh.shown(179), {"garden:running"})

        self.gh.labels[179] = {"garden:ready", "garden:needs-human", "garden:waiting"}
        self.publish({"schedule": {"waiting": []}})
        self.assertEqual(self.gh.shown(179), {"garden:needs-human"})

    def test_woken_issue_waiting_only_for_a_plan_shows_ready_alone(self) -> None:
        """#181: the wake arrived and nothing but the plan is missing."""
        self.gh.issue(181, "garden:ready")
        self.publish()
        self.assertEqual(self.gh.labels[181], {"garden:ready"})
        self.assertEqual(self.gh.comments[181], [])

    def test_run_limit_is_queueing_and_a_failed_plan_keeps_what_is_shown(self) -> None:
        self.write_catalog('[worker.schedule]\nmode = "on"\n\n')
        self.gh.issue(1, "garden:ready")
        self.gh.issue(2, "garden:ready", "garden:waiting")
        self.publish({"schedule": {"error": "schedule_inputs_failed"}})
        self.assertEqual(self.gh.shown(2), {"garden:waiting"})
        self.publish(_waiting(1, "run_limit"))
        self.assertEqual(self.gh.shown(1), set())
        self.assertEqual(self.gh.shown(2), set())

    def test_leftover_of_a_dead_worker_is_removed_only_with_proof(self) -> None:
        now = int(time.time())
        old = now - 20_000
        for number in (1, 2, 3, 4, 5):
            self.gh.issue(number, "garden:ready", "garden:running")
            self.gh.labeled_at[number] = old + 10
        self.gh.claim(1, ts=old, expires=old + 12_000)  # died: the claim ran out
        self.gh.claim(2, ts=now - 60, expires=now + 600)  # still working
        self.gh.claim(3, hub="other-hub", ts=old, expires=old + 12_000)  # not ours
        # 4 has no claim at all: a person or `garden work` put the label on.
        self.gh.claim(5, ts=old, expires=old + 12_000)
        self.gh.labeled_at[5] = now - 5  # put on again after our claim was over

        self.publish()

        self.assertEqual(self.gh.shown(1), set())
        for number in (2, 3, 4, 5):
            with self.subTest(number=number):
                self.assertEqual(self.gh.shown(number), {"garden:running"})

    def test_a_claimed_issue_is_left_to_its_worker(self) -> None:
        now = int(time.time())
        self.gh.issue(1, "garden:ready", "garden:waiting")
        self.gh.claim(1, hub="other-hub", ts=now, expires=now + 600)
        self.publish()
        self.assertEqual(self.gh.shown(1), {"garden:waiting"})

    def test_stale_pr_open_goes_without_granting_ready(self) -> None:
        self.gh.issue(1, "garden:pr-open")  # the PR was closed without a merge
        self.publish()
        self.assertEqual(self.gh.labels[1], set())

    def test_failed_update_converges_on_the_next_run_and_never_fails_the_worker(self) -> None:
        self.gh.issue(1, "garden:ready")
        self.gh.linked = {1}
        self.gh.fail_edits = True
        self.assertIn("HTTP 502", self.publish())
        self.assertEqual(self.gh.shown(1), set())
        self.gh.fail_edits = False
        self.publish()
        self.assertEqual(self.gh.shown(1), {"garden:pr-open"})

        self.gh.labels[1] = {"garden:ready", "garden:waiting"}
        self.gh.linked = set()
        self.gh.fail_views = True
        self.publish()
        self.assertEqual(self.gh.shown(1), {"garden:waiting"}, "unread comments: no change")

    def test_dry_run_and_lanes_write_nothing(self) -> None:
        self.gh.issue(1, "garden:pr-open")
        self.publish(None, "--dry-run")
        self.publish(None, "--lane", "app-1", "--plan-id", "p")
        self.assertEqual(self.gh.shown(1), {"garden:pr-open"})

    def test_the_worker_command_publishes_after_its_run(self) -> None:
        self.gh.issue(1, "garden:ready")
        self.gh.linked = {1}
        ran = {"status": "idle", "targets_checked": ["app"], "exit_code": 0}
        with (
            patch("garden.cli.run_worker", return_value=ran),
            patch("garden.control.worker._fetch_ready_issues", side_effect=self.gh.fetch_labeled),
            patch(
                "garden.control.worker._fetch_open_linked_issue_numbers",
                return_value=({1}, True, None),
            ),
            patch("garden.control.worker._fetch_authenticated_gh_login", return_value="owner"),
            patch("garden.control.worker._run_gh", side_effect=self.gh.run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main(
                [
                    "--catalog",
                    str(self.catalog),
                    "--workspace",
                    str(self.root),
                    "worker",
                    "--once",
                    "--lock-file",
                    str(self.root / "worker.lock"),
                ]
            )
        self.assertEqual((code, self.gh.shown(1)), (0, {"garden:pr-open"}))

    def poll_twice(self) -> list[set[str]]:
        """Labels of #1 at each poll of a resident worker. Its claim expires during the first."""
        now = int(time.time())
        self.gh.issue(1, "garden:ready", "garden:running")
        self.gh.labeled_at[1] = now - 50
        self.gh.claim(1, ts=now - 60, expires=now + 600)
        polls: list[set[str]] = []

        def cycle(*_args, **_kwargs):
            polls.append(self.gh.shown(1))
            self.gh.comments[1].clear()
            self.gh.claim(1, ts=now - 60, expires=now - 1)
            if len(polls) == 2:
                signal.raise_signal(signal.SIGTERM)
            return {"status": "idle", "targets_checked": ["app"], "skipped_targets": []}

        argv = ["--catalog", str(self.catalog), "--workspace", str(self.root), "worker"]
        argv += ["--lock-file", str(self.root / "worker.lock"), "--interval", "1"]
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch("garden.control.worker.LABEL_REFRESH_SEC", 0),
                patch("garden.control.worker.poll_worker_once", side_effect=cycle),
                patch("garden.control.worker._sleep_until_stop"),
                patch(
                    "garden.control.worker._fetch_ready_issues", side_effect=self.gh.fetch_labeled
                ),
                patch(
                    "garden.control.worker._fetch_open_linked_issue_numbers",
                    return_value=(set(), True, None),
                ),
                patch("garden.control.worker._fetch_authenticated_gh_login", return_value="owner"),
                patch(
                    "garden.control.worker._fetch_ready_label_timestamp",
                    side_effect=lambda _t, n, **_k: self.gh.labeled_at.get(n),
                ),
                patch("garden.control.worker._run_gh", side_effect=self.gh.run),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                stack.enter_context(patcher)
            cli.main(argv)
        return polls

    def test_a_resident_worker_recovers_a_leftover_whose_claim_expires_while_it_runs(self) -> None:
        self.assertEqual(self.poll_twice(), [{"garden:running"}, set()])

    def test_a_launch_that_outlives_its_claim_keeps_running(self) -> None:
        self.write_catalog('[worker.schedule]\nmode = "on"\nmax_parallel_per_garden = 2\n\n')
        pool = MagicMock(running={"app#1": None})
        pool.wait.side_effect = lambda *timeout: None if timeout else pool.running.clear()
        with patch("garden.control.worker.LaunchPool") as make_pool:
            make_pool.return_value = pool
            polls = self.poll_twice()
        self.assertEqual(polls[:2], [{"garden:running"}, {"garden:running"}])

    def test_running_warns_when_the_wait_labels_cannot_be_read(self) -> None:
        self.gh.issue(1, "garden:ready", "garden:waiting")
        self.gh.fail_views = True
        marked = self.report_side(report.mark_github_running, 1)
        self.assertEqual(marked["added_labels"], ["garden:running"])
        self.assertEqual(marked["label_warning"], "could not read labels")

    def test_pr_handover_replaces_running_and_keeps_a_human_stop(self) -> None:
        self.gh.issue(1, "garden:ready", "garden:running", "garden:waiting")
        self.report_side(report.mark_github_pr_open, 1)
        self.assertEqual(self.gh.shown(1), {"garden:pr-open"})
        self.gh.issue(2, "garden:running", "garden:needs-human")
        self.report_side(report.mark_github_pr_open, 2)
        self.assertEqual(self.gh.shown(2), {"garden:needs-human"})


class PrLabelTests(_Case):
    def test_planning_labels_the_waiting_prs_that_get_no_lane(self) -> None:
        self.gh.issue(7, "garden:fixing")  # left by a worker that died during a fix
        skipped = {"repo": "app", "pr_number": 7, "reason": "pr_waiting:pending_checks:2"}
        self.publish({"pr_care": {"skipped": [skipped]}}, "--plan")
        self.assertEqual(self.gh.shown(7), {"garden:ci-pending"})
        skipped["reason"] = "pr_waiting:review_in_progress"
        self.publish({"pr_care": {"skipped": [skipped]}}, "--plan")
        self.assertEqual(self.gh.shown(7), {"garden:review-pending"})

    def test_priority_when_several_states_hold(self) -> None:
        self.assertEqual(
            report.pr_wait_label(["awaiting_review", "pending_checks:1", "awaiting_prior_pr:#1:a"]),
            "garden:ci-pending",
        )
        self.assertEqual(
            report.pr_wait_label(["awaiting_prior_pr:#1:a", "review_in_progress"]),
            "garden:review-pending",
        )
        self.assertEqual(report.pr_wait_label(["awaiting_prior_pr:#1:a"]), "garden:waiting")
        self.assertIsNone(report.pr_wait_label(["usage_limit"]))

    def test_needs_human_outranks_and_pr_ready_outlasts_passing_waits(self) -> None:
        change = report.pr_label_change
        self.assertEqual(
            change({"garden:needs-human", "garden:fixing"}, "garden:ci-pending"),
            ([], ["garden:fixing"]),
        )
        self.assertEqual(change({"garden:pr-ready"}, "garden:ci-pending"), ([], []))
        self.assertEqual(
            change({"garden:pr-ready", "garden:running"}, "garden:fixing"),
            (["garden:fixing"], ["garden:pr-ready"]),
        )


if __name__ == "__main__":
    unittest.main()
