"""MVP-11 Step 3–4 tests: Proposal Store mirrored into the state store, wake-up signal, worker.yml."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from garden import __version__
from garden.control.doctor import run_cloud_worker_doctor
from garden.control.hub import _render_hub_worker_workflow, read_intake_config, write_worker_workflow
from garden.control.intake import (
    IntakeConfigError,
    check_proposal_file,
    list_proposals,
    reject_proposal,
    scan_intake,
    show_proposal,
    verify_adoption,
)
from garden.control.proposal_store_sync import (
    LEASE_TTL_SEC,
    ProposalStoreSyncError,
    migrate_local_store,
    parse_bundle,
    synced_proposal_store,
)
from garden.control.state_store import (
    PROPOSAL_STORE_STATE_KEY,
    DirectoryStateStore,
    StateSnapshot,
    empty_worker_state,
)
from garden.control.wake import WAKE_EVENT_TYPE, send_wake

from tests.test_proposal_intake import _commit_all, _init_control_plane, _make_proposal_md

HUB_ID = "example-garden-hub"


def _use_state_store(catalog: Path, state_toml: str) -> None:
    text = catalog.read_text(encoding="utf-8")
    text = text.replace(
        'store = ".garden/proposals"\n',
        'store = ".garden/proposals"\nstore_backend = "state_store"\n',
        1,
    )
    text += "\n[worker.state]\n" + state_toml
    catalog.write_text(text, encoding="utf-8")
    _commit_all(catalog.parent, "mirror proposal store into state store")


def _scan_one(cp: Path, catalog: Path, *, client_ref: str = "c-1") -> str:
    inbox = cp / ".garden" / "intake" / "inbox" / "signals"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / f"{client_ref}.md").write_bytes(
        _make_proposal_md(client_ref=client_ref, source_keys=f"mail:{client_ref}")
    )
    res = scan_intake(
        catalog, min_age_sec=0, now=datetime(2026, 12, 11, 6, 0, 0, tzinfo=timezone.utc)
    )
    assert res["exit_code"] == 0, res
    return res["processed"][0]["proposal_id"]


class ProposalStoreMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cp = self.tmp / "hub"
        self.catalog = _init_control_plane(self.cp)
        self.state_dir = self.tmp / "state"
        _use_state_store(self.catalog, f'backend = "directory"\npath = "{self.state_dir}"\n')
        self.store_dir = self.cp / ".garden" / "proposals"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _remote_files(self) -> dict[str, bytes]:
        snap = DirectoryStateStore(self.state_dir, hub_id=HUB_ID).read()
        return parse_bundle(snap.data.get(PROPOSAL_STORE_STATE_KEY))

    def test_config_requires_worker_state_and_hub_id(self) -> None:
        cfg = read_intake_config(self.catalog)
        self.assertEqual(cfg.store_backend, "state_store")
        self.assertEqual(cfg.store_state.backend, "directory")

        other = self.tmp / "other"
        catalog = _init_control_plane(other)
        text = catalog.read_text(encoding="utf-8").replace(
            'store = ".garden/proposals"\n',
            'store = ".garden/proposals"\nstore_backend = "state_store"\n',
        )
        catalog.write_text(text, encoding="utf-8")
        _commit_all(other, "no worker.state")
        with self.assertRaisesRegex(ValueError, r"requires \[worker.state\]"):
            read_intake_config(catalog)

        catalog.write_text(text.replace('store_backend = "state_store"', 'store_backend = "s3"'), encoding="utf-8")
        _commit_all(other, "bad backend")
        with self.assertRaisesRegex(ValueError, "store_backend must be one of"):
            read_intake_config(catalog)

    def test_store_survives_a_fresh_runner_and_never_touches_local_store(self) -> None:
        pid = _scan_one(self.cp, self.catalog)
        remote = self._remote_files()
        self.assertTrue(any(rel.startswith(f"{pid}/") for rel in remote), remote.keys())
        self.assertNotIn("state.lock", remote)
        # The configured local store is never used as the working copy.
        self.assertFalse(self.store_dir.exists())

        listed = list_proposals(self.catalog)
        self.assertEqual([p["proposal_id"] for p in listed["proposals"]], [pid])

        # A write keeps other state store keys (ledger) and releases the lease.
        store = DirectoryStateStore(self.state_dir, hub_id=HUB_ID)
        snap = store.read()
        data = dict(snap.data)
        data["ledger"] = {"2026-12-11": {"cost_usd": 1.0, "runs": 1}}
        store.write(data, expected_version=snap.version)
        reject_proposal(self.catalog, pid, "noise")
        self.assertEqual(list_proposals(self.catalog)["proposals"][0]["state"], "rejected")
        after = store.read().data
        self.assertEqual(after["ledger"]["2026-12-11"]["runs"], 1)
        self.assertNotIn("lease", after[PROPOSAL_STORE_STATE_KEY])

    def test_show_records_previewed_event(self) -> None:
        pid = _scan_one(self.cp, self.catalog)
        show_proposal(self.catalog, pid)
        events = self._remote_files()[f"{pid}/events.jsonl"].decode("utf-8")
        self.assertIn('"previewed"', events)

    def test_unreadable_state_store_fails_closed(self) -> None:
        _scan_one(self.cp, self.catalog)
        (self.state_dir / "state.json").write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(IntakeConfigError, "Proposal Store unavailable"):
            list_proposals(self.catalog)
        # The worker's adoption check raises too, so it never starts proposal-origin work.
        with self.assertRaises(IntakeConfigError):
            verify_adoption(
                self.catalog,
                expected_hub_id=HUB_ID,
                origin=mock.Mock(hub=HUB_ID),
                issue_title="t",
                issue_body_after_marker="b",
                work_ref="example-org/example-app#1",
            )

    def test_second_writer_fails_before_touching_inbox(self) -> None:
        cfg = read_intake_config(self.catalog)
        inbox = self.cp / ".garden" / "intake" / "inbox" / "signals"
        inbox.mkdir(parents=True)
        placed = inbox / "late.md"
        placed.write_bytes(_make_proposal_md(client_ref="late", source_keys="mail:late"))
        with synced_proposal_store(cfg, write=True):
            # Another checkout scans while this operation holds the lease.
            with self.assertRaisesRegex(IntakeConfigError, "in progress"):
                scan_intake(self.catalog, min_age_sec=0)
            self.assertTrue(placed.exists())  # still retryable
            self.assertFalse((self.cp / ".garden/intake/status/signals/late.json").exists())
        res = scan_intake(self.catalog, min_age_sec=0)
        self.assertEqual(res["processed"][0]["state"], "open")

    def test_expired_lease_is_taken_over_and_late_commit_is_refused(self) -> None:
        cfg = read_intake_config(self.catalog)
        store = DirectoryStateStore(self.state_dir, hub_id=HUB_ID)
        with self.assertRaisesRegex(ProposalStoreSyncError, "lease expired"):
            with synced_proposal_store(cfg, write=True, now=1000.0):
                # The holder stalls past the TTL; another operation takes over.
                with synced_proposal_store(cfg, write=True, now=1000.0 + LEASE_TTL_SEC + 1):
                    pass
        self.assertNotIn("lease", store.read().data[PROPOSAL_STORE_STATE_KEY])

    def test_writes_require_a_private_github_state_repository(self) -> None:
        other = self.tmp / "gh"
        catalog = _init_control_plane(other)
        _use_state_store(catalog, 'backend = "git_branch"\nrepository = "acme/garden-state"\nbranch = "garden-state"\n')
        with mock.patch(
            "garden.control.state_store.check_git_branch_repo_private",
            return_value=(False, "acme/garden-state is PUBLIC"),
        ), mock.patch("garden.control.state_store.GitBranchStateStore.write") as write, mock.patch(
            "garden.control.state_store.GitBranchStateStore.read",
            return_value=StateSnapshot(data=empty_worker_state(hub_id=HUB_ID), version=None),
        ):
            with self.assertRaisesRegex(IntakeConfigError, "PUBLIC"):
                reject_proposal(catalog, "P-20261211-0001", "noise")
            write.assert_not_called()

    def test_sender_check_does_not_need_the_state_store(self) -> None:
        (self.state_dir).mkdir(parents=True, exist_ok=True)
        (self.state_dir / "state.json").write_text("{not json", encoding="utf-8")
        f = self.tmp / "signals" / "c.md"
        f.parent.mkdir()
        f.write_bytes(_make_proposal_md(duplicate_of="P-20261211-0009"))
        res = check_proposal_file(f, catalog_path=self.catalog)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["deferred_checks"], ["duplicate_of"])

    def test_bundle_paths_are_validated(self) -> None:
        for bad in ("../x", "/abs", "state.lock", "a/../b", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ProposalStoreSyncError):
                    parse_bundle({"schema_version": 1, "files": {bad: ""}})

    def test_migrate_keeps_local_source_until_uploaded(self) -> None:
        other = self.tmp / "migrate"
        catalog = _init_control_plane(other)
        pid = _scan_one(other, catalog)  # local store
        state_dir = self.tmp / "state2"
        _use_state_store(catalog, f'backend = "directory"\npath = "{state_dir}"\n')
        # Reading before migration must not wipe the local source.
        self.assertEqual(list_proposals(catalog)["proposals"], [])
        cfg = read_intake_config(catalog)
        self.assertFalse(migrate_local_store(cfg, dry_run=True)["pushed"])
        res = migrate_local_store(cfg)
        self.assertTrue(res["pushed"])
        self.assertGreater(res["local_files"], 0)
        self.assertEqual(
            [p["proposal_id"] for p in list_proposals(catalog)["proposals"]], [pid]
        )
        # A different local store never overwrites the mirrored one.
        (other / ".garden" / "proposals" / "extra.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ProposalStoreSyncError, "refusing to overwrite"):
            migrate_local_store(cfg)


def _describe(catalog: Path) -> Path:
    catalog.write_text(
        catalog.read_text(encoding="utf-8").replace(
            'garden_dir = "gardens/example-app"\n',
            'garden_dir = "gardens/example-app"\ndescription = "example"\n',
            1,
        ),
        encoding="utf-8",
    )
    _commit_all(catalog.parent, "describe target")
    return catalog


class CloudDoctorProposalStoreTests(unittest.TestCase):
    def test_local_proposal_store_is_rejected_for_cloud_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _describe(_init_control_plane(cp))
            _, items = run_cloud_worker_doctor(catalog, skip_network=True)
            item = next(i for i in items if i.id == "proposal_store")
            self.assertEqual(item.status, "error")
            _use_state_store(catalog, f'backend = "directory"\npath = "{Path(tmp) / "state"}"\n')
            _, items = run_cloud_worker_doctor(catalog, skip_network=True)
            item = next(i for i in items if i.id == "proposal_store")
            self.assertEqual(item.status, "ok")

            _, items = run_cloud_worker_doctor(catalog, skip_network=True, repo_ids=("nope",))
            item = next(i for i in items if i.id == "agent_env_allow")
            self.assertEqual(item.status, "error")
            self.assertIn("unknown repository ID(s): nope", item.detail)

    def test_doctor_reads_intake_from_the_given_approval_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _describe(_init_control_plane(cp))
            _use_state_store(catalog, f'backend = "directory"\npath = "{Path(tmp) / "state"}"\n')
            subprocess.run(["git", "-C", str(cp), "branch", "-m", "main", "release"], check=True)
            _, items = run_cloud_worker_doctor(catalog, skip_network=True, approval_branch="release")
            item = next(i for i in items if i.id == "proposal_store")
            self.assertEqual(item.status, "ok", item.detail)

    def test_doctor_checks_the_default_agent_used_for_pr_care(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _describe(_init_control_plane(cp))
            gdef = cp / "gardens" / "example-app" / "garden.toml"
            gdef.write_text(
                gdef.read_text(encoding="utf-8")
                + '\n[agents.fixer]\nadapter = "custom"\ncommand = ["garden-missing-cli-xyz", "{prompt}"]\n'
                + '\n[workflow]\ndefault_agent = "fixer"\n',
                encoding="utf-8",
            )
            _commit_all(cp, "add default agent")
            _, items = run_cloud_worker_doctor(catalog, skip_network=True)
            item = next(i for i in items if i.id == "agent_env_allow")
            self.assertIn("garden-missing-cli-xyz", item.detail)


class WakeAndWorkflowTests(unittest.TestCase):
    def test_worker_workflow_accepts_wake_without_reading_payload(self) -> None:
        wf = _render_hub_worker_workflow(hub_id="h1", nursery_ref="v0.0.0")
        self.assertIn("repository_dispatch:\n    types: [garden-wake]", wf)
        self.assertNotIn("client_payload", wf)
        self.assertIn("group: garden-worker-h1", wf)
        self.assertIn("schedule:", wf)  # wake never replaces the periodic run
        self.assertIn("GARDEN_AGENT_NPM_PACKAGES", wf)
        self.assertIn("GARDEN_PSTACK_ADAPTER", wf)
        self.assertIn("uses: actions/checkout@v5", wf)
        self.assertIn("uses: actions/setup-python@v6", wf)
        self.assertIn("uses: actions/setup-node@v5", wf)
        self.assertIn("package-manager-cache: false", wf)
        self.assertIn("uses: actions/upload-artifact@v6", wf)
        self.assertIn("--clean-clone-cache .garden/clones", wf)
        self.assertEqual(wf.count("CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"), 4)

    def test_claude_subscription_token_reaches_agent_but_not_checks(self) -> None:
        from garden.core.env_sanitize import build_allowed_env

        src = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-x", "GH_TOKEN": "ghp_x"}
        agent_env = build_allowed_env(kind="agent", adapter="claude", source_env=src)
        self.assertEqual(agent_env.get("CLAUDE_CODE_OAUTH_TOKEN"), "sk-ant-oat-x")
        self.assertNotIn("GH_TOKEN", agent_env)
        check_env = build_allowed_env(
            kind="check", env_allow=("CLAUDE_CODE_OAUTH_TOKEN",), source_env=src
        )
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", check_env)

    def test_worker_workflow_for_existing_control_plane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "garden.toml"
            catalog.write_text('[hub]\nid = "hub-a"\nnursery_ref = "v9.9.9"\n', encoding="utf-8")
            res = write_worker_workflow(root)
            self.assertEqual(res["nursery_ref"], "v9.9.9")
            wf = (root / ".github" / "workflows" / "worker.yml").read_text(encoding="utf-8")
            self.assertIn("ref: v9.9.9", wf)
            self.assertIn("group: garden-worker-hub-a", wf)
            self.assertEqual(catalog.read_text(encoding="utf-8"), '[hub]\nid = "hub-a"\nnursery_ref = "v9.9.9"\n')
            with self.assertRaisesRegex(ValueError, "already exists"):
                write_worker_workflow(root)
            write_worker_workflow(root, nursery_ref="v1.2.3", force=True)
            self.assertIn("ref: v1.2.3", (root / ".github" / "workflows" / "worker.yml").read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, f"older than v{__version__}"):
                write_worker_workflow(root, nursery_ref="v0.6.2", force=True)
            write_worker_workflow(root, nursery_ref="main", force=True)  # branches are accepted
            catalog.write_text("[repositories]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "explicit \\[hub\\].id"):
                write_worker_workflow(root, force=True)

    def test_wake_sends_fixed_event_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/acme/cp.git"],
                check=True,
            )
            self.assertEqual(send_wake(root, dry_run=True)["repository"], "acme/cp")
            ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch("garden.control.wake.subprocess.run", return_value=ok) as run:
                res = send_wake(root, repository="other/plane")
            self.assertTrue(res["sent"])
            argv = run.call_args.args[0]
            self.assertEqual(
                argv,
                ["gh", "api", "-X", "POST", "repos/other/plane/dispatches", "-f", f"event_type={WAKE_EVENT_TYPE}"],
            )
            with self.assertRaises(ValueError):
                send_wake(root, repository="not a repo")


if __name__ == "__main__":
    unittest.main()


class TestControlPlaneApprovalFetchToken(unittest.TestCase):
    def test_token_goes_through_git_config_env_only(self) -> None:
        from unittest import mock
        from garden.control import pr_watch
        from garden.core.env_sanitize import FORBIDDEN_ENV_ALLOW_KEYS

        self.assertIn("GARDEN_CONTROL_PLANE_TOKEN", FORBIDDEN_ENV_ALLOW_KEYS)
        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            captured["env"] = kw["env"]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        base = {"GARDEN_CONTROL_PLANE_TOKEN": "tok123", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
        with mock.patch.dict(os.environ, base), mock.patch.object(
            pr_watch.subprocess, "run", side_effect=fake_run
        ):
            pr_watch._fetch_control_plane_approval(Path("/cp"), "https://github.com/o/cp", "main")
        self.assertNotIn("tok123", " ".join(captured["cmd"]))
        env = captured["env"]
        self.assertNotIn("GARDEN_CONTROL_PLANE_TOKEN", env)
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "a.b")  # existing entries are kept
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://github.com/o/cp.extraheader")
        self.assertTrue(env["GIT_CONFIG_VALUE_1"].startswith("AUTHORIZATION: basic "))

        with mock.patch.dict(os.environ, {"GARDEN_CONTROL_PLANE_TOKEN": "tok123"}), mock.patch.object(
            pr_watch.subprocess, "run", side_effect=fake_run
        ):
            pr_watch._fetch_control_plane_approval(Path("/cp"), "git@github.com:o/cp.git", "main")
        self.assertFalse(any("extraheader" in v for v in captured["env"].values()))

    def test_commit_identity_fallback_only_when_git_has_none(self) -> None:
        from unittest import mock
        from garden.control import pr_watch

        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EMAIL"))}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean, clear=True):
            os.environ.update({"HOME": tmp, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
            repo = Path(tmp) / "r"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            # Like an ephemeral CI runner: no usable identity.
            subprocess.run(["git", "-C", str(repo), "config", "user.name", ""], check=True)
            (repo / "f.txt").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
            bare = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "m"], capture_output=True, text=True)
            self.assertNotEqual(bare.returncode, 0)
            args = pr_watch._commit_identity_args(repo)
            self.assertIn("author.name=Software Garden", args)
            self.assertIn("committer.name=Software Garden", args)
            proc = subprocess.run(["git", "-C", str(repo), *args, "commit", "-qm", "m"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Op"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "op@example.invalid"], check=True)
            self.assertEqual(pr_watch._commit_identity_args(repo), [])  # the operator's identity wins

            # Only the committer is unresolved: the resolved author is kept as is.
            subprocess.run(["git", "-C", str(repo), "config", "user.name", ""], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "author.name", "Op"], check=True)
            args = pr_watch._commit_identity_args(repo)
            self.assertFalse(any(a.startswith("author.") for a in args))
            self.assertIn("committer.name=Software Garden", args)
            (repo / "g.txt").write_text("y\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "g.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), *args, "commit", "-qm", "m2"], check=True)
            log = subprocess.run(
                ["git", "-C", str(repo), "log", "-1", "--format=%an <%ae>|%cn <%ce>"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(log, "Op <op@example.invalid>|Software Garden <garden@local.invalid>")

    def test_worker_workflow_passes_job_token_for_control_plane(self) -> None:
        from garden.control.hub import _render_hub_worker_workflow

        text = _render_hub_worker_workflow(hub_id="h", nursery_ref="v0.6.1")
        self.assertEqual(text.count("GARDEN_CONTROL_PLANE_TOKEN: ${{ github.token }}"), 2)
