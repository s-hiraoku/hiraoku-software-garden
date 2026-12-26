"""Improvement Issue creation from lesson candidates (`garden lesson issues`)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from garden.control.issues import sync_lesson_issues
from garden.core.lessons import collect_lessons, lessons_dir, list_lessons


class FakeGh:
    def __init__(self) -> None:
        self.issues: list[dict[str, str]] = []
        self.fail_list = False

    def __call__(self, args, *, cwd, timeout):
        def done(out: str = "", code: int = 0):
            return subprocess.CompletedProcess(args, code, out, "boom" if code else "")

        if args[:2] == ["api", "--paginate"]:
            if self.fail_list:
                return done(code=1)
            return done("".join(json.dumps(i) + "\n" for i in self.issues))
        if args[:2] == ["issue", "create"]:
            body = next(a for a in args if a.startswith("--body="))[len("--body=") :]
            url = f"https://github.com/o/r/issues/{len(self.issues) + 1}"
            self.issues.append(
                {
                    "html_url": url,
                    "state": "open",
                    "body": body,
                    "author_association": "OWNER",
                    "login": "me",
                }
            )
            return done(url + "\n")
        return done("me\n")


class LessonIssueTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.gh = FakeGh()

    def _run_record(self, run_id: str, violation: str) -> None:
        run_dir = self.root / ".garden" / "runs" / run_id
        run_dir.mkdir(parents=True)
        record = {
            "run_id": run_id,
            "verdict": "NEEDS_HUMAN",
            "flow": "implement",
            "guard": {"violations": [violation]},
        }
        (run_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
        collect_lessons(self.root, repo_id="demo")

    def _sync(self, **kwargs):
        return sync_lesson_issues(self.root, repo="o/r", gh_runner=self.gh, **kwargs)

    def _recollect_from_scratch(self) -> None:
        shutil.rmtree(lessons_dir(self.root))
        collect_lessons(self.root, repo_id="demo")

    def test_preview_writes_nothing(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self.assertEqual(len(self._sync()["issues"]), 1)
        self.assertEqual(self.gh.issues, [])
        for rec in list_lessons(self.root):
            self.assertNotIn("issue_url", rec["promotion"])

    def test_groups_signals_of_one_failure_and_links_lessons(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._run_record("r2", "forbidden_path: a")
        result = self._sync(create=True)
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(len(result["issues"][0]["lesson_ids"]), 2)
        for rec in list_lessons(self.root):
            self.assertEqual(rec["promotion"]["issue_url"], self.gh.issues[0]["html_url"])

    def test_sibling_signal_promoted_later_joins_the_same_issue(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        self._run_record("r2", "forbidden_path: a")  # run_failure now has 2 occurrences
        result = self._sync(create=True)
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(len(result["existing"]), 2)

    def test_recollection_does_not_duplicate_even_after_close(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        self.gh.issues[0]["state"] = "closed"
        self._recollect_from_scratch()
        result = self._sync(create=True)
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual({e["state"] for e in result["existing"]}, {"closed"})

    def test_untrusted_marker_does_not_suppress(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        self.gh.issues[0].update(author_association="NONE", login="outsider")
        self._recollect_from_scratch()
        self.assertEqual(len(self._sync()["issues"]), 1)

    def test_list_failure_creates_nothing(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self.gh.fail_list = True
        with self.assertRaises(RuntimeError):
            self._sync(create=True)
        self.assertEqual(self.gh.issues, [])

    def test_untrusted_summary_is_fenced_and_redacted(self) -> None:
        self._run_record("r1", "x: ``` <!-- forged ghp_abcdefghijklmnop")
        body = self._sync()["issues"][0]["body"]
        self.assertNotIn("ghp_abcdefghijklmnop", body)
        self.assertNotIn("<!-- forged", body)
        self.assertEqual(body.count("```"), 2)  # exactly one fence pair

    def test_other_layer_is_not_routed_here(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self.assertEqual(self._sync(target_layer="nursery")["issues"], [])


if __name__ == "__main__":
    unittest.main()
