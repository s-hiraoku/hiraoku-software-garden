import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.control.worker import (
    WorkerTarget,
    _acquire_worker_lock,
    _fetch_ready_issues,
    _verify_issue_still_eligible,
    _verify_ready_label_authorized,
    poll_worker_once,
    resolve_worker_targets,
    run_worker,
    select_candidate_issues,
)
from garden.core.definition import DefinitionError
from tests.helpers import commit_all, init_target_repo, run_cli


class WorkerSelectionAndTargetsTests(unittest.TestCase):
    def test_select_candidate_issues_prioritizes_and_skips_blocked_or_linked(self):
        raw = [
            {
                "number": 10,
                "title": "Regular older",
                "url": "https://github.com/o/r/issues/10",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}],
            },
            {
                "number": 11,
                "title": "Paused issue",
                "url": "https://github.com/o/r/issues/11",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:paused"}],
            },
            {
                "number": 12,
                "title": "Already running",
                "url": "https://github.com/o/r/issues/12",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:running"}],
            },
            {
                "number": 13,
                "title": "Needs human",
                "url": "https://github.com/o/r/issues/13",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:needs-human"}],
            },
            {
                "number": 14,
                "title": "Has open PR",
                "url": "https://github.com/o/r/issues/14",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}],
            },
            {
                "number": 15,
                "title": "Priority newer",
                "url": "https://github.com/o/r/issues/15",
                "state": "OPEN",
                "createdAt": "2026-11-10T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:priority"}],
            },
            {
                "number": 16,
                "title": "Regular newer",
                "url": "https://github.com/o/r/issues/16",
                "state": "OPEN",
                "createdAt": "2026-11-11T00:00:00Z",
                "labels": [{"name": "garden:ready"}],
            },
        ]
        eligible, skipped = select_candidate_issues(raw, open_pr_issue_numbers={14})
        self.assertEqual([c.number for c in eligible], [15, 10, 16])
        self.assertTrue(eligible[0].priority)
        self.assertEqual({s["number"] for s in skipped}, {11, 12, 13, 14})

    def test_resolve_worker_targets_verifies_catalog_remote_and_filters_repos(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            r1 = init_target_repo(ws / "app-a", remote="https://github.com/s-hiraoku/app-a.git")
            (r1 / "README.md").write_text("a\n", encoding="utf-8")
            commit_all(r1, "init a")

            r2 = init_target_repo(ws / "app-b", remote="https://github.com/other/wrong.git")
            (r2 / "README.md").write_text("b\n", encoding="utf-8")
            commit_all(r2, "init b")

            catalog = ws / "garden.toml"
            catalog.write_text(
                """[repositories.app-a]
path = "app-a"
remote = "https://github.com/s-hiraoku/app-a.git"
description = "App A"
check = ["python3", "-c", "pass"]

[repositories.app-b]
path = "app-b"
remote = "https://github.com/s-hiraoku/app-b.git"
description = "App B (mismatched checkout)"
check = ["python3", "-c", "pass"]
""",
                encoding="utf-8",
            )
            valid, skipped = resolve_worker_targets(catalog_path=catalog, workspace=ws)
            self.assertEqual([t.repo_id for t in valid], ["app-a"])
            self.assertEqual(valid[0].gh_repo, "github.com/s-hiraoku/app-a")
            self.assertEqual(len(skipped), 1)
            self.assertIn("origin mismatch", skipped[0]["reason"])

            with self.assertRaises(ValueError):
                resolve_worker_targets(catalog_path=catalog, workspace=ws, repo_ids=["missing"])


class WorkerExecutionAndLockTests(unittest.TestCase):
    def test_verify_ready_label_authorized_rejects_bots_and_triage_and_allows_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "app", remote="https://github.com/s-hiraoku/app.git")
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/s-hiraoku/app",
                gh_repo="s-hiraoku/app",
            )

            def _events_resp(events_list):
                return subprocess.CompletedProcess(
                    ["gh"], 0, json.dumps([events_list]), ""
                )

            # 1) Bot labeler rejected
            with patch(
                "garden.control.worker._run_gh",
                return_value=_events_resp(
                    [
                        {
                            "event": "labeled",
                            "label": {"name": "garden:ready"},
                            "actor": {"login": "some-bot[bot]", "type": "Bot"},
                        }
                    ]
                ),
            ):
                ok, reason, is_err = _verify_ready_label_authorized(
                    target, 1, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
                )
            self.assertFalse(ok)
            self.assertEqual(reason, "bot_ready_labeler_disallowed")
            self.assertFalse(is_err)

            # 2) Triage-only human rejected
            with (
                patch(
                    "garden.control.worker._run_gh",
                    return_value=_events_resp(
                        [
                            {
                                "event": "labeled",
                                "label": {"name": "garden:ready"},
                                "actor": {"login": "triager", "type": "User"},
                            }
                        ]
                    ),
                ),
                patch("garden.control.worker._fetch_user_repo_permission", return_value="triage"),
            ):
                ok2, reason2, _ = _verify_ready_label_authorized(
                    target, 2, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
                )
            self.assertFalse(ok2)
            self.assertIn("untrusted_ready_labeler", reason2)

            # 3) Write-permission human allowed
            with (
                patch(
                    "garden.control.worker._run_gh",
                    return_value=_events_resp(
                        [
                            {
                                "event": "labeled",
                                "label": {"name": "garden:ready"},
                                "actor": {"login": "s-hiraoku", "type": "User"},
                            }
                        ]
                    ),
                ),
                patch("garden.control.worker._fetch_user_repo_permission", return_value="admin"),
            ):
                ok3, reason3, _ = _verify_ready_label_authorized(
                    target, 3, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
                )
            self.assertTrue(ok3)
            self.assertIn("admin", reason3)

    def test_worker_lock_prevents_concurrent_runs_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = init_target_repo(base / "app", remote="https://github.com/s-hiraoku/app.git")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            commit_all(repo, "init")

            lock_path = base / "worker.lock"
            with _acquire_worker_lock(lock_path) as first_acq:
                self.assertTrue(first_acq)
                # While first lock is held, a second run_worker MUST return status=locked without polling
                with patch("garden.control.worker.poll_worker_once") as mock_poll:
                    res = run_worker(targets=[repo], once=True, lock_file=lock_path)
                self.assertEqual(res["status"], "locked")
                self.assertEqual(res["exit_code"], 0)
                mock_poll.assert_not_called()

            # Symlink lock path must be rejected
            real_target = base / "real.txt"
            real_target.write_text("do not overwrite\n", encoding="utf-8")
            sym_lock = base / "sym.lock"
            sym_lock.symlink_to(real_target)
            with self.assertRaises(ValueError):
                with _acquire_worker_lock(sym_lock):
                    pass

    def test_poll_worker_once_dry_run_and_exec_removes_ready_label_and_respects_max_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "app", remote="https://github.com/s-hiraoku/app.git")
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/s-hiraoku/app",
                gh_repo="s-hiraoku/app",
            )
            issues = [
                {
                    "number": 21,
                    "title": "Normal task",
                    "url": "https://github.com/s-hiraoku/app/issues/21",
                    "state": "OPEN",
                    "createdAt": "2026-11-01T00:00:00Z",
                    "labels": [{"name": "garden:ready"}],
                },
                {
                    "number": 22,
                    "title": "Urgent task",
                    "url": "https://github.com/s-hiraoku/app/issues/22",
                    "state": "OPEN",
                    "createdAt": "2026-11-05T00:00:00Z",
                    "labels": [{"name": "garden:ready"}, {"name": "garden:priority"}],
                },
            ]

            # 1) Dry-run selects priority #22 first without invoking work_issue
            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)", False)),
                patch("garden.control.worker.work_issue") as mock_work,
            ):
                dry_res = poll_worker_once([target], max_issues=1, dry_run=True)
            self.assertEqual(dry_res["status"], "dry_run")
            self.assertEqual(dry_res["eligible_count"], 2)
            self.assertEqual([s["number"] for s in dry_res["selected"]], [22])
            mock_work.assert_not_called()

            # 2) Live run executes work_issue on #22 and removes garden:ready label after PR creation
            removed_labels: list[tuple[int, str]] = []
            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)", False)),
                patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
                patch(
                    "garden.control.worker.work_issue",
                    return_value={
                        "verdict": "SATISFIED",
                        "pr_number": 88,
                        "pr_url": "https://github.com/s-hiraoku/app/pull/88",
                        "watch": {"status": "merge_ready"},
                        "exit_code": 0,
                    },
                ) as mock_work2,
                patch(
                    "garden.control.worker._remove_ready_label",
                    side_effect=lambda t, num, ready_label: removed_labels.append((num, ready_label)) or None,
                ),
            ):
                live_res = poll_worker_once([target], max_issues=1, dry_run=False)
            self.assertEqual(live_res["status"], "processed")
            self.assertEqual(live_res["exit_code"], 0)
            self.assertEqual(len(live_res["processed"]), 1)
            self.assertEqual(live_res["processed"][0]["issue_number"], 22)
            self.assertEqual(removed_labels, [(22, "garden:ready")])
            mock_work2.assert_called_once()

            # 3) CLI option validation rejects invalid bounds before touching GitHub
            bad_int = run_cli("worker", "--interval", "0", "--once")
            self.assertEqual(bad_int.returncode, 2)
            self.assertIn("--interval must be >= 1", bad_int.stderr)
            bad_max = run_cli("worker", "--max-issues", "0", "--once")
            self.assertEqual(bad_max.returncode, 2)
            self.assertIn("--max-issues must be >= 1", bad_max.stderr)
            bad_wr = run_cli("worker", "--watch-max-rounds", "-1", "--once")
            self.assertEqual(bad_wr.returncode, 2)
            self.assertIn("max_rounds must be >= 0", bad_wr.stderr)

    def test_poll_worker_once_rechecks_live_state_before_each_issue_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "app", remote="https://github.com/s-hiraoku/app.git")
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/s-hiraoku/app",
                gh_repo="s-hiraoku/app",
            )
            issues = [
                {
                    "number": 101,
                    "title": "First issue",
                    "url": "https://github.com/s-hiraoku/app/issues/101",
                    "state": "OPEN",
                    "createdAt": "2026-11-01T00:00:00Z",
                    "labels": [{"name": "garden:ready"}],
                },
                {
                    "number": 102,
                    "title": "Paused while #101 runs",
                    "url": "https://github.com/s-hiraoku/app/issues/102",
                    "state": "OPEN",
                    "createdAt": "2026-11-02T00:00:00Z",
                    "labels": [{"name": "garden:ready"}],
                },
                {
                    "number": 103,
                    "title": "Closed while #101 runs",
                    "url": "https://github.com/s-hiraoku/app/issues/103",
                    "state": "OPEN",
                    "createdAt": "2026-11-03T00:00:00Z",
                    "labels": [{"name": "garden:ready"}],
                },
                {
                    "number": 104,
                    "title": "Unlabeled while #101 runs",
                    "url": "https://github.com/s-hiraoku/app/issues/104",
                    "state": "OPEN",
                    "createdAt": "2026-11-04T00:00:00Z",
                    "labels": [{"name": "garden:ready"}],
                },
            ]

            live_states: dict[int, dict[str, object]] = {
                101: {"state": "OPEN", "labels": [{"name": "garden:ready"}]},
                102: {"state": "OPEN", "labels": [{"name": "garden:ready"}]},
                103: {"state": "OPEN", "labels": [{"name": "garden:ready"}]},
                104: {"state": "OPEN", "labels": [{"name": "garden:ready"}]},
            }

            def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
                self.assertEqual(args[:2], ["issue", "view"])
                num = int(args[2])
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, json.dumps(live_states[num]), ""
                )

            executed: list[int] = []

            def fake_work_issue(root, *, issue_number, **kwargs):
                executed.append(issue_number)
                # While #101 executes, human pauses #102, closes #103, removes ready from #104
                live_states[102] = {
                    "state": "OPEN",
                    "labels": [{"name": "garden:ready"}, {"name": "garden:paused"}],
                }
                live_states[103] = {
                    "state": "CLOSED",
                    "labels": [{"name": "garden:ready"}],
                }
                live_states[104] = {"state": "OPEN", "labels": []}
                return {
                    "verdict": "SATISFIED",
                    "pr_number": 500,
                    "pr_url": "https://github.com/s-hiraoku/app/pull/500",
                    "watch": {"status": "merge_ready"},
                    "exit_code": 0,
                }

            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)", False)),
                patch("garden.control.worker._run_gh", side_effect=fake_run_gh),
                patch("garden.control.worker.work_issue", side_effect=fake_work_issue),
                patch("garden.control.worker._remove_ready_label", return_value=None),
            ):
                res = poll_worker_once([target], max_issues=4, dry_run=False)

            self.assertEqual(executed, [101])
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(len(res["processed"]), 1)
            skip_by_num = {s["number"]: s["reason"] for s in res["skipped_issues"]}
            self.assertEqual(skip_by_num[102], "pre_exec_blocked_by_labels:garden:paused")
            self.assertEqual(skip_by_num[103], "pre_exec_state_closed")
            self.assertEqual(skip_by_num[104], "pre_exec_missing_ready_label")

            # Also verify fail-closed error propagation when pre-exec fetch fails
            with patch(
                "garden.control.worker._run_gh",
                return_value=subprocess.CompletedProcess(["gh"], 1, "", "api timeout"),
            ):
                ok_err, reason_err, is_err = _verify_issue_still_eligible(
                    target, 105, ready_label="garden:ready", paused_label="garden:paused"
                )
            self.assertFalse(ok_err)
            self.assertTrue(is_err)
            self.assertIn("pre_exec_fetch_failed", reason_err)

    def test_fetch_ready_issues_paginates_all_pages_and_excludes_pull_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "app", remote="https://github.com/s-hiraoku/app.git")
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/s-hiraoku/app",
                gh_repo="s-hiraoku/app",
            )
            page1 = [
                {
                    "number": i,
                    "title": f"Regular issue {i}",
                    "html_url": f"https://github.com/s-hiraoku/app/issues/{i}",
                    "state": "open",
                    "created_at": f"2026-11-10T00:{i // 60:02d}:{i % 60:02d}Z",
                    "labels": [{"name": "garden:ready"}],
                }
                for i in range(1, 101)
            ]
            # Page 2 contains a PR (must be excluded) AND a priority issue beyond the 100-item boundary
            page2 = [
                {
                    "number": 101,
                    "title": "PR carrying ready label",
                    "html_url": "https://github.com/s-hiraoku/app/pull/101",
                    "state": "open",
                    "created_at": "2026-10-01T00:00:00Z",
                    "labels": [{"name": "garden:ready"}, {"name": "garden:priority"}],
                    "pull_request": {"url": "https://api.github.com/repos/s-hiraoku/app/pulls/101"},
                },
                {
                    "number": 102,
                    "title": "Page 2 priority issue",
                    "html_url": "https://github.com/s-hiraoku/app/issues/102",
                    "state": "open",
                    "created_at": "2026-11-20T00:00:00Z",
                    "labels": [{"name": "garden:ready"}, {"name": "garden:priority"}],
                },
            ]
            seen_args: list[list[str]] = []

            def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
                seen_args.append(list(args))
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, json.dumps([page1, page2]), ""
                )

            with patch("garden.control.worker._run_gh", side_effect=fake_run_gh):
                raw_issues, ok, err = _fetch_ready_issues(target, ready_label="garden:ready")

            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(len(raw_issues), 101)
            self.assertNotIn(101, {item["number"] for item in raw_issues})
            self.assertIn("--paginate", seen_args[0])
            self.assertIn("--slurp", seen_args[0])
            self.assertIn("labels=garden%3Aready", seen_args[0][1])

            eligible, skipped = select_candidate_issues(raw_issues)
            self.assertEqual(skipped, [])
            self.assertEqual(len(eligible), 101)
            # Page-2 priority issue #102 must rank #1 across all 101 issues
            self.assertEqual(eligible[0].number, 102)
            self.assertTrue(eligible[0].priority)
            self.assertEqual(eligible[0].url, "https://github.com/s-hiraoku/app/issues/102")


def _target(repo: Path, identity: str = "github.com/s-hiraoku/app") -> WorkerTarget:
    host, owner, name = identity.split("/")
    gh_repo = f"{owner}/{name}" if host == "github.com" else identity
    return WorkerTarget(repo_id=name, root=repo, repo_identity=identity, gh_repo=gh_repo)


def _issue(num: int, *, created: str, priority: bool = False) -> dict:
    labels = [{"name": "garden:ready"}]
    if priority:
        labels.append({"name": "garden:priority"})
    return {
        "number": num,
        "title": f"Issue {num}",
        "url": f"https://github.com/s-hiraoku/app/issues/{num}",
        "state": "OPEN",
        "createdAt": created,
        "labels": labels,
    }


class WorkerReviewFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = init_target_repo(
            Path(self._tmp.name) / "app", remote="https://github.com/s-hiraoku/app.git"
        )
        self.target = _target(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_lock_fails_closed_without_fcntl(self):
        lock_path = Path(self._tmp.name) / "nofcntl.lock"
        with patch("garden.control.worker.fcntl", None):
            with self.assertRaises(RuntimeError):
                with _acquire_worker_lock(lock_path):
                    pass
        self.assertFalse(lock_path.exists())

    def test_open_pr_scan_paginates_and_matches_same_repo_links_only(self):
        page1_nodes = [
            {"number": i, "body": "", "closingIssuesReferences": {"nodes": []}}
            for i in range(1000, 1100)
        ]
        page1_nodes[0]["closingIssuesReferences"] = {
            "nodes": [
                {"number": 7, "repository": {"nameWithOwner": "s-hiraoku/app"}},
                {"number": 8, "repository": {"nameWithOwner": "other/elsewhere"}},
            ]
        }
        page2_nodes = [
            # Body-text guard applies even to PRs on a non-default base (no GitHub link)
            {"number": 2000, "body": "Fixes #9", "closingIssuesReferences": {"nodes": []}},
            {"number": 2001, "body": "closes other/elsewhere#10", "closingIssuesReferences": {"nodes": []}},
            {"number": 2002, "body": "Resolves: s-hiraoku/app#11", "closingIssuesReferences": {"nodes": []}},
            {
                "number": 2003,
                "body": "fixes https://github.com/s-hiraoku/app/issues/12 and fixes https://github.com/other/x/issues/13",
                "closingIssuesReferences": {"nodes": []},
            },
        ]

        def _page(nodes, has_next):
            return {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": has_next, "endCursor": "c"},
                            "nodes": nodes,
                        }
                    }
                }
            }

        seen: list[list[str]] = []

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            seen.append(list(args))
            return subprocess.CompletedProcess(
                ["gh"], 0, json.dumps([_page(page1_nodes, True), _page(page2_nodes, False)]), ""
            )

        from garden.control.worker import _fetch_open_linked_issue_numbers

        with patch("garden.control.worker._run_gh", side_effect=fake_run_gh):
            linked, ok, err = _fetch_open_linked_issue_numbers(self.target)
        self.assertTrue(ok, err)
        self.assertEqual(linked, {7, 9, 11, 12})
        self.assertEqual(seen[0][:2], ["api", "graphql"])
        self.assertIn("--paginate", seen[0])
        self.assertEqual(seen[0][seen[0].index("--hostname") + 1], "github.com")

        # GraphQL errors / failed lookups are never treated as "no links"
        with patch(
            "garden.control.worker._run_gh",
            return_value=subprocess.CompletedProcess(["gh"], 0, json.dumps([{"errors": [{"message": "x"}]}]), ""),
        ):
            linked2, ok2, _ = _fetch_open_linked_issue_numbers(self.target)
        self.assertFalse(ok2)
        self.assertEqual(linked2, set())

    def test_rest_lookups_always_pin_hostname_including_github_com(self):
        seen: list[list[str]] = []

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            seen.append(list(args))
            if "/events" in args[1]:
                payload = [[{"event": "labeled", "label": {"name": "garden:ready"}, "actor": {"login": "dev", "type": "User"}}]]
                return subprocess.CompletedProcess(["gh"], 0, json.dumps(payload), "")
            if "/permission" in args[1]:
                return subprocess.CompletedProcess(["gh"], 0, "write\n", "")
            return subprocess.CompletedProcess(["gh"], 0, json.dumps([[]]), "")

        with patch("garden.control.worker._run_gh", side_effect=fake_run_gh), patch(
            "garden.control.pr_watch._run_gh", side_effect=fake_run_gh
        ):
            _fetch_ready_issues(self.target, ready_label="garden:ready")
            ok, reason, is_err = _verify_ready_label_authorized(
                self.target, 5, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
            )
        self.assertTrue(ok, reason)
        self.assertFalse(is_err)
        self.assertEqual(len(seen), 3)
        for args in seen:
            self.assertIn("--hostname", args)
            self.assertEqual(args[args.index("--hostname") + 1], "github.com")

    def test_authorization_lookup_failure_is_repo_error_not_silent_skip(self):
        issues = [_issue(31, created="2026-11-01T00:00:00Z")]
        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
            patch(
                "garden.control.worker._run_gh",
                return_value=subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502"),
            ),
        ):
            res = poll_worker_once([self.target], dry_run=True)
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(len(res["repo_errors"]), 1)
        self.assertIn("authorization lookup failed", res["repo_errors"][0]["error"])

    def test_dry_run_scan_failure_returns_nonzero(self):
        with patch(
            "garden.control.worker._fetch_open_linked_issue_numbers",
            return_value=(set(), False, "boom"),
        ):
            res = poll_worker_once([self.target], dry_run=True)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["exit_code"], 1)
        self.assertIn("open_pr_scan_failed", res["repo_errors"][0]["error"])

    def test_live_admission_rechecks_links_and_fresh_authorization_per_launch(self):
        issues = [
            _issue(41, created="2026-11-01T00:00:00Z"),
            _issue(42, created="2026-11-02T00:00:00Z"),
            _issue(43, created="2026-11-03T00:00:00Z"),
            _issue(44, created="2026-11-04T00:00:00Z"),
        ]
        state = {"links": set(), "links_ok": True, "relabeled_by": "dev", "perm": {"dev": "write", "outsider": "read"}}
        perm_lookups: list[str] = []
        executed: list[int] = []

        def fake_links(target):
            if not state["links_ok"]:
                return set(), False, "graphql timeout"
            return set(state["links"]), True, None

        def fake_events(args, *, cwd, gh_repo=None, timeout=30):
            num = int(args[1].split("/")[-2])
            actor = state["relabeled_by"] if num == 43 else "dev"
            if num == 43 and state["relabeled_by"] == "outsider":
                # The open-PR lookup breaks before #44's admission
                state["links_ok"] = False
            payload = [[{"event": "labeled", "label": {"name": "garden:ready"}, "actor": {"login": actor, "type": "User"}}]]
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(payload), "")

        def fake_perm(owner, repo, login, *, cwd, cache, hostname=None):
            perm_lookups.append(login)
            if login in cache:
                return cache[login]
            cache[login] = state["perm"][login]
            return cache[login]

        def fake_work(root, *, issue_number, **kwargs):
            executed.append(issue_number)
            # While #41 runs: a PR now links #42, #43's ready label is re-applied by a
            # non-writer, and later the open-PR lookup breaks for #44.
            state["links"] = {42}
            state["relabeled_by"] = "outsider"
            return {"verdict": "SATISFIED", "pr_number": 900, "pr_url": "u", "exit_code": 0}

        def fake_still_eligible(target, num, **kwargs):
            return True, "eligible", False

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", side_effect=fake_links),
            patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
            patch("garden.control.worker._run_gh", side_effect=fake_events),
            patch("garden.control.worker._fetch_user_repo_permission", side_effect=fake_perm),
            patch("garden.control.worker._verify_issue_still_eligible", side_effect=fake_still_eligible),
            patch("garden.control.worker.work_issue", side_effect=fake_work),
            patch("garden.control.worker._remove_ready_label", return_value=None),
        ):
            res = poll_worker_once([self.target], max_issues=4)

        self.assertEqual(executed, [41])
        reasons = {s["number"]: s["reason"] for s in res["skipped_issues"]}
        self.assertEqual(reasons[42], "pre_exec_open_pr_exists")
        self.assertTrue(reasons[43].startswith("pre_exec_untrusted_ready_labeler:outsider"))
        self.assertIn("pre_exec_open_pr_scan_failed", reasons[44])
        self.assertEqual(res["exit_code"], 1)
        # Launch-time permission lookups never reuse the cycle-wide cache
        self.assertGreaterEqual(perm_lookups.count("dev"), 5)

    def test_launch_time_permission_lookup_is_uncached(self):
        caches: list[dict] = []

        def fake_auth(target, num, *, ready_label, trusted_reviewers, permission_cache):
            caches.append(permission_cache)
            permission_cache["dev"] = "write"
            return True, "authorized:dev(write)", False

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch(
                "garden.control.worker._fetch_ready_issues",
                return_value=([_issue(51, created="2026-11-01T00:00:00Z"), _issue(52, created="2026-11-02T00:00:00Z")], True, None),
            ),
            patch("garden.control.worker._verify_ready_label_authorized", side_effect=fake_auth),
            patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
            patch("garden.control.worker.work_issue", return_value={"verdict": "SATISFIED", "pr_number": 1, "exit_code": 0}),
            patch("garden.control.worker._remove_ready_label", return_value=None),
        ):
            poll_worker_once([self.target], max_issues=2)
        # 2 discovery checks share one cache; each of 2 launch checks gets its own empty cache
        self.assertEqual(len(caches), 4)
        self.assertIs(caches[0], caches[1])
        self.assertIsNot(caches[2], caches[0])
        self.assertIsNot(caches[3], caches[2])

    def test_repeatedly_failing_issue_is_deferred_so_others_progress(self):
        issues = [
            _issue(61, created="2026-11-01T00:00:00Z", priority=True),
            _issue(62, created="2026-11-02T00:00:00Z"),
        ]
        executed: list[int] = []
        now = [1000.0]

        def fake_work(root, *, issue_number, **kwargs):
            executed.append(issue_number)
            if issue_number == 61:
                raise DefinitionError("broken flow")
            return {"verdict": "SATISFIED", "pr_number": 7, "exit_code": 0}

        failure_state: dict = {}
        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
            patch("garden.control.worker._fetch_ready_label_timestamp", return_value=None),
            patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
            patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
            patch("garden.control.worker.work_issue", side_effect=fake_work),
            patch("garden.control.worker._remove_ready_label", return_value=None),
        ):
            first = poll_worker_once(
                [self.target], failure_state=failure_state, failure_retry_sec=60, clock=lambda: now[0]
            )
            second = poll_worker_once(
                [self.target], failure_state=failure_state, failure_retry_sec=60, clock=lambda: now[0]
            )
            now[0] += 61
            issues.pop()  # #62 done
            third = poll_worker_once(
                [self.target], failure_state=failure_state, failure_retry_sec=60, clock=lambda: now[0]
            )
        self.assertEqual(executed, [61, 62, 61])
        self.assertTrue(first["processed"][0]["deferred"])
        self.assertTrue(
            any(s["number"] == 61 and s["reason"].startswith("deferred_after_failures:1") for s in second["skipped_issues"])
        )
        self.assertEqual(third["processed"][0]["issue_number"], 61)
        self.assertEqual(int(failure_state["github.com/s-hiraoku/app#61"]["failures"]), 2)

    def test_failure_deferral_persists_across_separate_once_launches(self):
        (self.repo / "README.md").write_text("x\n", encoding="utf-8")
        commit_all(self.repo, "init")
        lock_path = Path(self._tmp.name) / "state" / "worker.lock"
        issues = [
            _issue(91, created="2026-11-01T00:00:00Z", priority=True),
            _issue(92, created="2026-11-02T00:00:00Z"),
        ]
        executed: list[int] = []

        def fake_work(root, *, issue_number, **kwargs):
            executed.append(issue_number)
            if issue_number == 91:
                raise DefinitionError("broken flow")
            return {"verdict": "SATISFIED", "pr_number": 5, "exit_code": 0}

        def launch():
            # Each call is a fresh `garden worker --once` (as launchd StartInterval runs it)
            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.control.worker._fetch_ready_label_timestamp", return_value=None),
                patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
                patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
                patch("garden.control.worker.work_issue", side_effect=fake_work),
                patch("garden.control.worker._remove_ready_label", return_value=None),
            ):
                return run_worker(targets=[self.repo], once=True, max_issues=1, lock_file=lock_path)

        first = launch()
        second = launch()
        self.assertEqual(executed, [91, 92])
        self.assertEqual(first["exit_code"], 1)
        self.assertEqual(second["exit_code"], 0)
        self.assertTrue(
            any(s["number"] == 91 and s["reason"].startswith("deferred_after_failures:1") for s in second["skipped_issues"])
        )
        state_file = lock_path.with_name("worker.lock.failures.json")
        self.assertTrue(state_file.is_file())
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIn("github.com/s-hiraoku/app#91", saved["failures"])
        self.assertNotIn("github.com/s-hiraoku/app#92", saved["failures"])

        # Corrupt state never blocks the worker: it starts with an empty backoff table
        state_file.write_text("{not json", encoding="utf-8")
        executed.clear()
        launch()
        self.assertEqual(executed, [91])

    def test_blocked_reflect_keeps_ready_label_and_defers(self):
        removed: list[int] = []
        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(71, created="2026-11-01T00:00:00Z")], True, None)),
            patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
            patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
            patch(
                "garden.control.worker.work_issue",
                return_value={"verdict": "SATISFIED", "pr_number": None, "reflect": {"allowed_action": "blocked"}, "exit_code": 4},
            ),
            patch("garden.control.worker._remove_ready_label", side_effect=lambda t, n, ready_label: removed.append(n)),
        ):
            res = poll_worker_once([self.target])
        self.assertEqual(removed, [])
        self.assertTrue(res["processed"][0]["reflect_blocked"])
        self.assertTrue(res["processed"][0]["deferred"])

    def test_stop_request_prevents_next_launch_within_cycle(self):
        executed: list[int] = []
        stop = {"flag": False}

        def fake_work(root, *, issue_number, **kwargs):
            executed.append(issue_number)
            stop["flag"] = True
            return {"verdict": "SATISFIED", "pr_number": 1, "exit_code": 0}

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch(
                "garden.control.worker._fetch_ready_issues",
                return_value=([_issue(81, created="2026-11-01T00:00:00Z"), _issue(82, created="2026-11-02T00:00:00Z")], True, None),
            ),
            patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
            patch("garden.control.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
            patch("garden.control.worker.work_issue", side_effect=fake_work),
            patch("garden.control.worker._remove_ready_label", return_value=None),
        ):
            res = poll_worker_once([self.target], max_issues=2, should_stop=lambda: stop["flag"])
        self.assertEqual(executed, [81])
        self.assertTrue(res["stop_requested"])
        self.assertIn({"repo": "app", "number": 82, "reason": "stop_requested"}, res["skipped_issues"])

    def test_stop_requested_during_admission_lookup_prevents_launch(self):
        stop = {"flag": False}

        def fake_admit(target, num, **kwargs):
            # SIGTERM arrives while the admission lookups are in flight, and they succeed
            stop["flag"] = True
            return True, "admitted", False

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(85, created="2026-11-01T00:00:00Z")], True, None)),
            patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "ok", False)),
            patch("garden.control.worker._admit_issue_for_launch", side_effect=fake_admit),
            patch("garden.control.worker.work_issue") as mock_work,
        ):
            res = poll_worker_once([self.target], should_stop=lambda: stop["flag"])
        mock_work.assert_not_called()
        self.assertTrue(res["stop_requested"])
        self.assertIn({"repo": "app", "number": 85, "reason": "stop_requested"}, res["skipped_issues"])

    def test_pause_applied_during_admission_lookups_prevents_launch(self):
        live = {"state": "OPEN", "labels": [{"name": "garden:ready"}]}
        order: list[str] = []

        def fake_links(target):
            order.append("links")
            # Operator pauses (and later closes) the Issue while the slow PR scan runs
            live["labels"] = [{"name": "garden:ready"}, {"name": "garden:paused"}]
            return set(), True, None

        def fake_auth(target, num, **kwargs):
            order.append("auth")
            return True, "ok", False

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            order.append("state")
            self.assertEqual(args[:2], ["issue", "view"])
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(live), "")

        from garden.control.worker import _admit_issue_for_launch

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", side_effect=fake_links),
            patch("garden.control.worker._verify_ready_label_authorized", side_effect=fake_auth),
            patch("garden.control.worker._run_gh", side_effect=fake_run_gh),
        ):
            ok, reason, is_err = _admit_issue_for_launch(
                self.target,
                86,
                ready_label="garden:ready",
                paused_label="garden:paused",
                trusted_reviewers=frozenset(),
                require_authorized_labeler=True,
            )
        self.assertFalse(ok)
        self.assertFalse(is_err)
        self.assertEqual(reason, "pre_exec_blocked_by_labels:garden:paused")
        self.assertEqual(order, ["links", "auth", "state"])

        # End to end: an Issue closed during admission lookups never reaches work_issue
        live["labels"] = [{"name": "garden:ready"}]
        auth_calls = {"n": 0}

        def close_during_auth(*args, **kwargs):
            auth_calls["n"] += 1
            if auth_calls["n"] == 2:  # 1st = discovery, 2nd = live admission
                live["state"] = "CLOSED"
            return True, "ok", False

        with (
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([_issue(86, created="2026-11-01T00:00:00Z")], True, None)),
            # The Issue is closed while the launch-time permission lookup is in flight
            patch("garden.control.worker._verify_ready_label_authorized", side_effect=close_during_auth),
            patch("garden.control.worker._run_gh", side_effect=fake_run_gh),
            patch("garden.control.worker.work_issue") as mock_work,
        ):
            res = poll_worker_once([self.target])
        mock_work.assert_not_called()
        reasons = {s["number"]: s["reason"] for s in res["skipped_issues"]}
        self.assertEqual(reasons[86], "pre_exec_state_closed")

    def test_harvest_ready_with_retained_ready_label_stays_retryable(self):
        raw = [
            {
                "number": 95,
                "title": "Blocked publication earlier",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:harvest-ready"}],
            }
        ]
        eligible, skipped = select_candidate_issues(raw)
        self.assertEqual([c.number for c in eligible], [95])
        self.assertEqual(skipped, [])
        live = {"state": "OPEN", "labels": raw[0]["labels"]}
        with patch(
            "garden.control.worker._run_gh",
            return_value=subprocess.CompletedProcess(["gh"], 0, json.dumps(live), ""),
        ):
            ok, reason, _ = _verify_issue_still_eligible(
                self.target, 95, ready_label="garden:ready", paused_label="garden:paused"
            )
        self.assertTrue(ok, reason)

    def test_worker_distinguishes_empty_poll_from_scan_failure_and_blocked_work(self):
        (self.repo / "README.md").write_text("app", encoding="utf-8")
        commit_all(self.repo)
        paused = _issue(12, created="2026-11-01T00:00:00Z")
        paused["labels"].append({"name": "garden:paused"})
        for issues, ok, outcome in [([], True, "idle"), ([], False, "error"), ([paused], True, "skipped")]:
            with (
                self.subTest(outcome=outcome),
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=(issues, ok, None if ok else "timeout")),
            ):
                result = run_worker(targets=[self.repo], once=True, lock_file=self.repo.parent / "lock")
                self.assertEqual(result["exit_code"], 0 if ok else 1)
                self.assertEqual(result["poll_counts"], {outcome: 1})
                self.assertGreaterEqual(result["startup_sec"], 0)

    def test_continuous_worker_retains_counts_across_cycles(self):
        (self.repo / "README.md").write_text("app", encoding="utf-8")
        commit_all(self.repo)
        polls = [
            {"status": "processed", "exit_code": 0},
            {"status": "idle", "exit_code": 1, "repo_errors": [{"error": "timeout"}]},
            {"status": "idle", "exit_code": 0},
        ]
        with (
            patch("garden.control.worker.poll_worker_once", side_effect=polls),
            patch("garden.control.worker._sleep_until_stop") as sleep,
        ):
            def end_after_third(stop, seconds):
                if sleep.call_count == 3:
                    stop.handle(15, None)
            sleep.side_effect = end_after_third
            result = run_worker(targets=[self.repo], once=False, lock_file=self.repo.parent / "lock")
        self.assertEqual(result["cycles"], 3)
        self.assertEqual(result["poll_counts"], {"processed": 1, "error": 1, "idle": 1})

    def test_once_mode_installs_graceful_signal_handlers(self):
        import signal as _signal

        lock_path = Path(self._tmp.name) / "once.lock"
        (self.repo / "README.md").write_text("x\n", encoding="utf-8")
        commit_all(self.repo, "init")
        seen_handlers: list = []

        def fake_poll(targets, **kwargs):
            seen_handlers.append(_signal.getsignal(_signal.SIGTERM))
            # A first SIGTERM only records the stop request
            _signal.getsignal(_signal.SIGTERM)(_signal.SIGTERM, None)
            self.assertTrue(kwargs["should_stop"]())
            return {"status": "idle", "processed": [], "exit_code": 0}

        before = _signal.getsignal(_signal.SIGTERM)
        with patch("garden.control.worker.poll_worker_once", side_effect=fake_poll):
            res = run_worker(targets=[self.repo], once=True, lock_file=lock_path)
        self.assertEqual(res["exit_code"], 0)
        self.assertNotEqual(seen_handlers[0], before)
        self.assertEqual(_signal.getsignal(_signal.SIGTERM), before)

    def test_catalog_entry_with_unparsable_remote_is_skipped(self):
        ws = Path(self._tmp.name)
        (self.repo / "README.md").write_text("x\n", encoding="utf-8")
        commit_all(self.repo, "init")
        catalog = ws / "garden.toml"
        catalog.write_text(
            """[repositories.app]
path = "app"
remote = "not-a-github-remote"
description = "App"
check = ["python3", "-c", "pass"]
""",
            encoding="utf-8",
        )
        try:
            valid, skipped = resolve_worker_targets(catalog_path=catalog, workspace=ws)
        except ValueError:
            self.skipTest("catalog loader already rejects unparsable remotes")
        self.assertEqual(valid, [])
        self.assertIn("catalog remote not recognized", skipped[0]["reason"])


class IssueCallsPinRepositoryTests(unittest.TestCase):
    def test_fetch_github_issue_and_report_pass_repo_flag(self):
        from garden.control import issues as issues_mod
        from garden.control import report as report_mod

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "view"] and "number,title,body,labels,url,state,updatedAt,comments" in cmd:
                payload = {"number": 3, "title": "t", "body": "b", "labels": [], "url": "https://github.com/o/r/issues/3", "state": "OPEN", "comments": []}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            if cmd[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"labels": [{"name": "garden:running"}]}), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("garden.control.issues.shutil.which", return_value="/usr/bin/gh"),
            patch("garden.control.issues.subprocess.run", side_effect=fake_run),
        ):
            issues_mod.fetch_github_issue(3, cwd=Path("."), gh_repo="o/r")
        with patch("garden.control.report.subprocess.run", side_effect=fake_run):
            report_mod.mark_github_running(3, gh_repo="o/r")
            report_mod.clear_github_running(3, gh_repo="o/r")
        self.assertTrue(calls)
        for cmd in calls:
            self.assertIn("-R", cmd, cmd)
            self.assertEqual(cmd[cmd.index("-R") + 1], "o/r")


class OriginSelectorAndReflectRepoTests(unittest.TestCase):
    def test_resolve_origin_repo_always_host_qualifies_selector(self):
        from garden.control.pr_watch import _resolve_origin_repo

        with tempfile.TemporaryDirectory() as tmp:
            repo = init_target_repo(Path(tmp) / "a", remote="git@github.com:s-hiraoku/app.git")
            self.assertEqual(
                _resolve_origin_repo(repo), ("github.com/s-hiraoku/app", "github.com/s-hiraoku/app")
            )
            ghe = init_target_repo(Path(tmp) / "b", remote="https://ghe.example.com/team/svc.git")
            self.assertEqual(
                _resolve_origin_repo(ghe), ("ghe.example.com/team/svc", "ghe.example.com/team/svc")
            )


class ThreeTierPriorityTests(unittest.TestCase):
    def test_select_candidate_issues_orders_high_middle_unlabeled_low_and_legacy(self):
        raw = [
            {
                "number": 1,
                "title": "Low oldest",
                "url": "https://github.com/o/r/issues/1",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:priority:low"}],
            },
            {
                "number": 2,
                "title": "Unlabeled older",
                "url": "https://github.com/o/r/issues/2",
                "state": "OPEN",
                "createdAt": "2026-11-02T00:00:00Z",
                "labels": [{"name": "garden:ready"}],
            },
            {
                "number": 3,
                "title": "Middle newer",
                "url": "https://github.com/o/r/issues/3",
                "state": "OPEN",
                "createdAt": "2026-11-05T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:priority:middle"}],
            },
            {
                "number": 4,
                "title": "High newest",
                "url": "https://github.com/o/r/issues/4",
                "state": "OPEN",
                "createdAt": "2026-11-10T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:priority:high"}],
            },
            {
                "number": 5,
                "title": "Legacy bare priority older than high",
                "url": "https://github.com/o/r/issues/5",
                "state": "OPEN",
                "createdAt": "2026-11-08T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "garden:priority"}],
            },
            {
                "number": 6,
                "title": "Both middle and low -> middle wins",
                "url": "https://github.com/o/r/issues/6",
                "state": "OPEN",
                "createdAt": "2026-11-06T00:00:00Z",
                "labels": [
                    {"name": "garden:ready"},
                    {"name": "garden:priority:middle"},
                    {"name": "garden:priority:low"},
                ],
            },
        ]
        eligible, skipped = select_candidate_issues(raw)
        self.assertEqual(skipped, [])
        self.assertEqual([c.number for c in eligible], [5, 4, 3, 6, 2, 1])
        self.assertEqual(
            [c.priority_level for c in eligible],
            ["high", "high", "middle", "middle", None, "low"],
        )
        self.assertEqual([c.priority_rank for c in eligible], [0, 0, 1, 1, 2, 3])
        self.assertEqual(
            [c.priority for c in eligible],
            [True, True, True, True, False, False],
        )

        # Custom --priority-label prefix works with :high / :middle / :low
        custom_raw = [
            {
                "number": 10,
                "title": "low",
                "url": "https://github.com/o/r/issues/10",
                "state": "OPEN",
                "createdAt": "2026-11-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "prio:low"}],
            },
            {
                "number": 11,
                "title": "mid",
                "url": "https://github.com/o/r/issues/11",
                "state": "OPEN",
                "createdAt": "2026-11-02T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "prio:middle"}],
            },
            {
                "number": 12,
                "title": "high",
                "url": "https://github.com/o/r/issues/12",
                "state": "OPEN",
                "createdAt": "2026-11-03T00:00:00Z",
                "labels": [{"name": "garden:ready"}, {"name": "prio:high"}],
            },
        ]
        custom_eligible, _ = select_candidate_issues(custom_raw, priority_label="prio")
        self.assertEqual([c.number for c in custom_eligible], [12, 11, 10])
        self.assertEqual([c.priority_level for c in custom_eligible], ["high", "middle", "low"])

    def test_global_worker_sort_respects_three_tier_priority_across_repos(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            repo_a = init_target_repo(ws / "repo-a", remote="https://github.com/s-hiraoku/repo-a.git")
            (repo_a / "README.md").write_text("a\n", encoding="utf-8")
            commit_all(repo_a, "init a")
            repo_b = init_target_repo(ws / "repo-b", remote="https://github.com/s-hiraoku/repo-b.git")
            (repo_b / "README.md").write_text("b\n", encoding="utf-8")
            commit_all(repo_b, "init b")

            def _fake_list_issues(target, **_kwargs):
                if target.repo_id == "repo-a":
                    return (
                        [
                            {
                                "number": 1,
                                "title": "A low",
                                "url": "https://github.com/s-hiraoku/repo-a/issues/1",
                                "state": "OPEN",
                                "createdAt": "2026-11-01T00:00:00Z",
                                "labels": [{"name": "garden:ready"}, {"name": "garden:priority:low"}],
                            },
                            {
                                "number": 2,
                                "title": "A middle",
                                "url": "https://github.com/s-hiraoku/repo-a/issues/2",
                                "state": "OPEN",
                                "createdAt": "2026-11-02T00:00:00Z",
                                "labels": [{"name": "garden:ready"}, {"name": "garden:priority:middle"}],
                            },
                        ],
                        True,
                        None,
                    )
                return (
                    [
                        {
                            "number": 3,
                            "title": "B unlabeled",
                            "url": "https://github.com/s-hiraoku/repo-b/issues/3",
                            "state": "OPEN",
                            "createdAt": "2026-11-01T12:00:00Z",
                            "labels": [{"name": "garden:ready"}],
                        },
                        {
                            "number": 4,
                            "title": "B high",
                            "url": "https://github.com/s-hiraoku/repo-b/issues/4",
                            "state": "OPEN",
                            "createdAt": "2026-11-09T00:00:00Z",
                            "labels": [{"name": "garden:ready"}, {"name": "garden:priority:high"}],
                        },
                    ],
                    True,
                    None,
                )

            targets = [
                WorkerTarget("repo-a", repo_a, "github.com/s-hiraoku/repo-a", "github.com/s-hiraoku/repo-a"),
                WorkerTarget("repo-b", repo_b, "github.com/s-hiraoku/repo-b", "github.com/s-hiraoku/repo-b"),
            ]
            with (
                patch("garden.control.worker._fetch_ready_issues", side_effect=_fake_list_issues),
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            ):
                res = poll_worker_once(
                    targets,
                    max_issues=4,
                    dry_run=True,
                    require_authorized_labeler=False,
                )
            self.assertEqual(res["status"], "dry_run")
            self.assertEqual(
                [(s["repo"], s["number"], s["priority_level"]) for s in res["selected"]],
                [
                    ("repo-b", 4, "high"),
                    ("repo-a", 2, "middle"),
                    ("repo-b", 3, None),
                    ("repo-a", 1, "low"),
                ],
            )
