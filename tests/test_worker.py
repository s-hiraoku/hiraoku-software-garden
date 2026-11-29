import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.worker import (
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
            self.assertEqual(valid[0].gh_repo, "s-hiraoku/app-a")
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
                "garden.worker._run_gh",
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
                ok, reason = _verify_ready_label_authorized(
                    target, 1, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
                )
            self.assertFalse(ok)
            self.assertEqual(reason, "bot_ready_labeler_disallowed")

            # 2) Triage-only human rejected
            with (
                patch(
                    "garden.worker._run_gh",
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
                patch("garden.worker._fetch_user_repo_permission", return_value="triage"),
            ):
                ok2, reason2 = _verify_ready_label_authorized(
                    target, 2, ready_label="garden:ready", trusted_reviewers=frozenset(), permission_cache={}
                )
            self.assertFalse(ok2)
            self.assertIn("untrusted_ready_labeler", reason2)

            # 3) Write-permission human allowed
            with (
                patch(
                    "garden.worker._run_gh",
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
                patch("garden.worker._fetch_user_repo_permission", return_value="admin"),
            ):
                ok3, reason3 = _verify_ready_label_authorized(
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
                with patch("garden.worker.poll_worker_once") as mock_poll:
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
                patch("garden.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)")),
                patch("garden.worker.work_issue") as mock_work,
            ):
                dry_res = poll_worker_once([target], max_issues=1, dry_run=True)
            self.assertEqual(dry_res["status"], "dry_run")
            self.assertEqual(dry_res["eligible_count"], 2)
            self.assertEqual([s["number"] for s in dry_res["selected"]], [22])
            mock_work.assert_not_called()

            # 2) Live run executes work_issue on #22 and removes garden:ready label after PR creation
            removed_labels: list[tuple[int, str]] = []
            with (
                patch("garden.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)")),
                patch("garden.worker._verify_issue_still_eligible", return_value=(True, "eligible", False)),
                patch(
                    "garden.worker.work_issue",
                    return_value={
                        "verdict": "SATISFIED",
                        "pr_number": 88,
                        "pr_url": "https://github.com/s-hiraoku/app/pull/88",
                        "watch": {"status": "merge_ready"},
                        "exit_code": 0,
                    },
                ) as mock_work2,
                patch(
                    "garden.worker._remove_ready_label",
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
            bad_max = run_cli("worker", "--max-issues", "0", "--once")
            self.assertEqual(bad_max.returncode, 2)
            bad_wr = run_cli("worker", "--watch-max-rounds", "-1", "--once")
            self.assertEqual(bad_wr.returncode, 2)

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
                patch("garden.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                patch("garden.worker._fetch_ready_issues", return_value=(issues, True, None)),
                patch("garden.worker._verify_ready_label_authorized", return_value=(True, "authorized:s-hiraoku(admin)")),
                patch("garden.worker._run_gh", side_effect=fake_run_gh),
                patch("garden.worker.work_issue", side_effect=fake_work_issue),
                patch("garden.worker._remove_ready_label", return_value=None),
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
                "garden.worker._run_gh",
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

            with patch("garden.worker._run_gh", side_effect=fake_run_gh):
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
