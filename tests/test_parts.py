"""Parts of `garden.control` that settings choose (ADR-0002)."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from garden.control import parts
from tests.test_hooks import WEBHOOK, _WorkerFixture

HOOKS_MODULE = parts.PARTS["hooks"]


class PartsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _WorkerFixture(Path(tmp.name))

    def _without_hooks(self) -> None:
        text = self.fx.catalog.read_text(encoding="utf-8")
        self.fx.catalog.write_text(text.replace(WEBHOOK, ""), encoding="utf-8")
        self.assertEqual(parts.chosen_parts(self.fx.catalog), [])

    def _handover(self) -> dict:
        self.fx.open_prs, self.fx.pr_states = {"app": [11]}, {11: "needs_fix"}
        self.fx.pr_label = "garden:needs-human"
        plan_id = self.fx.run_loop("pr-care")["plan_id"]
        self.fx.care_lane("app-1", plan_id)
        return self.fx.finish_loop("pr-care", plan_id)

    def test_the_command_line_loads_no_part(self) -> None:
        code = (
            "import sys, garden.cli\n"
            "print([m for m in sys.modules if m.startswith('garden.control.parts.')])"
        )
        src = Path(parts.__file__).resolve().parents[3]
        done = subprocess.run(
            [sys.executable, "-c", code], cwd=src, capture_output=True, text=True, check=True
        )
        self.assertEqual(done.stdout.strip(), "[]")

    def test_a_run_works_without_the_file_of_a_part_that_is_not_chosen(self) -> None:
        self._without_hooks()
        with mock.patch.dict(sys.modules, {HOOKS_MODULE: None}):  # importing it now fails
            done = self._handover()
        self.assertEqual((done["exit_code"], done["finish_errors"]), (0, []))
        self.assertFalse({"hooks", parts.PART_ERRORS_KEY} & done.keys())

    def test_a_broken_part_leaves_the_run_as_it_was_and_shows_no_text(self) -> None:
        with mock.patch(f"{HOOKS_MODULE}.after_run", side_effect=RuntimeError("s3cret")):
            done = self._handover()
        self.assertEqual((done["exit_code"], done["finish_errors"]), (0, []))
        self.assertEqual(done[parts.PART_ERRORS_KEY], [{"part": "hooks", "error": "RuntimeError"}])
        self.assertEqual(parts.warnings(done), ["part hooks failed: RuntimeError"])
        self.assertIn("`hooks`", parts.render_markdown(done))

    def test_a_part_defines_only_the_functions_it_needs(self) -> None:
        run = parts.FinishedRun(self.fx.catalog, {}, hub_id=None, run_key="r")
        nothing = types.ModuleType("nothing")
        reporting = types.ModuleType("reporting")
        reporting.after_run = lambda run: {"seen": 1}
        with mock.patch.dict(sys.modules, {HOOKS_MODULE: nothing}):
            self.assertEqual(parts.after_run(run), {})
        with mock.patch.dict(sys.modules, {HOOKS_MODULE: reporting}):
            done = parts.after_run(run)
            self.assertEqual(done, {"hooks": {"seen": 1}})
            self.assertEqual((parts.warnings(done), parts.render_markdown(done)), ([], ""))
            self.assertEqual(parts.workflow_blocks(self.fx.catalog), {})

    def test_settings_that_cannot_be_read_are_reported(self) -> None:
        self.fx.catalog.write_text("[hooks", encoding="utf-8")
        run = parts.FinishedRun(self.fx.catalog, {}, hub_id=None, run_key="r")
        self.assertEqual([r["hook"] for r in parts.after_run(run)["hooks"]], [None])


if __name__ == "__main__":
    unittest.main()
