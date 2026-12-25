"""The package version has one literal, and a v* tag must name that version."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest

from garden import __version__
from garden.core.engine import CLI_VERSION
from garden.core.harness import _MCP_INITIALIZE_PAYLOAD


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_check_module():
    path = REPO_ROOT / "scripts" / "check_version_tag.py"
    spec = importlib.util.spec_from_file_location("check_version_tag", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tracked_python_files(root: Path) -> list[Path]:
    """Tracked ``*.py`` paths. Ignored build and worktree copies stay out."""
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or "git ls-files failed")
    files: list[Path] = []
    for raw in proc.stdout.split(b"\0"):
        if raw:
            files.append(root / raw.decode("utf-8"))
    return files


def _literal_version_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in _tracked_python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
                value = node.value
            if value is None or not isinstance(value, ast.Constant):
                continue
            if not isinstance(value.value, str):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    found.append(path)
    return sorted(found)


class VersionSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.check = _load_check_module()

    def test_only_package_init_assigns_a_version_literal(self) -> None:
        files = _literal_version_files(REPO_ROOT)
        self.assertEqual(files, [REPO_ROOT / "src" / "garden" / "__init__.py"])

    def test_ignored_build_and_worktree_copies_are_not_version_sources(self) -> None:
        copies = [
            REPO_ROOT / "build" / "lib" / "garden" / "__init__.py",
            REPO_ROOT / ".garden" / "worktrees" / "version-scan" / "src" / "garden" / "__init__.py",
        ]
        parents: list[Path] = []
        try:
            for path in copies:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('__version__ = "9.9.9"\n', encoding="utf-8")
                parent = path.parent
                while parent != REPO_ROOT:
                    parents.append(parent)
                    parent = parent.parent
            files = _literal_version_files(REPO_ROOT)
            self.assertEqual(files, [REPO_ROOT / "src" / "garden" / "__init__.py"])
        finally:
            for path in copies:
                path.unlink(missing_ok=True)
            for directory in sorted(set(parents), key=lambda item: len(item.parts), reverse=True):
                try:
                    directory.rmdir()
                except OSError:
                    pass

    def test_shim_parser_and_tag_check_parser_agree(self) -> None:
        import garden

        parsed = self.check.version_from_source(
            (REPO_ROOT / "src" / "garden" / "__init__.py").read_text(encoding="utf-8"),
            origin="src/garden/__init__.py",
        )
        self.assertEqual(garden._read_canonical_version(), parsed)
        self.assertEqual(garden.__version__, parsed)

    def test_pyproject_reads_version_from_attr(self) -> None:
        config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertNotIn("version", config["project"])
        self.assertIn("version", config["project"]["dynamic"])
        attr = config["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        self.assertEqual(attr, "garden.__version__")

    def test_shim_and_src_import_agree_with_the_literal(self) -> None:
        literal = self.check.version_from_source(
            (REPO_ROOT / "src" / "garden" / "__init__.py").read_text(encoding="utf-8"),
            origin="src/garden/__init__.py",
        )
        self.assertEqual(__version__, literal)
        self.assertEqual(CLI_VERSION, literal)
        payload = json.loads(_MCP_INITIALIZE_PAYLOAD)
        self.assertEqual(payload["params"]["clientInfo"]["name"], "garden-doctor")
        self.assertEqual(payload["params"]["clientInfo"]["version"], literal)

        src_first = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys\n"
                    "sys.path.insert(0, 'src')\n"
                    "from garden import __version__\n"
                    "from garden.core.engine import CLI_VERSION\n"
                    "from garden.core.harness import _MCP_INITIALIZE_PAYLOAD\n"
                    "import json\n"
                    "from pathlib import Path\n"
                    "import garden\n"
                    "payload = json.loads(_MCP_INITIALIZE_PAYLOAD)\n"
                    "assert CLI_VERSION == __version__\n"
                    "assert payload['params']['clientInfo']['version'] == __version__\n"
                    "assert Path(garden.__file__).name == '__init__.py'\n"
                    "print(__version__)\n"
                ),
            ],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(src_first.returncode, 0, src_first.stderr)
        self.assertEqual(src_first.stdout.strip(), literal)

    def test_setuptools_dynamic_attr_matches_literal(self) -> None:
        try:
            from setuptools.config.expand import read_attr
        except ImportError:
            self.skipTest("setuptools is not installed")
        resolved = read_attr(
            "garden.__version__",
            package_dir={"": "src"},
            root_dir=str(REPO_ROOT),
        )
        self.assertEqual(resolved, __version__)

    def test_tag_rule_accepts_only_an_exact_v_prefix(self) -> None:
        self.assertIsNone(self.check.mismatch_message("v0.1.0", "0.1.0"))
        mismatch = self.check.mismatch_message("v0.2.0", "0.1.0")
        self.assertIsNotNone(mismatch)
        self.assertIn("0.1.0", mismatch or "")
        for tag in ("0.1.0", "v", "release-v0.1.0"):
            with self.assertRaises(self.check.VersionTagError):
                self.check.version_from_tag(tag)

    def test_cli_compares_a_tag_to_the_working_tree(self) -> None:
        script = REPO_ROOT / "scripts" / "check_version_tag.py"
        match = subprocess.run(
            [sys.executable, str(script), "--tag", f"v{__version__}"],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(match.returncode, 0, match.stdout + match.stderr)
        self.assertIn("check_version_tag: OK", match.stdout)

        drifted = subprocess.run(
            [sys.executable, str(script), "--tag", "v9.9.9"],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(__version__, "9.9.9")
        self.assertEqual(drifted.returncode, 1, drifted.stdout + drifted.stderr)
        self.assertIn("check_version_tag: FAIL", drifted.stdout)
        self.assertIn(f"__version__: {__version__}", drifted.stdout)

        missing = subprocess.run(
            [sys.executable, str(script)],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("GITHUB_REF")},
        )
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)

    def test_recorded_release_tags_against_their_own_trees(self) -> None:
        script = REPO_ROOT / "scripts" / "check_version_tag.py"
        expected = {
            "v0.1.0": 0,
            "v0.1.1": 1,
            "v0.2.0": 1,
            "v0.3.0": 1,
        }
        missing = [
            tag
            for tag in expected
            if subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
            ).returncode
            != 0
        ]
        if missing:
            self.skipTest("release tags not in this clone: " + ", ".join(missing))
        for tag, code in expected.items():
            proc = subprocess.run(
                [sys.executable, str(script), "--rev", tag],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
            self.assertIn("__version__: 0.1.0", proc.stdout)
            if code == 1:
                self.assertIn("check_version_tag: FAIL", proc.stdout)
            else:
                self.assertIn("check_version_tag: OK", proc.stdout)

    def test_release_workflow_runs_the_check_on_v_tags(self) -> None:
        text = (REPO_ROOT / ".github" / "workflows" / "version-tag.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('tags:', text)
        self.assertIn('- "v*"', text)
        self.assertIn("python3 scripts/check_version_tag.py", text)
        self.assertNotIn("pull_request:", text)


if __name__ == "__main__":
    unittest.main()
