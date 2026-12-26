"""Issues without readable criteria are not started; unconfirmed criteria hold back Ready (#179)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.control.pr_watch import PrSnapshot, build_pr_snapshot, classify_pr_snapshot, watch_pr
from garden.control.work import _append_pending_checklist, work_issue
from garden.core.issue_criteria import (
    PR_SECTION_BEGIN,
    PR_SECTION_END,
    count_pending_criteria,
    criteria_problem,
    extract_issue_criteria,
    render_pending_checklist,
)
from garden.core.publish import _issue_criteria_section
from tests.helpers import run_cli
from tests.test_engine import _build_fixture_repo
from tests.test_pr_watch_and_work import _setup_repo_with_bare_origin


ITEMS = "".join(f"- [ ] 条件{n}\n" for n in range(1, 7))
ORIGINAL_177 = "## 作業と受け入れ条件\n\n" + ITEMS
FIXED_177 = "## 受け入れ条件\n\n" + ITEMS


class CriteriaProblemTests(unittest.TestCase):
    def test_issue_177_heading_is_rejected_and_the_fixed_one_yields_six(self) -> None:
        self.assertIsNotNone(criteria_problem(ORIGINAL_177))
        self.assertIsNone(criteria_problem(FIXED_177))
        self.assertEqual(len(extract_issue_criteria(FIXED_177)), 6)

    def test_blank_sections_and_empty_checkboxes_are_rejected(self) -> None:
        for body in (
            "",
            "## やること\n- 直す\n",
            "## 受け入れ条件\n",
            "## 完了条件\n\n-\n",
            "## 受け入れ条件\n- [ ]\n- [x] \n* [ ]\n",
            "## 受け入れ条件\n<!-- - 雛形の例 -->\n",
            "## 完了条件\n" + "".join(f"- c{n}\n" for n in range(51)),
        ):
            with self.subTest(body=body):
                self.assertIsNotNone(criteria_problem(body))

    def test_both_headings_are_accepted(self) -> None:
        for heading in ("受け入れ条件", "完了条件"):
            self.assertIsNone(criteria_problem(f"## {heading}\n- a\n"))


def _results(*items: tuple[str, bool]) -> list[dict]:
    return [{"criterion": c, "confirmed": ok, "evidence": ""} for c, ok in items]


class PendingCriteriaTests(unittest.TestCase):
    def test_self_report_gates_until_a_checklist_replaces_it(self) -> None:
        results = _results(("a @team", False), ("b", True), ("（人が確認）c", False), ("(人が確認) d", False))
        report = _issue_criteria_section(results)
        self.assertEqual(count_pending_criteria(report), 1)
        checklist = render_pending_checklist(results)
        self.assertNotIn("@team", checklist)
        body = f"{report}\n\n{checklist}"
        self.assertEqual(count_pending_criteria(body), 1)
        self.assertEqual(count_pending_criteria(body.replace("[ ]", "[x]")), 0)
        self.assertEqual(count_pending_criteria(body.replace("\n", "\r\n")), 1)

    def test_checklist_covers_criteria_the_self_report_truncates(self) -> None:
        checklist = render_pending_checklist(_results(*((f"c{n}", False) for n in range(30))))
        self.assertEqual(count_pending_criteria(checklist), 30)

    def test_no_checklist_when_nothing_is_required_and_pending(self) -> None:
        self.assertEqual(render_pending_checklist(_results(("a", True), ("（人が確認）b", False))), "")
        self.assertEqual(count_pending_criteria("- [ ] 別の作業\n"), 0)

    def test_checklist_is_appended_to_the_pr_body(self) -> None:
        bodies: list[str] = []

        def gh(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"body": "Closes #7"}), "")
            bodies.append(Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(argv, 0, "", "")

        run_data = {"issue": {"criteria": _results(("a", False))}}
        with patch("garden.control.work.subprocess.run", side_effect=gh):
            self.assertIsNone(_append_pending_checklist(8, run_data, cwd=Path("."), gh_repo="o/r"))
        self.assertTrue(bodies[0].startswith("Closes #7\n\n"))
        self.assertEqual(count_pending_criteria(bodies[0]), 1)

    def _snapshot(self, body: str) -> PrSnapshot:
        return build_pr_snapshot(
            {
                "number": 8,
                "url": "https://github.com/example/app/pull/8",
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "headRefName": "f",
                "baseRefName": "main",
                "headRefOid": "a" * 40,
                "body": body,
            },
            review_threads=[],
        )

    def test_ready_is_withheld_until_the_box_is_checked(self) -> None:
        pending = f"{PR_SECTION_BEGIN}\n- [ ] a\n{PR_SECTION_END}\n"
        self.assertEqual(
            classify_pr_snapshot(self._snapshot(pending)),
            {"status": "criteria_pending", "reasons": ["unconfirmed_issue_criteria:1"]},
        )
        resolved = pending.replace("[ ]", "[x]")
        self.assertEqual(classify_pr_snapshot(self._snapshot(resolved))["status"], "merge_ready")

    def test_watch_explains_once_and_adds_no_label(self) -> None:
        snapshot = self._snapshot(f"{PR_SECTION_BEGIN}\n- [ ] a\n{PR_SECTION_END}\n")
        posted: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo")
            with (
                patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                patch("garden.control.pr_watch._resolve_origin_repo", return_value=(None, None)),
                patch("garden.control.pr_watch._fetch_pr_attached_labels", return_value=set()),
                patch(
                    "garden.control.pr_watch.fetch_github_issue_comments",
                    side_effect=lambda *a, **k: list(posted),
                ),
                patch(
                    "garden.control.pr_watch._post_pr_comment",
                    side_effect=lambda n, body, **k: posted.append(body) or "url",
                ),
                patch("garden.control.pr_watch._set_pr_managed_label") as set_label,
            ):
                first = watch_pr(repo, 8, poll_interval_sec=1, max_rounds=1)
                watch_pr(repo, 8, poll_interval_sec=1, max_rounds=1)
        self.assertEqual(first["status"], "criteria_pending")
        self.assertEqual(first["reasons"], ["unconfirmed_issue_criteria:1"])
        self.assertEqual(len(posted), 1)
        set_label.assert_not_called()


class WorkPreflightTests(unittest.TestCase):
    def _repo(self, base: Path) -> Path:
        agent = base / "agent.py"
        agent.write_text("raise SystemExit('agent must not start')\n", encoding="utf-8")
        repo, _ = _setup_repo_with_bare_origin(base, agent_script=agent)
        return repo

    def test_stops_before_running_label_and_comments_once(self) -> None:
        comments: list[str] = []
        issue = {"number": 177, "title": "t", "body": ORIGINAL_177, "repository": None}
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            with (
                patch("garden.control.work.fetch_github_issue", return_value=issue),
                patch(
                    "garden.control.work.apply_needs_human_label",
                    return_value={"added_labels": ["garden:needs-human"], "label_warning": None},
                ) as label,
                patch(
                    "garden.control.work.fetch_github_issue_comments",
                    side_effect=lambda *a, **k: list(comments),
                ),
                patch(
                    "garden.control.work._post_issue_note",
                    side_effect=lambda n, body, **k: comments.append(body),
                ),
                patch("garden.control.work.mark_github_running") as running,
                patch("garden.control.work.run_flow") as run,
            ):
                first = work_issue(repo, issue_number=177)
                work_issue(repo, issue_number=177)
        running.assert_not_called()
        run.assert_not_called()
        self.assertEqual(label.call_count, 2)
        self.assertEqual(len(comments), 1)
        self.assertIn("## 受け入れ条件", comments[0])
        self.assertEqual((first["verdict"], first["exit_code"]), ("NEEDS_HUMAN", 4))

    def test_fixed_body_proceeds_to_implementation(self) -> None:
        issue = {"number": 177, "title": "t", "body": FIXED_177, "repository": None}

        class Started(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(Path(tmp))
            with (
                patch("garden.control.work.fetch_github_issue", return_value=issue),
                patch("garden.control.work.mark_github_running") as running,
                patch("garden.control.work.clear_github_running"),
                patch("garden.control.work.run_flow", side_effect=Started),
            ):
                with self.assertRaises(Started):
                    work_issue(repo, issue_number=177)
        running.assert_called_once()


class RunPreflightTests(unittest.TestCase):
    def _run(self, *extra: str, body: str | None) -> tuple[int, str, str, bool]:
        marker = "import pathlib; pathlib.Path('src/app.txt').write_text('OK')"
        flows = (
            '\n[agents.a]\nadapter = "mock"\ntimeout_sec = 30\n'
            f"command = {json.dumps([sys.executable, '-c', marker])}\n"
            '\n[flows.impl]\nscope = "flow_checks"\n'
            '\n[[flows.impl.steps]]\nid = "a"\ntype = "agent"\nagent = "a"\npurpose = "implement"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo", extra_flows_toml=flows)
            args = ["run", "impl", "--target", str(repo), "--json", *extra]
            if body is not None:
                issue = Path(tmp) / "issue.json"
                issue.write_text(json.dumps({"number": 7, "title": "t", "body": body}))
                args += ["--issue-file", str(issue)]
            proc = run_cli(*args)
            return proc.returncode, proc.stdout, proc.stderr, (repo / ".garden" / "runs").exists()

    def test_run_with_an_unreadable_issue_starts_nothing(self) -> None:
        code, _, stderr, has_runs = self._run(body=ORIGINAL_177)
        self.assertEqual(code, 4, stderr)
        self.assertIn("受け入れ条件を読み取れない", stderr)
        self.assertFalse(has_runs)

    def test_run_without_an_issue_is_unchanged(self) -> None:
        _, stdout, stderr, _ = self._run(body=None)
        self.assertTrue(json.loads(stdout)["run"]["steps"], stderr)


if __name__ == "__main__":
    unittest.main()
