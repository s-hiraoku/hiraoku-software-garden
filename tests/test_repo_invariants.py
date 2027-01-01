"""Regression and self-proof tests for `scripts/check_repo_invariants.py` and canonical helpers."""

from __future__ import annotations

import importlib.util
import math
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.control.doctor import _check_branch_protection
from garden.core.fs_utils import (
    atomic_write_private_bytes,
    is_finite_number,
    is_strict_int,
)
from garden.core.git_utils import GitError, is_valid_git_ref_name, resolve_branch_commit
from garden.core.publish import _resolve_base_ref
from garden.control.issues import fetch_authenticated_gh_login, parse_github_owner_repo


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_invariants_module():
    path = REPO_ROOT / "scripts" / "check_repo_invariants.py"
    spec = importlib.util.spec_from_file_location("check_repo_invariants", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RepoInvariantsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chk = _load_invariants_module()

    def test_repo_passes_all_static_invariants(self) -> None:
        errors = self.chk.run_all_checks(REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_numeric_bool_guard_check_fails_on_unguarded_isinstance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad_num.py"
            p.write_text(
                "def f(v):\n"
                "    if isinstance(v, (int, float)):\n"
                "        return float(v)\n"
                "    return 0.0\n"
                "def g(v):\n"
                "    return isinstance(v, int) or isinstance(v, bool)\n"
                "def h_bad_return(v):\n"
                "    return isinstance(v, bool) or not isinstance(v, int)\n"
                "def h_bad_two_stmt(v):\n"
                "    if isinstance(v, bool) or not isinstance(v, int):\n"
                "        result = True\n"
                "        return result\n"
                "    return False\n"
                "def h_bad_enclosing_and(v):\n"
                "    if (isinstance(v, bool) or not isinstance(v, int)) and v is None:\n"
                "        return False\n"
                "    return True\n"
                "def ok_optional_and(v):\n"
                "    if v is not None and (isinstance(v, bool) or not isinstance(v, int)):\n"
                "        raise ValueError('bad')\n"
                "    return v\n"
                "def ok_and(v):\n"
                "    return isinstance(v, int) and not isinstance(v, bool)\n"
                "def ok_or(v):\n"
                "    if isinstance(v, bool) or not isinstance(v, int):\n"
                "        return False\n"
                "    return True\n",
                encoding="utf-8",
            )
            errs = self.chk.check_numeric_bool_guards(Path(tmp))
            self.assertEqual(len(errs), 5, errs)
            self.assertIn("garden.core.fs_utils.is_finite_number", errs[0])
            self.assertIn("garden.core.fs_utils.is_strict_int", errs[1])
            self.assertIn(":8:", errs[2])
            self.assertIn(":10:", errs[3])
            self.assertIn(":15:", errs[4])

    def test_cross_module_signature_check_fails_on_os_gated_bwrap_bug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad_linux.py"
            p.write_text(
                "import sys\n"
                "from garden.control.pr_watch import _bwrap_usable\n"
                "def probe_shadowed(_bwrap_usable):\n"
                "    return _bwrap_usable()\n"
                "class Probe:\n"
                "    before_shadow = _bwrap_usable()\n"
                "    _bwrap_usable = None\n"
                "    def run(self):\n"
                "        return _bwrap_usable()\n"
                "def probe_real():\n"
                "    if sys.platform.startswith('linux'):\n"
                "        return _bwrap_usable()\n"
                "    return False\n",
                encoding="utf-8",
            )
            errs = self.chk.check_cross_module_call_signatures(Path(tmp))
            self.assertEqual(len(errs), 3, errs)
            self.assertIn(":6:", errs[0])
            self.assertIn(":9:", errs[1])
            self.assertIn(":12:", errs[2])
            self.assertIn("allow_network", errs[2])

    def test_single_source_helper_check_fails_on_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "other.py"
            p.write_text(
                'import os, re\n'
                'R = re.compile(r"https://github\\.com/([^/]+)/([^/]+)")\n'
                'Q = "query { viewer { login } }"\n'
                'TMP = f".x.{os.getpid()}.tmp"\n',
                encoding="utf-8",
            )
            errs = self.chk.check_single_source_helpers(Path(tmp))
            self.assertEqual(len(errs), 3, errs)
            joined = "\n".join(errs)
            self.assertIn("parse_github_owner_repo", joined)
            self.assertIn("fetch_authenticated_gh_login", joined)
            self.assertIn("atomic_write_private_bytes", joined)

    def _single_source_errors(self, source: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "other.py").write_text(source, encoding="utf-8")
            return self.chk.check_single_source_helpers(Path(tmp))

    def test_single_source_helper_check_fails_on_rewritten_variants(self) -> None:
        cases = {
            'T = name + str(os.getpid()) + ".tmp"\n': "atomic_write_private_bytes",
            'T: str = f".x.{os.getpid()}.tmp"\n': "atomic_write_private_bytes",
            'with open(f".x.{os.getpid()}.tmp", "wb") as f:\n    f.write(b)\n': "atomic_write_private_bytes",
            'T = ".x.{}.tmp".format(os.getpid())\n': "atomic_write_private_bytes",
            "def save(p, b):\n"
            "    fd, n = tempfile.mkstemp()\n"
            "    os.write(fd, b)\n"
            "    os.replace(n, p)\n": "atomic_write_private_bytes",
            'ARGS = ["gh", "api", "user", "--jq", ".login"]\n': "fetch_authenticated_gh_login",
            'def ok(branch):\n    return ".." not in branch\n': "is_valid_git_ref_name",
            'def ok(a):\n    return a.base_ref.strip().startswith("-")\n': "is_valid_git_ref_name",
        }
        for source, fix in cases.items():
            with self.subTest(source=source):
                errors = self._single_source_errors(source)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(fix, errors[0])

    def test_single_source_helper_check_allows_unrelated_code(self) -> None:
        self.assertEqual(
            self._single_source_errors(
                "def claim(src, dst):\n    os.replace(src, dst)\n"
                'def inside(rel):\n    return ".." not in rel.parts\n'
                'def is_option(remote):\n    return remote.startswith("-")\n'
            ),
            [],
        )

    def test_branch_lookup_rejects_revision_expressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.com"]
            subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
            for message in ("one", "two"):
                subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], check=True)
            self.assertEqual(resolve_branch_commit(root, "main")[0], "refs/heads/main")
            with self.assertRaises(GitError):
                resolve_branch_commit(root, "main~1")
            self.assertIsNone(_resolve_base_ref(root, "main~1"))

    def test_control_plane_workflow_check_fails_on_persisted_creds_and_token_fallback(self) -> None:
        bad_wf = (
            "jobs:\n"
            "  w:\n"
            "    steps:\n"
            "      - name: Checkout\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          fetch-depth: 0\n"
            "          # persist-credentials: false\n"
            "      - name: CheckoutWrongScope\n"
            "        uses: actions/checkout@v4\n"
            "        env:\n"
            "          persist-credentials: false\n"
            "      - name: CheckoutBlockScalar\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          path: |\n"
            "            persist-credentials: false\n"
            "      - name: CheckoutMultilineQuote\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          path: \"folder\n"
            "          persist-credentials: false\n"
            "          \"\n"
            "      - uses: actions/checkout@v4\n"
            "        with:\n"
            "          path: don't\n"
            "      - uses: actions/checkout@v4\n"
            "        with:\n"
            "          path: |\n"
            "            example: \"\n"
            "      - name: 'name with \" character'\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "      - name: Run\n"
            "        env:\n"
            "          GARDEN_STATE_TOKEN: ${{ secrets.GARDEN_STATE_TOKEN || github.token }}\n"
        )
        errs = self.chk.check_control_plane_workflow_checkout_credentials(
            {"bad.yml": bad_wf}
        )
        self.assertEqual(len(errs), 7, errs)
        joined = "\n".join(errs)
        self.assertIn("with.persist-credentials: false", joined)
        self.assertIn("secrets.GARDEN_STATE_TOKEN", joined)

    def test_catalog_resolution_check_fails_on_past_trees(self) -> None:
        cases = (
            (
                "42eb54fd6490e26b8029a3ad8c432f7ca8b1d58b",
                ("hub add", "does not call _resolve_hub_target", "hub watch"),
            ),
            (
                "6c44834efea5d6a87f09019ad365305a0ea2894e",
                ("require_garden_toml_name=False", "fallback_to_cwd=False", "_resolve_hub_target"),
            ),
        )
        missing: list[str] = []
        for rev, needles in cases:
            probe = subprocess.run(
                ["git", "cat-file", "-e", rev],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            if probe.returncode != 0:
                missing.append(rev)
                continue
            source = subprocess.check_output(
                ["git", "show", f"{rev}:src/garden/cli.py"],
                cwd=REPO_ROOT,
                text=True,
            )
            errors = self.chk.check_catalog_hub_resolution_source(
                source, filename=f"{rev}:src/garden/cli.py"
            )
            blob = "\n".join(errors)
            self.assertTrue(errors, rev)
            for needle in needles:
                self.assertIn(needle, blob, rev)
        if len(missing) == len(cases):
            self.skipTest("historical commits are not in this clone")
        self.assertEqual(missing, [])

    def test_catalog_resolution_check_fails_when_a_subcommand_resolves_itself(self) -> None:
        source = (
            "def build_parser():\n"
            "    commands = parser.add_subparsers(dest='action')\n"
            "    hub = commands.add_parser('hub')\n"
            "    hub_sub = hub.add_subparsers(dest='hub_action')\n"
            "    watch = hub_sub.add_parser('watch')\n"
            "    watch.add_argument('--hub', default=Path.cwd())\n"
            "def _resolve_hub_target(hub_arg, explicit_catalog, subcommand_catalog):\n"
            "    return hub_arg, explicit_catalog\n"
            "def main():\n"
            "    if args.action == 'hub':\n"
            "        if args.hub_action == 'watch':\n"
            "            catalog = args.hub / 'garden.toml'\n"
            "            return catalog\n"
        )
        errors = self.chk.check_catalog_hub_resolution_source(source, filename="synthetic.py")
        blob = "\n".join(errors)
        self.assertIn("_resolve_hub_target", blob)
        self.assertIn("hub watch", blob)
        self.assertIn("Path.cwd()", blob)
        self.assertIn("garden.toml", blob)

    def test_catalog_resolution_check_fails_when_a_caller_computes_the_option(self) -> None:
        source = (REPO_ROOT / "src/garden/cli.py").read_text(encoding="utf-8")
        raw = "_resolve_hub_target(args.hub, explicit_catalog, None)"
        self.assertIn(raw, source)
        errors = self.chk.check_catalog_hub_resolution_source(
            source.replace(raw, raw.replace("args.hub", "args.hub or Path.cwd()")),
            parser_source=(REPO_ROOT / "src/garden/cli_parser.py").read_text(encoding="utf-8"),
        )
        self.assertTrue(any("pass the raw option value" in e for e in errors), errors)

    def test_worker_version_alignment_names_the_fix_for_a_lagging_floor(self) -> None:
        version = '"""doc"""\n__version__ = "0.6.1"\n'
        hub = (
            "from garden import __version__\n"
            "MIN_WORKER_WORKFLOW_VERSION = (0, 6, 0)\n"
        )
        guide = (
            'nursery_ref = "v0.6.0"\n'
            "garden hub worker-workflow --hub . --nursery-ref v0.6.0\n"
            "`worker.yml` は v0.6.0 で入ったため、`v0.6.0` より古い版のタグは拒否します。\n"
            "クラウドワーカーを含む版（`v0.6.0` 以降）になっている\n"
        )
        step2 = 'init_hub(hub, nursery_ref="v0.6.0", with_worker_workflow=True)\n'
        step3 = 'self.assertRaisesRegex(ValueError, "older than v0.6.0")\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in (
                ("src/garden/__init__.py", version),
                ("src/garden/control/hub.py", hub),
                ("docs/guides/worker-cloud.md", guide),
                ("tests/test_cloud_worker_step2.py", step2),
                ("tests/test_cloud_worker_step3_4.py", step3),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            errors = self.chk.check_worker_version_alignment(root)
        blob = "\n".join(errors)
        self.assertGreaterEqual(len(errors), 6, blob)
        self.assertIn("hand-written tuple (0, 6, 0)", blob)
        self.assertIn("must be derived from garden.__version__ 0.6.1", blob)
        self.assertIn('_version_tuple(__version__)', blob)
        self.assertIn('nursery_ref = "v0.6.1"', blob)
        self.assertIn("--nursery-ref v0.6.1", blob)
        self.assertIn("`v0.6.1` より古い", blob)
        self.assertIn("`v0.6.1` 以降", blob)
        self.assertIn('f"v{__version__}"', blob)
        self.assertIn('f"older than v{__version__}"', blob)

    def test_worker_version_alignment_fails_on_merged_pr89_tree(self) -> None:
        rev = "543fbb575a301ab4a7944b5a9a9246c23b2275f0"
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            self.skipTest("PR #89 merge commit is not in this clone")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = subprocess.check_output(
                ["git", "ls-tree", "-r", "--name-only", rev],
                cwd=REPO_ROOT,
                text=True,
            ).splitlines()
            wanted = [
                path
                for path in paths
                if path in {
                    "src/garden/__init__.py",
                    "src/garden/hub.py",
                    "docs/guides/worker-cloud.md",
                }
                or (path.startswith("tests/") and path.endswith(".py") and path.count("/") == 1)
            ]
            for rel in wanted:
                text = subprocess.check_output(
                    ["git", "show", f"{rev}:{rel}"],
                    cwd=REPO_ROOT,
                    text=True,
                )
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
            errors = self.chk.check_worker_version_alignment(root)
        blob = "\n".join(errors)
        self.assertIn("src/garden/hub.py", blob)
        self.assertIn("hand-written tuple (0, 6, 0)", blob)
        self.assertIn("garden.__version__ 0.6.1", blob)
        self.assertIn("docs/guides/worker-cloud.md:40:", blob)
        self.assertIn('nursery_ref = "v0.6.1"', blob)
        self.assertIn("docs/guides/worker-cloud.md:93:", blob)
        self.assertIn("--nursery-ref v0.6.1", blob)
        self.assertIn("`v0.6.1` より古い", blob)
        self.assertIn("`v0.6.1` 以降", blob)
        self.assertIn('nursery_ref="v0.6.0"', blob)
        self.assertIn("expected worker floor text is 'v0.6.0'", blob)

    def test_current_doc_version_pins_name_the_fix_for_stale_docs(self) -> None:
        version = '"""doc"""\n__version__ = "0.9.2"\n'
        usage = (
            "garden hub init --target . --hub-id personal-hub --nursery-ref v0.9.1\n"
            "いまの `__version__` は `0.7.0` なので、合わせる前に別バージョンのタグを push すると失敗します。\n"
        )
        control_plane = "garden hub init --target . --nursery-ref v0.9.1\n"
        current_mvp = (
            "全段階の実装が完了した（最新版は `v0.9.1`）。\n"
            "最新リリースは `v0.9.1`。\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in (
                ("src/garden/__init__.py", version),
                ("docs/guides/usage.md", usage),
                ("docs/design/external-control-plane.md", control_plane),
                ("docs/evolution/current-mvp.md", current_mvp),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            errors = self.chk.check_current_doc_version_pins(root)
        blob = "\n".join(errors)
        self.assertEqual(len(errors), 5, blob)
        self.assertIn("docs/guides/usage.md:1:", blob)
        self.assertIn("--nursery-ref v0.9.2", blob)
        self.assertIn("docs/guides/usage.md:2:", blob)
        self.assertIn("いまの `__version__` は `0.9.2`", blob)
        self.assertIn("docs/design/external-control-plane.md:1:", blob)
        self.assertIn("docs/evolution/current-mvp.md:1:", blob)
        self.assertIn("最新版は `v0.9.2`", blob)
        self.assertIn("docs/evolution/current-mvp.md:2:", blob)
        self.assertIn("最新リリースは `v0.9.2`", blob)

    def test_current_doc_version_pins_reject_suffixed_nursery_ref(self) -> None:
        version = '"""doc"""\n__version__ = "0.9.2"\n'
        usage = (
            "garden hub init --target . --hub-id personal-hub --nursery-ref v0.9.2-rc1\n"
            "いまの `__version__` は `0.9.2` なので、合わせる前に別バージョンのタグを push すると失敗します。\n"
        )
        control_plane = "garden hub init --target . --nursery-ref v0.9.2\n"
        current_mvp = (
            "全段階の実装が完了した（最新版は `v0.9.2`）。\n"
            "最新リリースは `v0.9.2`。\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in (
                ("src/garden/__init__.py", version),
                ("docs/guides/usage.md", usage),
                ("docs/design/external-control-plane.md", control_plane),
                ("docs/evolution/current-mvp.md", current_mvp),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            errors = self.chk.check_current_doc_version_pins(root)
        blob = "\n".join(errors)
        self.assertEqual(len(errors), 1, blob)
        self.assertIn("v0.9.2-rc1", blob)
        self.assertIn("--nursery-ref v0.9.2", blob)

        usage_ok = usage.replace("v0.9.2-rc1", "v0.9.2")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in (
                ("src/garden/__init__.py", version),
                ("docs/guides/usage.md", usage_ok),
                ("docs/design/external-control-plane.md", control_plane),
                ("docs/evolution/current-mvp.md", current_mvp),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            self.assertEqual(self.chk.check_current_doc_version_pins(root), [])

    def test_current_doc_version_pins_report_missing_pins_in_empty_docs(self) -> None:
        version = '"""doc"""\n__version__ = "0.9.2"\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in (
                ("src/garden/__init__.py", version),
                ("docs/guides/usage.md", ""),
                ("docs/design/external-control-plane.md", ""),
                ("docs/evolution/current-mvp.md", ""),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            errors = self.chk.check_current_doc_version_pins(root)
        blob = "\n".join(errors)
        self.assertEqual(len(errors), 5, blob)
        self.assertIn("docs/guides/usage.md: missing usage hub init example", blob)
        self.assertIn("docs/guides/usage.md: missing usage current __version__ sentence", blob)
        self.assertIn(
            "docs/design/external-control-plane.md: missing external control plane hub init example",
            blob,
        )
        self.assertIn("docs/evolution/current-mvp.md: missing current MVP latest version", blob)
        self.assertIn("docs/evolution/current-mvp.md: missing current MVP latest release", blob)

    def test_current_doc_version_pins_fail_on_v092_bump_tree(self) -> None:
        rev = "8e3672d7692988a24f64c97f8e3b95ea5d2e1a30"
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            self.skipTest("PR #141 merge commit is not in this clone")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "src/garden/__init__.py",
                "docs/guides/usage.md",
                "docs/design/external-control-plane.md",
                "docs/evolution/current-mvp.md",
            ):
                text = subprocess.check_output(
                    ["git", "show", f"{rev}:{rel}"],
                    cwd=REPO_ROOT,
                    text=True,
                )
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
            errors = self.chk.check_current_doc_version_pins(root)
        blob = "\n".join(errors)
        self.assertGreaterEqual(len(errors), 5, blob)
        self.assertIn("garden.__version__ is 0.9.2", blob)
        self.assertIn("docs/guides/usage.md:", blob)
        self.assertIn("--nursery-ref v0.9.2", blob)
        self.assertIn("いまの `__version__` は `0.9.2`", blob)
        self.assertIn("docs/design/external-control-plane.md:", blob)
        self.assertIn("docs/evolution/current-mvp.md:", blob)
        self.assertIn("最新版は `v0.9.2`", blob)
        self.assertIn("最新リリースは `v0.9.2`", blob)

    def test_doc_references_fail_on_missing_link_and_adr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "docs" / "adr" / "README.md").write_text(
                "| [0001](0001-example.md) | Example | Accepted | 2026-12-25 |\n",
                encoding="utf-8",
            )
            (root / "docs" / "adr" / "0001-example.md").write_text(
                "# ADR-0001\nSee [missing](no-such.md) and ADR-0002.\n",
                encoding="utf-8",
            )
            (root / "docs" / "guide.md").write_text(
                "Broken [old](../src/garden/issue_criteria.py).\n"
                "Code sample `[ignored](also-missing.md)` stays quiet.\n"
                "Double ticks ``[also-ignored](double-missing.md)`` stay quiet.\n"
                "A stray ` tick must not hide [later](still-missing.md).\n"
                "See [broken][target].\n"
                "\n"
                "[target]: ref-missing.md\n",
                encoding="utf-8",
            )
            errors = self.chk.check_doc_references(root)
        blob = "\n".join(errors)
        self.assertIn("docs/adr/0001-example.md:2: relative link 'no-such.md'", blob)
        self.assertIn("ADR-0002 is referenced", blob)
        self.assertIn("docs/guide.md:1: relative link '../src/garden/issue_criteria.py'", blob)
        self.assertIn("docs/guide.md:4: relative link 'still-missing.md'", blob)
        self.assertIn("docs/guide.md:7: relative link 'ref-missing.md'", blob)
        self.assertNotIn("also-missing.md", blob)
        self.assertNotIn("double-missing.md", blob)

    def test_doc_references_accept_valid_markdown_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "docs" / "adr" / "README.md").write_text(
                "| [0001](0001-example.md) | Example | Accepted | 2026-12-25 |\n",
                encoding="utf-8",
            )
            (root / "docs" / "adr" / "0001-example.md").write_text(
                "# ADR-0001\n",
                encoding="utf-8",
            )
            (root / "docs" / "file(one).md").write_text("ok\n", encoding="utf-8")
            (root / "docs" / "file one.md").write_text("ok\n", encoding="utf-8")
            (root / "docs" / "exists.md").write_text("ok\n", encoding="utf-8")
            (root / "docs" / "guide.md").write_text(
                "[paren](file(one).md)\n"
                "[angle](<file(one).md>)\n"
                "[space](file%20one.md)\n"
                "[query](exists.md?plain=1)\n"
                "[cdn](//example.com/file)\n"
                "~~~\n[x](missing.md) ADR-9999\n~~~\n"
                "```\n```not-a-close\n[x](also-missing.md)\n```\n"
                "start ` unmatched\n"
                "still [later](still-missing.md)\n"
                "\n"
                "later `code`\n",
                encoding="utf-8",
            )
            errors = self.chk.check_doc_references(root)
        blob = "\n".join(errors)
        self.assertIn("docs/guide.md:14: relative link 'still-missing.md'", blob)
        self.assertNotIn("missing.md", blob.replace("still-missing.md", ""))
        self.assertNotIn("also-missing.md", blob)
        self.assertNotIn("ADR-9999", blob)
        self.assertNotIn("file(one)", blob)
        self.assertNotIn("file%20one.md", blob)
        self.assertNotIn("exists.md?plain=1", blob)
        self.assertNotIn("example.com", blob)

    def test_doc_references_require_index_links_and_unique_adr_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "docs" / "adr" / "README.md").write_text(
                "see `0001-a.md`\n| [0001](0001-b.md) |\n",
                encoding="utf-8",
            )
            (root / "docs" / "adr" / "0001-a.md").write_text("# a\n", encoding="utf-8")
            (root / "docs" / "adr" / "0001-b.md").write_text("# b\n", encoding="utf-8")
            errors = self.chk.check_doc_references(root)
        blob = "\n".join(errors)
        self.assertIn("0001-a.md is not listed", blob)
        self.assertIn("ADR-0001 is already used by 0001-a.md", blob)

    def test_doc_references_fail_on_pr174_parent_tree(self) -> None:
        rev = "613fc757baa6c7859d9aaf712dd0e5da0e70ee8c"
        errors = self._doc_reference_errors_at(rev)
        blob = "\n".join(errors)
        self.assertTrue(errors, blob)
        self.assertIn("src/garden/issue_criteria.py", blob)
        self.assertIn("src/garden/adapters/base.py", blob)
        self.assertIn("relative link", blob)

    def test_doc_references_fail_on_pr208_tree(self) -> None:
        rev = "2bc322f5965999c8dc486e4432e0e26c480d1010"
        errors = self._doc_reference_errors_at(rev)
        blob = "\n".join(errors)
        self.assertTrue(errors, blob)
        self.assertIn("ADR-0002 is referenced", blob)
        self.assertIn("docs/adr/0003-reliable-agent-lessons.md", blob)
        self.assertIn("0003-reliable-agent-lessons.md is not listed", blob)

    def _doc_reference_errors_at(self, rev: str) -> list[str]:
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            self.skipTest(f"{rev} is not in this clone")
        with tempfile.TemporaryDirectory() as tmp:
            archive = subprocess.run(
                ["git", "archive", rev],
                cwd=REPO_ROOT,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ["tar", "-x", "-C", tmp],
                input=archive.stdout,
                check=True,
            )
            return self.chk.check_doc_references(Path(tmp))


class CanonicalHelperUnitTests(unittest.TestCase):
    def test_strict_numeric_helpers_reject_bool_and_non_finite(self) -> None:
        self.assertTrue(is_strict_int(42))
        self.assertFalse(is_strict_int(True))
        self.assertFalse(is_strict_int(1.0))
        self.assertTrue(is_finite_number(3.5))
        self.assertTrue(is_finite_number(0))
        self.assertFalse(is_finite_number(False))
        self.assertFalse(is_finite_number(float("nan")))
        self.assertFalse(is_finite_number(float("inf")))

    def test_atomic_write_private_bytes_sets_0600_and_refuses_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            atomic_write_private_bytes(target, b'{"ok": true}\n')
            self.assertEqual(target.read_bytes(), b'{"ok": true}\n')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

            link = Path(tmp) / "link.json"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                atomic_write_private_bytes(link, b"{}")

    def test_canonical_git_ref_and_github_owner_repo_helpers(self) -> None:
        self.assertTrue(is_valid_git_ref_name("garden-state"))
        self.assertTrue(is_valid_git_ref_name("feat/v1.0"))
        self.assertTrue(is_valid_git_ref_name("archive./garden-state"))
        self.assertFalse(is_valid_git_ref_name("garden-state."))
        self.assertFalse(is_valid_git_ref_name("bad..branch"))
        self.assertFalse(is_valid_git_ref_name("-flag"))
        self.assertFalse(is_valid_git_ref_name("ref.lock"))
        self.assertTrue(is_valid_git_ref_name("release]"))

        self.assertEqual(
            parse_github_owner_repo("https://github.com/org/garden.state.git"),
            ("org", "garden.state"),
        )
        self.assertEqual(
            parse_github_owner_repo("ssh://git@github.com/org/garden.state.git"),
            ("org", "garden.state"),
        )
        self.assertEqual(parse_github_owner_repo("owner/repo"), ("owner", "repo"))
        self.assertIsNone(parse_github_owner_repo("/tmp/local.git"))

    def test_fetch_authenticated_gh_login_omits_hostname_unless_supplied(self) -> None:
        seen_calls: list[list[str]] = []

        def fake_runner(args: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
            seen_calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="garden-bot\n", stderr="")

        login, err = fetch_authenticated_gh_login(REPO_ROOT, gh_runner=fake_runner)
        self.assertEqual(login, "garden-bot")
        self.assertIsNone(err)
        self.assertNotIn("--hostname", seen_calls[-1])

        login2, err2 = fetch_authenticated_gh_login(
            REPO_ROOT, hostname="ghe.example.com", gh_runner=fake_runner
        )
        self.assertEqual(login2, "garden-bot")
        self.assertIsNone(err2)
        self.assertIn("--hostname", seen_calls[-1])
        self.assertIn("ghe.example.com", seen_calls[-1])

    def test_doctor_branch_protection_skips_local_remote_before_github_remote(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with (
            mock.patch("garden.control.doctor.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("garden.control.doctor.subprocess.run", side_effect=fake_run),
        ):
            item = _check_branch_protection(
                {"local": "../target.git", "origin": "https://github.com/org/app.git"},
                "main",
            )
        self.assertEqual(item.status, "ok")
        self.assertEqual(len(captured), 1)
        self.assertIn("repos/org/app/branches/main/protection", captured[0])

    def test_verify_garden_harness_strips_git_config_env_overrides(self) -> None:
        harness_path = (
            REPO_ROOT / ".agents" / "skills" / "verify-garden" / "scripts" / "verify-garden-harness.py"
        )
        spec = importlib.util.spec_from_file_location("verify_garden_harness", harness_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "core.excludesFile",
                    "GIT_CONFIG_VALUE_0": "/tmp/evil",
                    "GIT_CONFIG_PARAMETERS": "'core.excludesFile=/tmp/evil'",
                    "GARDEN_SKILL_PATHS": "/tmp/host-skills",
                    "GARDEN_MCP_CONFIG_PATHS": "/tmp/host-mcp.json",
                    "GH_TOKEN": "tok",
                    "GITHUB_TOKEN": "tok2",
                },
                clear=False,
            ):
                iso = mod._isolated_env(Path(tmp))
            for forbidden in (
                "GIT_CONFIG_COUNT",
                "GIT_CONFIG_KEY_0",
                "GIT_CONFIG_VALUE_0",
                "GIT_CONFIG_PARAMETERS",
                "GARDEN_SKILL_PATHS",
                "GARDEN_MCP_CONFIG_PATHS",
                "GH_TOKEN",
                "GITHUB_TOKEN",
            ):
                self.assertNotIn(forbidden, iso)
            self.assertEqual(iso["GIT_CONFIG_NOSYSTEM"], "1")

    def test_module_direction_rejects_upward_and_unclassified_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Core importing adapter (forbidden: direct, module import, and `from garden.control import ...`)
            (root / "core").mkdir()
            (root / "core" / "guard.py").write_text(
                "from garden.control.worker import run_worker\n"
                "import garden.control.hub\n"
                "from garden.control import pr_watch\n",
                encoding="utf-8",
            )
            # Adapter importing core (allowed)
            (root / "control").mkdir()
            (root / "control" / "worker.py").write_text(
                "from garden.core.layout import resolve_garden_layout\n"
                "from garden.core.engine import run_flow\n",
                encoding="utf-8",
            )
            # Unclassified new module (forbidden)
            (root / "unregistered_mod.py").write_text("X = 1\n", encoding="utf-8")

            errs = _load_invariants_module().check_module_direction(root)
            self.assertEqual(len(errs), 5, errs)
            self.assertTrue(any("garden.core.guard" in e and "garden.control.worker" in e for e in errs), errs)
            self.assertTrue(any("garden.core.guard" in e and "garden.control.hub" in e for e in errs), errs)
            self.assertTrue(any("garden.core.guard" in e and "'garden.control'" in e for e in errs), errs)
            self.assertTrue(any("garden.core.guard" in e and "garden.control.pr_watch" in e for e in errs), errs)
            self.assertTrue(any("unclassified module 'garden.unregistered_mod'" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
