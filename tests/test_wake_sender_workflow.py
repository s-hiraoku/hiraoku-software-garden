"""Sender-side wake workflow (`garden hub wake-workflow`): deterministic, payload-free."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from garden.cli import main as garden_main
from garden.wake import (
    WAKE_SENDER_WORKFLOW_PATH,
    discover_ci_workflow_names,
    render_wake_sender_workflow,
    write_wake_sender_workflow,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestWakeSenderWorkflow(unittest.TestCase):
    def test_render_is_deterministic_and_order_independent(self) -> None:
        a = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["B", "A", "A"])
        b = render_wake_sender_workflow(control_plane="https://github.com/o/cp.git", ci_workflows=["A", "B"])
        self.assertEqual(a, b)

    def test_wake_has_fixed_event_and_no_payload(self) -> None:
        text = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["CI"])
        self.assertIn("CONTROL_PLANE: o/cp", text)
        self.assertIn('gh api -X POST "repos/$CONTROL_PLANE/dispatches" -f event_type=garden-wake', text)
        self.assertNotIn("client_payload", text)
        self.assertNotIn("github.event.pull_request.title", text)
        self.assertIn("permissions: {}", text)
        self.assertNotIn("actions/checkout", text)

    def test_only_worker_branches_in_same_repository_wake(self) -> None:
        text = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["CI"])
        self.assertIn("startsWith(github.event.workflow_run.head_branch, 'garden/')", text)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", text)
        self.assertIn("startsWith(github.event.pull_request.head.ref, 'garden/')", text)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", text)

    def test_unrelated_runs_cannot_cancel_a_wake(self) -> None:
        # Workflow-level concurrency applies before the job `if`, so runs for other
        # PRs would cancel a wake in progress.
        text = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["CI"])
        self.assertNotIn("\nconcurrency:\n", text)
        self.assertIn("\n    concurrency:\n      group: garden-wake\n", text)

    def test_missing_secret_skips_without_failing(self) -> None:
        text = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=[])
        self.assertIn('if [ -z "$GH_TOKEN" ] || [ -z "$CONTROL_PLANE" ]; then', text)
        self.assertNotIn("workflow_run:", text)  # no CI listed -> PR open/review only

    def test_names_are_quoted_and_validated(self) -> None:
        text = render_wake_sender_workflow(control_plane="o/cp", ci_workflows=["it's CI"])
        self.assertIn("- 'it''s CI'", text)
        for bad in ["", "a\nb", "${{ secrets.X }}"]:
            with self.assertRaises(ValueError):
                render_wake_sender_workflow(control_plane="o/cp", ci_workflows=[bad])
        with self.assertRaises(ValueError):
            render_wake_sender_workflow(control_plane="not a repo", ci_workflows=[])

    def test_discovers_workflow_names_excluding_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "ci.yml").write_text("name: 'Main CI'  # c\non: push\n", encoding="utf-8")
            (wf / "lint.yaml").write_text('name: "Lint"\n', encoding="utf-8")
            (wf / "garden-wake.yml").write_text("name: Garden Wake\n", encoding="utf-8")
            self.assertEqual(discover_ci_workflow_names(root), ["Lint", "Main CI"])
            res = write_wake_sender_workflow(root, control_plane="o/cp", force=True)
            self.assertEqual(res["ci_workflows"], ["Lint", "Main CI"])

    def test_existing_file_requires_force_unless_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_wake_sender_workflow(root, control_plane="o/cp", ci_workflows=["CI"])
            again = write_wake_sender_workflow(root, control_plane="o/cp", ci_workflows=["CI"])
            self.assertEqual(again["unchanged_files"], [WAKE_SENDER_WORKFLOW_PATH])
            with self.assertRaises(ValueError):
                write_wake_sender_workflow(root, control_plane="o/cp", ci_workflows=["Other"])

    def test_cli_writes_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with redirect_stdout(out):
                code = garden_main(
                    ["hub", "wake-workflow", "--target", tmp, "--repository", "o/cp", "--ci-workflow", "CI"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["created_files"], [WAKE_SENDER_WORKFLOW_PATH])
            self.assertTrue((Path(tmp) / WAKE_SENDER_WORKFLOW_PATH).is_file())

    def test_variable_form_names_no_control_plane(self) -> None:
        text = render_wake_sender_workflow(control_plane=None, ci_workflows=["CI"])
        self.assertIn("CONTROL_PLANE: ${{ vars.GARDEN_CONTROL_PLANE }}", text)
        self.assertIn('=~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$', text)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            self.assertEqual(
                garden_main(["hub", "wake-workflow", "--target", tmp, "--repository-from-variable"]), 0
            )
            self.assertEqual(
                garden_main(
                    ["hub", "wake-workflow", "--target", tmp, "--force", "--repository", "o/cp", "--repository-from-variable"]
                ),
                2,
            )

    def test_checked_in_nursery_workflow_matches_generator(self) -> None:
        text = (REPO_ROOT / WAKE_SENDER_WORKFLOW_PATH).read_text(encoding="utf-8")
        expected = render_wake_sender_workflow(
            control_plane=None,
            ci_workflows=["Nursery CI", "Garden Self-Dogfood"],
        )
        self.assertEqual(text, expected)


if __name__ == "__main__":
    unittest.main()
