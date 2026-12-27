"""`[pr_watch] require_review` and what a waiting PR keeps or loses (`gh` is faked)."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.core.definition import DefinitionError, load_definition_bytes
from garden.control.pr_watch import watch_pr
from tests.helpers import commit_all, git
from tests.test_engine import _build_fixture_repo


BOT = {"login": "coderabbitai", "__typename": "Bot"}
AUTHOR = {"login": "garden-bot", "__typename": "User"}
SKIPPED = (
    "<!-- This is an auto-generated comment: skip review by coderabbit.ai -->\n"
    "This repository does not receive automatic reviews"
)
COVERAGE = '<!-- final_review_risk_coverage:{"coveredCommitId":"%s","kind":"reviewed"} -->'
NO_FINDINGS = "No actionable comments were generated in the recent review. 🎉"


def _check(name, conclusion):
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": "CI",
        "status": "COMPLETED",
        "conclusion": conclusion,
        "startedAt": "2026-12-22T10:00:00Z",
        "detailsUrl": "",
    }


def _item(author, body="", *, association="NONE", state="COMMENTED"):
    return {"author": author, "body": body, "authorAssociation": association, "state": state}


class RequireReviewTests(unittest.TestCase):
    def _watch(self, *, config="", local_config="", labels=None, threads=(), **pr_fields):
        """Run one `watch_pr --once` pass; `labels` is updated like GitHub would."""
        labels = set() if labels is None else labels
        reviews = pr_fields.pop("reviews", [])
        comments = pr_fields.pop("comments", [])
        pr = {
            "number": 7,
            "url": "https://github.com/o/r/pull/7",
            "author": {"login": "garden-bot", "is_bot": False},
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "headRefName": "feature/x",
            "baseRefName": "main",
            "headRefOid": "a" * 40,
            "statusCheckRollup": [_check("test", "SUCCESS")],
            "comments": [],
            "commits": [],
        } | pr_fields

        def connection(nodes):
            return {"pageInfo": {"hasNextPage": False}, "nodes": list(nodes)}

        graphql = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": connection(threads),
                        "comments": connection(comments),
                        "reviews": connection(reviews),
                    }
                }
            }
        }

        def fake_gh(args, *, cwd, gh_repo=None, timeout=30):
            out = ""
            if args[:2] == ["pr", "view"]:
                out = json.dumps(pr)
            elif args[:2] == ["api", "graphql"]:
                out = json.dumps(graphql)
            elif args[0] == "api":
                out = "read"  # collaborator permission
            elif args[:2] == ["issue", "view"]:
                out = json.dumps({"labels": [{"name": name} for name in labels]})
            elif args[:2] == ["issue", "edit"]:
                for flag, value in zip(args, args[1:]):
                    if flag == "--add-label":
                        labels.add(value)
                    elif flag == "--remove-label":
                        labels.discard(value)
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "repo")
            git(repo, "remote", "set-url", "origin", "https://github.com/o/r.git")
            definition = repo / ".garden" / "garden.toml"
            base = definition.read_text()
            definition.write_text(base + config)
            if config:
                commit_all(repo)
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            if local_config:
                definition.write_text(base + local_config)
                commit_all(repo)
            with (
                patch("garden.control.pr_watch._run_gh", side_effect=fake_gh),
                patch(
                    "garden.control.pr_watch._run_pr_fix_round",
                    return_value={"outcome": "waiting", "cost_usd": 0.0},
                ) as fix_round,
            ):
                result = watch_pr(repo, 7, once=True, claim_trusted_bots=frozenset({"garden-bot"}))
        self.fix_rounds = fix_round.call_count
        self.labels = labels
        self.label_warning = result.get("label_warning")
        return result["status"], result["reasons"]

    def _watch_required(self, **kwargs):
        return self._watch(config="\n[pr_watch]\nrequire_review = true\n", **kwargs)

    def assert_waits(self, outcome):
        self.assertEqual(outcome, ("waiting", ["awaiting_review"]))
        self.assertEqual((self.fix_rounds, self.labels), (0, {"garden:review-pending"}))

    def test_disabled_by_default(self):
        self.assertEqual(self._watch(), ("merge_ready", []))
        self.assertEqual(self.labels, {"garden:pr-ready"})

    def test_waits_without_agent_or_label_until_reviewed(self):
        self.assert_waits(self._watch_required())
        self.assert_waits(self._watch_required(comments=[_item(BOT, SKIPPED)]))
        self.assert_waits(self._watch_required(reviewDecision="REVIEW_REQUIRED"))

    def test_a_failed_progress_label_is_reported(self):
        with patch("garden.control.pr_watch._show_pr_progress", return_value="HTTP 502"):
            self._watch_required()
        self.assertEqual(self.label_warning, "HTTP 502")

    def test_broken_ci_is_fixed_before_the_review(self):
        self._watch_required(statusCheckRollup=[_check("test", "FAILURE")])
        self.assertEqual((self.fix_rounds, self.labels), (1, set()))

    def test_first_review_in_progress_drops_pr_ready(self):
        body = "<!-- This is an auto-generated comment: review in progress by coderabbit.ai -->"
        labels = {"garden:pr-ready"}
        outcome = self._watch_required(labels=labels, comments=[_item(BOT, body)])
        self.assertEqual(outcome, ("waiting", ["review_in_progress", "awaiting_review"]))
        self.assertEqual(labels, {"garden:review-pending"})

    def test_only_trusted_reviewers_other_than_the_author_count(self):
        stranger = {"login": "someone", "__typename": "User"}
        impostor = {"login": "coderabbitai", "__typename": "User"}
        owner = {"login": "o", "__typename": "User"}
        self.assert_waits(
            self._watch_required(
                reviews=[
                    _item(AUTHOR, "done", association="OWNER"),
                    _item(stranger, "LGTM", state="APPROVED"),
                    _item(owner, "<!-- garden:v1 kind=x -->", association="OWNER"),
                ],
                comments=[
                    _item(AUTHOR, NO_FINDINGS, association="OWNER"),
                    _item(owner, NO_FINDINGS, association="OWNER"),
                    _item(impostor, NO_FINDINGS),
                ],
            )
        )
        for reviewer, association in ((BOT, "NONE"), (owner, "OWNER")):
            outcome = self._watch_required(reviews=[_item(reviewer, association=association)])
            self.assertEqual(outcome, ("merge_ready", []))

    def test_summary_comment_without_findings_counts_as_a_review(self):
        for body in (NO_FINDINGS, COVERAGE % ("a" * 40)):
            outcome = self._watch_required(comments=[_item(BOT, body)])
            self.assertEqual(outcome, ("merge_ready", []))

    def test_push_after_the_review_does_not_wait_for_another(self):
        body = SKIPPED + COVERAGE % ("b" * 40)
        outcome = self._watch_required(comments=[_item(BOT, body)])
        self.assertEqual(outcome, ("merge_ready", []))

    def test_setting_is_read_from_the_approved_definition(self):
        outcome = self._watch(local_config="\n[pr_watch]\nrequire_review = true\n")
        self.assertEqual(outcome, ("merge_ready", []))

    def test_invalid_setting_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = (_build_fixture_repo(Path(tmp) / "r") / ".garden/garden.toml").read_text()
        self.assertFalse(load_definition_bytes(base.encode()).pr_watch.require_review)
        for table in ('require_review = "yes"', "require_reviews = true"):
            with self.assertRaises(DefinitionError):
                load_definition_bytes(f"{base}\n[pr_watch]\n{table}\n".encode())

    def test_cancelled_names_stay_in_every_other_result(self):
        cancelled = [_check("lint", "SUCCESS"), _check("test", "CANCELLED")]
        name = "cancelled_checks:test"
        for decision, reason in (
            ("REVIEW_REQUIRED", "review_required"),
            ("CHANGES_REQUESTED", "review_changes_requested"),
        ):
            outcome = self._watch(statusCheckRollup=cancelled, reviewDecision=decision)
            self.assertEqual(outcome, ("needs_human", [reason, name]))
        _, reasons = self._watch(statusCheckRollup=cancelled, mergeable="CONFLICTING")
        self.assertEqual(self.fix_rounds, 1)
        self.assertIn(name, reasons)
        with patch(
            "garden.control.pr_watch._fetch_review_threads_graphql", return_value=([], False, "down")
        ):
            outcome = self._watch(statusCheckRollup=cancelled)
        self.assertEqual(outcome, ("inconclusive", ["review_threads_incomplete", name]))
        outcome = self._watch_required(statusCheckRollup=cancelled)
        self.assertEqual(outcome, ("waiting", ["awaiting_review", name]))

    def test_pr_ready_is_removed_while_waiting_and_comes_back(self):
        labels = {"garden:pr-ready", "bug"}
        self._watch(labels=labels, statusCheckRollup=[_check("test", "CANCELLED")])
        self.assertEqual(labels, {"garden:ci-pending", "bug"})
        self._watch(labels=labels)
        self.assertEqual(labels, {"garden:pr-ready", "bug"})
        self._watch_required(labels=labels)
        self.assertEqual(labels, {"garden:review-pending", "bug"})

    def test_running_checks_keep_pr_ready(self):
        running = _check("test", "") | {"status": "IN_PROGRESS"}
        status, _ = self._watch(labels={"garden:pr-ready"}, statusCheckRollup=[running])
        self.assertEqual((status, self.labels), ("waiting", {"garden:pr-ready"}))


if __name__ == "__main__":
    unittest.main()
