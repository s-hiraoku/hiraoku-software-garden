"""Parallel work on one file next to an open worker PR (worker-schedule design §5.6, §7.7)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import unquote

from garden.control.pr_watch import build_pr_snapshot, watch_pr
from garden.control.schedule import (
    IssueRef,
    OpenPullRequest,
    ScheduleCandidate,
    ScheduleSettings,
    build_schedule,
)
from garden.control.schedule_analysis import (
    ANALYSIS_SCHEMA,
    FileChange,
    independence_reasons,
    parse_analysis,
)
from garden.control.schedule_inputs import (
    Hold,
    IssueScope,
    PlanInputs,
    ScheduleItem,
    check_regions,
    hold_parallel_pr,
    parallel_marker,
    plan_worker_run,
)
from tests.helpers import commit_all, init_target_repo

CODE = """\
import os

LIMIT = 3
CACHE = {}


def first(value):
    return value + 1


def second(value):
    return value + LIMIT


def caller():
    return first(1)


def remember(key):
    CACHE[key] = os.sep


def recall(key):
    return CACHE.get(key)
"""

GUIDE = """\
# Guide

intro

## Metrics

old

## Lessons

```sh
# not a heading
```

### Detail

text
"""


def reasons(path: str, head: str, units: list[str], *, base: str = CODE, uses=()) -> list[str]:
    return independence_reasons(
        planned_units={path: units},
        planned_texts={path: base},
        uses=uses,
        changes=[FileChange(path, base, head)],
    )


class IndependenceTests(unittest.TestCase):
    def test_different_functions_and_sections_are_independent(self) -> None:
        head = CODE.replace("value + 1", "value + 2")
        self.assertEqual(reasons("a.py", head, ["second"]), [])
        guide = GUIDE.replace("old", "new")
        self.assertEqual(reasons("g.md", guide, ["## Lessons"], base=GUIDE), [])

    def test_an_added_import_matters_only_to_code_that_uses_its_name(self) -> None:
        head = CODE.replace("import os\n", "import os\nimport sys\n")
        self.assertEqual(reasons("a.py", head, ["second"]), [])
        self.assertEqual(reasons("a.py", head, ["second"], uses=["sys"]), ["uses_changed:sys"])

    def test_same_place_interface_and_shared_state_wait(self) -> None:
        first = CODE.replace("value + 1", "value + 2")
        self.assertIn("same_unit:a.py::first", reasons("a.py", first, ["first"]))
        # `caller` calls what the PR changes, and the PR's change is called by the plan.
        self.assertEqual(reasons("a.py", first, ["caller"]), ["uses_changed:a.py::first"])
        caller = CODE.replace("return first(1)", "return first(2)")
        self.assertEqual(reasons("a.py", caller, ["first"]), ["used_by_pr:a.py::first"])
        remember = CODE.replace("os.sep", "os.linesep")
        self.assertEqual(reasons("a.py", remember, ["recall"]), ["shared_state:a.py::CACHE"])

    def test_anything_that_cannot_be_decided_waits(self) -> None:
        head = CODE.replace("value + 1", "value + 2")
        for label, got in {
            "no units": reasons("a.py", head, []),
            "unknown unit": reasons("a.py", head, ["missing"]),
            "syntax error": reasons("a.py", "def (", ["second"]),
            "module level": reasons("a.py", CODE + "\nprint(1)\n", ["second"]),
            "other type": reasons("a.toml", "b = 1", ["b"], base="a = 1"),
            "new section": reasons("g.md", GUIDE, ["New"], base=GUIDE),
            "parent section": reasons(
                "g.md", GUIDE.replace("\ntext", "\nchanged"), ["Lessons"], base=GUIDE
            ),
        }.items():
            with self.subTest(label):
                self.assertTrue(got)

    def test_interface_changed_in_another_file_of_the_pr(self) -> None:
        got = independence_reasons(
            planned_units={"a.py": ["second"]},
            planned_texts={"a.py": CODE},
            uses=["helper"],
            changes=[
                FileChange("a.py", CODE, CODE.replace("value + 1", "value + 2")),
                FileChange("b.py", "def helper():\n    pass\n", "def helper(x):\n    pass\n"),
            ],
        )
        self.assertEqual(got, ["uses_changed:helper"])


class AnalysisRegionTests(unittest.TestCase):
    def _parse(self, **entry) -> dict:
        payload = {"schema": ANALYSIS_SCHEMA, "issues": [{"number": 1, **entry}]}
        found = parse_analysis(json.dumps(payload), [1])
        assert found is not None
        return found[1]

    def test_regions_are_kept_only_for_listed_paths_and_whole_lists(self) -> None:
        got = self._parse(
            paths=["a.py"], regions={"a.py": ["f"], "other.py": ["g"]}, uses=["h"]
        )
        self.assertEqual((got["regions"], got["uses"]), ({"a.py": ["f"]}, ["h"]))
        self.assertNotIn("regions", self._parse(paths=["a.py"], regions={"a.py": ["f", 2]}))


class ScheduleTests(unittest.TestCase):
    def test_only_the_proven_pair_stops_waiting(self) -> None:
        candidate = ScheduleCandidate(IssueRef("g", 1), "2026-12-01", 2, paths=("a.py",))
        prs = [OpenPullRequest("g", n, ("a.py",), by_worker=True) for n in (7, 8)]
        plan = build_schedule(
            [candidate],
            open_prs=prs,
            settings=ScheduleSettings(),
            independent={(IssueRef("g", 1), 7)},
        )
        self.assertEqual(plan.waiting[0].reasons, ("waiting_merge:#8",))


class _Target:
    repo_id = "g"
    root = Path(".")
    repo_identity = "github.com/org/app"


class _GitHub:
    """Answers `gh api` for files at versions, open PRs, their files and comparisons."""

    def __init__(self) -> None:
        self.contents: dict[tuple[str, str], str] = {}
        self.prs: list[dict] = []
        self.files: dict[int, list[str]] = {}
        self.moved: list[str] = []

    def __call__(self, args, **_kwargs):
        path, _, query = args[1].removeprefix("repos/org/app/").partition("?")
        if path.startswith("contents/"):
            key = (unquote(path.removeprefix("contents/")), query.removeprefix("ref="))
            if key not in self.contents:
                return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 404")
            content = base64.b64encode(self.contents[key].encode()).decode()
            payload: object = {"encoding": "base64", "content": content}
        elif path.startswith("compare/"):
            payload = {
                "merge_base_commit": {"sha": "fork"},
                "files": [{"filename": name} for name in self.moved],
            }
        elif path == "pulls":
            payload = [self.prs]
        else:
            number = int(path.split("/")[1])
            payload = [[{"filename": name} for name in self.files[number]]]
        return subprocess.CompletedProcess(["gh"], 0, json.dumps(payload), "")


class CheckRegionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = _GitHub()
        self.gh.contents = {
            ("a.py", "fork"): CODE,
            ("a.py", "head"): CODE.replace("value + 1", "value + 2"),
            ("a.py", "planned"): CODE,
        }
        patcher = mock.patch("garden.control.schedule_inputs._run_gh", side_effect=self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _check(self, units: list[str]) -> dict:
        pr = OpenPullRequest("g", 7, ("a.py",), by_worker=True, head_sha="head", base_sha="main")
        return check_regions(
            _Target(), pr, paths=("a.py",), regions={"a.py": units}, uses=(), planned_sha="planned"
        )

    def test_record_keeps_the_versions_and_the_grounds(self) -> None:
        record = self._check(["second"])
        self.assertTrue(record["independent"])
        self.assertEqual(
            (record["head_sha"], record["merge_base_sha"], record["planned_sha"]),
            ("head", "fork", "planned"),
        )
        self.assertEqual(record["regions"], {"a.py": ["second"]})
        self.assertEqual(self._check(["first"])["reasons"][0], "same_unit:a.py::first")

    def test_plan_starts_the_issue_and_keeps_the_grounds(self) -> None:
        candidate = SimpleNamespace(number=1, created_at="", priority_rank=2, work_marker=None)
        pr = OpenPullRequest("g", 7, ("a.py",), by_worker=True, head_sha="head", base_sha="main")
        inputs = PlanInputs(
            (ScheduleItem(_Target(), candidate),), {IssueRef("g", 1): frozenset()}, {},
            frozenset(), (pr,),
        )
        for units, lanes, waiting in (("second", 1, 0), ("first", 0, 1)):
            scope = IssueScope(("a.py",), regions={"a.py": (units,)}, base_sha="planned")
            plan = plan_worker_run(
                inputs,
                settings=ScheduleSettings(),
                mode="on",
                now=0.0,
                scopes={IssueRef("g", 1): scope},
            )
            self.assertEqual((len(plan["lanes"]), len(plan["waiting"])), (lanes, waiting))
            self.assertEqual(plan["region_checks"][0]["head_sha"], "head")
            self.assertEqual(plan["region_checks"][0]["planned_sha"], "planned")

    def test_unreadable_version_waits(self) -> None:
        del self.gh.contents[("a.py", "head")]
        self.assertFalse(self._check(["second"])["independent"])


class HoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = _GitHub()
        self.gh.files = {9: ["a.py"], 7: ["a.py"]}
        self.comments: list[str] | None = [parallel_marker(3)]
        for patcher in (
            mock.patch("garden.control.schedule_inputs._run_gh", side_effect=self.gh),
            mock.patch(
                "garden.control.schedule_inputs._fetch_github_issue_comments_checked",
                side_effect=lambda *a, **k: self.comments,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _hold(self) -> Hold | None:
        return hold_parallel_pr(
            Path("."),
            repo_identity="github.com/org/app",
            gh_repo=None,
            pr_number=9,
            head_ref="garden/x",
            head_sha="head",
            base_ref="main",
            closes=(3,),
        )

    def _open(self, number: int) -> None:
        head = {"ref": "garden/y", "repo": {"full_name": "org/app"}, "sha": "s"}
        self.gh.prs = [{"number": number, "head": head, "base": {"sha": "b"}}]

    def test_waits_for_an_earlier_pr_then_takes_the_base_in(self) -> None:
        self._open(7)
        hold = self._hold()
        assert hold is not None
        self.assertFalse(hold.behind)
        self.assertEqual(hold.reasons, ("awaiting_prior_pr:#7", "shared_files:#7:a.py"))
        # Merged: its change is on the base branch and not yet in this PR.
        self.gh.prs, self.gh.moved = [], ["a.py"]
        self.assertEqual(self._hold(), Hold(True, ("base_changed_shared_files:a.py",)))
        self.gh.moved = []
        self.assertIsNone(self._hold())

    def test_unmarked_prs_are_left_alone_and_unreadable_ones_wait(self) -> None:
        self._open(7)
        self.comments = ["no marker"]
        self.assertIsNone(self._hold())
        self.comments = None
        self.assertEqual(self._hold(), Hold(False, ("parallel_check_unreadable",)))


class PrReadyGateTests(unittest.TestCase):
    def test_held_pr_gets_no_ready_label(self) -> None:
        snapshot = build_pr_snapshot(
            {
                "number": 9,
                "url": "https://github.com/org/app/pull/9",
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "headRefName": "garden/x",
                "body": "Closes #3\n",
            }
        )
        self.assertEqual(snapshot.closes, (3,))
        with tempfile.TemporaryDirectory() as tmp:
            root = init_target_repo(Path(tmp) / "app", remote="https://github.com/org/app.git")
            (root / "a").write_text("a", encoding="utf-8")
            commit_all(root, "init")
            with (
                mock.patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                mock.patch(
                    "garden.control.schedule_inputs.hold_parallel_pr",
                    return_value=Hold(False, ("awaiting_prior_pr:#7",)),
                ),
                mock.patch("garden.control.pr_watch._set_pr_managed_label") as label,
                mock.patch(
                    "garden.control.pr_watch._remove_stale_pr_ready_label",
                    return_value={"label_warning": None},
                ),
                mock.patch(
                    "garden.control.pr_watch.fetch_github_issue_comments", return_value=[]
                ),
                mock.patch("garden.control.pr_watch._post_pr_comment") as comment,
            ):
                result = watch_pr(root, 9)
        self.assertEqual(
            (result["status"], result["reasons"]), ("waiting", ["awaiting_prior_pr:#7"])
        )
        label.assert_not_called()
        self.assertIn("awaiting_prior_pr:#7", comment.call_args.args[1])


class MergedResultTests(unittest.TestCase):
    def test_independent_changes_merge_and_pass_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = init_target_repo(Path(tmp) / "app", remote="https://github.com/org/app.git")

            def git(*args: str) -> None:
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

            module = root / "a.py"
            module.write_text(CODE, encoding="utf-8")
            commit_all(root, "init")
            git("branch", "later")
            module.write_text(CODE.replace("value + 1", "value + 2"), encoding="utf-8")
            commit_all(root, "prior")
            git("checkout", "-q", "later")
            module.write_text(CODE.replace("value + LIMIT", "value * LIMIT"), encoding="utf-8")
            commit_all(root, "later")
            git("merge", "-q", "--no-edit", "-")
            check = "import a; assert (a.first(1), a.second(2)) == (3, 6)"
            subprocess.run([sys.executable, "-B", "-c", check], cwd=root, check=True)


if __name__ == "__main__":
    unittest.main()
