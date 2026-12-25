"""Tests for MVP-9 Step 2: multi-plane safety (hub markers, claim guard, clean clone cache, per-plane locks)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import garden.control.worker as worker
from garden.core.artifacts import render_summary_markdown
from garden.control.fleet import collect_fleet_status
from garden.control.hub import add_hub_target, default_plane_lock_file, init_hub, sync_clean_clone
from garden.control.report import (
    filter_trusted_claim_comments,
    find_earlier_foreign_active_claim,
    find_foreign_active_claim,
    find_satisfied_marker,
    parse_claim_markers,
    parse_garden_markers,
    render_claim_marker,
)
from garden.control.work import work_issue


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

    def test_claim_marker_roundtrip_ttl_race_and_author_filtering(self) -> None:
        c_a = render_claim_marker(hub_id="hub-a", issue_number=10, ts=1000)
        parsed = parse_claim_markers(c_a)
        self.assertEqual(
            parsed,
            [{"hub": "hub-a", "issue": "10", "status": "active", "ts": "1000"}],
        )

        # Hub B sees Hub A's non-expired active claim -> yields
        self.assertEqual(
            find_foreign_active_claim([c_a], own_hub_id="hub-b", now=1100, ttl_sec=600),
            "hub-a",
        )
        # In-repo worker (own_hub_id=None) also yields to Hub A's active claim
        self.assertEqual(
            find_foreign_active_claim([c_a], own_hub_id=None, now=1100, ttl_sec=600),
            "hub-a",
        )
        # Once TTL expires, Hub A's abandoned claim no longer blocks Hub B
        self.assertIsNone(
            find_foreign_active_claim([c_a], own_hub_id="hub-b", now=2000, ttl_sec=600)
        )
        # Missing or malformed `ts` is treated as expired (fail-safe against stuck claims)
        ts_less = "<!-- garden:claim v1 hub=hub-a issue=10 status=active -->"
        self.assertIsNone(
            find_foreign_active_claim([ts_less], own_hub_id="hub-b", now=1100, ttl_sec=600)
        )
        # Hub A sees its own claim -> proceeds
        self.assertIsNone(
            find_foreign_active_claim([c_a], own_hub_id="hub-a", now=1100, ttl_sec=600)
        )
        # Once released, Hub B may proceed immediately
        c_rel = render_claim_marker(hub_id="hub-a", issue_number=10, status="released", ts=1050)
        self.assertIsNone(
            find_foreign_active_claim([c_a, c_rel], own_hub_id="hub-b", now=1100, ttl_sec=600)
        )

        # Race arbitration: Hub A posted at 1000, Hub B posted at 1001 -> Hub B sees Hub A as earlier winner
        c_b = render_claim_marker(hub_id="hub-b", issue_number=10, ts=1001)
        self.assertEqual(
            find_earlier_foreign_active_claim([c_a, c_b], own_hub_id="hub-b", own_ts=1001, now=1005),
            "hub-a",
        )
        self.assertIsNone(
            find_earlier_foreign_active_claim([c_a, c_b], own_hub_id="hub-a", own_ts=1000, now=1005)
        )

        # Untrusted commenter cannot forge a claim; OWNER / trusted_reviewers are accepted
        raw_comments = [
            {"author": {"login": "stranger"}, "authorAssociation": "NONE", "body": c_a},
            {"author": {"login": "maintainer"}, "authorAssociation": "OWNER", "body": c_b},
        ]
        filtered = filter_trusted_claim_comments(raw_comments)
        self.assertEqual(filtered, [c_b])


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

            # 2. Second sync fetches v2, updates local refs/heads/main, and wipes dirty/untracked files
            cloned2 = sync_clean_clone(str(bare), cache, "demo-app")
            self.assertEqual(cloned2, cloned)
            self.assertEqual(_git(cloned2, "rev-parse", "HEAD"), sha_v2)
            self.assertEqual(_git(cloned2, "rev-parse", "refs/heads/main"), sha_v2)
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

    def test_worker_pre_exec_yields_to_trusted_foreign_claim_and_ignores_forged_claim(self) -> None:
        target = worker.WorkerTarget(
            repo_id="demo",
            root=Path("/tmp"),
            repo_identity="github.com/o/r",
            gh_repo="o/r",
            hub_id="hub-b",
        )
        foreign_comment = render_claim_marker(hub_id="hub-a", issue_number=7)
        # 1. Forged claim from unprivileged commenter (NONE) is ignored -> eligible!
        forged_payload = {
            "state": "OPEN",
            "labels": [{"name": "garden:ready"}],
            "comments": [
                {"author": {"login": "outsider"}, "authorAssociation": "NONE", "body": foreign_comment}
            ],
        }
        with patch(
            "garden.control.worker._run_gh",
            return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(forged_payload), stderr=""),
        ):
            ok_forged, reason_forged, _ = worker._verify_issue_still_eligible(
                target,
                7,
                ready_label="garden:ready",
                paused_label="garden:paused",
            )
        self.assertTrue(ok_forged, reason_forged)

        # 2. Authorized claim from OWNER causes both Control Plane and In-repo workers to yield
        trusted_payload = {
            "state": "OPEN",
            "labels": [{"name": "garden:ready"}],
            "comments": [
                {"author": {"login": "owner"}, "authorAssociation": "OWNER", "body": foreign_comment}
            ],
        }
        for candidate_target in (
            target,
            worker.WorkerTarget(
                repo_id="demo",
                root=Path("/tmp"),
                repo_identity="github.com/o/r",
                gh_repo="o/r",
                hub_id=None,
            ),
        ):
            with patch(
                "garden.control.worker._run_gh",
                return_value=subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps(trusted_payload), stderr=""
                ),
            ):
                ok, reason, is_err = worker._verify_issue_still_eligible(
                    candidate_target,
                    7,
                    ready_label="garden:ready",
                    paused_label="garden:paused",
                )
            self.assertFalse(ok)
            self.assertFalse(is_err)
            self.assertEqual(reason, "claimed_by_other_hub:hub-a")

    def test_locked_worker_does_not_mutate_clean_clone_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_path = tmp_path / "plane.lock"
            hub = tmp_path / "hub"
            hub.mkdir()
            init_hub(hub, hub_id="ops-hub")
            with worker._acquire_worker_lock(lock_path) as held:
                self.assertTrue(held)
                with patch("garden.control.worker.resolve_worker_targets") as resolve_mock:
                    res = worker.run_worker(
                        catalog_path=hub / "garden.toml",
                        clean_clone_cache=tmp_path / "cache",
                        lock_file=lock_path,
                        once=True,
                    )
                resolve_mock.assert_not_called()
                self.assertEqual(res["status"], "locked")

    def test_foreign_claim_does_not_starve_slot_and_claim_is_released_with_garden_dir(self) -> None:
        ext_gdir = Path("/tmp/hub/gardens/demo")
        target = worker.WorkerTarget(
            repo_id="demo",
            root=Path("/tmp/demo"),
            repo_identity="github.com/o/r",
            gh_repo="o/r",
            garden_dir=ext_gdir,
            hub_id="hub-b",
        )
        raw_issues = [
            {
                "number": 10,
                "title": "Claimed by hub-a",
                "url": "https://github.com/o/r/issues/10",
                "state": "OPEN",
                "createdAt": "2026-01-01T00:00:00Z",
                "labels": [{"name": "garden:ready"}],
                "body": "",
            },
            {
                "number": 11,
                "title": "Available for hub-b",
                "url": "https://github.com/o/r/issues/11",
                "state": "OPEN",
                "createdAt": "2026-01-01T01:00:00Z",
                "labels": [{"name": "garden:ready"}],
                "body": "",
            },
        ]
        claim_calls: list[tuple[int, str]] = []
        work_calls: list[dict] = []

        def fake_admit(_target, num, **kwargs):
            if num == 10:
                return False, "claimed_by_other_hub:hub-a", False
            return True, "admitted", False

        def fake_claim(num, *, hub_id, status="active", **kwargs):
            claim_calls.append((num, status))
            return f"https://github.com/o/r/issues/{num}#comment", 1000

        def fake_work(root, **kwargs):
            work_calls.append(dict(kwargs))
            raise RuntimeError("simulated failure to verify finally claim release")

        with (
            patch("garden.control.worker._check_worker_target_flow_ready", return_value=None),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=(raw_issues, True, None)),
            patch("garden.control.worker._admit_issue_for_launch", side_effect=fake_admit),
            patch("garden.control.worker.post_github_claim_marker", side_effect=fake_claim),
            patch(
                "garden.control.worker._run_gh",
                return_value=subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps({"comments": []}), stderr=""
                ),
            ),
            patch("garden.control.worker.work_issue", side_effect=fake_work),
        ):
            res = worker.poll_worker_once(
                [target],
                max_issues=1,
                require_authorized_labeler=False,
            )

        # #10 was skipped due to hub-a's claim, so #11 got the single max_issues=1 slot!
        self.assertEqual(len(work_calls), 1)
        self.assertEqual(work_calls[0]["issue_number"], 11)
        # External target's garden_dir was forwarded into work_issue!
        self.assertEqual(work_calls[0]["garden_dir"], ext_gdir)
        # Even though work_issue raised, claim was posted as active AND released in finally!
        self.assertEqual(claim_calls, [(11, "active"), (11, "released")])
        self.assertIn(
            {"repo": "demo", "number": 10, "reason": "claimed_by_other_hub:hub-a"},
            res["skipped_issues"],
        )

    def test_work_issue_external_garden_dir_runs_cleanly_without_target_garden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "clean-app"
            hub_repo = tmp_path / "hub"
            target_repo.mkdir()
            hub_repo.mkdir()

            for repo_dir, remote in (
                (target_repo, "https://github.com/example/clean-app.git"),
                (hub_repo, "https://github.com/example/hub.git"),
            ):
                _git(repo_dir, "init", "-b", "main")
                _git(repo_dir, "config", "user.email", "t@example.com")
                _git(repo_dir, "config", "user.name", "T")
                _git(repo_dir, "remote", "add", "origin", remote)

            (target_repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            _git(target_repo, "add", ".")
            _git(target_repo, "commit", "-m", "init app")

            init_hub(hub_repo, hub_id="work-hub")
            add_hub_target(
                hub_repo,
                "https://github.com/example/clean-app.git",
                repo_id="clean-app",
                check_command=["python3", "-c", "print('ok')"],
            )
            gdir = hub_repo / "gardens" / "clean-app"
            spec_p = gdir / "specs" / "clean-app.md"
            spec_p.write_text(
                spec_p.read_text(encoding="utf-8").replace("status: draft", "status: approved"),
                encoding="utf-8",
            )
            _git(hub_repo, "add", ".")
            _git(hub_repo, "commit", "-m", "approve external spec")

            issue_file = tmp_path / "issue.json"
            issue_file.write_text(
                json.dumps({"number": 5, "title": "Check external", "body": "Verify"}),
                encoding="utf-8",
            )
            res = work_issue(
                target_repo,
                issue_file=issue_file,
                flow_name="verify",
                watch=False,
                dry_run=True,
                garden_dir=gdir,
            )
            self.assertEqual(res["verdict"], "SATISFIED")
            self.assertFalse((target_repo / ".garden").exists())

    def test_fleet_status_handles_external_catalog_entry_without_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "hub"
            hub.mkdir()
            _git(hub, "init", "-b", "main")
            _git(hub, "config", "user.email", "t@example.com")
            _git(hub, "config", "user.name", "T")
            init_hub(hub, hub_id="status-hub")
            add_hub_target(
                hub,
                "https://github.com/example/ext-app.git",
                repo_id="ext-app",
            )
            for spec_file in (hub / "gardens" / "ext-app" / "specs").glob("*.md"):
                spec_file.write_text(
                    spec_file.read_text(encoding="utf-8").replace("status: draft", "status: approved"),
                    encoding="utf-8",
                )
            _git(hub, "add", ".")
            _git(hub, "commit", "-m", "approve external spec")
            fleet = collect_fleet_status(
                hub / "garden.toml",
                tmp_path,
                include_self=False,
                skip_network=True,
            )
            self.assertFalse(fleet["has_errors"])
            self.assertEqual(len(fleet["gardens"]), 1)
            self.assertEqual(fleet["gardens"][0]["repo"], "ext-app")
            self.assertEqual(fleet["gardens"][0]["mode"], "external")
            self.assertEqual(fleet["gardens"][0]["doctor"]["exit_code"], 0)
            self.assertIn(fleet["gardens"][0]["health"], ("ok", "warn"))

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
