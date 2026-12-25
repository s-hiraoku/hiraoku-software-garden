"""`garden doctor --all`: one ordered, read-only check of a whole setup."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from garden import __version__
from garden.cli import main
from garden.core.definition import load_definition
from garden.core.harness import build_step_skill_context
from garden.control.health import GitHubReadError, render_health, run_health_check
from garden.control.hub import add_hub_target, init_hub
from garden.core.templates import init_garden

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
HUB_SLUG = "someone/control-plane"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo(root: Path, slug: str) -> Path:
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    _git(root, "remote", "add", "origin", f"https://github.com/{slug}.git")
    return root


def _run(conclusion: str, hours_ago: float) -> dict[str, str]:
    updated = (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    return {"conclusion": conclusion, "updated_at": updated, "html_url": "https://github.com/run/1"}


class FakeGitHub:
    """Answers the reads of one healthy setup; tests change single fields."""

    def __init__(self) -> None:
        self.owner_type = "User"
        self.secrets = ["GARDEN_TARGET_TOKEN", "GARDEN_STATE_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
        self.org_secrets: list[str] | None = None
        self.variables = ["GARDEN_AGENT_NPM_PACKAGES", "GARDEN_PSTACK_ADAPTER"]
        self.workflow_state = "active"
        self.runs = [_run("success", 1)]
        self.waiting: list[dict[str, object]] = []
        self.latest = f"v{__version__}"

    def __call__(self, path: str) -> object:
        path = path.split("?")[0]
        if path.endswith("/releases/latest"):
            return {"tag_name": self.latest}
        if path.endswith("/actions/secrets"):
            return {"secrets": [{"name": name} for name in self.secrets]}
        if path.endswith("/actions/organization-secrets"):
            if self.org_secrets is None:
                raise GitHubReadError("Resource not accessible", 403)
            return {"secrets": [{"name": name} for name in self.org_secrets]}
        if path.endswith("/actions/variables"):
            return {"variables": [{"name": name} for name in self.variables]}
        if path.endswith("/actions/organization-variables"):
            return {"variables": []}
        if path.endswith("/runs"):
            return {"workflow_runs": self.runs}
        if path.endswith("/workflows/worker.yml"):
            return {"state": self.workflow_state}
        if path.endswith("/issues"):
            return self.waiting
        if path == f"repos/{HUB_SLUG}":
            return {"owner": {"type": self.owner_type}}
        raise AssertionError(f"unexpected read: {path}")


class HealthTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.github = FakeGitHub()
        # Branch protection and the state store's privacy are read outside `_gh_get`.
        for target, stub in (
            ("garden.control.health._gh_get", self.github),
            ("garden.control.doctor.shutil.which", lambda name: None if name == "gh" else f"/bin/{name}"),
        ):
            patcher = mock.patch(target, stub)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _hub(self) -> Path:
        hub = _repo(self.tmp / "control-plane", HUB_SLUG)
        init_hub(hub, hub_id="someone-hub", with_worker_workflow=True)
        catalog = hub / "garden.toml"
        add_hub_target(hub, "https://github.com/someone/app.git")
        definition = next((hub / "gardens").glob("*/garden.toml"))
        text = definition.read_text(encoding="utf-8")
        text = text.replace('mode = "observe_only"', 'mode = "propose_pr"')
        text = text.replace("allowed_paths = []", 'allowed_paths = ["src/**"]')
        text = text.replace("max_cost_usd = 0.0", "max_cost_usd = 1.0")
        text += '\n[agents.claude]\nadapter = "claude"\ncommand = ["claude", "-p"]\n'
        definition.write_text(text, encoding="utf-8")
        return catalog

    def _check(self, catalog: Path, **kwargs: object) -> dict[str, object]:
        return run_health_check(catalog.parent, catalog, self.tmp, now=NOW, **kwargs)

    def _found(self, result: dict[str, object], check_id: str) -> list[tuple[str, str]]:
        return [(f["severity"], f["detail"]) for f in result["findings"] if f["id"] == check_id]

    def test_control_plane_reports_registered_names_runs_and_versions(self) -> None:
        result = self._check(self._hub())
        self.assertEqual(result["kind"], "control_plane")
        self.assertEqual([s for s, _ in self._found(result, "garden_definition")], ["ok"])
        for check_id in ("secrets", "variables", "worker_runs", "needs_human", "versions"):
            self.assertEqual([s for s, _ in self._found(result, check_id)], ["ok"], check_id)

    def test_missing_secrets_come_first_and_name_the_garden(self) -> None:
        self.github.secrets = ["GARDEN_TARGET_TOKEN"]
        self.github.variables = []
        result = self._check(self._hub())
        details = [detail for severity, detail in self._found(result, "secrets") if severity == "error"]
        self.assertEqual(len(details), 2)
        self.assertIn("GARDEN_STATE_TOKEN", details[0])
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", details[1])
        self.assertEqual({s for s, _ in self._found(result, "variables")}, {"warn"})
        ranks = [{"error": 0, "warn": 1, "ok": 2}[f["severity"]] for f in result["findings"]]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("## すぐ直す", render_health(result))

    def test_organization_secrets_count_and_an_unreadable_list_is_not_called_missing(self) -> None:
        catalog = self._hub()
        self.github.owner_type = "Organization"
        self.github.secrets = []
        self.assertEqual([s for s, _ in self._found(self._check(catalog), "secrets")], ["warn"])
        self.github.org_secrets = ["GARDEN_TARGET_TOKEN", "GARDEN_STATE_TOKEN", "ANTHROPIC_API_KEY"]
        self.assertEqual([s for s, _ in self._found(self._check(catalog), "secrets")], ["ok"])

    def test_each_agent_step_needs_its_own_login(self) -> None:
        catalog = self._hub()
        # `[worker].default_agent` would override the step's own choice.
        text, count = re.subn(r"(?m)^default_agent = .*\n", "", catalog.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        catalog.write_text(text, encoding="utf-8")
        definition = next((catalog.parent / "gardens").glob("*/garden.toml"))
        with definition.open("a", encoding="utf-8") as handle:
            handle.write(
                '\n[agents.codex]\nadapter = "codex"\ncommand = ["codex", "exec"]\n'
                '\n[workflow]\ndefault_agent = "claude"\n'
                '\n[flows.implement]\nmax_iterations = 1\n'
                '[[flows.implement.steps]]\nid = "build"\ntype = "agent"\nagent = "codex"\n'
            )
        result = self._check(catalog)
        self.assertEqual([s for s, _ in self._found(result, "garden_definition")], ["ok"])
        errors = [detail for severity, detail in self._found(result, "secrets") if severity == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("OPENAI_API_KEY", errors[0])
        self.github.secrets.append("OPENAI_API_KEY")
        self.assertEqual([s for s, _ in self._found(self._check(catalog), "secrets")], ["ok"])

    def test_top_level_hub_id_is_a_control_plane_too(self) -> None:
        catalog = self._hub()
        text = catalog.read_text(encoding="utf-8")
        text = re.sub(r"(?ms)^\[hub\]\n.*?(?=^\[|\Z)", "", text)
        catalog.write_text('hub_id = "someone-hub"\n' + text, encoding="utf-8")
        result = self._check(catalog)
        self.assertEqual(result["kind"], "control_plane")
        self.assertEqual([s for s, _ in self._found(result, "versions")], ["ok"])

    def test_worker_runs(self) -> None:
        catalog = self._hub()
        cases = (
            ("active", [_run("cancelled", 1), _run("success", 2)], "ok"),
            ("active", [_run("failure", 1), _run("success", 2)], "warn"),
            ("active", [_run("failure", n) for n in (1, 2, 3)], "error"),
            ("active", [_run("success", 72)], "warn"),
            ("active", [], "warn"),
            ("disabled_manually", [_run("success", 1)], "error"),
        )
        for state, runs, expected in cases:
            with self.subTest(state=state, runs=runs):
                self.github.workflow_state, self.github.runs = state, runs
                self.assertEqual([s for s, _ in self._found(self._check(catalog), "worker_runs")], [expected])

    def test_waiting_issues_and_old_versions_are_listed(self) -> None:
        catalog = self._hub()
        self.github.waiting = [
            {"number": 7, "title": "a\n## `b`", "updated_at": "2026-12-20T12:00:00Z"},
            {"number": 8, "title": "c", "updated_at": "2026-12-25T11:00:00Z", "pull_request": {"url": "x"}},
        ]
        self.github.latest = "v99.0.0"
        result = self._check(catalog)
        ((severity, detail),) = self._found(result, "needs_human")
        self.assertEqual(severity, "warn")
        self.assertIn("Issue #7 a ## 'b'（5 日動きなし）、PR #8 c", detail)
        self.assertNotIn("0 日", detail)
        outdated = " ".join(detail for _, detail in self._found(result, "versions"))
        for place in ("この CLI", "worker.yml", "hub-watch.yml", "[hub].nursery_ref"):
            self.assertIn(place, outdated)

    def test_moving_nursery_ref_is_reported_for_a_single_garden(self) -> None:
        target = _repo(self.tmp / "solo", "someone/solo")
        init_garden(target, template_type="cli", nursery_ref="main")
        result = run_health_check(target, target / "garden.toml", self.tmp, now=NOW)
        self.assertEqual(result["kind"], "garden")
        self.assertIn("`main`", self._found(result, "versions")[0][1])
        self.assertEqual(self._found(result, "worker_runs"), [])

    def test_cli_reads_no_github_with_skip_network_and_rejects_single_garden_options(self) -> None:
        catalog = self._hub()
        out = io.StringIO()
        with mock.patch("garden.control.health._gh_get", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(out):
                code = main(
                    ["--catalog", str(catalog), "--workspace", str(self.tmp)]
                    + ["doctor", "--all", "--skip-network", "--json"]
                )
        result = json.loads(out.getvalue())
        self.assertEqual((result["kind"], result["exit_code"]), ("control_plane", code))
        self.assertFalse(result["network_checked"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--version"])
        self.assertEqual(out.getvalue().strip(), f"garden {__version__}")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["doctor", "--all", "--cloud-worker"]), 2)
            conflicting = ["--catalog", str(catalog), "doctor", "--all", "--target", str(self.tmp)]
            self.assertEqual(main(conflicting), 2)


class SetupSkillTests(unittest.TestCase):
    def test_skills_are_for_people_and_use_real_commands(self) -> None:
        definition = load_definition(ROOT / ".garden" / "garden.toml")
        _, catalog = build_step_skill_context(ROOT, definition, nursery_root=ROOT, adapter="claude")
        for name in ("garden-setup", "garden-hub-setup", "garden-doctor"):
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertRegex(text, rf"\A---\nname: {name}\ndescription: .+\n---\n")
            self.assertNotIn(name, [entry.name for entry in catalog])
            self.assertTrue(re.search(r"garden doctor --target \. --all", text))


if __name__ == "__main__":
    unittest.main()
