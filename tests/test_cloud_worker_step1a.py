"""Regression tests for MVP-11 Step 1a: [worker] config, extended claim markers, stateless backoff, and cloud trust."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import garden.control.worker as worker
from garden.core.definition import DefinitionError
from garden.control.hub import (
    DEFAULT_CLAIM_TTL_MARGIN_SEC,
    DEFAULT_WORKER_CLAIM_TTL_SEC,
    init_hub,
    read_worker_config,
)
from garden.control.report import (
    filter_trusted_claim_comments,
    find_earlier_foreign_active_claim,
    find_foreign_active_claim,
    find_latest_claim_failure_backoff,
    parse_claim_markers,
    render_claim_marker,
)
from tests.helpers import commit_all, init_target_repo, run_cli


def _issue(num: int, *, created: str = "2026-12-01T00:00:00Z") -> dict:
    return {
        "number": num,
        "title": f"Issue {num}",
        "url": f"https://github.com/s-hiraoku/app/issues/{num}",
        "state": "OPEN",
        "createdAt": created,
        "labels": [{"name": "garden:ready"}],
    }


class TestWorkerConfigParsing(unittest.TestCase):
    def test_read_worker_config_full_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "garden.toml"
            cat.write_text(
                """
[hub]
id = "personal-hub"

[worker]
runner_id = "cloud-ci"
max_runtime_sec = 3600
claim_ttl_sec = 4500
max_issues_per_run = 2
max_prs_per_run = 5
daily_cost_usd = 10.5
daily_max_runs = 20
trusted_reviewers = ["Alice", "alice", "Bob"]
trusted_bots = ["Other-Hub-Bot[bot]"]
care_pr_authors = ["Alice"]

[worker.state]
backend = "git_branch"
repository = "owner/private-garden-state"
branch = "garden-state"
""",
                encoding="utf-8",
            )
            cfg = read_worker_config(cat)
            self.assertTrue(cfg.declared)
            self.assertEqual(cfg.runner_id, "cloud-ci")
            self.assertEqual(cfg.max_runtime_sec, 3600)
            self.assertEqual(cfg.claim_ttl_sec, 4500)
            self.assertEqual(cfg.effective_claim_ttl_sec, 4500)
            self.assertEqual(cfg.max_issues_per_run, 2)
            self.assertEqual(cfg.max_prs_per_run, 5)
            self.assertEqual(cfg.daily_cost_usd, 10.5)
            self.assertEqual(cfg.daily_max_runs, 20)
            self.assertEqual(cfg.trusted_reviewers, ("alice", "bob"))
            self.assertEqual(cfg.care_pr_authors, ("alice",))
            self.assertEqual(cfg.trusted_bots, ("other-hub-bot[bot]",))
            assert cfg.state is not None
            self.assertEqual(cfg.state.backend, "git_branch")
            self.assertEqual(cfg.state.repository, "owner/private-garden-state")
            self.assertEqual(cfg.state.branch, "garden-state")

            # Omitting claim_ttl_sec derives max_runtime_sec + margin; omitting both uses 7200
            cat.write_text("[worker]\nmax_runtime_sec = 1800\n", encoding="utf-8")
            cfg2 = read_worker_config(cat)
            self.assertEqual(cfg2.effective_claim_ttl_sec, 1800 + DEFAULT_CLAIM_TTL_MARGIN_SEC)

            cat.write_text("[repositories]\n", encoding="utf-8")
            cfg3 = read_worker_config(cat)
            self.assertFalse(cfg3.declared)
            self.assertEqual(cfg3.effective_claim_ttl_sec, DEFAULT_WORKER_CLAIM_TTL_SEC)

    def test_read_worker_config_state_directory_and_command_backends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "garden.toml"
            cat.write_text(
                '[worker.state]\nbackend = "directory"\npath = "/var/lib/garden/state"\n',
                encoding="utf-8",
            )
            cfg_dir = read_worker_config(cat)
            assert cfg_dir.state is not None
            self.assertEqual(cfg_dir.state.backend, "directory")
            self.assertEqual(cfg_dir.state.path, "/var/lib/garden/state")

            cat.write_text(
                '[worker.state]\nbackend = "command"\nread_command = ["state-cli", "get"]\nwrite_command = ["state-cli", "put"]\n',
                encoding="utf-8",
            )
            cfg_cmd = read_worker_config(cat)
            assert cfg_cmd.state is not None
            self.assertEqual(cfg_cmd.state.backend, "command")
            self.assertEqual(cfg_cmd.state.read_command, ("state-cli", "get"))
            self.assertEqual(cfg_cmd.state.write_command, ("state-cli", "put"))

    def test_read_worker_config_rejects_invalid_values(self) -> None:
        invalid_cases = [
            '[worker]\nunknown_key = 1\n',
            '[worker]\nrunner_id = "BAD RUNNER!"\n',
            '[worker]\nhub_id = "BAD HUB!"\n',
            '[worker]\nmax_runtime_sec = 3600\nclaim_ttl_sec = 1800\n',
            '[worker]\nmax_issues_per_run = 0\n',
            '[worker]\nmax_prs_per_run = true\n',
            '[worker]\ndaily_cost_usd = -1.0\n',
            '[worker]\ndaily_cost_usd = 0\n',
            '[worker]\ndaily_max_runs = 0\n',
            '[worker]\ntrusted_reviewers = "alice"\n',
            '[worker.state]\nbackend = "s3"\n',
            '[worker.state]\nbackend = "git_branch"\nrepository = "o/r"\n',
            '[worker.state]\nbackend = "git_branch"\nrepository = "o/r"\nbranch = "--evil"\n',
            '[worker.state]\nbackend = "directory"\n',
            '[worker.state]\nbackend = "command"\nread_command = []\nwrite_command = ["put"]\n',
            '[worker.state]\nbackend = "directory"\npath = "/x"\nextra = 1\n',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "garden.toml"
            for toml_text in invalid_cases:
                cat.write_text(toml_text, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"expected ValueError for:\n{toml_text}"):
                    read_worker_config(cat)

    def test_runner_id_precedence_cli_over_env_over_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "garden.toml"
            cat.write_text('[worker]\nrunner_id = "from-config"\n', encoding="utf-8")
            cfg = read_worker_config(cat)

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GARDEN_RUNNER_ID", None)
                self.assertEqual(worker.resolve_runner_id(None, cfg), "from-config")
                self.assertEqual(worker.resolve_runner_id("from-cli", cfg), "from-cli")

            with patch.dict(os.environ, {"GARDEN_RUNNER_ID": "from-env"}, clear=False):
                self.assertEqual(worker.resolve_runner_id(None, cfg), "from-env")
                self.assertEqual(worker.resolve_runner_id("from-cli", cfg), "from-cli")


class TestClaimMarkerExtensions(unittest.TestCase):
    def test_render_and_parse_extended_and_legacy_markers(self) -> None:
        legacy = render_claim_marker(hub_id="hub-a", issue_number=12, status="active", ts=1000)
        self.assertEqual(
            legacy,
            "<!-- garden:claim v1 hub=hub-a issue=12 status=active ts=1000 -->",
        )

        active = render_claim_marker(
            hub_id="hub-a",
            runner_id="cloud-ci",
            issue_number=12,
            status="active",
            ts=1000,
            expires=5500,
        )
        self.assertEqual(
            active,
            "<!-- garden:claim v1 hub=hub-a runner=cloud-ci issue=12 status=active ts=1000 expires=5500 -->",
        )
        self.assertEqual(
            parse_claim_markers(active),
            [
                {
                    "hub": "hub-a",
                    "runner": "cloud-ci",
                    "issue": "12",
                    "status": "active",
                    "ts": "1000",
                    "expires": "5500",
                }
            ],
        )

        failed = render_claim_marker(
            hub_id="hub-a",
            runner_id="cloud-ci",
            issue_number=12,
            status="released",
            outcome="failed",
            failures=2,
            retry_after=2800,
            ts=1000,
        )
        self.assertEqual(
            failed,
            "<!-- garden:claim v1 hub=hub-a runner=cloud-ci issue=12 status=released outcome=failed failures=2 retry_after=2800 ts=1000 -->",
        )

        succeeded = render_claim_marker(
            hub_id="hub-a",
            runner_id="cloud-ci",
            issue_number=12,
            status="released",
            outcome="succeeded",
            ts=3000,
        )
        self.assertEqual(
            succeeded,
            "<!-- garden:claim v1 hub=hub-a runner=cloud-ci issue=12 status=released outcome=succeeded ts=3000 -->",
        )

        # Validation failures
        with self.assertRaises(ValueError):
            render_claim_marker(hub_id="hub-a", issue_number=1, status="released", ts=100, expires=200)
        with self.assertRaises(ValueError):
            render_claim_marker(hub_id="hub-a", issue_number=1, status="active", ts=100, outcome="failed")
        with self.assertRaises(ValueError):
            render_claim_marker(hub_id="hub-a", issue_number=1, status="active", ts=100, expires=50)
        with self.assertRaises(ValueError):
            render_claim_marker(hub_id="hub-a", issue_number=1, status="released", outcome="succeeded", failures=1, ts=100)

    def test_same_hub_different_runner_yields_and_expires_allows_takeover(self) -> None:
        c_cloud = render_claim_marker(
            hub_id="personal-hub",
            runner_id="cloud-ci",
            issue_number=5,
            status="active",
            ts=1000,
            expires=2000,
        )
        # Same hub_id + different runner_id -> yields!
        self.assertEqual(
            find_foreign_active_claim(
                [c_cloud],
                own_hub_id="personal-hub",
                own_runner_id="laptop",
                now=1500,
            ),
            "personal-hub/cloud-ci",
        )
        # Upgraded local worker (no runner_id) also yields to cloud-ci on same hub_id
        self.assertEqual(
            find_foreign_active_claim(
                [c_cloud],
                own_hub_id="personal-hub",
                own_runner_id=None,
                now=1500,
            ),
            "personal-hub/cloud-ci",
        )
        # Same hub_id + same runner_id -> own claim, does not block
        self.assertIsNone(
            find_foreign_active_claim(
                [c_cloud],
                own_hub_id="personal-hub",
                own_runner_id="cloud-ci",
                now=1500,
            )
        )
        # Once `expires` is reached, takeover is allowed (even though < 7200s default TTL)
        self.assertIsNone(
            find_foreign_active_claim(
                [c_cloud],
                own_hub_id="personal-hub",
                own_runner_id="laptop",
                now=2000,
                ttl_sec=7200,
            )
        )
        # Releasing a DIFFERENT runner on the same hub does NOT clear cloud-ci's active claim
        c_laptop_release = render_claim_marker(
            hub_id="personal-hub",
            runner_id="laptop",
            issue_number=5,
            status="released",
            ts=1501,
        )
        self.assertEqual(
            find_foreign_active_claim(
                [c_cloud, c_laptop_release],
                own_hub_id="personal-hub",
                own_runner_id="laptop",
                now=1600,
            ),
            "personal-hub/cloud-ci",
        )

        # Race arbitration between two runners on the same hub_id
        c_laptop = render_claim_marker(
            hub_id="personal-hub",
            runner_id="laptop",
            issue_number=5,
            status="active",
            ts=1001,
            expires=2001,
        )
        self.assertEqual(
            find_earlier_foreign_active_claim(
                [c_cloud, c_laptop],
                own_hub_id="personal-hub",
                own_runner_id="laptop",
                own_ts=1001,
                now=1005,
            ),
            "personal-hub/cloud-ci",
        )
        self.assertIsNone(
            find_earlier_foreign_active_claim(
                [c_cloud, c_laptop],
                own_hub_id="personal-hub",
                own_runner_id="cloud-ci",
                own_ts=1000,
                now=1005,
            )
        )

    def test_find_latest_claim_failure_backoff_tracks_failures_and_resets_on_success(self) -> None:
        fail1 = render_claim_marker(
            hub_id="hub-a",
            runner_id="cloud-ci",
            issue_number=9,
            status="released",
            outcome="failed",
            failures=1,
            retry_after=1900,
            ts=1000,
        )
        neutral_release = render_claim_marker(
            hub_id="hub-a",
            runner_id="laptop",
            issue_number=9,
            status="released",
            ts=1100,
        )
        other_hub_success = render_claim_marker(
            hub_id="hub-b",
            runner_id="cloud-ci",
            issue_number=9,
            status="released",
            outcome="succeeded",
            ts=1200,
        )
        self.assertEqual(
            find_latest_claim_failure_backoff(
                [fail1, neutral_release, other_hub_success], hub_id="hub-a"
            ),
            {"failures": 1, "retry_after": 1900, "ts": 1000},
        )
        success_a = render_claim_marker(
            hub_id="hub-a",
            runner_id="cloud-ci",
            issue_number=9,
            status="released",
            outcome="succeeded",
            ts=2000,
        )
        self.assertIsNone(
            find_latest_claim_failure_backoff(
                [fail1, neutral_release, success_a], hub_id="hub-a"
            )
        )


class TestStatelessFailureBackoffAndRelabel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = init_target_repo(
            Path(self._tmp.name) / "app", remote="https://github.com/s-hiraoku/app.git"
        )
        self.target = worker.WorkerTarget(
            repo_id="app",
            root=self.repo,
            repo_identity="github.com/s-hiraoku/app",
            gh_repo="s-hiraoku/app",
            hub_id="personal-hub",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stateless_claim_backoff_exponential_and_relabel_clear(self) -> None:
        comments: list[dict] = []
        now = [1000.0]
        labeled_at = [500.0]  # initially labeled before any failure
        fail_work = [True]
        executed: list[int] = []

        def fake_claim(num, *, hub_id, status="active", ts=None, runner_id=None, expires=None, outcome=None, failures=None, retry_after=None, **kwargs):
            stamp = int(now[0]) if ts is None else int(ts)
            marker = render_claim_marker(
                hub_id=hub_id,
                runner_id=runner_id,
                issue_number=num,
                status=status,
                ts=stamp,
                expires=expires,
                outcome=outcome,
                failures=failures,
                retry_after=retry_after,
            )
            # Posted by our GitHub App (authorAssociation=NONE, GraphQL bot login without [bot])
            comments.append(
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": marker,
                }
            )
            return f"https://github.com/s-hiraoku/app/issues/{num}#c{len(comments)}", stamp

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            if args[:2] == ["issue", "view"]:
                payload = {
                    "state": "OPEN",
                    "labels": [{"name": "garden:ready"}],
                    "comments": list(comments),
                }
                return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(payload), "")
            if "/events" in args[1]:
                from datetime import datetime, timezone

                iso = datetime.fromtimestamp(labeled_at[0], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                events = [
                    [
                        {
                            "event": "labeled",
                            "label": {"name": "garden:ready"},
                            "actor": {"login": "s-hiraoku", "type": "User"},
                            "created_at": iso,
                        }
                    ]
                ]
                return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(events), "")
            raise AssertionError(f"unexpected gh call: {args}")

        def fake_work(root, *, issue_number, **kwargs):
            executed.append(issue_number)
            if fail_work[0]:
                raise DefinitionError("transient failure")
            return {"verdict": "SATISFIED", "pr_number": 77, "pr_url": "u", "exit_code": 0}

        def run_ephemeral_cycle():
            # Every call passes a fresh empty `failure_state={}` simulating a brand-new cloud runner!
            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(10)], True, None)),
                patch("garden.control.worker._run_gh", side_effect=fake_run_gh),
                patch("garden.control.worker._fetch_user_repo_permission", return_value="admin"),
                patch("garden.control.worker.post_github_claim_marker", side_effect=fake_claim),
                patch("garden.control.worker.work_issue", side_effect=fake_work),
                patch("garden.control.worker._remove_ready_label", return_value=None),
            ):
                return worker.poll_worker_once(
                    [self.target],
                    failure_state={},
                    failure_retry_sec=900,
                    clock=lambda: now[0],
                    runner_id="cloud-ci",
                    claim_ttl_sec=4500,
                    claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                )

        # 1. First failure at t=1000 -> writes failures=1, retry_after=1900, active had expires=5500
        res1 = run_ephemeral_cycle()
        self.assertEqual(executed, [10])
        self.assertEqual(res1["exit_code"], 1)
        active_parsed = parse_claim_markers(comments[0]["body"])[0]
        self.assertEqual(active_parsed["runner"], "cloud-ci")
        self.assertEqual(active_parsed["expires"], "5500")
        rel1 = parse_claim_markers(comments[1]["body"])[0]
        self.assertEqual(rel1["outcome"], "failed")
        self.assertEqual(rel1["failures"], "1")
        self.assertEqual(rel1["retry_after"], "1900")
        self.assertEqual(rel1["ts"], "1000")

        # 2. Fresh runner at t=1500 (< 1900, relabeled_at=500 <= 1000) -> deferred!
        now[0] = 1500.0
        res2 = run_ephemeral_cycle()
        self.assertEqual(executed, [10])
        self.assertEqual(res2["status"], "idle")
        self.assertTrue(
            any(s["number"] == 10 and s["reason"].startswith("deferred_after_failures:1") for s in res2["skipped_issues"])
        )

        # 3. Fresh runner at t=2000 (>= 1900) -> retries & fails again -> exponential failures=2 (1800s)
        now[0] = 2000.0
        run_ephemeral_cycle()
        self.assertEqual(executed, [10, 10])
        rel2 = parse_claim_markers(comments[-1]["body"])[0]
        self.assertEqual(rel2["failures"], "2")
        self.assertEqual(rel2["retry_after"], "3800")
        self.assertEqual(rel2["ts"], "2000")

        # 4. At t=2100 (< 3800), relabel at exact failure ts (2000) does NOT clear backoff
        now[0] = 2100.0
        labeled_at[0] = 2000.0
        res4 = run_ephemeral_cycle()
        self.assertEqual(executed, [10, 10])
        self.assertTrue(
            any(s["number"] == 10 and s["reason"].startswith("deferred_after_failures:2") for s in res4["skipped_issues"])
        )

        # 5. Human re-applies garden:ready at t=2150 (> failure ts 2000) -> clears backoff IMMEDIATELY at t=2200!
        labeled_at[0] = 2150.0
        now[0] = 2200.0
        run_ephemeral_cycle()
        self.assertEqual(executed, [10, 10, 10])
        # Failure count was reset by relabel, so this failure writes failures=1 (not 3)!
        rel3 = parse_claim_markers(comments[-1]["body"])[0]
        self.assertEqual(rel3["failures"], "1")
        self.assertEqual(rel3["retry_after"], "3100")

        # 6. After retry_after passes and run succeeds -> outcome=succeeded resets backoff
        now[0] = 3200.0
        fail_work[0] = False
        res6 = run_ephemeral_cycle()
        self.assertEqual(res6["exit_code"], 0)
        rel_ok = parse_claim_markers(comments[-1]["body"])[0]
        self.assertEqual(rel_ok["outcome"], "succeeded")
        self.assertIsNone(
            find_latest_claim_failure_backoff(
                [c["body"] for c in comments], hub_id="personal-hub"
            )
        )

    def test_local_failure_backoff_also_clears_on_ready_relabel(self) -> None:
        local_target = worker.WorkerTarget(
            repo_id="app",
            root=self.repo,
            repo_identity="github.com/s-hiraoku/app",
            gh_repo="s-hiraoku/app",
            hub_id=None,
        )
        key = worker._failure_key(local_target, 33)
        failure_state = {key: {"failures": 2.0, "retry_at": 5000.0, "ts": 1000.0}}
        executed: list[int] = []

        def run_with_relabel(lbl_ts: float):
            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(33)], True, None)),
                patch("garden.control.worker._fetch_ready_label_timestamp", return_value=lbl_ts),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
                patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
                patch(
                    "garden.control.worker.work_issue",
                    side_effect=lambda root, *, issue_number, **kw: executed.append(issue_number)
                    or {"verdict": "SATISFIED", "pr_number": 1, "exit_code": 0},
                ),
                patch("garden.control.worker._remove_ready_label", return_value=None),
            ):
                return worker.poll_worker_once(
                    [local_target],
                    failure_state=failure_state,
                    clock=lambda: 1500.0,
                )

        # Before failure ts -> stays deferred
        res_deferred = run_with_relabel(900.0)
        self.assertEqual(executed, [])
        self.assertTrue(
            any(s["number"] == 33 and s["reason"].startswith("deferred_after_failures:2") for s in res_deferred["skipped_issues"])
        )
        # After failure ts -> clears local backoff immediately and executes
        res_cleared = run_with_relabel(1200.0)
        self.assertEqual(executed, [33])
        self.assertEqual(res_cleared["exit_code"], 0)
        self.assertNotIn(key, failure_state)

    def test_forged_backoff_comment_from_untrusted_user_is_ignored(self) -> None:
        forged_marker = render_claim_marker(
            hub_id="personal-hub",
            runner_id="cloud-ci",
            issue_number=15,
            status="released",
            outcome="failed",
            failures=5,
            retry_after=9999999999,
            ts=1000,
        )
        raw_comments = [
            # Random outsider cannot forge backoff
            {"author": {"login": "outsider", "is_bot": False}, "authorAssociation": "NONE", "body": forged_marker},
            # Human whose username matches bot slug WITHOUT is_bot=True cannot impersonate app[bot]
            {"author": {"login": "garden-runner", "is_bot": False}, "authorAssociation": "NONE", "body": forged_marker},
        ]
        trusted = filter_trusted_claim_comments(
            raw_comments,
            trusted_bots=frozenset({"garden-runner[bot]"}),
        )
        self.assertEqual(trusted, [])


class TestCloudIdentityAndTrustRules(unittest.TestCase):
    def test_cloud_mode_auto_trusts_machine_login_for_claims_but_rejects_ready_label_and_cli_widening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            repo = init_target_repo(ws / "inrepo-app", remote="https://github.com/s-hiraoku/inrepo-app.git")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            commit_all(repo, "init")

            catalog = ws / "garden.toml"
            catalog.write_text(
                """
[worker]
hub_id = "inrepo-hub"
runner_id = "cloud-ci"
max_runtime_sec = 1800
max_issues_per_run = 2
trusted_reviewers = ["approved-reviewer"]
trusted_bots = ["peer-hub-bot[bot]"]

[repositories.inrepo-app]
mode = "in_repo"
path = "inrepo-app"
remote = "https://github.com/s-hiraoku/inrepo-app.git"
description = "In-repo target"
check = ["python3", "-c", "pass"]
""",
                encoding="utf-8",
            )

            # Machine identity is a dedicated User account ("garden-machine") to verify
            # even non-[bot] machine identities cannot authorize `garden:ready` in cloud mode!
            captured_poll_kwargs: dict = {}

            def fake_gh(args, *, cwd, gh_repo=None, timeout=30):
                if args[:2] == ["api", "graphql"]:
                    return subprocess.CompletedProcess(["gh"], 1, "", "403")
                if args[:2] == ["api", "user"]:
                    return subprocess.CompletedProcess(["gh"], 0, "garden-machine\n", "")
                raise AssertionError(f"unexpected gh call: {args}")

            def fake_poll(resolved_targets, **kwargs):
                captured_poll_kwargs["targets"] = resolved_targets
                captured_poll_kwargs.update(kwargs)
                return {"status": "idle", "processed": [], "exit_code": 0}

            with (
                patch("garden.control.worker._run_gh", side_effect=fake_gh),
                patch("garden.control.worker.poll_worker_once", side_effect=fake_poll),
            ):
                res = worker.run_worker(
                    catalog_path=catalog,
                    workspace=ws,
                    once=True,
                    lock_file=ws / "worker.lock",
                    # Attempt to widen trust via CLI args -> MUST be ignored in cloud mode (§8 #3)!
                    trusted_reviewers=frozenset({"cli-attacker"}),
                    trusted_bots=frozenset({"evil-cli-bot"}),
                )

            self.assertEqual(res["exit_code"], 0)
            # In-repo target receives explicit hub_id from [worker].hub_id
            self.assertEqual(captured_poll_kwargs["targets"][0].hub_id, "inrepo-hub")
            self.assertIsNone(captured_poll_kwargs["targets"][0].garden_dir)
            # max_issues picked up from [worker].max_issues_per_run
            self.assertEqual(captured_poll_kwargs["max_issues"], 2)
            # claim_ttl_sec derived from max_runtime_sec + margin
            self.assertEqual(
                captured_poll_kwargs["claim_ttl_sec"], 1800 + DEFAULT_CLAIM_TTL_MARGIN_SEC
            )
            # CLI widening rejected in cloud mode
            self.assertEqual(
                captured_poll_kwargs["trusted_reviewers"], frozenset({"approved-reviewer"})
            )
            self.assertNotIn("evil-cli-bot", captured_poll_kwargs["trusted_bots"])
            self.assertIn("peer-hub-bot[bot]", captured_poll_kwargs["trusted_bots"])
            # Own machine identity auto-added to claim_trusted_bots ONLY, and disallowed as ready labeler
            self.assertIn("garden-machine", captured_poll_kwargs["claim_trusted_bots"])
            self.assertNotIn("garden-machine", captured_poll_kwargs["trusted_reviewers"])
            self.assertEqual(
                captured_poll_kwargs["disallowed_ready_labelers"],
                frozenset({"garden-machine"}),
            )

            # Verify _verify_ready_label_authorized rejects BOTH [bot] app and machine User identity
            target = captured_poll_kwargs["targets"][0]
            for actor, expected_reason in (
                ({"login": "garden-app[bot]", "type": "Bot"}, "bot_ready_labeler_disallowed"),
                ({"login": "garden-machine", "type": "User"}, "machine_identity_ready_labeler_disallowed"),
            ):
                ev_payload = [[{"event": "labeled", "label": {"name": "garden:ready"}, "actor": actor}]]
                with patch(
                    "garden.control.worker._run_gh",
                    return_value=subprocess.CompletedProcess(["gh"], 0, json.dumps(ev_payload), ""),
                ):
                    ok, reason, is_err = worker._verify_ready_label_authorized(
                        target,
                        1,
                        ready_label="garden:ready",
                        trusted_reviewers=frozenset({"garden-machine", "garden-app[bot]"}),
                        permission_cache={},
                        disallowed_labelers=frozenset({"garden-machine", "garden-app[bot]"}),
                    )
                self.assertFalse(ok)
                self.assertFalse(is_err)
                self.assertEqual(reason, expected_reason)

    def test_cloud_mode_requires_hub_id_and_emits_claim_for_in_repo_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            repo = init_target_repo(ws / "app", remote="https://github.com/s-hiraoku/app.git")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            commit_all(repo, "init")

            # 1. CLI --runner-id without hub_id fails closed with exit code 2
            res_cli = run_cli("worker", "--target", str(repo), "--runner-id", "cloud-ci", "--once")
            self.assertEqual(res_cli.returncode, 2)
            self.assertIn("hub_id", res_cli.stderr)

            # 2. GARDEN_RUNNER_ID env without hub_id also fails closed
            cat_no_hub = ws / "no-hub.toml"
            cat_no_hub.write_text(
                """
[repositories.app]
path = "app"
remote = "https://github.com/s-hiraoku/app.git"
description = "App"
check = ["python3", "-c", "pass"]
""",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"GARDEN_RUNNER_ID": "cloud-ci"}, clear=False):
                with self.assertRaises(ValueError) as ctx:
                    worker.run_worker(
                        catalog_path=cat_no_hub,
                        workspace=ws,
                        once=True,
                        lock_file=ws / "nohub.lock",
                    )
            self.assertIn("hub_id", str(ctx.exception))

            # 3. With [hub].id declared, cloud worker emits claim markers even on in_repo target!
            cat_with_hub = ws / "hub.toml"
            cat_with_hub.write_text(
                """
[hub]
id = "inrepo-cloud-hub"

[repositories.app]
mode = "in_repo"
path = "app"
remote = "https://github.com/s-hiraoku/app.git"
description = "App"
check = ["python3", "-c", "pass"]
""",
                encoding="utf-8",
            )
            posted_claims: list[dict] = []

            def fake_claim(num, **kwargs):
                posted_claims.append({"issue": num, **kwargs})
                return "https://github.com/s-hiraoku/app/issues/1#c1", int(kwargs.get("ts") or 1000)

            with (
                patch("garden.control.worker._fetch_authenticated_gh_login", return_value="my-app[bot]"),
                patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(1)], True, None)),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner(admin)", False)),
                patch(
                    "garden.control.worker._run_gh",
                    return_value=subprocess.CompletedProcess(
                        ["gh"],
                        0,
                        json.dumps({"state": "OPEN", "labels": [{"name": "garden:ready"}], "comments": []}),
                        "",
                    ),
                ),
                patch("garden.control.worker.post_github_claim_marker", side_effect=fake_claim),
                patch(
                    "garden.control.worker.work_issue",
                    return_value={"verdict": "SATISFIED", "pr_number": 9, "pr_url": "u", "exit_code": 0},
                ),
                patch("garden.control.worker._remove_ready_label", return_value=None),
            ):
                res_ok = worker.run_worker(
                    catalog_path=cat_with_hub,
                    workspace=ws,
                    once=True,
                    lock_file=ws / "withhub.lock",
                    runner_id="cloud-ci",
                )

            self.assertEqual(res_ok["exit_code"], 0)
            self.assertEqual(res_ok["runner_id"], "cloud-ci")
            self.assertEqual(len(posted_claims), 2)
            self.assertEqual(posted_claims[0]["hub_id"], "inrepo-cloud-hub")
            self.assertEqual(posted_claims[0]["runner_id"], "cloud-ci")
            self.assertEqual(posted_claims[0]["status"], "active")
            self.assertIsNotNone(posted_claims[0]["expires"])
            self.assertEqual(posted_claims[1]["status"], "released")
            self.assertEqual(posted_claims[1]["runner_id"], "cloud-ci")
            self.assertEqual(posted_claims[1]["outcome"], "succeeded")


if __name__ == "__main__":
    unittest.main()
