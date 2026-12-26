"""Agent self-reports on the acceptance criteria written in an Issue."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.core.adapters.base import CriterionReport, load_agent_response
from garden.core.adapters.providers import parse_provider_stdout
from garden.core.issue_criteria import extract_issue_criteria, match_criteria_reports
from garden.core.publish import _issue_criteria_section, reflect_run
from tests.helpers import commit_all, git, run_cli
from tests.test_engine import _build_fixture_repo


BODY = """\
## やること
- 直す

## 完了条件
- テストが通る
- [ ] Mac 実機で
  記録される
  - 入れ子の条件
- x` <!-- garden:v1 --> @team Closes #19 closes https://github.com/example/app/issues/5
```sh
- コードの中
```

### 補足の条件
1. 番号つき

## 範囲外
- 別の話
"""
HOSTILE = "x` @team Closes #19 closes https://github.com/example/app/issues/5"


class ExtractTests(unittest.TestCase):
    def test_takes_bullets_of_the_criteria_section_only(self):
        self.assertEqual(
            extract_issue_criteria(BODY),
            ["テストが通る", "Mac 実機で 記録される", "入れ子の条件", HOSTILE, "番号つき"],
        )

    def test_no_heading_is_distinct_from_an_empty_section(self):
        self.assertIsNone(extract_issue_criteria("## やること\n- 直す\n"))
        self.assertIsNone(extract_issue_criteria("```\n## 完了条件\n- x\n```\n"))
        self.assertEqual(extract_issue_criteria("## 受け入れ条件\n\n-\n\n## 補足\n- x\n"), [])

    def test_comment_markers_in_code_do_not_hide_criteria(self):
        body = "```html\n<!--\n```\n## 完了条件\n- a <!-- x --> b\n<!--\n- c\n--> \n- d\n<!-- y -->\n"
        self.assertEqual(extract_issue_criteria(body), ["a b", "d"])

    def test_only_a_bare_marker_closes_a_fence(self):
        body = "```\n```~~~\n## 完了条件\n- code\n````\t\n## 完了条件\n- real\n"
        self.assertEqual(extract_issue_criteria(body), ["real"])

    def test_count_and_length_are_capped(self):
        body = "## 完了条件\n" + "".join(f"- {i} {'x' * 999}\n" for i in range(99))
        criteria = extract_issue_criteria(body)
        self.assertEqual(len(criteria), 50)
        self.assertEqual({len(text) for text in criteria}, {300})

    def test_unreported_is_unconfirmed_and_unknown_reports_are_dropped(self):
        reports = [CriterionReport("a", True, "cmd"), CriterionReport("別の条件", True, "嘘")]
        self.assertEqual(
            match_criteria_reports(["a", "b"], reports),
            [
                {"criterion": "a", "confirmed": True, "evidence": "cmd"},
                {"criterion": "b", "confirmed": False, "evidence": ""},
            ],
        )


class ResponseTests(unittest.TestCase):
    def _load(self, extra):
        payload = {"schema_version": 1, "outcome": "completed", "summary": "ok"} | extra
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "response.json"
            path.write_text(json.dumps(payload))
            from_file = load_agent_response(path)
        from_stdout = parse_provider_stdout("antigravity", json.dumps(payload), 0)
        self.assertEqual(from_file.issue_criteria, from_stdout.issue_criteria)
        self.assertEqual((from_file.outcome, from_stdout.outcome), ("completed", "completed"))
        return from_file.issue_criteria

    def test_field_is_optional_and_malformed_entries_do_not_fail_the_step(self):
        self.assertEqual(self._load({}), ())
        self.assertEqual(self._load({"issue_criteria": "yes"}), ())
        self.assertEqual(
            self._load(
                {
                    "issue_criteria": [
                        None,
                        {"criterion": 3, "status": "confirmed"},
                        {"criterion": "a", "status": True},
                        {"criterion": "b", "status": "confirmed", "evidence": ["x"]},
                    ]
                }
            ),
            (CriterionReport("a", False), CriterionReport("b", True)),
        )


class LaterStepTests(unittest.TestCase):
    """The first agent edits src/app.txt and confirms `a`; the second one varies."""

    def _confirmed_after(self, edit, outcome):
        agent = (
            "import json, os, pathlib; app = pathlib.Path('src/app.txt'); {edit}; "
            "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps({{"
            "'schema_version': 1, 'outcome': '{outcome}', 'summary': 's', "
            "'issue_criteria': {reports}}}))"
        )
        report = "[{'criterion': 'a', 'status': 'confirmed', 'evidence': 't'}]"
        first = agent.format(edit="app.write_text('ONE')", outcome="completed", reports=report)
        second = agent.format(edit=edit, outcome=outcome, reports="[]")
        flows = "".join(
            f"\n[agents.{name}]\nadapter = \"mock\"\ntimeout_sec = 30\n"
            f"command = {json.dumps([sys.executable, '-c', code])}\n"
            for name, code in (("first", first), ("second", second))
        )
        flows += "\n[flows.two]\nscope = \"flow_checks\"\n" + "".join(
            f'\n[[flows.two.steps]]\nid = "{name}"\ntype = "agent"\nagent = "{name}"\n'
            'purpose = "implement"\n'
            for name in ("first", "second")
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo", extra_flows_toml=flows)
            issue = Path(tmp) / "issue.json"
            issue.write_text(
                json.dumps({"number": 7, "title": "t", "body": "## 完了条件\n- a\n"})
            )
            proc = run_cli(
                "run", "two", "--target", str(repo), "--issue-file", str(issue), "--json"
            )
            run_dir = Path(json.loads(proc.stdout)["run_dir"])
            run = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(len([s for s in run["steps"] if "first" in s or "second" in s]), 2)
        return run["issue"]["criteria"][0]["confirmed"]

    def test_only_a_step_that_changes_files_drops_earlier_reports(self):
        baseline = "app.write_text('OK')"
        for edit, outcome, expected in (
            ("0", "completed", True),
            ("app.write_text('TWO')", "completed", False),
            (baseline, "completed", False),
            ("app.write_text('TWO')", "failed", False),
        ):
            with self.subTest(edit=edit, outcome=outcome):
                self.assertEqual(self._confirmed_after(edit, outcome), expected)


class PullRequestBodyTests(unittest.TestCase):
    def _pr_body(self, issue_body, reports, url="https://github.com/example/app/issues/7"):
        """Run the fix flow with an agent that returns `reports`; return (run.json, PR body)."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo", app_value="BROKEN")
            git(repo, "remote", "set-url", "origin", "https://github.com/example/app.git")
            if reports is not None:
                agent = next(
                    path
                    for path in repo.rglob("*.py")
                    if "GARDEN_AGENT_RESPONSE" in path.read_text()
                )
                agent.write_text(
                    agent.read_text()
                    + "\nimport json as _j, os as _o\n"
                    + "from pathlib import Path as _P\n"
                    + "_p = _P(_o.environ['GARDEN_AGENT_RESPONSE'])\n"
                    + "_d = _j.loads(_p.read_text())\n"
                    + f"_d['issue_criteria'] = _j.loads({json.dumps(reports)!r})\n"
                    + "_p.write_text(_j.dumps(_d))\n"
                )
                commit_all(repo)
            issue = Path(tmp) / "issue.json"
            issue.write_text(
                json.dumps(
                    {
                        "number": 7,
                        "title": "Fix app",
                        "body": issue_body,
                        "url": url,
                    }
                )
            )
            proc = run_cli(
                "run", "verify_and_fix", "--target", str(repo), "--issue-file", str(issue), "--json"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            run_dir = Path(json.loads(proc.stdout)["run_dir"])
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
            return json.loads((run_dir / "run.json").read_text()), bodies[0]

    def test_partial_report_lists_unconfirmed_first_and_keeps_the_verdict(self):
        run, body = self._pr_body(
            BODY,
            [
                {"criterion": "テストが通る", "status": "confirmed", "evidence": "unittest @me"},
                {"criterion": "入れ子の条件", "status": "unconfirmed", "evidence": "実機がない"},
                {"criterion": "Issue にない条件", "status": "confirmed", "evidence": "x"},
            ],
        )
        self.assertEqual(run["verdict"], "SATISFIED")
        self.assertIn("自己申告", body)
        self.assertIn("未確認 4 件、確認した 1 件", body)
        self.assertIn("**未確認**: `入れ子の条件` — `実機がない`", body)
        self.assertIn("**確認した**: `テストが通る` — `unittest ＠me`", body)
        self.assertLess(body.index("番号つき"), body.index("テストが通る"))
        for bad in ("Issue にない条件", "@team", "@me", "Closes #19", "closes https://", "別の話"):
            self.assertNotIn(bad, body)

    def test_agent_without_the_field_leaves_everything_unconfirmed(self):
        run, body = self._pr_body(BODY, None)
        self.assertEqual(run["verdict"], "SATISFIED")
        self.assertIn("未確認 5 件、確認した 0 件", body)

    def test_issue_of_unknown_or_other_repository(self):
        _, body = self._pr_body(BODY, None, url="")
        self.assertIn("未確認 5 件", body)
        self.assertNotIn("Closes #7", body)
        _, body = self._pr_body(BODY, None, url="https://github.com/other/private/issues/7")
        self.assertNotIn("テストが通る", body)

    def test_all_confirmed(self):
        _, body = self._pr_body(
            "## 受け入れ条件\n- a\n", [{"criterion": "a", "status": "confirmed", "evidence": "t"}]
        )
        self.assertIn("未確認 0 件、確認した 1 件", body)

    def test_record_without_the_heading(self):
        # New runs stop before the agent; records written earlier can still be published.
        self.assertIn("Issue に受け入れ条件の記載なし", _issue_criteria_section(None))

    def test_verification_kind_and_ref_are_parsed_rendered_and_non_authoritative(self):
        # 1. Parsing normalizes valid verification_kind and drops invalid kinds safely.
        payload = {
            "schema_version": 1,
            "outcome": "completed",
            "summary": "ok",
            "issue_criteria": [
                {
                    "criterion": "a",
                    "status": "confirmed",
                    "verification_kind": "TEST",
                    "verification_ref": "tests/test_a.py::test_ok",
                    "evidence": "pytest",
                },
                {
                    "criterion": "b",
                    "status": "confirmed",
                    "verification_kind": "invalid_kind",
                    "verification_ref": "  ",
                    "evidence": "checked",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "resp.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            parsed = load_agent_response(p)
        self.assertEqual(
            parsed.issue_criteria,
            (
                CriterionReport("a", True, "pytest", "test", "tests/test_a.py::test_ok"),
                CriterionReport("b", True, "checked", "", ""),
            ),
        )
        matched = match_criteria_reports(["a", "b"], parsed.issue_criteria)
        self.assertEqual(matched[0]["verification_kind"], "test")
        self.assertEqual(matched[0]["verification_ref"], "tests/test_a.py::test_ok")
        self.assertNotIn("verification_kind", matched[1])
        self.assertNotIn("verification_ref", matched[1])

        # 2. PR body renders verification kind/ref and labels prose-only claims clearly.
        run, body = self._pr_body(
            "## 完了条件\n- a\n- b\n",
            [
                {
                    "criterion": "a",
                    "status": "confirmed",
                    "verification_kind": "test",
                    "verification_ref": "tests/test_a.py::test_ok @team",
                    "evidence": "unittest",
                },
                {
                    "criterion": "b",
                    "status": "confirmed",
                    "evidence": "目視確認",
                },
            ],
        )
        self.assertEqual(run["verdict"], "SATISFIED")
        self.assertIn("（`test`: `tests/test_a.py::test_ok ＠team`）", body)
        self.assertIn("**確認した**: `b` — `目視確認`（自己申告・検証参照なし）", body)
        self.assertNotIn("@team", body)

        # 3. INV-CRITERIA-NON-AUTHORITATIVE: self-reported confirmed criteria cannot
        # turn a failing check into SATISFIED.
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo", app_value="BROKEN")
            agent = next(
                path
                for path in repo.rglob("*.py")
                if "GARDEN_AGENT_RESPONSE" in path.read_text()
            )
            agent.write_text(
                "import json, os\n"
                "from pathlib import Path\n"
                "Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps({\n"
                "  'schema_version': 1, 'outcome': 'completed', 'summary': 'claimed ok',\n"
                "  'issue_criteria': [{'criterion': 'a', 'status': 'confirmed',\n"
                "    'verification_kind': 'test', 'verification_ref': 'tests/fake.py::t',\n"
                "    'evidence': 'fake'}],\n"
                "}))\n",
                encoding="utf-8",
            )
            commit_all(repo)
            issue = Path(tmp) / "issue.json"
            issue.write_text(json.dumps({"number": 7, "title": "t", "body": "## 完了条件\n- a\n"}))
            proc = run_cli(
                "run", "verify_and_fix", "--target", str(repo), "--issue-file", str(issue), "--json"
            )
            self.assertNotEqual(proc.returncode, 0)
            result = json.loads(proc.stdout)
            self.assertEqual(result["verdict"], "UNSATISFIED")


if __name__ == "__main__":
    unittest.main()
