"""Parallel work on one file next to an open worker PR (worker-schedule design §5.6, §7.7)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import unquote

from garden.control.change_regions import independence_reasons
from garden.control.pr_watch import build_pr_snapshot, watch_pr
from garden.control.schedule import IssueRef, OpenPullRequest, ScheduleSettings
from garden.control.schedule_analysis import ANALYSIS_SCHEMA, parse_analysis
from garden.control.schedule_inputs import (
    IssueScope,
    PlanInputs,
    ScheduleItem,
    check_regions,
    parallel_hold,
    plan_worker_run,
)
from garden.control.worker import _stale_pr_ready_reasons
from garden.core.git_utils import GitError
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

````md
```
## Example
```
````
"""


FIRST = CODE.replace("value + 1", "value + 2")


def reasons(path: str, head: str, units: list[str], *, base: str = CODE, uses=(), also=None):
    """`also` holds further files: what the plan edits in them, and the PR's text before and after."""
    planned = {path: (base, units)}
    changes = {path: (base, head)}
    for name, (text, own, change) in (also or {}).items():
        if own is not None:
            planned[name] = (text, own)
        if change is not None:
            changes[name] = (text, change)
    return independence_reasons(planned=planned, uses=uses, changes=changes)


class IndependenceTests(unittest.TestCase):
    def test_different_functions_and_sections_are_independent(self) -> None:
        self.assertEqual(reasons("a.py", FIRST, ["second", "added"]), [])
        guide = GUIDE.replace("old", "new")
        self.assertEqual(reasons("g.md", guide, ["## Lessons"], base=GUIDE), [])

    def test_an_added_import_matters_only_to_code_that_uses_its_name(self) -> None:
        head = CODE.replace("import os\n", "import os\nimport sys\n")
        self.assertEqual(reasons("a.py", head, ["second"]), [])
        self.assertEqual(reasons("a.py", head, ["second"], uses=["sys"]), ["uses_changed:a.py::sys"])
        # The same import in another file changes nothing here.
        also = {"b.py": ("", None, "import os\n")}
        self.assertEqual(reasons("a.py", FIRST, ["remember"], also=also), [])

    def test_same_place_interface_and_shared_state_wait(self) -> None:
        self.assertIn("same_unit:first", reasons("a.py", FIRST, ["first"]))
        self.assertEqual(reasons("a.py", FIRST, ["caller"]), ["uses_changed:first"])
        caller = CODE.replace("return first(1)", "return first(2)")
        self.assertEqual(reasons("a.py", caller, ["first"]), ["used_by_pr:first"])
        remember = CODE.replace("os.sep", "os.linesep")
        self.assertEqual(reasons("a.py", remember, ["recall"]), ["shared_state:CACHE"])

    def test_anything_that_cannot_be_decided_waits(self) -> None:
        lessons = GUIDE.replace("## Example", "## Changed")
        for label, got in {
            "syntax error": reasons("a.py", "def (", ["second"]),
            "redefined": reasons("a.py", CODE + "\ndef first():\n    pass\n", ["second"]),
            "star import": reasons("a.py", "from b import *\n" + CODE, ["second"]),
            "module level": reasons("a.py", CODE + "\nprint(1)\n", ["second"]),
            "new file": independence_reasons(
                planned={"a.py": (None, ["f"])}, uses=(), changes={"a.py": (None, CODE)}
            ),
            "new section": reasons("g.md", GUIDE, ["New"], base=GUIDE),
            "parent section, inside a longer fence": reasons(
                "g.md", lessons, ["Lessons"], base=GUIDE
            ),
        }.items():
            with self.subTest(label):
                self.assertTrue(got)

    def test_interfaces_are_compared_across_files(self) -> None:
        helper = "def helper():\n    pass\n"
        changed = helper.replace("()", "(x)")
        guide = GUIDE.replace("old", "new")
        # The PR changes what the plan relies on, also when only Markdown is shared.
        for path, head, base, unit in (
            ("a.py", FIRST, CODE, "second"),
            ("g.md", guide, GUIDE, "Lessons"),
        ):
            got = reasons(
                path, head, [unit], base=base, uses=["helper"], also={"b.py": (helper, None, changed)}
            )
            self.assertEqual(got, ["uses_changed:helper"])
        # The plan changes what the PR calls, in a file that only one of them edits.
        caller = "from b import helper\n\n\ndef run():\n    return helper()\n"
        also = {
            "b.py": (helper, ["helper"], None),
            "c.py": (caller, None, caller.replace("helper()", "helper() or 1")),
        }
        self.assertEqual(reasons("a.py", FIRST, ["second"], also=also), ["used_by_pr:helper"])

    def test_module_code_that_is_not_split_counts(self) -> None:
        # State bound by unpacking or under a condition is shared state all the same.
        for line in ("CACHE, OTHER = {}, {}", "if LIMIT:\n    CACHE = {}"):
            base = CODE.replace("CACHE = {}", line)
            head = base.replace("os.sep", "os.linesep")
            self.assertEqual(reasons("a.py", head, ["recall"], base=base), ["shared_state:CACHE"])
        # A conditional definition may be what the plan uses; a file the PR adds is used by nobody.
        old, new = ("if 1:\n    def helper():\n        return %d\n" % n for n in (1, 2))
        for text, expected in ((old, ["module_level_changed:b.py"]), (None, [])):
            also = {"b.py": (text, None, new)}
            self.assertEqual(reasons("a.py", FIRST, ["second"], also=also), expected)

    def test_a_replaced_import_is_an_interface_of_its_module(self) -> None:
        also = {"b.py": ("from old import helper\n", None, "from new import helper\n")}
        got = reasons("a.py", FIRST, ["second"], uses=["helper"], also=also)
        self.assertEqual(got, ["uses_changed:helper"])

    def test_an_import_alias_stands_for_the_original_name(self) -> None:
        base = "from b import helper as h\n\n\ndef one():\n    return h()\n\n\ndef two():\n    pass\n"
        also = {"b.py": ("def helper():\n    pass\n", None, "def helper(x):\n    pass\n")}
        head = base.replace("pass", "return 2")
        self.assertEqual(reasons("a.py", head, ["one"], base=base, also=also), ["uses_changed:helper"])
        self.assertEqual(
            reasons("a.py", head, ["new"], base=base, uses=["h"], also=also), ["uses_changed:helper"]
        )


class AnalysisRegionTests(unittest.TestCase):
    def _parse(self, **entry) -> dict:
        payload = {"schema": ANALYSIS_SCHEMA, "issues": [{"number": 1, "paths": ["a.py"], **entry}]}
        found = parse_analysis(json.dumps(payload), [1])
        assert found is not None
        return found[1]

    def test_only_complete_answers_are_kept(self) -> None:
        got = self._parse(regions={"a.py": ["f"], "other.py": ["g"]}, uses=["h"])
        self.assertEqual((got["regions"], got["uses"]), ({"a.py": ["f"]}, ["h"]))
        self.assertEqual(self._parse(regions={"a.py": ["f", 2]}, uses=[])["regions"], {})
        self.assertNotIn("regions", self._parse(regions={"a.py": ["f"]}, uses=["h", 7]))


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
                "base_commit": {"sha": "main"},
                "merge_base_commit": {"sha": "fork"},
                "files": [
                    {"filename": "renamed.py", "previous_filename": name} for name in self.moved
                ],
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
            ("a.py", "head"): FIRST,
            ("a.py", "main"): CODE,
            ("b.py", "main"): "def helper():\n    pass\n",
        }
        self.pr = OpenPullRequest(
            "g", 7, ("a.py",), by_worker=True, head_sha="head", base_ref="main"
        )
        patcher = mock.patch("garden.control.schedule_inputs._run_gh", side_effect=self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _reasons(self, regions: dict, *paths: str) -> list[str]:
        scope = IssueScope(("a.py", *paths), regions=regions)
        (check,) = check_regions(_Target(), (self.pr,), scope, ())
        return check["reasons"]

    def test_plan_starts_the_issue_and_keeps_the_grounds(self) -> None:
        candidate = SimpleNamespace(number=1, created_at="", priority_rank=2, work_marker=None)
        ref = IssueRef("g", 1)
        inputs = PlanInputs(
            (ScheduleItem(_Target(), candidate),), {ref: frozenset()}, {}, frozenset(), (self.pr,)
        )
        for unit, waiting, why in (("second", [], []), ("first", ["waiting_merge:#7"], None)):
            plan = plan_worker_run(
                inputs,
                settings=ScheduleSettings(),
                mode="on",
                now=0.0,
                scopes={ref: IssueScope(("a.py",), regions={"a.py": (unit,)})},
            )
            self.assertEqual([r for w in plan["waiting"] for r in w["reasons"]], waiting)
            (check,) = plan["region_checks"]
            versions = (check["head_sha"], check["base_sha"], check["merge_base_sha"])
            self.assertEqual(versions, ("head", "main", "fork"))
            if why is not None:
                self.assertEqual(check["reasons"], why)

    def test_unknown_or_unreadable_parts_wait(self) -> None:
        known = {"a.py": ["second"]}
        self.assertEqual(self._reasons(known, "new.py"), [])
        self.assertEqual(self._reasons({}), ["regions_unknown:a.py"])
        # An existing file that only the Issue edits, and a directory, may hide an interface.
        self.assertEqual(self._reasons(known, "b.py"), ["regions_unknown:b.py"])
        self.assertEqual(self._reasons(known, "src/"), ["regions_unknown:src/"])
        # The present text counts, not the one the estimate was made from.
        self.gh.contents["a.py", "main"] = CODE.replace("value + LIMIT", "first(value)")
        self.assertEqual(self._reasons(known), ["uses_changed:first"])
        del self.gh.contents["a.py", "head"]
        self.assertTrue(self._reasons(known))


class HoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = _GitHub()
        self.gh.files = {9: ["a.py", "generated.json"], 7: ["a.py", "generated.json"]}
        self._open(7)
        patcher = mock.patch("garden.control.schedule_inputs._run_gh", side_effect=self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _open(self, *numbers: int) -> None:
        head = {"ref": "garden/y", "repo": {"full_name": "org/app"}, "sha": "s"}
        self.gh.prs = [{"number": n, "head": head, "base": {"ref": "main"}} for n in numbers]

    def _hold(self) -> dict | None:
        return parallel_hold(
            _Target(), pr_number=9, head_sha="head", base_ref="main", ignore=("generated.json",)
        )

    def test_waits_for_an_earlier_pr_then_takes_the_base_in(self) -> None:
        self.assertEqual(
            self._hold(), {"status": "waiting", "reasons": ["awaiting_prior_pr:#7:a.py"]}
        )
        # Merged: its change is on the base branch and not yet in this PR.
        self._open()
        self.gh.moved = ["a.py"]
        self.assertEqual(
            self._hold(), {"status": "needs_fix", "reasons": ["base_changed_files:a.py"]}
        )
        self.gh.moved = ["other.py", "generated.json"]
        self.assertIsNone(self._hold())

    def test_later_prs_and_ignored_files_do_not_hold(self) -> None:
        self.gh.files[7] = ["generated.json"]
        self._open(7, 9, 12)
        self.gh.files[12] = ["a.py"]
        self.assertIsNone(self._hold())


class PrReadyGateTests(unittest.TestCase):
    def _watch(self, hold: dict, *, head: str = "garden/x", state: str = "CLEAN", **options) -> tuple[dict, mock.Mock]:
        snapshot = build_pr_snapshot(
            {
                "number": 9,
                "url": "https://github.com/org/app/pull/9",
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": state,
                "headRefName": head,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = init_target_repo(Path(tmp) / "app", remote="https://github.com/org/app.git")
            (root / "a").write_text("a", encoding="utf-8")
            commit_all(root, "init")
            with (
                mock.patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                mock.patch("garden.control.schedule_inputs.parallel_hold", return_value=hold),
                mock.patch(
                    "garden.control.pr_watch._set_pr_managed_label", return_value={}
                ) as label,
                mock.patch(
                    "garden.control.pr_watch._fetch_pr_attached_labels",
                    return_value={"garden:pr-ready"},
                ),
                mock.patch(
                    "garden.control.pr_watch._run_gh",
                    return_value=subprocess.CompletedProcess(["gh"], 0, "", ""),
                ),
            ):
                return watch_pr(root, 9, **options), label

    def test_held_pr_loses_the_ready_label_and_never_needs_a_person(self) -> None:
        hold = {"status": "waiting", "reasons": ["awaiting_prior_pr:#7:a.py"]}
        result, label = self._watch(hold, poll_interval_sec=1, max_wait_sec=1)
        self.assertEqual((result["status"], result["reasons"]), ("waiting", hold["reasons"]))
        self.assertEqual(result["labels"]["removed_labels"], ["garden:pr-ready"])
        label.assert_not_called()
        self.assertEqual(self._watch(hold, head="feature/x")[0]["status"], "merge_ready")

    def test_the_ready_label_goes_before_the_base_is_taken_in(self) -> None:
        hold = {"status": "needs_fix", "reasons": ["base_changed_files:a.py"]}
        with (
            mock.patch("garden.control.pr_watch._run_pr_fix_round", side_effect=GitError("stop")),
            mock.patch("garden.control.pr_watch._remove_stale_pr_ready_label") as remove,
            self.assertRaises(GitError),
        ):
            self._watch(hold)
        self.assertEqual(remove.call_args.args, (9, hold["reasons"]))

    def test_a_ready_pr_is_taken_up_again(self) -> None:
        for status, reason, state in (
            ("waiting", "awaiting_prior_pr:#7:a.py", "CLEAN"),
            ("needs_fix", "base_changed_files:a.py", "CLEAN"),
            ("needs_fix", "base_changed_files:a.py", "BEHIND"),
        ):
            result, _ = self._watch(
                {"status": status, "reasons": [reason]}, state=state, dry_run=True
            )
            self.assertEqual(result["status"], status)
            self.assertEqual(_stale_pr_ready_reasons(result), [reason])


if __name__ == "__main__":
    unittest.main()
