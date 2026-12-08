"""Regression and self-proof tests for `scripts/check_repo_invariants.py` and canonical helpers."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import stat
import tempfile
import unittest

from garden.fs_utils import (
    atomic_write_private_bytes,
    is_finite_number,
    is_strict_int,
)
from garden.git_utils import is_valid_git_ref_name
from garden.issues import parse_github_owner_repo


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
                "    return 0.0\n",
                encoding="utf-8",
            )
            errs = self.chk.check_numeric_bool_guards(Path(tmp))
            self.assertEqual(len(errs), 1)
            self.assertIn("garden.fs_utils.is_finite_number", errs[0])

    def test_cross_module_signature_check_fails_on_os_gated_bwrap_bug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad_linux.py"
            p.write_text(
                "import sys\n"
                "from garden.pr_watch import _bwrap_usable\n"
                "def probe():\n"
                "    if sys.platform.startswith('linux'):\n"
                "        return _bwrap_usable()\n"
                "    return False\n",
                encoding="utf-8",
            )
            errs = self.chk.check_cross_module_call_signatures(Path(tmp))
            self.assertEqual(len(errs), 1)
            self.assertIn("_bwrap_usable", errs[0])
            self.assertIn("allow_network", errs[0])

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

    def test_control_plane_workflow_check_fails_on_persisted_creds_and_token_fallback(self) -> None:
        bad_wf = (
            "jobs:\n"
            "  w:\n"
            "    steps:\n"
            "      - name: Checkout\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          fetch-depth: 0\n"
            "      - name: Run\n"
            "        env:\n"
            "          GARDEN_STATE_TOKEN: ${{ secrets.GARDEN_STATE_TOKEN || github.token }}\n"
        )
        errs = self.chk.check_control_plane_workflow_checkout_credentials(
            {"bad.yml": bad_wf}
        )
        self.assertEqual(len(errs), 2, errs)
        joined = "\n".join(errs)
        self.assertIn("persist-credentials: false", joined)
        self.assertIn("secrets.GARDEN_STATE_TOKEN", joined)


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
        self.assertFalse(is_valid_git_ref_name("bad..branch"))
        self.assertFalse(is_valid_git_ref_name("-flag"))
        self.assertFalse(is_valid_git_ref_name("ref.lock"))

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


if __name__ == "__main__":
    unittest.main()
