"""MVP-11 Step 2 tests: pluggable state store, daily ledger, worker.yml, cloud doctor, and fleet status."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from garden import __version__
from garden.cli import main as cli_main
from garden.control.doctor import _parse_github_owner_repo, run_cloud_worker_doctor
from garden.control.fleet import collect_fleet_status
from garden.control.hub import WorkerStateConfig, init_hub, read_worker_config
from garden.control.pr_watch import PrCheckItem, PrSnapshot, watch_pr
from garden.control.state_store import (
    CommandStateStore,
    DirectoryStateStore,
    GitBranchStateStore,
    StateStoreConflictError,
    StateStoreError,
    _git_state_env,
    check_daily_budget,
    empty_worker_state,
    get_daily_ledger_entry,
    open_state_store,
    reconcile_state_store_usage,
    record_ledger_usage,
    reserve_state_store_run,
)
from garden.control.work import _count_executed_agent_steps
from garden.control.worker import (
    WorkerTarget,
    _record_watch_round_usage,
    _record_work_usage_payload,
    poll_worker_once,
    run_worker,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path, *, remote_url: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    if remote_url:
        _git(path, "remote", "add", "origin", remote_url)
    return path


def _init_bare_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare")
    return path


class TestStateStoreBackends(unittest.TestCase):
    def test_git_branch_state_store_roundtrip_and_cas_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = _init_bare_repo(Path(tmp) / "state.git")
            store = GitBranchStateStore(str(bare), "garden-state", hub_id="cloud-hub")

            # Initial empty branch -> version=None
            snap0 = store.read()
            self.assertIsNone(snap0.version)
            self.assertEqual(snap0.data["hub_id"], "cloud-hub")
            self.assertEqual(snap0.data["ledger"], {})

            # First write creates orphan branch
            record_ledger_usage(
                snap0.data,
                cost_usd=1.25,
                cost_unknown=False,
                fallback_max_cost_usd=2.0,
                runs_delta=1,
                date_str="2026-12-08",
            )
            snap0.data["pr_care"]["github.com/org/app#pr7"] = 1700000100.0
            snap0.data["last_run"] = {
                "runner_id": "cloud-ci",
                "finished_at": "2026-12-08T12:00:00Z",
                "status": "processed",
                "exit_code": 0,
            }
            sha1 = store.write(snap0.data, expected_version=snap0.version)
            self.assertTrue(len(sha1) >= 7)

            # Second read restores all state
            snap1 = store.read()
            self.assertEqual(snap1.version, sha1)
            entry = get_daily_ledger_entry(snap1.data, date_str="2026-12-08")
            self.assertAlmostEqual(entry["cost_usd"], 1.25)
            self.assertEqual(entry["runs"], 1)
            self.assertEqual(snap1.data["pr_care"]["github.com/org/app#pr7"], 1700000100.0)
            self.assertEqual(snap1.data["last_run"]["runner_id"], "cloud-ci")

            # Update from valid version succeeds
            record_ledger_usage(
                snap1.data,
                cost_usd=None,
                cost_unknown=True,
                fallback_max_cost_usd=1.5,
                runs_delta=1,
                date_str="2026-12-08",
            )
            sha2 = store.write(snap1.data, expected_version=sha1)
            self.assertNotEqual(sha1, sha2)

            # Stale expected_version fails with StateStoreConflictError (never force-pushes)
            with self.assertRaises(StateStoreConflictError):
                store.write(snap1.data, expected_version=sha1)

            # Remote branch still at sha2 with accumulated ledger
            snap2 = store.read()
            self.assertEqual(snap2.version, sha2)
            entry2 = get_daily_ledger_entry(snap2.data, date_str="2026-12-08")
            self.assertAlmostEqual(entry2["cost_usd"], 2.75)
            self.assertEqual(entry2["runs"], 2)
            self.assertEqual(entry2["unknown_cost_runs"], 1)

    def test_directory_state_store_roundtrip_cas_and_relative_base_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            cfg = WorkerStateConfig(backend="directory", path=".garden/state")
            store = open_state_store(cfg, hub_id="local-hub", base_dir=hub_dir)
            self.assertIsInstance(store, DirectoryStateStore)
            self.assertEqual(store.directory, (hub_dir / ".garden/state").resolve())

            snap0 = store.read()
            self.assertIsNone(snap0.version)
            v1 = store.write(snap0.data, expected_version=None)
            self.assertIsNotNone(v1)
            self.assertEqual(store.read().version, v1)

            # Stale CAS fails
            with self.assertRaises(StateStoreConflictError):
                store.write(snap0.data, expected_version=None)

    def test_command_state_store_roundtrip_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_file = tmp_path / "db.json"
            read_script = tmp_path / "read_state.py"
            write_script = tmp_path / "write_state.py"
            read_script.write_text(
                "import json, pathlib, sys\n"
                f"p = pathlib.Path({str(db_file)!r})\n"
                "if not p.exists():\n"
                "    print(json.dumps({'version': None, 'data': None}))\n"
                "else:\n"
                "    print(p.read_text(encoding='utf-8'))\n",
                encoding="utf-8",
            )
            write_script.write_text(
                "import json, pathlib, sys\n"
                f"p = pathlib.Path({str(db_file)!r})\n"
                "req = json.loads(sys.stdin.read())\n"
                "cur = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {'version': None}\n"
                "if cur.get('version') != req.get('expected_version'):\n"
                "    sys.stderr.write('version conflict\\n')\n"
                "    sys.exit(75)\n"
                "new_ver = 'v1' if cur.get('version') is None else 'v2'\n"
                "p.write_text(json.dumps({'version': new_ver, 'data': req['data']}), encoding='utf-8')\n"
                "sys.stderr.write('benign notice: zero conflict detected\\n')\n"
                "print(new_ver)\n",
                encoding="utf-8",
            )
            store = CommandStateStore(
                (sys.executable, str(read_script)),
                (sys.executable, str(write_script)),
                hub_id="cmd-hub",
            )
            snap0 = store.read()
            self.assertIsNone(snap0.version)
            v1 = store.write(snap0.data, expected_version=None)
            self.assertEqual(v1, "v1")
            snap1 = store.read()
            self.assertEqual(snap1.version, "v1")
            with self.assertRaises(StateStoreConflictError):
                store.write(snap1.data, expected_version=None)


class TestDailyBudgetAndWorkerIntegration(unittest.TestCase):
    def test_daily_budget_unknown_cost_uses_fallback_max_cost(self) -> None:
        state = empty_worker_state(hub_id="hub-a")
        record_ledger_usage(
            state,
            cost_usd=None,
            cost_unknown=True,
            fallback_max_cost_usd=4.0,
            runs_delta=1,
            date_str="2026-12-08",
        )
        ok, reason = check_daily_budget(
            state, daily_cost_usd=5.0, daily_max_runs=5, date_str="2026-12-08"
        )
        self.assertTrue(ok)
        self.assertIsNone(reason)

        record_ledger_usage(
            state,
            cost_usd=1.2,
            cost_unknown=False,
            fallback_max_cost_usd=4.0,
            runs_delta=1,
            date_str="2026-12-08",
        )
        ok2, reason2 = check_daily_budget(
            state, daily_cost_usd=5.0, daily_max_runs=5, date_str="2026-12-08"
        )
        self.assertFalse(ok2)
        self.assertIn("daily_cost_limit_reached", reason2 or "")

    def test_watch_pr_allow_agent_fixes_false_defers_needs_fix_without_needs_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "target", remote_url="https://github.com/org/app.git"
            )
            snapshot = PrSnapshot(
                number=12,
                url="https://github.com/org/app/pull/12",
                state="OPEN",
                is_draft=False,
                is_cross_repository=False,
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
                head_ref_name="garden/fix-12",
                base_ref_name="main",
                head_ref_oid="a" * 40,
                checks=(
                    PrCheckItem(
                        name="ci",
                        status="failed",
                        conclusion="FAILURE",
                        details_url="",
                    ),
                ),
                findings=(),
                review_decision="",
                review_pending=False,
                review_threads_complete=True,
                review_threads_error=None,
            )
            with (
                mock.patch("garden.control.pr_watch._hydrate_pr_watch_round_state", return_value=(0, set(), None, True, None)),
                mock.patch("garden.control.pr_watch._fetch_authenticated_pr_watch_login", return_value="garden-bot"),
                mock.patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                mock.patch("garden.control.pr_watch._set_pr_managed_label") as set_lbl,
                mock.patch("garden.control.pr_watch._run_pr_fix_round") as run_round,
            ):
                res = watch_pr(
                    repo,
                    12,
                    once=True,
                    allow_agent_fixes=False,
                )
            self.assertEqual(res["status"], "waiting")
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("agent_fixes_deferred_budget_or_state", res["reasons"])
            set_lbl.assert_not_called()
            run_round.assert_not_called()

    def test_poll_worker_once_daily_cap_blocks_issues_and_defers_pr_fixes_but_allows_readonly_pr_care(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "target", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            state_data = empty_worker_state(hub_id="cloud-hub")
            # Already hit daily_cost_usd=5.0
            record_ledger_usage(
                state_data,
                cost_usd=5.0,
                cost_unknown=False,
                fallback_max_cost_usd=5.0,
                runs_delta=1,
                date_str="2026-12-08",
            )
            fixed_clock = lambda: 1796731200.0  # 2026-12-08T12:00:00Z
            open_pr = {
                "number": 55,
                "url": "https://github.com/org/app/pull/55",
                "created_at": "2026-12-08T10:00:00Z",
                "labels": [],
                "author": {"login": "garden-bot", "__typename": "User"},
                "linked_issues": [10],
            }
            ready_issue = {
                "number": 11,
                "title": "New task",
                "body": "",
                "url": "https://github.com/org/app/issues/11",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            watch_calls: list[dict] = []

            def fake_watch_pr(*args, **kwargs):
                watch_calls.append(kwargs)
                # Green PR -> merge_ready with cumulative rounds_used=1 from earlier run, 0 rounds THIS cycle
                return {
                    "pr_number": 55,
                    "pr_url": open_pr["url"],
                    "status": "merge_ready",
                    "reasons": [],
                    "rounds_used": 1,
                    "rounds": [],
                    "cost_usd": 0.0,
                    "cost_unknown": False,
                    "exit_code": 0,
                }

            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([open_pr], True, None)),
                mock.patch("garden.control.worker._issue_has_trusted_work_pr_marker", return_value=True),
                mock.patch("garden.control.worker._verify_pr_still_care_eligible", return_value=(True, "eligible", False)),
                mock.patch("garden.control.worker.watch_pr", side_effect=fake_watch_pr),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker.work_issue") as mock_work,
            ):
                res = poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=fixed_clock,
                    state_data=state_data,
                    daily_cost_usd=5.0,
                    daily_max_runs=10,
                )

            # PR care ran with allow_agent_fixes=False, and did NOT double-charge cumulative rounds_used=1
            self.assertEqual(len(watch_calls), 1)
            self.assertIs(watch_calls[0].get("allow_agent_fixes"), False)
            self.assertEqual(res["pr_care"]["processed"][0]["status"], "merge_ready")
            self.assertEqual(get_daily_ledger_entry(state_data, date_str="2026-12-08")["runs"], 1)

            # New Issue pickup was blocked by daily_cost_limit_reached
            mock_work.assert_not_called()
            self.assertTrue(res.get("budget_exhausted"))
            self.assertIn("daily_cost_limit_reached", res.get("budget_reason") or "")
            self.assertTrue(
                any(
                    s["number"] == 11 and "daily_cost_limit_reached" in s["reason"]
                    for s in res["skipped_issues"]
                )
            )

    def test_poll_worker_once_non_agent_work_does_not_burn_daily_max_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "target", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            state_data = empty_worker_state(hub_id="cloud-hub")
            ready_issue = {
                "number": 21,
                "title": "Observe only",
                "body": "",
                "url": "https://github.com/org/app/issues/21",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker._remove_ready_label", return_value=None),
                mock.patch(
                    "garden.control.worker.work_issue",
                    return_value={
                        "verdict": "SATISFIED",
                        "skipped_duplicate": False,
                        "agent_steps_executed": 0,
                        "usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "cost_unknown": False},
                        "max_cost_usd": 2.0,
                        "exit_code": 0,
                    },
                ),
            ):
                poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=state_data,
                    daily_cost_usd=10.0,
                    daily_max_runs=2,
                )
            entry = get_daily_ledger_entry(state_data, date_str="2026-12-08")
            self.assertEqual(entry["runs"], 0)
            self.assertEqual(entry["cost_usd"], 0.0)

    def test_run_worker_cloud_requires_state_store_when_daily_caps_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "requires \\[worker\\.state\\]"):
                run_worker(catalog_path=catalog, once=True, runner_id="cloud-ci")

    def test_run_worker_unreadable_state_store_fails_closed_for_issues_and_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            target_repo = _init_git_repo(
                tmp_path / "app", remote_url="https://github.com/org/app.git"
            )
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                f'repository = "{tmp_path / "missing-state.git"}"\n'
                'branch = "garden-state"\n\n'
                '[repositories.app]\n'
                'mode = "in_repo"\n'
                'path = "app"\n'
                'description = "Test app"\n'
                'check = ["true"]\n'
                'remote = "https://github.com/org/app.git"\n',
                encoding="utf-8",
            )
            ready_issue = {
                "number": 99,
                "title": "Blocked by unreadable state",
                "body": "",
                "url": "https://github.com/org/app/issues/99",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_authenticated_gh_login", return_value="garden-bot"),
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker.work_issue") as mock_work,
            ):
                res = run_worker(
                    catalog_path=catalog,
                    workspace=tmp_path,
                    once=True,
                    runner_id="cloud-ci",
                    lock_file=tmp_path / "worker.lock",
                )
            mock_work.assert_not_called()
            self.assertEqual(res["exit_code"], 1)
            self.assertTrue(
                any("state_store_read_failed" in e["error"] for e in res["repo_errors"])
            )
            self.assertTrue(
                any(
                    s["number"] == 99 and s["reason"] == "state_store_unreadable"
                    for s in res["skipped_issues"]
                )
            )

    def test_care_pr_authors_adds_only_marked_prs_of_the_listed_login(self) -> None:
        def _pr(number: int, author: str) -> dict:
            return {
                "number": number,
                "url": f"https://github.com/org/app/pull/{number}",
                "created_at": "2026-12-08T11:00:00Z",
                "author": {"login": author, "__typename": "User"},
                "labels": [],
                "linked_issues": [number + 100],
            }

        prs = [_pr(1, "garden-bot"), _pr(2, "Operator"), _pr(3, "stranger"), _pr(4, "operator")]
        cases = [
            ('care_pr_authors = ["Operator"]\n', "garden-bot", [1, 2]),
            ("", "garden-bot", [1]),
            ('care_pr_authors = ["Operator"]\n', None, []),
        ]
        for setting, own_login, expected in cases:
            with (
                self.subTest(setting=setting, own_login=own_login),
                tempfile.TemporaryDirectory() as tmp,
            ):
                tmp_path = Path(tmp)
                hub_dir = tmp_path / "hub"
                hub_dir.mkdir()
                _init_git_repo(tmp_path / "app", remote_url="https://github.com/org/app.git")
                catalog = hub_dir / "garden.toml"
                catalog.write_text(
                    f'[hub]\nid = "cloud-hub"\n\n[worker]\nrunner_id = "cloud-ci"\n{setting}\n'
                    '[repositories.app]\nmode = "in_repo"\npath = "app"\n'
                    'description = "Test app"\ncheck = ["true"]\n'
                    'remote = "https://github.com/org/app.git"\n',
                    encoding="utf-8",
                )
                watched: list[int] = []

                def _watch(_root, number, **kwargs):
                    watched.append(number)
                    # Rounds recorded by the runner that opened the PR stay readable after takeover.
                    self.assertEqual(
                        {login.lower() for login in kwargs["claim_trusted_bots"]},
                        {"garden-bot", "operator"} if setting else {"garden-bot"},
                    )
                    return {"status": "merge_ready", "reasons": [], "exit_code": 0}

                with (
                    mock.patch("garden.control.worker._fetch_authenticated_gh_login", return_value=own_login),
                    mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=(prs, True, None)),
                    # PR 4 was opened by hand: no work_pr_created marker.
                    mock.patch(
                        "garden.control.worker._issue_has_trusted_work_pr_marker",
                        side_effect=lambda _t, _i, *, pr_number, **_k: pr_number != 4,
                    ),
                    mock.patch(
                        "garden.control.worker._verify_pr_still_care_eligible",
                        return_value=(True, "eligible", False),
                    ),
                    mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                    mock.patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
                    mock.patch("garden.control.worker.watch_pr", side_effect=_watch),
                ):
                    run_worker(
                        catalog_path=catalog,
                        workspace=tmp_path,
                        once=True,
                        runner_id="cloud-ci",
                        lock_file=tmp_path / "worker.lock",
                    )
                self.assertEqual(sorted(watched), expected)

    def test_run_worker_persists_last_run_and_ledger_to_git_branch_state_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_bare = _init_bare_repo(tmp_path / "state.git")
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            _init_git_repo(tmp_path / "app", remote_url="https://github.com/org/app.git")
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\ndaily_max_runs = 5\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                f'repository = "{state_bare}"\n'
                'branch = "garden-state"\n\n'
                '[repositories.app]\n'
                'mode = "in_repo"\n'
                'path = "app"\n'
                'description = "Test app"\n'
                'check = ["true"]\n'
                'remote = "https://github.com/org/app.git"\n',
                encoding="utf-8",
            )
            ready_issue = {
                "number": 7,
                "title": "Run task",
                "body": "",
                "url": "https://github.com/org/app/issues/7",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_authenticated_gh_login", return_value="garden-bot"),
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker._remove_ready_label", return_value=None),
                mock.patch(
                    "garden.control.worker.work_issue",
                    return_value={
                        "verdict": "SATISFIED",
                        "pr_number": 70,
                        "pr_url": "https://github.com/org/app/pull/70",
                        "skipped_duplicate": False,
                        "agent_steps_executed": 1,
                        "usage": {"input_tokens": 500, "output_tokens": 200, "cost_usd": 0.42, "cost_unknown": False},
                        "max_cost_usd": 1.5,
                        "exit_code": 0,
                    },
                ),
            ):
                res = run_worker(
                    catalog_path=catalog,
                    workspace=tmp_path,
                    once=True,
                    runner_id="cloud-ci",
                    lock_file=tmp_path / "worker.lock",
                )
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["status"], "processed")

            # Verify state persisted to git_branch store & readable by collect_fleet_status
            store = GitBranchStateStore(str(state_bare), "garden-state", hub_id="cloud-hub")
            snap = store.read()
            self.assertIsNotNone(snap.version)
            self.assertEqual(snap.data["last_run"]["runner_id"], "cloud-ci")
            self.assertEqual(snap.data["last_run"]["status"], "processed")
            self.assertEqual(snap.data["last_run"]["issues_processed"], 1)
            today_entry = get_daily_ledger_entry(snap.data)
            self.assertAlmostEqual(today_entry["cost_usd"], 0.42)
            self.assertEqual(today_entry["runs"], 1)

            fleet = collect_fleet_status(
                catalog, tmp_path, include_self=False, skip_network=True
            )
            self.assertIn("worker", fleet)
            self.assertEqual(fleet["worker"]["hub_id"], "cloud-hub")
            self.assertEqual(fleet["worker"]["last_run"]["runner_id"], "cloud-ci")
            self.assertEqual(fleet["worker"]["daily_ledger"]["runs"], 1)

            # CLI `garden status` non-JSON renders the [WORKER      ] summary line
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli_rc = cli_main(
                    [
                        "--catalog",
                        str(catalog),
                        "--workspace",
                        str(tmp_path),
                        "status",
                        "--no-self",
                        "--skip-network",
                    ]
                )
            out = buf.getvalue()
            self.assertIn("[WORKER", out)
            self.assertIn("hub=cloud-hub", out)
            self.assertIn("last_runner=cloud-ci", out)
            self.assertIn("result=processed", out)
            self.assertIn(cli_rc, (0, 1))


class TestHubInitWorkerWorkflowAndCloudDoctor(unittest.TestCase):
    def test_hub_init_with_worker_workflow_generates_workflow_and_worker_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "my-hub"
            hub_dir.mkdir()
            res = init_hub(
                hub_dir,
                hub_id="my-cloud-hub",
                nursery_ref=f"v{__version__}",
                with_worker_workflow=True,
            )
            wf_path = hub_dir / ".github" / "workflows" / "worker.yml"
            self.assertTrue(wf_path.is_file())
            self.assertIn(".github/workflows/worker.yml", res["created_files"])
            wf_text = wf_path.read_text(encoding="utf-8")
            self.assertIn("cron: '*/30 * * * *'", wf_text)
            self.assertIn("workflow_dispatch:", wf_text)
            self.assertIn("group: garden-worker-my-cloud-hub", wf_text)
            self.assertIn("timeout-minutes: 60", wf_text)
            self.assertIn("doctor --cloud-worker --json", wf_text)
            self.assertIn("worker --once --runner-id cloud-ci --clean-clone-cache .garden/clones --json", wf_text)
            self.assertIn("GARDEN_TARGET_TOKEN", wf_text)
            self.assertIn("GARDEN_STATE_TOKEN", wf_text)
            self.assertIn("gardens/*/runs/", wf_text)

            toml_text = (hub_dir / "garden.toml").read_text(encoding="utf-8")
            self.assertIn("[worker]", toml_text)
            self.assertIn('runner_id = "cloud-ci"', toml_text)
            self.assertIn("daily_cost_usd = 10.0", toml_text)

        # Without flag -> worker.yml is NOT generated
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "plain-hub"
            hub_dir.mkdir()
            init_hub(hub_dir, hub_id="plain-hub", nursery_ref="v0.1.0")
            self.assertFalse((hub_dir / ".github" / "workflows" / "worker.yml").exists())

    def test_cloud_worker_doctor_passes_with_local_git_state_and_detects_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_bare = _init_bare_repo(tmp_path / "state.git")
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                f'repository = "{state_bare}"\n'
                'branch = "garden-state"\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            with (
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=("garden-bot", None)),
            ):
                code, items = run_cloud_worker_doctor(catalog, skip_network=False)
            self.assertEqual(code, 0, [i.to_dict() for i in items])
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["worker_config"].status, "ok")
            self.assertEqual(by_id["state_store"].status, "ok")
            self.assertEqual(by_id["machine_identity"].status, "ok")

            # CLI wiring check (`garden --catalog ... doctor --cloud-worker --json`)
            buf = io.StringIO()
            with (
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=("garden-bot", None)),
                contextlib.redirect_stdout(buf),
            ):
                cli_rc = cli_main(
                    ["--catalog", str(catalog), "doctor", "--cloud-worker", "--json"]
                )
            self.assertEqual(cli_rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["exit_code"], 0)

    def test_cloud_worker_doctor_rejects_public_git_branch_state_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                'repository = "owner/public-state"\n'
                'branch = "garden-state"\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            with (
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=("garden-bot", None)),
                mock.patch(
                    "garden.control.doctor._check_git_branch_repo_private",
                    return_value=(False, "owner/public-state is PUBLIC"),
                ),
            ):
                code, items = run_cloud_worker_doctor(catalog, skip_network=False)
            self.assertEqual(code, 1)
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["state_store"].status, "error")
            self.assertIn("PUBLIC", by_id["state_store"].detail)

    def test_cloud_worker_doctor_fails_when_daily_cap_missing_state_or_missing_hub_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[worker]\nrunner_id = "cloud-ci"\ndaily_max_runs = 10\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            with (
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=(None, "not logged in")),
            ):
                code, items = run_cloud_worker_doctor(catalog, skip_network=False)
            self.assertEqual(code, 1)
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["worker_config"].status, "error")
            self.assertIn("hub_id", by_id["worker_config"].detail)
            self.assertEqual(by_id["state_store"].status, "error")
            self.assertEqual(by_id["machine_identity"].status, "error")


class TestStep2AdversarialHardening(unittest.TestCase):
    def test_count_executed_agent_steps_reads_step_json_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "steps" / "01-impl").mkdir(parents=True)
            (run_dir / "steps" / "02-check").mkdir(parents=True)
            (run_dir / "steps" / "01-impl" / "step.json").write_text(
                json.dumps({"id": "impl", "type": "agent"}), encoding="utf-8"
            )
            (run_dir / "steps" / "02-check" / "step.json").write_text(
                json.dumps({"id": "check", "type": "check"}), encoding="utf-8"
            )
            count = _count_executed_agent_steps(
                run_dir,
                ["steps/01-impl/step.json", "steps/02-check/step.json"],
            )
            self.assertEqual(count, 1)

    def test_git_state_env_isolates_credentials_and_disables_global_gitconfig(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GH_TOKEN": "target-secret",
                "GITHUB_TOKEN": "gh-actions-secret",
                "GIT_HTTP_EXTRAHEADER": "Authorization: basic xxx",
                "GIT_CONFIG_PARAMETERS": "'credential.helper=store'",
                "GARDEN_STATE_TOKEN": "  state-secret-123 \n",
            },
            clear=False,
        ):
            env, askpass = _git_state_env()
            try:
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("GITHUB_TOKEN", env)
                self.assertNotIn("GIT_HTTP_EXTRAHEADER", env)
                self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
                self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertEqual(env["_GARDEN_STATE_ASKPASS_TOKEN"], "state-secret-123")
                self.assertIsNotNone(askpass)
                assert askpass is not None
                mode = stat.S_IMODE(askpass.stat().st_mode)
                self.assertEqual(mode, 0o700)
                proc = subprocess.run(
                    [str(askpass), "Password for https://github.com"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(proc.stdout.strip(), "state-secret-123")
            finally:
                if askpass is not None:
                    askpass.unlink(missing_ok=True)

    def test_state_store_fails_closed_on_corruption_nan_hub_mismatch_and_unbounded_unknown_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DirectoryStateStore(Path(tmp) / "st", hub_id="hub-a")
            store.directory.mkdir(parents=True)

            # Corrupt ledger type -> StateStoreError
            store.state_file.write_text(
                json.dumps({"schema_version": 1, "hub_id": "hub-a", "ledger": "bad"}),
                encoding="utf-8",
            )
            with self.assertRaises(StateStoreError):
                store.read()

            # NaN cost_usd -> StateStoreError
            store.state_file.write_text(
                '{"schema_version": 1, "hub_id": "hub-a", "ledger": {"2026-12-08": {"cost_usd": NaN, "runs": 1, "unknown_cost_runs": 0}}}',
                encoding="utf-8",
            )
            with self.assertRaises(StateStoreError):
                store.read()

            # Cross-hub hub_id mismatch -> StateStoreError
            store.state_file.write_text(
                json.dumps({"schema_version": 1, "hub_id": "other-hub", "ledger": {}}),
                encoding="utf-8",
            )
            with self.assertRaises(StateStoreError):
                store.read()

        # cost_unknown=True with no positive fallback_max_cost_usd -> fails closed on daily_cost_usd
        st = empty_worker_state(hub_id="hub-a")
        record_ledger_usage(
            st,
            cost_usd=None,
            cost_unknown=True,
            fallback_max_cost_usd=0.0,
            runs_delta=1,
            date_str="2026-12-08",
        )
        ok, reason = check_daily_budget(
            st, daily_cost_usd=10.0, daily_max_runs=None, date_str="2026-12-08"
        )
        self.assertFalse(ok)
        self.assertIn("unbounded_unknown_cost", reason or "")

    def test_post_agent_exception_still_records_ledger_via_callback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "target", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            state_data = empty_worker_state(hub_id="cloud-hub")
            ready_issue = {
                "number": 33,
                "title": "Crash after agent",
                "body": "",
                "url": "https://github.com/org/app/issues/33",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }

            def crashing_work_issue(*args, **kwargs):
                cb = kwargs.get("on_usage")
                if cb is not None:
                    cb(
                        {
                            "usage": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.77, "cost_unknown": False},
                            "max_cost_usd": 1.5,
                            "agent_steps_executed": 1,
                            "skipped_duplicate": False,
                        }
                    )
                raise RuntimeError("post-agent reflect network failure")

            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker.work_issue", side_effect=crashing_work_issue),
            ):
                res = poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=state_data,
                    daily_cost_usd=10.0,
                    daily_max_runs=5,
                )
            self.assertEqual(res["processed"][0]["verdict"], "ERROR")
            entry = get_daily_ledger_entry(state_data, date_str="2026-12-08")
            self.assertEqual(entry["runs"], 1)
            self.assertAlmostEqual(entry["cost_usd"], 0.77)

    def test_pre_agent_pr_watch_failure_does_not_burn_daily_max_runs(self) -> None:
        st = empty_worker_state(hub_id="hub-a")
        recorded = _record_watch_round_usage(
            st,
            {
                "outcome": "needs_human",
                "reason": "pr_sandbox_unavailable",
                "pushed": False,
                "cost_usd": 0.0,
                "agent_invoked": False,
            },
            date_str="2026-12-08",
        )
        self.assertFalse(recorded)
        self.assertEqual(get_daily_ledger_entry(st, date_str="2026-12-08")["runs"], 0)

    def test_worker_yml_hardening_and_state_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            init_hub(hub_dir, hub_id="secure-hub", nursery_ref=f"v{__version__}", with_worker_workflow=True)
            wf = (hub_dir / ".github" / "workflows" / "worker.yml").read_text(encoding="utf-8")
            self.assertEqual(wf.count("persist-credentials: false"), wf.count("uses: actions/checkout@"))
            self.assertNotIn("|| github.token", wf)

            # Reject embedded credentials in git_branch repository URL
            bad_cat = hub_dir / "bad1.toml"
            bad_cat.write_text(
                '[worker.state]\nbackend = "git_branch"\n'
                'repository = "https://user:secret@github.com/org/state.git"\n'
                'branch = "garden-state"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "must not embed credentials"):
                read_worker_config(bad_cat)

            # Reject invalid git branch ref
            bad_cat2 = hub_dir / "bad2.toml"
            bad_cat2.write_text(
                '[worker.state]\nbackend = "git_branch"\n'
                'repository = "org/state"\n'
                'branch = "bad..branch"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "valid branch name"):
                read_worker_config(bad_cat2)

    def test_parse_github_owner_repo_handles_dots_and_ssh_urls(self) -> None:
        self.assertEqual(
            _parse_github_owner_repo("https://github.com/org/garden.state.git"),
            ("org", "garden.state"),
        )
        self.assertEqual(
            _parse_github_owner_repo("ssh://git@github.com/org/garden.state.git"),
            ("org", "garden.state"),
        )
        self.assertEqual(
            _parse_github_owner_repo("git@github.com:org/garden.state.git"),
            ("org", "garden.state"),
        )

    def test_dry_run_respects_budget_exhaustion_and_status_reports_skipped_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(
                tmp_path / "app", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            state_data = empty_worker_state(hub_id="cloud-hub")
            record_ledger_usage(
                state_data,
                cost_usd=10.0,
                cost_unknown=False,
                fallback_max_cost_usd=10.0,
                runs_delta=1,
                date_str="2026-12-08",
            )
            ready_issue = {
                "number": 44,
                "title": "Should not be selected in dry_run",
                "body": "",
                "url": "https://github.com/org/app/issues/44",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
            ):
                res = poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=state_data,
                    daily_cost_usd=10.0,
                    dry_run=True,
                )
            self.assertTrue(res.get("budget_exhausted"))
            self.assertEqual(res["selected"], [])
            self.assertEqual(res["skipped_issues"][0]["number"], 44)

            # garden status --skip-network on remote git_branch state prints skipped(--skip-network)
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            cat = hub_dir / "garden.toml"
            cat.write_text(
                '[hub]\nid = "remote-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                'repository = "org/private-state"\n'
                'branch = "garden-state"\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli_main(["--catalog", str(cat), "status", "--no-self", "--skip-network"])
            self.assertIn("result=skipped(--skip-network)", buf.getvalue())

    def test_cloud_worker_doctor_linux_sandbox_probe_passes_allow_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_bare = _init_bare_repo(tmp_path / "state.git")
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                f'repository = "{state_bare}"\n'
                'branch = "garden-state"\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            calls: list[bool] = []

            def fake_bwrap(*, allow_network: bool) -> bool:
                calls.append(allow_network)
                return True

            with (
                mock.patch("garden.control.doctor.sys.platform", "linux"),
                mock.patch("garden.control.doctor._bwrap_usable", side_effect=fake_bwrap),
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=("garden-bot", None)),
            ):
                code, items = run_cloud_worker_doctor(catalog, skip_network=False)
            self.assertEqual(code, 0)
            self.assertEqual(calls, [False, True])
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["sandbox"].status, "ok")

    def test_doctor_does_not_require_optional_base_url_env_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_bare = _init_bare_repo(tmp_path / "state.git")
            hub_dir = tmp_path / "hub"
            garden_dir = hub_dir / "gardens" / "app"
            garden_dir.mkdir(parents=True)
            (garden_dir / "garden.toml").write_text(
                'schema_version = 1\n\n'
                '[template]\nname = "cli"\nversion = 1\n\n'
                '[spec]\npaths = ["specs/*.md"]\napproval_branch = "main"\n\n'
                '[common_harness]\nname = "pstack"\nref = "0123456789abcdef0123456789abcdef01234567"\n\n'
                '[target_harness]\nname = "app"\nversion = 1\nrequired_skills = []\nrequired_mcp = []\n\n'
                '[checks.unit]\ncommand = ["true"]\n\n'
                '[agents.codex_dev]\nadapter = "codex"\ncommand = ["python3", "-c", "pass"]\n'
                'timeout_sec = 60\nmax_cost_usd = 1.0\n\n'
                '[workflow]\ndefault_agent = "codex_dev"\n\n'
                '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
                'forbidden_paths = [".garden/**", "specs/**"]\n'
                'max_retries = 1\nmax_cost_usd = 1.0\nmax_duration_sec = 60\n'
                'require_checks = ["unit"]\n',
                encoding="utf-8",
            )
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\ndaily_cost_usd = 10.0\n\n'
                '[worker.state]\nbackend = "git_branch"\n'
                f'repository = "{state_bare}"\n'
                'branch = "garden-state"\n\n'
                '[repositories.app]\nmode = "external"\ngarden_dir = "gardens/app"\n'
                'remote = "https://github.com/org/app.git"\ndescription = "app"\ncheck = ["true"]\n',
                encoding="utf-8",
            )
            env_without_base_url = {k: v for k, v in os.environ.items() if k != "OPENAI_BASE_URL"}
            env_without_base_url["OPENAI_API_KEY"] = "sk-test-key"
            with (
                mock.patch.dict(os.environ, env_without_base_url, clear=True),
                mock.patch("garden.control.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.control.doctor._check_cloud_machine_identity", return_value=("garden-bot", None)),
                mock.patch("garden.control.doctor._bwrap_usable", return_value=True),
            ):
                code, items = run_cloud_worker_doctor(catalog, skip_network=False)
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["agent_env_allow"].status, "ok", by_id["agent_env_allow"].detail)
            self.assertEqual(code, 0)

    def test_state_store_rejects_directory_named_state_json_and_blank_command_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Directory named state.json in DirectoryStateStore
            dstore = DirectoryStateStore(tmp_path / "dir_store", hub_id="hub-a")
            (dstore.directory / "state.json").mkdir(parents=True)
            with self.assertRaises(StateStoreError):
                dstore.read()

            # Blank stdout from CommandStateStore.read_command raises StateStoreError
            blank_script = tmp_path / "blank.py"
            blank_script.write_text("pass\n", encoding="utf-8")
            cstore = CommandStateStore(
                (sys.executable, str(blank_script)),
                (sys.executable, str(blank_script)),
                hub_id="hub-a",
            )
            with self.assertRaises(StateStoreError):
                cstore.read()

    def test_multi_step_work_counts_all_agent_steps_and_cas_reservation_is_atomic_and_idempotent(self) -> None:
        # Multi-step agent flow (agent_steps_executed=2) consumes 2 run slots and charges cost once
        st = empty_worker_state(hub_id="hub-a")
        _record_work_usage_payload(
            st,
            {
                "usage": {"input_tokens": 200, "output_tokens": 100, "cost_usd": 0.65, "cost_unknown": False},
                "max_cost_usd": 2.0,
                "agent_steps_executed": 2,
                "skipped_duplicate": False,
            },
            date_str="2026-12-08",
        )
        entry = get_daily_ledger_entry(st, date_str="2026-12-08")
        self.assertEqual(entry["runs"], 2)
        self.assertAlmostEqual(entry["cost_usd"], 0.65)

        # Atomic pre-launch CAS reservation prevents concurrent runners from exceeding daily_max_runs=1
        with tempfile.TemporaryDirectory() as tmp:
            store = DirectoryStateStore(Path(tmp) / "shared", hub_id="hub-a")
            ok1, reason1, _ = reserve_state_store_run(
                store,
                daily_cost_usd=10.0,
                daily_max_runs=1,
                date_str="2026-12-08",
                reservation_id="res-1",
            )
            self.assertTrue(ok1)
            self.assertIsNone(reason1)
            ok2, reason2, _ = reserve_state_store_run(
                store,
                daily_cost_usd=10.0,
                daily_max_runs=1,
                date_str="2026-12-08",
                reservation_id="res-2",
            )
            self.assertFalse(ok2)
            self.assertIn("daily_max_runs_reached", reason2 or "")

            # Idempotent reconciliation with same exec_id never double-charges
            entries = [
                {
                    "exec_id": "exec-abc",
                    "date": "2026-12-08",
                    "cost_usd": 0.55,
                    "cost_unknown": False,
                    "fallback_max_cost_usd": 1.0,
                    "runs_delta": 0,
                }
            ]
            reconcile_state_store_usage(store, entries)
            reconcile_state_store_usage(store, entries)
            snap = store.read()
            final_entry = get_daily_ledger_entry(snap.data, date_str="2026-12-08")
            self.assertEqual(final_entry["runs"], 1)
            self.assertAlmostEqual(final_entry["cost_usd"], 0.55)

    def test_watch_pr_live_budget_predicate_blocks_nested_fix_without_needs_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(
                Path(tmp) / "target", remote_url="https://github.com/org/app.git"
            )
            snapshot = PrSnapshot(
                number=19,
                url="https://github.com/org/app/pull/19",
                state="OPEN",
                is_draft=False,
                is_cross_repository=False,
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
                head_ref_name="garden/fix-19",
                base_ref_name="main",
                head_ref_oid="b" * 40,
                checks=(
                    PrCheckItem(
                        name="ci",
                        status="failed",
                        conclusion="FAILURE",
                        details_url="",
                    ),
                ),
                findings=(),
                review_decision="",
                review_pending=False,
                review_threads_complete=True,
                review_threads_error=None,
            )
            with (
                mock.patch("garden.control.pr_watch._hydrate_pr_watch_round_state", return_value=(0, set(), None, True, None)),
                mock.patch("garden.control.pr_watch._fetch_authenticated_pr_watch_login", return_value="garden-bot"),
                mock.patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                mock.patch("garden.control.pr_watch._set_pr_managed_label") as set_lbl,
                mock.patch("garden.control.pr_watch._run_pr_fix_round") as run_round,
            ):
                res = watch_pr(
                    repo,
                    19,
                    once=True,
                    can_run_agent_fix=lambda: (False, "daily_max_runs_reached:1/1"),
                )
            self.assertEqual(res["status"], "waiting")
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("daily_max_runs_reached:1/1", res["reasons"])
            set_lbl.assert_not_called()
            run_round.assert_not_called()

    def test_in_flight_cost_reservation_and_pending_usage_flush_before_nested_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DirectoryStateStore(Path(tmp) / "shared_cost", hub_id="hub-a")
            now_ts = 1796731200.0
            # Runner 1 reserves 1 run + $5.00 in-flight cost against daily_cost_usd=5.0
            ok1, r1, _ = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-r1",
                reserved_cost_usd=5.0,
                now_ts=now_ts,
            )
            self.assertTrue(ok1)
            self.assertIsNone(r1)

            # Runner 2 tries to reserve concurrently while Runner 1's $5.00 is still in flight -> BLOCKED!
            ok2, r2, _ = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-r2",
                reserved_cost_usd=1.0,
                now_ts=now_ts + 10,
            )
            self.assertFalse(ok2)
            self.assertIn("daily_cost_limit_reached", r2 or "")

            # Runner 1 completes having actually spent $5.00 (pending in-cycle usage entry)
            # and tries to reserve a nested PR fix -> pending usage is flushed BEFORE check and BLOCKS!
            pending = [
                {
                    "exec_id": "issue-step-1",
                    "date": "2026-12-08",
                    "cost_usd": 5.0,
                    "cost_unknown": False,
                    "fallback_max_cost_usd": 5.0,
                    "runs_delta": 0,
                    "settle_reservation_id": "res-r1",
                }
            ]
            ok_nested, r_nested, snap_after = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-nested",
                reserved_cost_usd=1.0,
                pending_entries=pending,
                now_ts=now_ts + 20,
            )
            self.assertFalse(ok_nested)
            self.assertIn("daily_cost_limit_reached", r_nested or "")
            # Pending usage was durably persisted and res-r1 settled
            self.assertNotIn("res-r1", snap_after.data["in_flight_reservations"])
            self.assertAlmostEqual(
                get_daily_ledger_entry(snap_after.data, date_str="2026-12-08")["cost_usd"], 5.0
            )

    def test_multi_step_issue_flow_blocks_second_agent_step_when_daily_max_runs_is_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = DirectoryStateStore(tmp_path / "st", hub_id="cloud-hub")
            repo = _init_git_repo(
                tmp_path / "app", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            snap = store.read()
            cycle_entries: list[dict] = []

            def reserve_fn(kind: str, *, reserved_cost_usd: float = 0.0, runs_delta: int = 1):
                ok_r, reason_r, fresh = reserve_state_store_run(
                    store,
                    daily_cost_usd=10.0,
                    daily_max_runs=1,
                    date_str="2026-12-08",
                    reservation_id=f"res-{kind}-{len(cycle_entries)}",
                    reserved_cost_usd=reserved_cost_usd,
                    runs_delta=runs_delta,
                    pending_entries=cycle_entries,
                )
                snap.data.clear()
                snap.data.update(fresh.data)
                return ok_r, reason_r, False, (f"res-{kind}" if ok_r else None)

            step_gates: list[tuple[bool, str | None]] = []

            def fake_multi_step_work(*args, **kwargs):
                before_step = kwargs["before_agent_step"]
                on_usage = kwargs["on_usage"]
                # Step 1 allowed (consumes pre-launch reservation)
                g1 = before_step({"step_id": "implement", "max_cost_usd": 1.0})
                step_gates.append(g1)
                on_usage(
                    {
                        "usage": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.4, "cost_unknown": False},
                        "max_cost_usd": 1.0,
                        "agent_steps_executed": 1,
                        "skipped_duplicate": False,
                    }
                )
                # Step 2 (fix_and_retry) must be blocked by daily_max_runs=1!
                g2 = before_step({"step_id": "fix_retry", "max_cost_usd": 1.0})
                step_gates.append(g2)
                return {"verdict": "NEEDS_HUMAN", "exit_code": 4}

            ready_issue = {
                "number": 88,
                "title": "Multi-step issue",
                "body": "",
                "url": "https://github.com/org/app/issues/88",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker.work_issue", side_effect=fake_multi_step_work),
            ):
                poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=snap.data,
                    daily_cost_usd=10.0,
                    daily_max_runs=1,
                    reserve_agent_run=reserve_fn,
                    cycle_usage_entries=cycle_entries,
                )
            self.assertEqual(step_gates[0], (True, None))
            self.assertFalse(step_gates[1][0])
            self.assertIn("daily_max_runs_reached", step_gates[1][1] or "")

    def test_projected_cost_blocks_overlapping_reservations_and_step1_settles_cost_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = DirectoryStateStore(tmp_path / "proj", hub_id="cloud-hub")
            now_ts = 1796731200.0
            # With $5 limit, Runner 1 reserves $4; Runner 2 requesting $4 ($4+$4=$8 > $5) MUST be blocked!
            ok1, _, _ = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-a",
                reserved_cost_usd=4.0,
                now_ts=now_ts,
            )
            self.assertTrue(ok1)
            ok2, r2, _ = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-b",
                reserved_cost_usd=4.0,
                now_ts=now_ts + 5,
            )
            self.assertFalse(ok2)
            self.assertIn("daily_cost_limit_would_exceed", r2 or "")

        # Issue launch (run slot) + Step 1 cost reservation -> Step 1 completion settles the cost reservation!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = DirectoryStateStore(tmp_path / "settle", hub_id="cloud-hub")
            repo = _init_git_repo(
                tmp_path / "app", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            snap = store.read()
            cycle_entries: list[dict] = []
            seq = [0]

            def reserve_fn(kind: str, *, reserved_cost_usd: float = 0.0, runs_delta: int = 1):
                seq[0] += 1
                rid = f"res-{kind}-{seq[0]}"
                ok_r, reason_r, fresh = reserve_state_store_run(
                    store,
                    daily_cost_usd=5.0,
                    daily_max_runs=5,
                    date_str="2026-12-08",
                    reservation_id=rid,
                    reserved_cost_usd=reserved_cost_usd,
                    runs_delta=runs_delta,
                    pending_entries=cycle_entries,
                )
                snap.data.clear()
                snap.data.update(fresh.data)
                return ok_r, reason_r, False, (rid if ok_r else None)

            def fake_work(*args, **kwargs):
                g1 = kwargs["before_agent_step"]({"step_id": "impl", "max_cost_usd": 4.0})
                self.assertEqual(g1, (True, None))
                kwargs["on_usage"](
                    {
                        "usage": {"input_tokens": 50, "output_tokens": 20, "cost_usd": 0.5, "cost_unknown": False},
                        "max_cost_usd": 4.0,
                        "agent_steps_executed": 1,
                        "skipped_duplicate": False,
                    }
                )
                return {"verdict": "SATISFIED", "exit_code": 0}

            ready_issue = {
                "number": 91,
                "title": "Settle cost reservation",
                "body": "",
                "url": "https://github.com/org/app/issues/91",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker._remove_ready_label", return_value=None),
                mock.patch("garden.control.worker.work_issue", side_effect=fake_work),
            ):
                poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=snap.data,
                    daily_cost_usd=5.0,
                    daily_max_runs=5,
                    reserve_agent_run=reserve_fn,
                    cycle_usage_entries=cycle_entries,
                )
            reconciled = reconcile_state_store_usage(store, cycle_entries)
            # The $4.00 in-flight cost reservation was settled cleanly; $4.50 remains available!
            self.assertEqual(reconciled.data["in_flight_reservations"], {})
            self.assertAlmostEqual(
                get_daily_ledger_entry(reconciled.data, date_str="2026-12-08")["cost_usd"], 0.5
            )
            ok_next, _, _ = reserve_state_store_run(
                store,
                daily_cost_usd=5.0,
                daily_max_runs=5,
                date_str="2026-12-08",
                reservation_id="res-next",
                reserved_cost_usd=4.0,
            )
            self.assertTrue(ok_next)

    def test_rejected_step_cost_reservation_does_not_consume_daily_run_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = DirectoryStateStore(tmp_path / "atomic", hub_id="cloud-hub")
            repo = _init_git_repo(
                tmp_path / "app", remote_url="https://github.com/org/app.git"
            )
            target = WorkerTarget(
                repo_id="app",
                root=repo,
                repo_identity="github.com/org/app",
                gh_repo="org/app",
                hub_id="cloud-hub",
            )
            snap = store.read()
            cycle_entries: list[dict] = []

            def reserve_fn(kind: str, *, reserved_cost_usd: float = 0.0, runs_delta: int = 1):
                rid = f"res-{kind}"
                ok_r, reason_r, fresh = reserve_state_store_run(
                    store,
                    daily_cost_usd=5.0,
                    daily_max_runs=1,
                    date_str="2026-12-08",
                    reservation_id=rid,
                    reserved_cost_usd=reserved_cost_usd,
                    runs_delta=runs_delta,
                    pending_entries=cycle_entries,
                )
                snap.data.clear()
                snap.data.update(fresh.data)
                return ok_r, reason_r, False, (rid if ok_r else None)

            gate_results: list[tuple[bool, str | None]] = []

            def fake_work(*args, **kwargs):
                # Step cap $6 exceeds daily_cost_usd $5 -> rejected atomically BEFORE agent starts
                gate_results.append(
                    kwargs["before_agent_step"]({"step_id": "expensive", "max_cost_usd": 6.0})
                )
                return {"verdict": "NEEDS_HUMAN", "agent_steps_executed": 0, "exit_code": 4}

            ready_issue = {
                "number": 95,
                "title": "Expensive step",
                "body": "",
                "url": "https://github.com/org/app/issues/95",
                "createdAt": "2026-12-08T11:00:00Z",
                "state": "OPEN",
                "labels": [{"name": "garden:ready"}],
            }
            with (
                mock.patch("garden.control.worker._fetch_open_prs_for_care", return_value=([], True, None)),
                mock.patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
                mock.patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue], True, None)),
                mock.patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner", False)),
                mock.patch("garden.control.worker._fetch_issue_claim_comments", return_value=[]),
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker.work_issue", side_effect=fake_work),
            ):
                poll_worker_once(
                    [target],
                    runner_id="cloud-ci",
                    own_pr_authors=frozenset({"garden-bot"}),
                    own_pr_authors_by_host={"github.com": frozenset({"garden-bot"})},
                    clock=lambda: 1796731200.0,
                    state_data=snap.data,
                    daily_cost_usd=5.0,
                    daily_max_runs=1,
                    reserve_agent_run=reserve_fn,
                    cycle_usage_entries=cycle_entries,
                )
            self.assertFalse(gate_results[0][0])
            self.assertIn("daily_cost_limit_would_exceed", gate_results[0][1] or "")
            # Run slot was NOT leaked when cost reservation failed before agent invocation!
            after = store.read()
            self.assertEqual(get_daily_ledger_entry(after.data, date_str="2026-12-08")["runs"], 0)
            self.assertEqual(after.data["in_flight_reservations"], {})


if __name__ == "__main__":
    unittest.main()
