"""Improvement Issue creation from lesson candidates (`garden lesson issues`)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from garden.control.issues import sync_lesson_issues
from garden.core.feedback import add_intervention
from garden.core.lessons import (
    collect_lessons,
    lesson_issue_key,
    lesson_run_ids,
    lessons_dir,
    list_lessons,
    parse_lesson_issue_keys,
    promote_lesson,
)


class FakeGh:
    def __init__(self) -> None:
        self.issues: list[dict[str, str]] = []
        self.fail_list = False
        self.fail_edit = False
        self.fail_identity = False
        self.edits = 0

    def __call__(self, args, *, cwd, timeout):
        def done(out: str = "", code: int = 0):
            return subprocess.CompletedProcess(args, code, out, "boom" if code else "")

        if args[0] == "api":
            host_index = args.index("--hostname")
            assert args[host_index + 1] == "github.com"
            args = args[:host_index] + args[host_index + 2:]
        if args[:2] == ["api", "--paginate"]:
            if self.fail_list:
                return done(code=1)
            repo = args[2].split("/")[1:3]
            prefix = f"https://github.com/{'/'.join(repo)}/issues/"
            return done("".join(
                json.dumps(i) + "\n" for i in self.issues if i["html_url"].casefold().startswith(prefix.casefold())
            ))
        if args[:2] == ["api", "--method"]:
            method, endpoint = args[2:4]
            url = "https://github.com/" + endpoint.removeprefix("repos/")
            issue = next(i for i in self.issues if i["html_url"].casefold() == url.casefold())
            if method == "GET":
                return done(json.dumps(issue))
            if method == "PATCH":
                if self.fail_edit:
                    return done(code=1)
                issue["body"] = args[5].removeprefix("body=")
                self.edits += 1
                return done()
        if args[:2] == ["issue", "create"]:
            body = next(a for a in args if a.startswith("--body="))[len("--body=") :]
            repo = args[args.index("-R") + 1]
            assert repo.startswith("github.com/")
            url = f"https://{repo}/issues/{len(self.issues) + 1}"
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
        if args[:2] in (["api", "graphql"], ["api", "user"]):
            return done(code=1) if self.fail_identity else done("me\n")
        raise AssertionError(f"unexpected gh args: {args!r}")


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
        return sync_lesson_issues(self.root, repo=kwargs.pop("repo", "o/r"), gh_runner=self.gh, **kwargs)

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

    def test_later_sibling_marker_survives_recollection_with_different_runs(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        original_body = self.gh.issues[0]["body"]
        self._run_record("r2", "forbidden_path: a")
        expected_keys = {lesson_issue_key(rec) for rec in list_lessons(self.root)}

        self._sync()
        self.assertEqual(self.gh.issues[0]["body"], original_body)
        self._sync(create=True)
        self.assertEqual(parse_lesson_issue_keys(self.gh.issues[0]["body"]), expected_keys)
        updated_body = self.gh.issues[0]["body"]
        self.assertTrue(updated_body.startswith(original_body))
        sibling = next(rec for rec in list_lessons(self.root) if rec["source"] == "run_failure")
        self.assertIn(f"fingerprint: {sibling['signal_fingerprint']}", updated_body)
        self.assertIn(f"summary: {sibling['summary']}", updated_body)
        self.assertIn("sources: run:r1:", updated_body)
        self._sync(create=True)
        self.assertEqual(self.gh.edits, 1)

        self._run_record("r3", "forbidden_path: b")
        self._recollect_from_scratch()
        result = self._sync(create=True)
        self.assertEqual(len(self.gh.issues), 2)  # Only the new guard violation files an Issue.
        self.assertEqual(len(result["issues"][0]["lesson_ids"]), 1)
        self.assertEqual(len(result["existing"]), 2)

    def test_failed_marker_write_leaves_sibling_unlinked_for_retry(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        self._run_record("r2", "forbidden_path: a")
        self.gh.fail_edit = True

        with self.assertRaises(RuntimeError):
            self._sync(create=True)

        sibling = next(rec for rec in list_lessons(self.root) if rec["source"] != "guard_violation")
        self.assertNotIn("issue_url", sibling["promotion"])
        self.gh.fail_edit = False
        self._sync(create=True)
        self.assertEqual(self.gh.edits, 1)
        self.assertEqual(len(self.gh.issues), 1)

    def test_promotion_creates_issue_in_new_repository(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        original = self._sync(create=True)["issues"][0]["url"]
        lesson_id = list_lessons(self.root)[0]["lesson_id"]
        promote_lesson(self.root, lesson_id, target_layer="nursery")

        result = self._sync(repo="o/nursery", target_layer="nursery", create=True)
        new_url = result["issues"][0]["url"]
        self.assertIn("/o/nursery/issues/", new_url)
        self.assertEqual(self.gh.issues[0]["html_url"], original)
        repeated = self._sync(repo="o/nursery", target_layer="nursery", create=True)
        self.assertEqual(repeated["issues"], [])
        self.assertEqual(repeated["existing"][0]["url"], new_url)

    def test_retains_links_to_each_destination_when_remote_markers_are_removed(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        original = self._sync(create=True)["issues"][0]["url"]
        lesson_id = list_lessons(self.root)[0]["lesson_id"]
        promote_lesson(self.root, lesson_id, target_layer="nursery")
        new_url = self._sync(repo="o/nursery", target_layer="nursery", create=True)["issues"][0]["url"]
        self.assertEqual(
            list_lessons(self.root)[0]["promotion"]["issue_urls"],
            {"o/r": original, "o/nursery": new_url},
        )
        for issue in self.gh.issues:
            issue["body"] = "Edited by a maintainer."

        promote_lesson(self.root, lesson_id, target_layer="garden")
        result = self._sync(repo="O/R", create=True)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["existing"][0]["url"], original)
        self.assertEqual(len(self.gh.issues), 2)

    def test_identity_lookup_failure_allows_preview_but_blocks_writes(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        self._sync(create=True)
        self.gh.issues[0].update(author_association="NONE")
        self._recollect_from_scratch()
        self.gh.fail_identity = True
        self.assertEqual(len(self._sync()["issues"]), 1)
        with self.assertRaisesRegex(RuntimeError, "authenticated GitHub user or app"):
            self._sync(create=True)
        self.assertEqual(len(self.gh.issues), 1)
        self.gh.fail_identity = False
        self.assertEqual(len(self._sync(create=True)["existing"]), 1)

    def test_grouping_uses_all_intervention_run_ids_and_backfills_legacy_records(self) -> None:
        self._run_record("r1", "forbidden_path: a")
        feedback = {"category": "harness_bug", "summary": "Add harness coverage"}
        add_intervention(self.root, run_id="r1", **feedback)
        collect_lessons(self.root, repo_id="demo")
        self.assertEqual(len(self._sync()["issues"][0]["lesson_ids"]), 2)
        self._run_record("r2", "forbidden_path: b")
        add_intervention(self.root, run_id="r2", **feedback)
        collect_lessons(self.root, repo_id="demo")
        intervention = next(rec for rec in list_lessons(self.root) if rec["source"] == "intervention")
        self.assertEqual(lesson_run_ids(intervention), {"r1", "r2"})
        del intervention["intervention_run_ids"]
        lesson_path = lessons_dir(self.root) / f"{intervention['lesson_id']}.json"
        lesson_path.write_text(json.dumps(intervention), encoding="utf-8")
        self.assertEqual(lesson_run_ids(intervention), set())
        collect_lessons(self.root, repo_id="demo")
        backfilled = json.loads(lesson_path.read_text(encoding="utf-8"))
        self.assertEqual(lesson_run_ids(backfilled), {"r1", "r2"})
        self.assertEqual(backfilled["occurrences"], 2)
        self.assertEqual(sorted(len(row["lesson_ids"]) for row in self._sync()["issues"]), [1, 1, 2])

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
