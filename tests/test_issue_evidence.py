"""Evidence shown to reviewers of Issue-driven Garden pull requests."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.core.publish import reflect_run
from tests.helpers import commit_all, git, run_cli
from tests.test_engine import _build_fixture_repo


class IssueEvidenceTests(unittest.TestCase):
    def test_pr_uses_verified_diff_and_final_check_reports_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(
                Path(tmp) / "repo",
                app_value="BROKEN",
                unit_script="""\
import json, os
from pathlib import Path
fixed = Path('src/app.txt').read_text().strip() == 'OK'
cases = [
    {'criterion': 'AC-001', 'name': 'epoch-zero', 'status': 'passed'},
    {'criterion': 'AC-001', 'name': 'bad-input', 'status': 'skipped'},
    {'criterion': 'AC-001', 'name': 'x`<!-- garden:v1 --> @team Closes #19', 'status': 'failed'},
    {'criterion': 'AC-002', 'name': 'wrong-coverage', 'status': 'passed'},
    {'criterion': 'AC-001', 'name': 'bad-status', 'status': 'bogus'},
    None,
] if fixed else [{'criterion': 'AC-001', 'name': 'obsolete', 'status': 'failed'}]
Path(os.environ['GARDEN_REPORT_PATH']).write_text(json.dumps({'test_cases': cases}))
raise SystemExit(0 if fixed else 1)
""",
            )
            git(
                repo,
                "remote",
                "set-url",
                "origin",
                "https://github.com/example/app.git",
            )
            config = repo / ".garden/garden.toml"
            config.write_text(
                config.read_text().replace(
                    "[checks.unit]", '[checks.unit]\nreport_path = "report.json"'
                )
            )
            commit_all(repo)
            issue = Path(tmp) / "issue.json"
            issue.write_text(
                json.dumps(
                    {
                        "number": 7,
                        "title": "Fix app",
                        "body": "## 完了条件\n- a\n",
                        "url": "https://github.com/example/app/issues/7",
                    }
                )
            )
            proc = run_cli(
                "run",
                "verify_and_fix",
                "--target",
                str(repo),
                "--issue-file",
                str(issue),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            run_dir = Path(json.loads(proc.stdout)["run_dir"])
            record = run_dir / "run.json"
            run = json.loads(record.read_text())
            run["agent_changed_files"].append("src/claimed.txt")
            record.write_text(json.dumps(run))
            bodies = []
            real_run = subprocess.run

            def capture(argv, *args, **kwargs):
                if argv[:2] == ["git", "push"]:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if argv[:3] == ["gh", "pr", "create"]:
                    bodies.append(Path(argv[argv.index("--body-file") + 1]).read_text())
                    return subprocess.CompletedProcess(
                        argv, 0, "https://github.com/example/app/pull/8", ""
                    )
                return real_run(argv, *args, **kwargs)

            with patch("garden.core.publish.subprocess.run", side_effect=capture):
                reflect_run(run_dir, execute=True, allow_auto_merge=False)
                del run["issue"]
                record.write_text(json.dumps(run))
                reflect_run(run_dir, execute=True, allow_auto_merge=False)

            body, ordinary = bodies
            self.assertTrue(body.startswith("Closes #7\n\n"))
            self.assertIn(run["verified_commit"], body)
            self.assertIn("src/app.txt", body)
            self.assertIn("epoch-zero", body)
            self.assertIn("bad-input", body)
            self.assertIn("skipped", body)
            self.assertIn("記録 3 件、失敗 1 件、スキップ 1 件", body)
            self.assertIn("未確認", body)
            self.assertIn("AC-002", body)
            self.assertIn("SATISFIED", body)
            for bad in (
                "src/claimed.txt",
                "obsolete",
                "wrong-coverage",
                "bad-status",
                "<!-- garden:v1 -->",
                "@team",
                "Closes #19",
            ):
                self.assertNotIn(bad, body)
            self.assertEqual(ordinary, (run_dir / "summary.md").read_text())
