"""MVP-11 Step 2 tests: pluggable state store, worker.yml, cloud doctor, and fleet status."""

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
from garden.control.state_store import (
    CommandStateStore,
    DirectoryStateStore,
    GitBranchStateStore,
    StateStoreConflictError,
    StateStoreError,
    _git_state_env,
    open_state_store,
)
from garden.control.work import _count_executed_agent_steps
from garden.control.worker import run_worker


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

            # First write creates orphan branch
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
            self.assertEqual(snap1.data["pr_care"]["github.com/org/app#pr7"], 1700000100.0)
            self.assertEqual(snap1.data["last_run"]["runner_id"], "cloud-ci")

            # Update from valid version succeeds
            snap1.data["pr_care"]["github.com/org/app#pr8"] = 1700000200.0
            sha2 = store.write(snap1.data, expected_version=sha1)
            self.assertNotEqual(sha1, sha2)

            # Stale expected_version fails with StateStoreConflictError (never force-pushes)
            with self.assertRaises(StateStoreConflictError):
                store.write(snap1.data, expected_version=sha1)

            # Remote branch still at sha2 with both entries
            snap2 = store.read()
            self.assertEqual(snap2.version, sha2)
            self.assertEqual(len(snap2.data["pr_care"]), 2)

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


class TestWorkerIntegration(unittest.TestCase):
    def test_run_worker_reports_an_unreadable_state_store_and_still_works_the_issue(self) -> None:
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
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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
                "title": "Work without the state store",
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
                mock.patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "admitted", False)),
                mock.patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1796731200)),
                mock.patch("garden.control.worker._run_gh", return_value=subprocess.CompletedProcess(["gh"], 0, '{"comments": []}', "")),
                mock.patch("garden.control.worker._remove_ready_label", return_value=None),
                mock.patch(
                    "garden.control.worker.work_issue", return_value={"verdict": "SATISFIED", "exit_code": 0}
                ) as mock_work,
            ):
                res = run_worker(
                    catalog_path=catalog,
                    workspace=tmp_path,
                    once=True,
                    runner_id="cloud-ci",
                    lock_file=tmp_path / "worker.lock",
                )
            mock_work.assert_called_once()
            self.assertEqual(res["exit_code"], 1)
            self.assertTrue(
                any("state_store_read_failed" in e["error"] for e in res["repo_errors"])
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

    def test_run_worker_persists_last_run_to_git_branch_state_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_bare = _init_bare_repo(tmp_path / "state.git")
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            _init_git_repo(tmp_path / "app", remote_url="https://github.com/org/app.git")
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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

            fleet = collect_fleet_status(
                catalog, tmp_path, include_self=False, skip_network=True
            )
            self.assertIn("worker", fleet)
            self.assertEqual(fleet["worker"]["hub_id"], "cloud-hub")
            self.assertEqual(fleet["worker"]["last_run"]["runner_id"], "cloud-ci")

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
            self.assertIn("timeout-minutes: 180", wf_text)
            self.assertIn("doctor --cloud-worker --json", wf_text)
            self.assertIn("worker --once --runner-id cloud-ci --clean-clone-cache .garden/clones --json", wf_text)
            self.assertIn("GARDEN_TARGET_TOKEN", wf_text)
            self.assertIn("GARDEN_STATE_TOKEN", wf_text)
            self.assertIn("gardens/*/runs/", wf_text)

            toml_text = (hub_dir / "garden.toml").read_text(encoding="utf-8")
            self.assertIn("[worker]", toml_text)
            self.assertIn('runner_id = "cloud-ci"', toml_text)
            self.assertNotRegex(toml_text, r"cost|daily|max_runtime")
            self.assertNotIn("API_KEY", wf_text)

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
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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

    def test_cloud_worker_doctor_fails_without_hub_id_or_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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
            self.assertEqual(by_id["state_store"].status, "warn")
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

    def test_state_store_fails_closed_on_corruption_and_hub_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DirectoryStateStore(Path(tmp) / "st", hub_id="hub-a")
            store.directory.mkdir(parents=True)

            store.state_file.write_text("{", encoding="utf-8")
            with self.assertRaises(StateStoreError):
                store.read()

            # Cross-hub hub_id mismatch -> StateStoreError
            store.state_file.write_text(
                json.dumps({"schema_version": 1, "hub_id": "other-hub"}),
                encoding="utf-8",
            )
            with self.assertRaises(StateStoreError):
                store.read()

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

    def test_status_reports_the_skipped_state_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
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
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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
                'timeout_sec = 60\n\n'
                '[workflow]\ndefault_agent = "codex_dev"\n\n'
                '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
                'forbidden_paths = [".garden/**", "specs/**"]\n'
                'max_retries = 1\nmax_duration_sec = 60\n'
                'require_checks = ["unit"]\n',
                encoding="utf-8",
            )
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "cloud-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\n\n'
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


if __name__ == "__main__":
    unittest.main()
