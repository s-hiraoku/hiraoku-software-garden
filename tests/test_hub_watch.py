"""Tests for `garden hub watch` and production `hub-watch.yml` workflow generation (MVP-9)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.cli import main as cli_main
from garden.core.engine import EngineRunResult
from garden.control.hub import add_hub_target, init_hub
from garden.control.hub_watch import watch_hub
from garden.control.worker import _acquire_worker_lock


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_bare_target(tmp_path: Path, name: str, *, marker_file: str) -> Path:
    bare = tmp_path / f"{name}.git"
    seed = tmp_path / f"{name}-seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / marker_file).write_text("ok\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", "main")
    return bare


def _configure_external_garden(hub: Path, repo_id: str, *, check_file: str) -> None:
    gdir = hub / "gardens" / repo_id
    specs_dir = gdir / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "main.md").write_text(
        "---\n"
        f"spec_id: {repo_id}\n"
        f"title: {repo_id} spec\n"
        "version: 1\n"
        "status: approved\n"
        "approval_branch: main\n"
        "---\n\n"
        "# Spec\n\n"
        "## Acceptance Criteria\n"
        f"- **AC-001**: {check_file} exists in target repository\n",
        encoding="utf-8",
    )
    (gdir / "garden.toml").write_text(
        "schema_version = 1\n\n"
        "[template]\n"
        'name = "cli"\n'
        "version = 2\n\n"
        "[common_harness]\n"
        'name = "pstack"\n'
        'ref = "f09950273196c873301500390bc6626a59705779"\n\n'
        "[target_harness]\n"
        f'name = "{repo_id}"\n'
        "version = 1\n\n"
        "[spec]\n"
        'paths = ["specs/main.md"]\n\n'
        "[delegation]\n"
        'mode = "observe_only"\n'
        "max_retries = 0\n"
        "max_duration_sec = 60\n"
        "[checks.exists_check]\n"
        f'command = ["python3", "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path({check_file!r}).is_file() else 1)"]\n'
        'covers = ["AC-001"]\n'
        'status = "active"\n',
        encoding="utf-8",
    )


class TestHubWatchOrchestrator(unittest.TestCase):
    def test_hub_init_renders_safe_production_hub_watch_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp) / "my-hub"
            hub.mkdir()
            init_hub(hub, hub_id="ops-hub", nursery_ref="v0.4.0")
            wf = (hub / ".github" / "workflows" / "hub-watch.yml").read_text(encoding="utf-8")
            self.assertNotIn("\t", wf)
            self.assertIn("concurrency:", wf)
            self.assertIn("ref: v0.4.0", wf)
            self.assertIn("status --no-self --skip-network --json", wf)
            self.assertIn("hub watch", wf)
            # Ensure workflow_dispatch inputs are passed via env, never interpolated directly in run:
            run_body = wf.split("run: |", 2)[-1]
            self.assertNotIn("${{ inputs.", run_body)
            self.assertIn("WATCH_REPO: ${{ inputs.repo }}", wf)
            self.assertIn(
                "POST_COMMIT_STATUS: ${{ inputs.post_commit_status || vars.GARDEN_POST_COMMIT_STATUS || 'false' }}",
                wf,
            )
            self.assertIn("actions/upload-artifact@v4", wf)
            # Exactly these two files are uploaded: no agent or check output, and no missing summary.
            self.assertIn(
                "          path: |\n"
                "            gardens/*/runs/*/run.json\n"
                "            gardens/*/runs/*/summary.md\n"
                "            gardens/*/runs/*/diagnostics.json\n"
                "          if-no-files-found: ignore\n",
                wf,
            )

    def test_hub_watch_rejects_non_garden_toml_catalog_before_lock_and_clone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "control-plane"
            hub.mkdir()
            init_hub(hub, hub_id="fleet-hub")
            add_hub_target(hub, "https://github.com/example/app.git", repo_id="app")
            catalog = hub / "my-hub.toml"
            catalog.write_text((hub / "garden.toml").read_text(encoding="utf-8"), encoding="utf-8")
            cache_dir = tmp_path / "clones"
            lock_file = tmp_path / "hub-watch.lock"

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = cli_main(
                    [
                        "--catalog",
                        str(catalog),
                        "hub",
                        "watch",
                        "--clean-clone-cache",
                        str(cache_dir),
                        "--lock-file",
                        str(lock_file),
                    ]
                )

            self.assertEqual(rc, 2)
            self.assertIn(str(catalog), err.getvalue())
            self.assertIn("--catalog <hub>/garden.toml", err.getvalue())
            self.assertFalse(lock_file.exists())
            self.assertFalse(cache_dir.exists())

    def test_in_repo_watch_reports_gate_and_preflight_errors_without_raw_detail(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        init_hub(root, hub_id="local")
        catalog = root / "garden.toml"
        with catalog.open("a") as fh:
            fh.write(
                '\n[repositories.app]\npath = "app"\n'
                'remote = "https://example.org/app.git"\n'
                'description = "App"\ncheck = ["true"]\n'
            )
        (root / "app").mkdir()
        gate = root / "steps" / "02-gate" / "step.json"
        gate.parent.mkdir(parents=True)
        gate.write_text(json.dumps({
            "step_id": "gate", "type": "gate",
            "checks": {
                "node": {"status": "inconclusive", "reason": "exit_code_inconclusive"},
                "smoke": {"status": "passed", "reason": "ok"},
            },
        }))
        data = {
            "steps": ["steps/02-gate/step.json"],
            "escalation": {"reason": "exit_code_inconclusive", "detail": "sensitive output"},
            "artifacts_url": "https://example.org/actions/runs/1",
        }
        run = EngineRunResult(3, "INCONCLUSIVE", "run", root, data)
        with mock.patch("garden.control.hub_watch.run_flow", return_value=run):
            item = watch_hub(catalog, workspace=root)["results"][0]
            self.assertEqual(item["diagnostic"]["step_id"], "gate")
            self.assertEqual(item["diagnostic"]["check"], "node")
            self.assertEqual(item["diagnostic"]["reason"], "exit_code_inconclusive")
            self.assertEqual(item["diagnostic"]["artifacts_url"], "https://example.org/actions/runs/1")
            self.assertNotIn("sensitive output", json.dumps(item))

            gate.write_text("broken json")
            item = watch_hub(catalog, workspace=root)["results"][0]
            self.assertEqual(item["verdict"], "INCONCLUSIVE")
            self.assertEqual(item["diagnostic"]["reason"], "exit_code_inconclusive")

            data.update(steps=[], escalation={"reason": "harness_requirements_missing"})
            item = watch_hub(catalog, workspace=root)["results"][0]
            self.assertEqual(item["diagnostic"]["reason"], "harness_requirements_missing")
            self.assertIsNone(item["diagnostic"].get("check"))

    def test_hub_watch_dry_run_isolation_status_writeback_dedupe_and_locking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare_ok = _create_bare_target(tmp_path, "app-ok", marker_file="GOOD.txt")
            bare_bad = _create_bare_target(tmp_path, "app-bad", marker_file="OTHER.txt")

            hub = tmp_path / "control-plane"
            hub.mkdir()
            _git(hub, "init", "-b", "main")
            _git(hub, "config", "user.email", "t@example.com")
            _git(hub, "config", "user.name", "T")
            init_hub(hub, hub_id="fleet-hub")
            add_hub_target(hub, str(bare_ok), repo_id="app-ok", mode="external", force=True)
            add_hub_target(hub, str(bare_bad), repo_id="app-bad", mode="external", force=True)
            _configure_external_garden(hub, "app-ok", check_file="GOOD.txt")
            _configure_external_garden(hub, "app-bad", check_file="REQUIRED.txt")
            _git(hub, "add", ".")
            _git(hub, "commit", "-m", "configure fleet hub")

            cache_dir = tmp_path / "clones"
            lock_file = tmp_path / "hub-watch.lock"

            # 1) Dry-run plans both targets without creating clones
            buf_dry = io.StringIO()
            with contextlib.redirect_stdout(buf_dry):
                rc_dry = cli_main(
                    [
                        "--catalog",
                        str(hub / "garden.toml"),
                        "hub",
                        "watch",
                        "--clean-clone-cache",
                        str(cache_dir),
                        "--lock-file",
                        str(lock_file),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            dry_res = json.loads(buf_dry.getvalue())
            self.assertEqual(dry_res["status"], "dry_run")
            self.assertEqual([r["repo"] for r in dry_res["results"]], ["app-ok", "app-bad"])
            self.assertFalse(cache_dir.exists())

            # 2) Full run executes both targets; failure in app-bad does not block app-ok
            buf_run = io.StringIO()
            with contextlib.redirect_stdout(buf_run):
                rc_run = cli_main(
                    [
                        "--catalog",
                        str(hub / "garden.toml"),
                        "hub",
                        "watch",
                        "--clean-clone-cache",
                        str(cache_dir),
                        "--lock-file",
                        str(lock_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc_run, 1)
            run_out = json.loads(buf_run.getvalue())
            by_repo = {r["repo"]: r for r in run_out["results"]}
            self.assertEqual(by_repo["app-ok"]["verdict"], "SATISFIED")
            self.assertEqual(by_repo["app-bad"]["verdict"], "UNSATISFIED")
            self.assertNotIn("diagnostic", by_repo["app-ok"])
            bad = by_repo["app-bad"]
            diagnostic = bad["diagnostic"]
            self.assertEqual(diagnostic["reason"], "assertion_failed")
            self.assertEqual(diagnostic["check"], "exists_check")
            self.assertEqual(diagnostic["step_id"], "check_exists_check")
            self.assertEqual(diagnostic["exit_code"], 1)
            self.assertTrue((Path(bad["run_dir"]) / diagnostic["step_path"]).is_file())
            # Zero pollution in clean clones
            self.assertFalse((cache_dir / "app-ok" / ".garden").exists())
            self.assertFalse((cache_dir / "app-bad" / ".garden").exists())

            # 3) Repeated watch on app-ok skips duplicate commit status write unless --force
            with mock.patch("garden.control.hub_watch.post_github_commit_status") as mock_post:
                dup_res = watch_hub(
                    hub / "garden.toml",
                    repo_ids=["app-ok"],
                    clean_clone_cache=cache_dir,
                    lock_file=lock_file,
                    post_commit_status=True,
                )
            self.assertEqual(dup_res["exit_code"], 0)
            self.assertTrue(dup_res["results"][0]["skipped_duplicate"])
            mock_post.assert_not_called()

            # With --force and --post-commit-status, posts Commit Status for app-ok
            with mock.patch(
                "garden.control.hub_watch.post_github_commit_status",
                return_value={"state": "success", "context": "garden/fleet-hub/verify", "posted": True},
            ) as mock_post_force:
                forced_res = watch_hub(
                    hub / "garden.toml",
                    repo_ids=["app-ok"],
                    clean_clone_cache=cache_dir,
                    lock_file=lock_file,
                    post_commit_status=True,
                    force=True,
                )
            self.assertEqual(forced_res["exit_code"], 0)
            mock_post_force.assert_called_once()
            self.assertEqual(
                forced_res["results"][0]["commit_status"]["context"],
                "garden/fleet-hub/verify",
            )

            # 4) Locked watch exits 0 without touching sync_clean_clone
            with _acquire_worker_lock(lock_file) as held:
                self.assertTrue(held)
                with mock.patch("garden.control.hub_watch.sync_clean_clone") as mock_sync:
                    locked_res = watch_hub(
                        hub / "garden.toml",
                        clean_clone_cache=cache_dir,
                        lock_file=lock_file,
                    )
                self.assertEqual(locked_res["status"], "locked")
                self.assertEqual(locked_res["exit_code"], 0)
                mock_sync.assert_not_called()

            # 5) Unknown --repo returns exit code 2
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_unk = cli_main(
                    [
                        "hub",
                        "watch",
                        "--hub",
                        str(hub),
                        "--repo",
                        "does-not-exist",
                    ]
                )
            self.assertEqual(rc_unk, 2)

            # 6) Unexpected exception (e.g. KeyError) in one target is isolated so the other still finishes
            orig_run_flow = __import__("garden.control.hub_watch", fromlist=["run_flow"]).run_flow

            def _boom_on_first(*args, **kwargs):
                if kwargs.get("trigger_id") == "hub-watch-app-bad":
                    raise KeyError("simulated unexpected failure")
                return orig_run_flow(*args, **kwargs)

            with mock.patch("garden.control.hub_watch.run_flow", side_effect=_boom_on_first):
                iso_res = watch_hub(
                    hub / "garden.toml",
                    clean_clone_cache=cache_dir,
                    lock_file=lock_file,
                    force=True,
                )
            iso_by_repo = {r["repo"]: r for r in iso_res["results"]}
            self.assertEqual(iso_by_repo["app-ok"]["verdict"], "SATISFIED")
            self.assertEqual(iso_by_repo["app-bad"]["verdict"], "ERROR")
            self.assertIn("KeyError", iso_by_repo["app-bad"]["error"])
            self.assertEqual(iso_res["exit_code"], 1)

            # 7) In-repo entry whose checkout does not exist on runner is cleanly skipped (not error)
            with (hub / "garden.toml").open("a", encoding="utf-8") as fh:
                fh.write(
                    '\n[repositories.local-only]\n'
                    'mode = "in_repo"\n'
                    'path = "nonexistent-local-checkout"\n'
                    'remote = "https://github.com/example/local-only.git"\n'
                    'description = "Local only"\n'
                    'check = ["true"]\n'
                )
            skip_res = watch_hub(
                hub / "garden.toml",
                repo_ids=["app-ok", "local-only"],
                clean_clone_cache=cache_dir,
                lock_file=lock_file,
            )
            self.assertEqual(skip_res["exit_code"], 0)
            self.assertEqual(len(skip_res["skipped"]), 1)
            self.assertEqual(skip_res["skipped"][0]["repo"], "local-only")
            self.assertEqual(skip_res["skipped"][0]["reason"], "in_repo_checkout_not_found")


if __name__ == "__main__":
    unittest.main()
