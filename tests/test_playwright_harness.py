"""The web-frontend template's Playwright check: what `garden init` places and how results map to verdicts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from garden.core.templates import default_nursery_root, init_garden

HARNESS = default_nursery_root() / "templates" / "web-frontend" / "v2" / "ui-smoke.mjs"

# Stands in for @playwright/test: writes the report the real JSON reporter would, then exits.
FAKE_CLI = """
const fs = require("fs");
const fake = JSON.parse(fs.readFileSync("fake.json", "utf8"));
if (fake.report) fs.writeFileSync(process.env.PLAYWRIGHT_JSON_OUTPUT_NAME, JSON.stringify(fake.report));
process.exit(fake.exit);
"""


def _report(*, expected=0, failures=(), skipped=0, flaky=0, error=None, title="AC-001"):
    failed = [{"status": "unexpected", "results": [{"error": {"message": message}}]} for message in failures]
    return {
        "suites": [{"specs": [], "suites": [{"specs": [{"title": title, "tests": failed}]}]}],
        "errors": [{"message": error}] if error else [],
        "stats": {
            "expected": expected,
            "unexpected": len(failures),
            "skipped": skipped,
            "flaky": flaky,
        },
    }


class InitPlacesPlaywrightFilesTests(unittest.TestCase):
    def test_init_adds_playwright_config_and_starter_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "app"
            target.mkdir()
            created = init_garden(target, template_type="web-frontend")["created_files"]
            for rel in (".garden/harness/ui-smoke.mjs", "playwright.config.mjs", "e2e/smoke.e2e.mjs"):
                self.assertIn(rel, created)
                self.assertTrue((target / rel).is_file(), rel)

    def test_init_keeps_the_playwright_setup_the_target_already_has(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "app"
            target.mkdir()
            (target / "playwright.config.ts").write_text("// mine\n", encoding="utf-8")
            for force in (False, True):
                created = init_garden(target, template_type="web-frontend", force=force)["created_files"]
                self.assertIn(".garden/harness/ui-smoke.mjs", created)
                self.assertFalse((target / "playwright.config.mjs").exists())
                self.assertFalse((target / "e2e").exists())
                self.assertEqual((target / "playwright.config.ts").read_text(encoding="utf-8"), "// mine\n")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class UiSmokeVerdictTests(unittest.TestCase):
    def _run(self, fake=None, *, node_modules=True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            evidence = Path(tmp) / "evidence"
            root.mkdir()
            evidence.mkdir()
            if node_modules:
                (root / "node_modules").mkdir()
            if fake is not None:
                cli = root / "node_modules" / "@playwright" / "test" / "cli.js"
                cli.parent.mkdir(parents=True)
                cli.write_text(FAKE_CLI, encoding="utf-8")
                (root / "fake.json").write_text(json.dumps(fake), encoding="utf-8")
            proc = subprocess.run(
                ["node", str(HARNESS)],
                cwd=root,
                env={**os.environ, "GARDEN_EVIDENCE_DIR": str(evidence)},
                capture_output=True,
                text=True,
                check=False,
            )
            result = json.loads((evidence / "ui-smoke-result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["passed"], proc.returncode == 0)
            return proc.returncode, result["reason"]

    def test_only_a_full_pass_exits_zero(self):
        launch = "\x1b[31mError: browserType.launch: Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome"
        port = "Error: http://localhost:4173 is already used, make sure that nothing is running on the port/url"
        mismatch = "Error: expect(locator).toHaveText(expected) failed\n\nReceived: No tests found"
        cases = [
            ("all passed", {"exit": 0, "report": _report(expected=2)}, (0, "passed")),
            ("passed on retry", {"exit": 0, "report": _report(flaky=1)}, (0, "passed")),
            ("one failed", {"exit": 1, "report": _report(expected=1, failures=[mismatch])}, (1, "ui_smoke_failed")),
            (
                "environment words outside the error",
                {"exit": 1, "report": _report(failures=[mismatch], title=f"No tests found {launch} {port}")},
                (1, "ui_smoke_failed"),
            ),
            (
                "a test's own error uses the runner's words",
                {"exit": 1, "report": _report(failures=["Error: No tests found", port])},
                (1, "ui_smoke_failed"),
            ),
            (
                "browser failed for one test, screen for another",
                {"exit": 1, "report": _report(failures=[launch, mismatch])},
                (1, "ui_smoke_failed"),
            ),
            ("one unwritten", {"exit": 0, "report": _report(expected=1, skipped=1)}, (75, "skipped_tests")),
            ("nothing ran", {"exit": 0, "report": _report()}, (75, "no_tests")),
            ("no test files", {"exit": 1, "report": _report(error="Error: No tests found")}, (75, "no_tests")),
            ("no browser", {"exit": 1, "report": _report(failures=[launch])}, (75, "browser_unavailable")),
            ("port taken", {"exit": 1, "report": _report(error=port)}, (75, "port_in_use")),
            ("crashed", {"exit": 1, "report": None}, (75, "report_missing")),
            ("exit 0 without a report", {"exit": 0, "report": None}, (75, "report_missing")),
        ]
        for name, fake, expected in cases:
            with self.subTest(name):
                self.assertEqual(self._run(fake), expected)

    def test_missing_setup_is_inconclusive(self):
        self.assertEqual(self._run(), (75, "playwright_not_installed"))
        self.assertEqual(self._run(node_modules=False), (75, "lockfile_not_supported"))


if __name__ == "__main__":
    unittest.main()
