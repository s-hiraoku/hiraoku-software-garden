"""Tests for MVP-9 Step 1: Control Plane scaffolding (garden hub) and External Trust Anchor (--garden-dir)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from garden import __version__
import garden.cli as cli
from garden.control.catalog import check_repository, read_catalog
from garden.core.definition import DefinitionError
from garden.control.doctor import run_doctor
from garden.core.engine import run_flow
from garden.control.hub import add_hub_target, init_hub, read_hub_config, resolve_garden_layout
from garden.core.spec import verify_trust_anchor


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(root: Path, *, remote: str | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    if remote:
        _git(root, "remote", "add", "origin", remote)


def _seed_target_product_repo(target: Path) -> str:
    """Create a completely clean target product repository with ZERO .garden/ files."""
    _init_git_repo(target, remote="https://github.com/example/clean-app.git")
    (target / "app.py").write_text("def greet():\n    return 'hello-clean-world'\n", encoding="utf-8")
    _git(target, "add", ".")
    _git(target, "commit", "-m", "initial clean product app")
    return _git(target, "rev-parse", "HEAD")


class TestHubScaffoldingAndCatalog(unittest.TestCase):
    def test_hub_init_and_add_external_and_in_repo_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "personal-garden-hub"
            _init_git_repo(hub_dir)

            # 1. garden hub init via CLI
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "hub",
                        "init",
                        "--target",
                        str(hub_dir),
                        "--hub-id",
                        "personal-hub",
                        "--nursery-ref",
                        "v0.3.0",
                    ]
                )
            self.assertEqual(rc, 0)
            init_res = json.loads(out.getvalue())
            self.assertEqual(init_res["hub_id"], "personal-hub")
            self.assertTrue((hub_dir / "garden.toml").is_file())
            self.assertTrue((hub_dir / "gardens" / ".gitkeep").is_file())
            self.assertTrue((hub_dir / ".gitignore").is_file())
            self.assertTrue((hub_dir / ".github" / "workflows" / "hub-watch.yml").is_file())

            # 2. read_hub_config reads explicit hub_id
            hcfg = read_hub_config(hub_dir / "garden.toml")
            self.assertEqual(hcfg.hub_id, "personal-hub")
            self.assertEqual(hcfg.local_namespace, "personal-hub")

            # 3. garden hub add in External mode
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "hub",
                        "add",
                        "https://github.com/example/clean-app.git",
                        "--hub",
                        str(hub_dir),
                        "--type",
                        "cli",
                    ]
                )
            self.assertEqual(rc, 0)
            added = json.loads(out.getvalue())
            self.assertEqual(added["repo_id"], "clean-app")
            self.assertEqual(added["mode"], "external")
            self.assertEqual(added["garden_dir"], "gardens/clean-app")
            self.assertTrue((hub_dir / "gardens" / "clean-app" / "garden.toml").is_file())
            self.assertTrue((hub_dir / "gardens" / "clean-app" / "specs" / "clean-app.md").is_file())
            self.assertTrue((hub_dir / "gardens" / "clean-app" / "harness" / ".gitkeep").is_file())

            # 4. garden hub add in In-repo mode alongside External entry
            add_hub_target(
                hub_dir,
                "https://github.com/example/legacy-app.git",
                mode="in_repo",
                path="../legacy-app",
                description="Legacy in-repo target",
            )

            # 5. Existing read_catalog parses mixed [hub] + external + in_repo cleanly
            catalog = read_catalog(hub_dir / "garden.toml")
            self.assertIn("clean-app", catalog)
            self.assertIn("legacy-app", catalog)
            self.assertEqual(catalog["clean-app"]["mode"], "external")
            self.assertEqual(catalog["clean-app"]["garden_dir"], "gardens/clean-app")

            # 6. check_repository on external entry without path returns helpful unavailable status
            chk = check_repository("clean-app", catalog["clean-app"], hub_dir)
            self.assertEqual(chk["status"], "unavailable")
            self.assertEqual(chk["mode"], "external")

    def test_read_hub_config_uses_local_hash_only_when_hub_id_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "garden.toml"
            cat.write_text("[repositories]\n", encoding="utf-8")
            cfg = read_hub_config(cat)
            self.assertIsNone(cfg.hub_id)
            self.assertTrue(cfg.local_namespace.startswith("local-"))


class TestExternalTrustAnchorAndZeroPollutionRun(unittest.TestCase):
    def test_external_doctor_and_run_keep_target_repo_completely_unpolluted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "clean-app"
            hub_repo = tmp_path / "control-plane"

            target_sha = _seed_target_product_repo(target_repo)
            _init_git_repo(hub_repo, remote="https://github.com/example/control-plane.git")
            init_hub(hub_repo, hub_id="ops-hub", nursery_ref="v0.3.0")

            # Add external target with a harness script stored inside the Control Plane
            add_hub_target(
                hub_repo,
                "https://github.com/example/clean-app.git",
                repo_id="clean-app",
                template_type="cli",
                check_command=[
                    "python3",
                    "-c",
                    "import os, pathlib, sys; "
                    "assert os.environ['GARDEN_DIR'].endswith('gardens/clean-app'); "
                    "exec(pathlib.Path('app.py').read_text()); "
                    "assert greet() == 'hello-clean-world'; "
                    "assert not pathlib.Path('.garden').exists(); "
                    "print('external harness passed')",
                ],
            )
            gdir = hub_repo / "gardens" / "clean-app"

            # Commit draft spec first -> verify_trust_anchor & run_flow must stop with NEEDS_HUMAN
            _git(hub_repo, "add", ".")
            _git(hub_repo, "commit", "-m", "add draft external spec for clean-app")

            draft_res = run_flow(
                target_repo,
                "verify",
                garden_dir=gdir,
                force=True,
                use_worktree=True,
            )
            self.assertEqual(draft_res.verdict, "NEEDS_HUMAN")
            self.assertEqual(draft_res.run_data["escalation"]["reason"], "spec_not_approved")
            # Target repo STILL has zero .garden/ files!
            self.assertFalse((target_repo / ".garden").exists())
            self.assertEqual(_git(target_repo, "status", "--porcelain"), "")

            # Now approve spec on Control Plane's main branch
            spec_file = gdir / "specs" / "clean-app.md"
            spec_file.write_text(
                spec_file.read_text(encoding="utf-8").replace("status: draft", "status: approved"),
                encoding="utf-8",
            )
            _git(hub_repo, "add", ".")
            _git(hub_repo, "commit", "-m", "approve clean-app external spec")
            hub_approval_sha = _git(hub_repo, "rev-parse", "HEAD")

            # 1. garden doctor --garden-dir passes cleanly
            with tempfile.TemporaryDirectory() as empty_home:
                with patch.dict(os.environ, {"HOME": empty_home}):
                    code, items = run_doctor(
                        target_repo,
                        skip_network=True,
                        garden_dir=gdir,
                    )
            self.assertEqual(code, 0, [i.to_dict() for i in items])
            by_id = {i.id: i for i in items}
            self.assertEqual(by_id["control_plane"].status, "ok")
            self.assertIn("hub_id=ops-hub", by_id["control_plane"].detail)
            self.assertEqual(by_id["specs_and_trust"].status, "ok")
            self.assertEqual(by_id["garden_gitignore"].status, "ok")

            # 2. garden run verify --garden-dir succeeds using isolated worktree in Control Plane
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "run",
                        "verify",
                        "--target",
                        str(target_repo),
                        "--garden-dir",
                        str(gdir),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["verdict"], "SATISFIED")
            run_data = payload["run"]
            self.assertEqual(run_data["target"]["commit"], target_sha)
            self.assertEqual(run_data["control_plane"]["mode"], "external")
            self.assertEqual(run_data["control_plane"]["hub_id"], "ops-hub")
            self.assertEqual(run_data["control_plane"]["approval_commit"], hub_approval_sha)
            # Run Artifacts stored under Control Plane (gardens/clean-app/runs), NOT target_repo!
            self.assertTrue(
                Path(payload["run_dir"]).resolve().is_relative_to((gdir / "runs").resolve())
            )
            self.assertFalse((target_repo / ".garden").exists())
            self.assertEqual(_git(target_repo, "status", "--porcelain"), "")
            # Control Plane git status also stays clean because runs/ and worktrees/ are gitignored!
            self.assertEqual(_git(hub_repo, "status", "--porcelain"), "")

            # 3. Unapproved edit to spec inside Control Plane triggers evaluation_criteria_changed
            spec_file.write_text(
                spec_file.read_text(encoding="utf-8") + "\n- **AC-002**: unapproved edit\n",
                encoding="utf-8",
            )
            layout = resolve_garden_layout(target_repo, garden_dir=gdir)
            anchor = verify_trust_anchor(
                layout.config_repo_root,
                layout.definition_rel_path,
                approval_branch="main",
                spec_base_rel_dir=layout.spec_base_rel_dir,
            )
            self.assertTrue(anchor.evaluation_criteria_changed)
            self.assertTrue(anchor.force_observe_only)

    def test_external_spec_path_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "app"
            hub_repo = tmp_path / "hub"
            _seed_target_product_repo(target_repo)
            _init_git_repo(hub_repo)
            init_hub(hub_repo, hub_id="sec-hub")
            add_hub_target(hub_repo, "https://github.com/example/app.git", repo_id="app")
            gdir = hub_repo / "gardens" / "app"
            toml_path = gdir / "garden.toml"
            toml_path.write_text(
                toml_path.read_text(encoding="utf-8").replace(
                    'paths = ["specs/app.md"]', 'paths = ["../../etc/passwd"]'
                ),
                encoding="utf-8",
            )
            _git(hub_repo, "add", ".")
            _git(hub_repo, "commit", "-m", "bad spec path")
            with self.assertRaises(DefinitionError):
                run_flow(target_repo, "verify", garden_dir=gdir, force=True)


class TestHubCatalogSelectorConsistency(unittest.TestCase):
    def test_hub_add_honors_top_level_catalog_without_polluting_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            unrelated_cwd = tmp_path / "unrelated-nursery"
            hub_dir = tmp_path / "control-plane"
            unrelated_cwd.mkdir()
            hub_dir.mkdir()
            init_hub(hub_dir, hub_id="ops-hub")

            prev_cwd = Path.cwd()
            out = io.StringIO()
            err = io.StringIO()
            try:
                os.chdir(unrelated_cwd)
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(
                        [
                            "--catalog",
                            str(hub_dir / "garden.toml"),
                            "hub",
                            "add",
                            "https://github.com/example/my-cli.git",
                            "--type",
                            "cli",
                        ]
                    )
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(rc, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(Path(payload["hub_root"]).resolve(), hub_dir.resolve())
            self.assertTrue((hub_dir / "gardens" / "my-cli" / "garden.toml").is_file())
            self.assertFalse((unrelated_cwd / "gardens").exists())
            self.assertFalse((unrelated_cwd / "garden.toml").exists())

    def test_hub_add_and_watch_reject_conflicting_catalog_and_hub_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub_a = tmp_path / "hub-a"
            hub_b = tmp_path / "hub-b"
            hub_a.mkdir()
            hub_b.mkdir()
            init_hub(hub_a, hub_id="hub-a")
            init_hub(hub_b, hub_id="hub-b")

            for sub_argv in (
                [
                    "--catalog",
                    str(hub_a / "garden.toml"),
                    "hub",
                    "add",
                    "https://github.com/example/app.git",
                    "--hub",
                    str(hub_b),
                ],
                [
                    "--catalog",
                    str(hub_a / "garden.toml"),
                    "hub",
                    "watch",
                    "--hub",
                    str(hub_b),
                    "--dry-run",
                ],
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(sub_argv)
                self.assertEqual(rc, 2)
                self.assertIn("conflicting --hub", err.getvalue())

            self.assertFalse((hub_a / "gardens" / "app").exists())
            self.assertFalse((hub_b / "gardens" / "app").exists())

            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc_same = cli.main(
                    [
                        "--catalog",
                        str(hub_a / "garden.toml"),
                        "hub",
                        "add",
                        "https://github.com/example/app.git",
                        "--hub",
                        str(hub_a),
                    ]
                )
            self.assertEqual(rc_same, 0, err.getvalue())
            self.assertTrue((hub_a / "gardens" / "app" / "garden.toml").is_file())

    def test_hub_add_rejects_non_garden_toml_catalog_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            init_hub(hub_dir, hub_id="ops-hub")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(
                    [
                        "--catalog",
                        str(hub_dir / "custom.toml"),
                        "hub",
                        "add",
                        "https://github.com/example/app.git",
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("garden.toml", err.getvalue())
            self.assertIn("always named 'garden.toml'", err.getvalue())
            self.assertFalse((hub_dir / "gardens" / "app").exists())

    def test_hub_commands_reject_alias_catalog_even_with_matching_hub_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            init_hub(hub_dir, hub_id="ops-hub")
            alias = hub_dir / "my-hub.toml"
            alias.symlink_to(hub_dir / "garden.toml")
            before = (hub_dir / "garden.toml").read_text(encoding="utf-8")

            for sub_argv in (
                ["init", "--target", str(hub_dir), "--force"],
                ["add", "https://github.com/example/app.git", "--hub", str(hub_dir)],
                ["watch", "--hub", str(hub_dir), "--dry-run"],
            ):
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc = cli.main(["--catalog", str(alias), "hub", *sub_argv])
                self.assertEqual(rc, 2, sub_argv)
                self.assertIn(str(alias), err.getvalue())
                self.assertIn("always named 'garden.toml'", err.getvalue())

            self.assertEqual((hub_dir / "garden.toml").read_text(encoding="utf-8"), before)
            self.assertFalse((hub_dir / "gardens" / "app").exists())

    def test_hub_commands_accept_hub_directory_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            for sub_argv in (
                ["init", "--target", str(hub_dir)],
                ["add", "https://github.com/example/app.git", "--hub", str(hub_dir)],
                [
                    "watch",
                    "--hub",
                    str(hub_dir),
                    "--dry-run",
                    "--lock-file",
                    str(Path(tmp) / "watch.lock"),
                    "--clean-clone-cache",
                    str(Path(tmp) / "clones"),
                ],
            ):
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc = cli.main(["hub", *sub_argv])
                self.assertEqual(rc, 0, err.getvalue())

    def test_hub_init_honors_catalog_rejects_conflict_and_pins_default_version_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            unrelated_cwd = tmp_path / "unrelated-cwd"
            hub_dir = tmp_path / "new-hub"
            other_dir = tmp_path / "other-hub"
            unrelated_cwd.mkdir()
            hub_dir.mkdir()
            other_dir.mkdir()

            prev_cwd = Path.cwd()
            out = io.StringIO()
            err = io.StringIO()
            try:
                os.chdir(unrelated_cwd)
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(
                        [
                            "--catalog",
                            str(hub_dir / "garden.toml"),
                            "hub",
                            "init",
                            "--hub-id",
                            "catalog-hub",
                        ]
                    )
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(rc, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(Path(payload["hub_root"]).resolve(), hub_dir.resolve())
            self.assertEqual(payload["nursery_ref"], f"v{__version__}")
            self.assertTrue((hub_dir / "garden.toml").is_file())
            wf_text = (hub_dir / ".github" / "workflows" / "hub-watch.yml").read_text(
                encoding="utf-8"
            )
            self.assertIn(f"ref: v{__version__}", wf_text)
            self.assertFalse((unrelated_cwd / "garden.toml").exists())

            err_conflict = io.StringIO()
            with redirect_stderr(err_conflict):
                rc_conflict = cli.main(
                    [
                        "--catalog",
                        str(hub_dir / "garden.toml"),
                        "hub",
                        "init",
                        "--target",
                        str(other_dir),
                    ]
                )
            self.assertEqual(rc_conflict, 2)
            self.assertIn("conflicting --target", err_conflict.getvalue())
            self.assertFalse((other_dir / "garden.toml").exists())

            err_name = io.StringIO()
            with redirect_stderr(err_name):
                rc_name = cli.main(
                    [
                        "--catalog",
                        str(other_dir / "custom.toml"),
                        "hub",
                        "init",
                    ]
                )
            self.assertEqual(rc_name, 2)
            self.assertIn("always named 'garden.toml'", err_name.getvalue())
            self.assertEqual(list(other_dir.iterdir()), [])

    def test_symlinked_garden_toml_keeps_consistent_hub_root_and_accepts_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub_dir = tmp_path / "hub"
            shared_dir = tmp_path / "shared"
            hub_dir.mkdir()
            shared_dir.mkdir()
            init_hub(hub_dir, hub_id="symlink-hub")

            real_catalog = shared_dir / "catalog.toml"
            real_catalog.write_text((hub_dir / "garden.toml").read_text(encoding="utf-8"), encoding="utf-8")
            (hub_dir / "garden.toml").unlink()
            (hub_dir / "garden.toml").symlink_to(real_catalog)

            out_add = io.StringIO()
            err_add = io.StringIO()
            with redirect_stdout(out_add), redirect_stderr(err_add):
                rc_add = cli.main(
                    [
                        "--catalog",
                        str(hub_dir / "garden.toml"),
                        "hub",
                        "add",
                        "https://github.com/example/sym-app.git",
                    ]
                )
            self.assertEqual(rc_add, 0, err_add.getvalue())
            payload_add = json.loads(out_add.getvalue())
            self.assertEqual(Path(payload_add["hub_root"]).resolve(), hub_dir.resolve())
            self.assertTrue((hub_dir / "gardens" / "sym-app" / "garden.toml").is_file())
            self.assertFalse((shared_dir / "gardens").exists())

            out_watch = io.StringIO()
            err_watch = io.StringIO()
            with redirect_stdout(out_watch), redirect_stderr(err_watch):
                rc_watch = cli.main(
                    [
                        "--catalog",
                        str(hub_dir / "garden.toml"),
                        "hub",
                        "watch",
                        "--dry-run",
                        "--json",
                        "--lock-file",
                        str(tmp_path / "watch.lock"),
                        "--clean-clone-cache",
                        str(tmp_path / "clones"),
                    ]
                )
            self.assertEqual(rc_watch, 0, err_watch.getvalue())
            payload_watch = json.loads(out_watch.getvalue())
            self.assertEqual(
                Path(payload_watch["results"][0]["garden_dir"]).resolve(),
                (hub_dir / "gardens" / "sym-app").resolve(),
            )

    def test_hub_watch_without_flags_uses_cwd_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "empty"
            cwd.mkdir()
            prev = Path.cwd()
            err = io.StringIO()
            try:
                os.chdir(cwd)
                with redirect_stderr(err):
                    rc = cli.main(["hub", "watch", "--dry-run"])
            finally:
                os.chdir(prev)
            self.assertEqual(rc, 2)
            self.assertIn(str((cwd / "garden.toml").resolve()), err.getvalue())


if __name__ == "__main__":
    unittest.main()
