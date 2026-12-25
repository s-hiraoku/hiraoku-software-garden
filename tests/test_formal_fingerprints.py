"""Fingerprint gate for the formal invariant verifier."""

from __future__ import annotations

from contextlib import redirect_stderr
import importlib.util
import io
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py"


def _load():
    spec = importlib.util.spec_from_file_location("verify_invariants_fingerprints", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FormalFingerprintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load()

    def test_current_tree_matches_stored_fingerprints(self) -> None:
        self.assertEqual(self.mod.source_fingerprint_drift(REPO_ROOT), [])

    def test_crlf_checkout_matches_lf_fingerprint(self) -> None:
        with self._tree() as root:
            target = root / "src/garden/core/engine.py"
            lf = target.read_bytes().replace(b"\r\n", b"\n")
            self.assertIn(b"\n", lf)
            target.write_bytes(lf.replace(b"\n", b"\r\n"))
            self.assertEqual(self.mod.source_fingerprint_drift(root), [])
            target.write_bytes(target.read_bytes() + b"# drift\r\n")
            drifts = self.mod.source_fingerprint_drift(root)
        self.assertEqual([item[0] for item in drifts], ["src/garden/core/engine.py"])

    def test_changed_bytes_are_reported(self) -> None:
        with self._tree() as root:
            target = root / "src/garden/core/engine.py"
            target.write_bytes(target.read_bytes() + b"\n# drift\n")
            drifts = self.mod.source_fingerprint_drift(root)
        self.assertEqual([item[0] for item in drifts], ["src/garden/core/engine.py"])
        stored, actual = drifts[0][1], drifts[0][2]
        self.assertNotEqual(stored, actual)
        self.assertIsNotNone(actual)

    def test_missing_watched_file_is_reported(self) -> None:
        with self._tree() as root:
            (root / "src/garden/core/guard.py").unlink()
            drifts = self.mod.source_fingerprint_drift(root)
        self.assertEqual(
            drifts,
            [("src/garden/core/guard.py", self.mod.SOURCE_FINGERPRINTS["src/garden/core/guard.py"], None)],
        )

    def test_drift_error_tells_author_to_revisit_and_update(self) -> None:
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            self.mod._report_fingerprint_drift([("src/garden/core/definition.py", "stored", "actual")])
        message = buffer.getvalue()
        self.assertIn("Revisit the invariants", message)
        self.assertIn("--update-fingerprint", message)
        self.assertIn("src/garden/core/definition.py", message)
        self.assertIn("stored", message)
        self.assertIn("actual", message)

    def test_preflight_fails_closed_on_drift(self) -> None:
        original = dict(self.mod.SOURCE_FINGERPRINTS)
        self.mod.SOURCE_FINGERPRINTS["src/garden/core/publish.py"] = "f" * 64
        buffer = io.StringIO()
        try:
            with redirect_stderr(buffer):
                code = self.mod._preflight([])
        finally:
            self.mod.SOURCE_FINGERPRINTS.clear()
            self.mod.SOURCE_FINGERPRINTS.update(original)
        self.assertEqual(code, 1)
        self.assertIn("--update-fingerprint", buffer.getvalue())

    def test_fingerprint_block_rewrite_is_stable(self) -> None:
        hashes = {rel: f"{index:064x}" for index, rel in enumerate(self.mod.WATCHED_SOURCE_FILES)}
        block = self.mod._format_fingerprint_block(hashes)
        source = f"header\n{block}\ntrailer\n"
        rewritten = self.mod._replace_fingerprint_block(source, block)
        self.assertEqual(rewritten, source)
        changed = dict(hashes)
        changed["src/garden/core/engine.py"] = "ab" * 32
        updated = self.mod._replace_fingerprint_block(source, self.mod._format_fingerprint_block(changed))
        self.assertIn('"src/garden/core/engine.py": "' + "ab" * 32 + '"', updated)
        self.assertIn("trailer", updated)
        self.assertNotIn(hashes["src/garden/core/engine.py"], updated)

    def _tree(self):
        return _TempTree(self.mod, REPO_ROOT)


class _TempTree:
    def __init__(self, mod, repo_root: Path) -> None:
        self.mod = mod
        self.repo_root = repo_root
        self.tmp = None

    def __enter__(self) -> Path:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for rel in self.mod.WATCHED_SOURCE_FILES:
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((self.repo_root / rel).read_bytes())
        return root

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.tmp is not None:
            self.tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
