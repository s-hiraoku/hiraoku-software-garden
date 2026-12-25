"""New Control Planes start with operation loops, and `garden init` can add the wake-ups."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from garden.cli import main as cli_main
from garden.control.hub import read_worker_config
from garden.control.loops import read_loops, scheduled_loops
from tests.helpers import git

WAKE = ".github/workflows/garden-wake.yml"


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TestLoopsOnboarding(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hub = self._repo("hub", "https://github.com/someone/control-plane.git")
        self.app = self._repo("app", "https://github.com/someone/app.git")

    def _repo(self, name: str, remote: str) -> Path:
        path = self.root / name
        path.mkdir()
        git(path, "init", "-q")
        git(path, "remote", "add", "origin", remote)
        return path

    def _hub_init(self, *extra: str) -> tuple[int, str, str]:
        return _run("hub", "init", "--target", str(self.hub), "--hub-id", "ops", *extra)

    def _init(self, *extra: str) -> tuple[int, str, str]:
        return _run("init", "--target", str(self.app), "--type", "cli", *extra)

    def test_new_control_plane_runs_pr_care_apart_from_implementation(self) -> None:
        code, out, err = self._hub_init("--with-worker-workflow", "--state-repository", "someone/state")
        self.assertEqual(code, 0, err)
        self.assertIn(".github/workflows/worker.yml", json.loads(out)["created_files"])
        catalog = self.hub / "garden.toml"
        loops = read_loops(catalog)
        self.assertEqual({n: (loop.run, loop.every_min) for n, loop in loops.items()},
                         {"pr-care": ("pr_care", 15), "implement": ("implement", 30)})
        self.assertEqual(read_worker_config(catalog).state.repository, "someone/state")
        workflow = (self.hub / ".github/workflows/worker.yml").read_text(encoding="utf-8")
        self.assertEqual(scheduled_loops(workflow, loops), {"pr-care", "implement"})

    def test_without_a_state_store_the_worker_stays_one_job(self) -> None:
        self.assertEqual(self._hub_init("--with-worker-workflow")[0], 0)
        self.assertEqual(read_loops(self.hub / "garden.toml"), {})
        self.assertIn(
            "cron: '*/30 * * * *'",
            (self.hub / ".github/workflows/worker.yml").read_text(encoding="utf-8"),
        )

    def test_a_refused_hub_init_writes_nothing(self) -> None:
        for extra in (
            ["--state-repository", "someone/state"],
            ["--with-worker-workflow", "--state-repository", "https://user:secret@github.com/a/b"],
        ):
            code, _, err = self._hub_init(*extra)
            self.assertEqual(code, 2)
            self.assertNotIn("secret", err)
            self.assertFalse((self.hub / "garden.toml").exists())

    def test_existing_worker_workflow_is_not_overwritten(self) -> None:
        worker = self.hub / ".github/workflows/worker.yml"
        worker.parent.mkdir(parents=True)
        worker.write_text("mine\n", encoding="utf-8")
        self.assertEqual(self._hub_init("--with-worker-workflow")[0], 2)
        self.assertEqual(worker.read_text(encoding="utf-8"), "mine\n")
        self.assertFalse((self.hub / "garden.toml").exists())

    def test_init_adds_wake_ups_for_a_garden_that_is_not_registered_yet(self) -> None:
        self._hub_init("--with-worker-workflow", "--state-repository", "someone/state")
        code, out, err = self._init("--with-wake-workflow", "--hub", str(self.hub))
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertIn(WAKE, result["created_files"])
        self.assertEqual(result["wake"]["loops"], ["implement", "pr-care"])
        self.assertTrue(result["wake"]["ci_workflows"])  # the garden.yml that init just wrote
        text = (self.app / WAKE).read_text(encoding="utf-8")
        self.assertIn("garden-wake-pr-care", text)
        self.assertIn("someone/control-plane", text)

    def test_control_plane_name_can_stay_out_of_the_file(self) -> None:
        self._hub_init()
        code, _, err = self._init(
            "--with-wake-workflow", "--hub", str(self.hub), "--repository-from-variable"
        )
        self.assertEqual(code, 0, err)
        text = (self.app / WAKE).read_text(encoding="utf-8")
        self.assertNotIn("someone/control-plane", text)
        self.assertIn("vars.GARDEN_CONTROL_PLANE", text)

    def test_plain_init_adds_no_wake_workflow(self) -> None:
        self.assertEqual(self._init()[0], 0)
        self.assertFalse((self.app / WAKE).exists())

    def test_a_refused_init_writes_nothing(self) -> None:
        self._hub_init()
        for extra in (
            ["--with-wake-workflow"],
            ["--with-wake-workflow", "--hub", str(self.root / "missing")],
            ["--hub", str(self.hub)],
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self._init(*extra)[0], 2)
                self.assertFalse((self.app / ".garden").exists())
        (self.app / WAKE).parent.mkdir(parents=True)
        (self.app / WAKE).write_text("mine\n", encoding="utf-8")
        self.assertEqual(self._init("--with-wake-workflow", "--hub", str(self.hub))[0], 2)
        self.assertFalse((self.app / ".garden").exists())
        self.assertEqual((self.app / WAKE).read_text(encoding="utf-8"), "mine\n")


if __name__ == "__main__":
    unittest.main()
