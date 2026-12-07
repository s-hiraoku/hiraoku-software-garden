"""Tests for MVP-9 Step 2: multi-plane safety (hub markers, claim guard, clean clone cache, per-plane locks)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import garden.worker as worker
from garden.artifacts import render_summary_markdown
from garden.hub import default_plane_lock_file, init_hub, sync_clean_clone
from garden.report import (
    find_foreign_active_claim,
    find_satisfied_marker,
    parse_claim_markers,
    parse_garden_markers,
    render_claim_marker,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class TestHubMarkersAndClaimGuard(unittest.TestCase):
    def _base_run_data(self, *, hub_id: str | None = None) -> dict:
        data = {
            "schema_version": 1,
            "run_id": "20261207T000000Z-abcdef12",
            "idempotency_key": "abcdef1234567890",
            "flow": "verify",
            "flow_scope": "all_specs",
            "verdict": "SATISFIED",
            "target": {"commit": "a" * 40, "evaluation_criteria_changed": False},
            "trigger": {"event": "pull_request"},
        }
        if hub_id is not None:
            data["control_plane"] = {"mode": "external", "hub_id": hub_id}
        return data

    def test_v1_marker_emits_explicit_hub_id_and_preserves_in_repo_compatibility(self) -> None:
        # In-repo mode: no hub= attribute
        in_repo_md = render_summary_markdown(self._base_run_data(hub_id=None))
        in_repo_markers = parse_garden_markers(in_repo_md)
        self.assertEqual(len(in_repo_markers), 1)
        self.assertNotIn("hub", in_repo_markers[0])

        # External mode with explicit hub_id: emits hub=<hub_id>
        hub_a_md = render_summary_markdown(self._base_run_data(hub_id="personal-hub"))
        hub_a_markers = parse_garden_markers(hub_a_md)
        self.assertEqual(len(hub_a_markers), 1)
        self.assertEqual(hub_a_markers[0]["hub"], "personal-hub")

        # Strict isolation in find_satisfied_marker
        comments = [in_repo_md, hub_a_md]
        m_in_repo = find_satisfied_marker(comments, "abcdef1234567890", hub_id=None)
        self.assertIsNotNone(m_in_repo)
        assert m_in_repo is not None
        self.assertNotIn("hub", m_in_repo)

        m_hub_a = find_satisfied_marker(comments, "abcdef1234567890", hub_id="personal-hub")
        self.assertIsNotNone(m_hub_a)
        assert m_hub_a is not None
        self.assertEqual(m_hub_a["hub"], "personal-hub")

        # Foreign plane B must NOT match hub-a or in-repo markers!
        self.assertIsNone(
            find_satisfied_marker(comments, "abcdef1234567890", hub_id="team-hub")
        )

    def test_invalid_hub_id_never_leaks_into_marker(self) -> None:
        md = render_summary_markdown(self._base_run_data(hub_id="INVALID HUB!-->"))
        markers = parse_garden_markers(md)
        self.assertEqual(len(markers), 1)
        self.assertNotIn("hub", markers[0])

    def test_claim_marker_roundtrip_and_foreign_plane_yield(self) -> None:
        c_a = render_claim_marker(hub_id="hub-a", issue_number=10)
        parsed = parse_claim_markers(c_a)
        self.assertEqual(parsed, [{"hub": "hub-a", "issue": "10", "status": "active"}])

        # Hub B sees Hub A's active claim -> yields
        self.assertEqual(
            find_foreign_active_claim([c_a], own_hub_id="hub-b"), "hub-a"
        )
        # Hub A sees its own claim -> proceeds
        self.assertIsNone(find_foreign_active_claim([c_a], own_hub_id="hub-a"))
        # Once released, Hub B may proceed
        c_rel = render_claim_marker(hub_id="hub-a", issue_number=10, status="released")
        self.assertIsNone(find_foreign_active_claim([c_a, c_rel], own_hub_id="hub-b"))


class TestCleanCloneCacheAndPerPlaneLocks(unittest.TestCase):
    def test_sync_clean_clone_initial_update_and_dirty_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare = tmp_path / "upstream.git"
            seed = tmp_path / "seed"
            cache = tmp_path / "cache"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
            _git(seed, "config", "user.email", "t@example.com")
            _git(seed, "config", "user.name", "T")
            (seed / "README.md").write_text("v1\n", encoding="utf-8")
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "v1")
            _git(seed, "push", "origin", "main")
            sha_v1 = _git(seed, "rev-parse", "HEAD")

            # 1. Initial clone
            cloned = sync_clean_clone(str(bare), cache, "demo-app")
            self.assertEqual(_git(cloned, "rev-parse", "HEAD"), sha_v1)
            self.assertEqual((cloned / "README.md").read_text(encoding="utf-8"), "v1\n")

            # Dirty the cached clone & push v2 upstream
            (cloned / "untracked.tmp").write_text("junk\n", encoding="utf-8")
            (cloned / "README.md").write_text("dirty\n", encoding="utf-8")
            (seed / "README.md").write_text("v2\n", encoding="utf-8")
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "v2")
            _git(seed, "push", "origin", "main")
            sha_v2 = _git(seed, "rev-parse", "HEAD")

            # 2. Second sync fetches v2 and wipes dirty/untracked files cleanly
            cloned2 = sync_clean_clone(str(bare), cache, "demo-app")
            self.assertEqual(cloned2, cloned)
            self.assertEqual(_git(cloned2, "rev-parse", "HEAD"), sha_v2)
            self.assertEqual((cloned2 / "README.md").read_text(encoding="utf-8"), "v2\n")
            self.assertFalse((cloned2 / "untracked.tmp").exists())
            self.assertEqual(_git(cloned2, "status", "--porcelain"), "")

    def test_per_plane_lock_files_are_distinct_and_concurrently_acquirable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub_a = tmp_path / "hub-a"
            hub_b = tmp_path / "hub-b"
            hub_a.mkdir()
            hub_b.mkdir()
            init_hub(hub_a, hub_id="plane-alpha")
            init_hub(hub_b, hub_id="plane-beta")

            lock_a = default_plane_lock_file(hub_a / "garden.toml")
            lock_b = default_plane_lock_file(hub_b / "garden.toml")
            self.assertNotEqual(lock_a, lock_b)
            self.assertIn("plane-alpha", str(lock_a))
            self.assertIn("plane-beta", str(lock_b))

            # Both planes can hold locks concurrently without blocking each other
            local_lock_a = tmp_path / "locks" / "plane-alpha" / "worker.lock"
            local_lock_b = tmp_path / "locks" / "plane-beta" / "worker.lock"
            with worker._acquire_worker_lock(local_lock_a) as acq_a:
                self.assertTrue(acq_a)
                with worker._acquire_worker_lock(local_lock_b) as acq_b:
                    self.assertTrue(acq_b)

    def test_worker_pre_exec_yields_when_foreign_hub_claim_marker_present(self) -> None:
        target = worker.WorkerTarget(
            repo_id="demo",
            root=Path("/tmp"),
            repo_identity="github.com/o/r",
            gh_repo="o/r",
            hub_id="hub-b",
        )
        foreign_comment = render_claim_marker(hub_id="hub-a", issue_number=7)
        payload = {
            "state": "OPEN",
            "labels": [{"name": "garden:ready"}],
            "comments": [{"body": foreign_comment}],
        }
        with patch(
            "garden.worker._run_gh",
            return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr=""),
        ):
            ok, reason, is_err = worker._verify_issue_still_eligible(
                target,
                7,
                ready_label="garden:ready",
                paused_label="garden:paused",
            )
        self.assertFalse(ok)
        self.assertFalse(is_err)
        self.assertEqual(reason, "claimed_by_other_hub:hub-a")

    def test_resolve_worker_targets_external_mode_requires_cache_or_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp) / "hub"
            hub.mkdir()
            init_hub(hub, hub_id="ops-hub")
            (hub / "gardens" / "ext-app").mkdir(parents=True)
            (hub / "gardens" / "ext-app" / "garden.toml").write_text("schema_version = 1\n", encoding="utf-8")
            with (hub / "garden.toml").open("a", encoding="utf-8") as fh:
                fh.write(
                    '\n[repositories.ext-app]\n'
                    'mode = "external"\n'
                    'remote = "https://github.com/o/ext-app.git"\n'
                    'description = "Ext app"\n'
                    'garden_dir = "gardens/ext-app"\n'
                )

            valid, skipped = worker.resolve_worker_targets(
                catalog_path=hub / "garden.toml",
                workspace=None,
                clean_clone_cache=None,
            )
            self.assertEqual(valid, [])
            self.assertEqual(
                skipped,
                [{"repo": "ext-app", "reason": "external_requires_clean_clone_cache_or_path"}],
            )


if __name__ == "__main__":
    unittest.main()
