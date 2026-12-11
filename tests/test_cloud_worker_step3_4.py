"""MVP-11 Step 3–4 tests: Proposal Store mirrored into the state store, wake-up signal, worker.yml."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from garden.doctor import run_cloud_worker_doctor
from garden.hub import _render_hub_worker_workflow, read_intake_config, write_worker_workflow
from garden.intake import IntakeConfigError, list_proposals, reject_proposal, scan_intake, verify_adoption
from garden.proposal_store_sync import (
    ProposalStoreSyncError,
    migrate_local_store,
    parse_bundle,
    synced_proposal_store,
)
from garden.state_store import PROPOSAL_STORE_STATE_KEY, DirectoryStateStore
from garden.wake import WAKE_EVENT_TYPE, send_wake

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

    def test_store_survives_a_fresh_runner(self) -> None:
        pid = _scan_one(self.cp, self.catalog)
        remote = self._remote_files()
        self.assertTrue(any(rel.startswith(f"{pid}/") for rel in remote), remote.keys())
        self.assertNotIn("state.lock", remote)

        # A disposable runner starts without the local Proposal Store.
        shutil.rmtree(self.store_dir)
        listed = list_proposals(self.catalog)
        self.assertEqual([p["proposal_id"] for p in listed["proposals"]], [pid])

        # A write on the fresh runner is pushed back; other state store keys are kept.
        store = DirectoryStateStore(self.state_dir, hub_id=HUB_ID)
        snap = store.read()
        data = dict(snap.data)
        data["ledger"] = {"2026-12-11": {"cost_usd": 1.0, "runs": 1}}
        store.write(data, expected_version=snap.version)
        shutil.rmtree(self.store_dir)
        reject_proposal(self.catalog, pid, "noise")
        shutil.rmtree(self.store_dir)
        listed = list_proposals(self.catalog)
        self.assertEqual(listed["proposals"][0]["state"], "rejected")
        self.assertEqual(store.read().data["ledger"]["2026-12-11"]["runs"], 1)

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

    def test_concurrent_bundle_change_is_not_overwritten(self) -> None:
        _scan_one(self.cp, self.catalog)
        cfg = read_intake_config(self.catalog)
        store = DirectoryStateStore(self.state_dir, hub_id=HUB_ID)
        with self.assertRaisesRegex(ProposalStoreSyncError, "changed during this operation"):
            with synced_proposal_store(cfg, write=True):
                (self.store_dir / "receipts.jsonl").write_text("{}\n", encoding="utf-8")
                snap = store.read()
                data = dict(snap.data)
                data[PROPOSAL_STORE_STATE_KEY] = {"schema_version": 1, "files": {}}
                store.write(data, expected_version=snap.version)
        self.assertEqual(self._remote_files(), {})

    def test_bundle_paths_are_validated(self) -> None:
        for bad in ("../x", "/abs", "state.lock", "a/../b", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ProposalStoreSyncError):
                    parse_bundle({"schema_version": 1, "files": {bad: ""}})

    def test_migrate_local_store_once(self) -> None:
        other = self.tmp / "migrate"
        catalog = _init_control_plane(other)
        pid = _scan_one(other, catalog)  # local store
        state_dir = self.tmp / "state2"
        _use_state_store(catalog, f'backend = "directory"\npath = "{state_dir}"\n')
        cfg = read_intake_config(catalog)
        self.assertFalse(migrate_local_store(cfg, dry_run=True)["pushed"])
        res = migrate_local_store(cfg)
        self.assertTrue(res["pushed"])
        self.assertGreater(res["local_files"], 0)
        shutil.rmtree(other / ".garden" / "proposals")
        self.assertEqual(
            [p["proposal_id"] for p in list_proposals(catalog)["proposals"]], [pid]
        )
        # A different local store never overwrites the mirrored one.
        (other / ".garden" / "proposals" / "extra.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ProposalStoreSyncError, "refusing to overwrite"):
            migrate_local_store(cfg)


class CloudDoctorProposalStoreTests(unittest.TestCase):
    def test_local_proposal_store_is_rejected_for_cloud_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            catalog.write_text(
                catalog.read_text(encoding="utf-8").replace(
                    'garden_dir = "gardens/example-app"\n',
                    'garden_dir = "gardens/example-app"\ndescription = "example"\n',
                    1,
                ),
                encoding="utf-8",
            )
            _commit_all(cp, "describe target")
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


class WakeAndWorkflowTests(unittest.TestCase):
    def test_worker_workflow_accepts_wake_without_reading_payload(self) -> None:
        wf = _render_hub_worker_workflow(hub_id="h1", nursery_ref="v0.0.0")
        self.assertIn("repository_dispatch:\n    types: [garden-wake]", wf)
        self.assertNotIn("client_payload", wf)
        self.assertIn("group: garden-worker-h1", wf)
        self.assertIn("schedule:", wf)  # wake never replaces the periodic run
        self.assertIn("GARDEN_AGENT_NPM_PACKAGES", wf)
        self.assertIn("GARDEN_PSTACK_ADAPTER", wf)
        self.assertEqual(wf.count("CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"), 2)

    def test_claude_subscription_token_reaches_agent_but_not_checks(self) -> None:
        from garden.env_sanitize import build_allowed_env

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
            with mock.patch("garden.wake.subprocess.run", return_value=ok) as run:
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
