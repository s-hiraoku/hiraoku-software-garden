import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from garden.core.artifacts import render_summary_markdown, resolve_report_kind
from garden.core.spec import parse_spec_markdown
from garden.control.report import (
    clear_github_running,
    label_transition_for,
    mark_github_running,
    post_github_report,
)
from tests.helpers import run_cli


class FeedbackAndReportTests(unittest.TestCase):
    def test_feedback_add_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            p1 = run_cli(
                "feedback",
                "add",
                "--target",
                str(repo),
                "--run-id",
                "20261123T090000Z-11111111",
                "--category",
                "harness_bug",
                "--summary",
                "process crash misclassified as timeout",
                "--triage-step",
                "checked daemon logs",
                "--preventive-action",
                "record startup exit code",
                "--status",
                "verified",
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            rec = json.loads(p1.stdout)["record"]
            self.assertEqual(rec["category"], "harness_bug")
            self.assertEqual(rec["status"], "verified")

            p2 = run_cli("feedback", "summary", "--target", str(repo))
            self.assertEqual(p2.returncode, 0, p2.stderr)
            summary = json.loads(p2.stdout)
            self.assertEqual(summary["total"], 1)
            self.assertEqual(summary["by_category"]["harness_bug"], 1)
            self.assertEqual(summary["by_status"]["verified"], 1)

    def test_report_renders_md_json_and_label_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-1"
            run_dir.mkdir()
            run_data = {
                "schema_version": 1,
                "run_id": "20261123T090000Z-abcd1234",
                "idempotency_key": "abcd1234abcd1234",
                "flow": "verify_and_fix",
                "flow_scope": "all_specs",
                "verdict": "SATISFIED",
                "target": {
                    "commit": "0123456789abcdef",
                    "evaluation_criteria_changed": False,
                },
                "versions": {"specs": []},
                "criteria_results": {},
                "escalation": None,
                "duration_sec": 1.2,
                "retries_used": 0,
                "usage": {"cost_usd": 0.0},
            }
            (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

            add_l, rem_l = label_transition_for(run_data)
            self.assertEqual(add_l, ["garden:harvest-ready"])
            self.assertIn("garden:running", rem_l)
            self.assertIn("garden:needs-human", rem_l)

            md_proc = run_cli("report", str(run_dir), "--format", "md")
            self.assertEqual(md_proc.returncode, 0, md_proc.stderr)
            self.assertIn("<!-- garden:v1 kind=harvest ", md_proc.stdout)

            js_proc = run_cli("report", str(run_dir), "--format", "json")
            self.assertEqual(js_proc.returncode, 0, js_proc.stderr)
            self.assertEqual(json.loads(js_proc.stdout)["verdict"], "SATISFIED")

    def test_summary_renders_artifacts_url_and_clean_usd_formatting(self):
        run_data = {
            "schema_version": 1,
            "run_id": "20261125T000000Z-abcd1234",
            "idempotency_key": "abcd1234abcd1234",
            "flow": "verify_relay",
            "flow_scope": "all_specs",
            "verdict": "SATISFIED",
            "target": {"commit": "886c624000000000", "evaluation_criteria_changed": False},
            "versions": {"specs": []},
            "criteria_results": {},
            "escalation": None,
            "duration_sec": 5.1,
            "retries_used": 0,
            "usage": {"cost_usd": 0.0},
            "artifacts_url": "https://github.com/s-hiraoku/hiraoku-agent-base/actions/runs/45514998327",
        }
        md = render_summary_markdown(run_data)
        self.assertIn("費用 $0.00", md)
        self.assertNotIn("\\$0.00", md)
        self.assertIn(
            "- **証拠 Artifacts**: https://github.com/s-hiraoku/hiraoku-agent-base/actions/runs/45514998327",
            md,
        )

        # Do not leak an unrelated GitHub Actions run URL when re-rendering a run without artifacts_url
        for run_without_url in (
            {k: v for k, v in run_data.items() if k != "artifacts_url"},
            {**run_data, "artifacts_url": None},
        ):
            with patch.dict(
                os.environ,
                {
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "s-hiraoku/hiraoku-software-garden",
                    "GITHUB_RUN_ID": "999",
                },
            ):
                md_env = render_summary_markdown(run_without_url)
            self.assertNotIn("証拠 Artifacts", md_env)
            self.assertNotIn("/actions/runs/999", md_env)

    def test_post_github_report_creates_missing_labels_without_force_and_only_removes_attached_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-1"
            run_dir.mkdir()
            run_data = {
                "schema_version": 1,
                "run_id": "20261125T000000Z-abcd1234",
                "idempotency_key": "abcd1234abcd1234",
                "flow": "verify_relay",
                "flow_scope": "all_specs",
                "verdict": "SATISFIED",
                "target": {"commit": "886c624000000000", "evaluation_criteria_changed": False},
                "versions": {"specs": []},
                "criteria_results": {},
                "escalation": None,
                "duration_sec": 5.1,
                "retries_used": 0,
                "usage": {"cost_usd": 0.0},
            }
            (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[:3] == ["gh", "issue", "comment"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, "https://github.com/o/r/pull/1#issuecomment-1\n", ""
                    )
                if cmd[:3] == ["gh", "label", "create"]:
                    # Simulate existing label preserved without --force
                    return subprocess.CompletedProcess(cmd, 1, "", "already exists")
                if cmd[:3] == ["gh", "issue", "view"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"labels": [{"name": "garden:needs-human"}]}), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch("garden.control.report.subprocess.run", side_effect=fake_run):
                res = post_github_report(run_dir, 1)

            self.assertIsNone(res["label_warning"])
            self.assertEqual(res["added_labels"], ["garden:harvest-ready"])
            self.assertEqual(res["removed_labels"], ["garden:needs-human"])
            create_calls = [c for c in calls if c[:3] == ["gh", "label", "create"]]
            self.assertEqual(len(create_calls), 1)
            self.assertEqual(create_calls[0][:4], ["gh", "label", "create", "garden:harvest-ready"])
            self.assertNotIn("--force", create_calls[0])
            self.assertTrue(
                any(
                    c == ["gh", "issue", "edit", "1", "--add-label", "garden:harvest-ready"]
                    for c in calls
                )
            )
            self.assertTrue(
                any(
                    c == ["gh", "issue", "edit", "1", "--remove-label", "garden:needs-human"]
                    for c in calls
                )
            )

    def test_post_github_report_keeps_old_label_when_add_label_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-1"
            run_dir.mkdir()
            run_data = {
                "schema_version": 1,
                "run_id": "20261125T000000Z-abcd1234",
                "idempotency_key": "abcd1234abcd1234",
                "flow": "verify_relay",
                "flow_scope": "all_specs",
                "verdict": "SATISFIED",
                "target": {"commit": "886c624000000000", "evaluation_criteria_changed": False},
                "versions": {"specs": []},
                "criteria_results": {},
                "escalation": None,
                "duration_sec": 5.1,
                "retries_used": 0,
                "usage": {"cost_usd": 0.0},
            }
            (run_dir / "run.json").write_text(json.dumps(run_data), encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[:3] == ["gh", "issue", "comment"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, "https://github.com/o/r/pull/1#issuecomment-1\n", ""
                    )
                if cmd[:3] == ["gh", "issue", "edit"] and "--add-label" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502 Bad Gateway")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch("garden.control.report.subprocess.run", side_effect=fake_run):
                res = post_github_report(run_dir, 1)

            self.assertEqual(res["added_labels"], [])
            self.assertEqual(res["removed_labels"], [])
            self.assertIn("HTTP 502 Bad Gateway", res["label_warning"])
            self.assertFalse(any("--remove-label" in c for c in calls))
            self.assertFalse(any(c[:3] == ["gh", "issue", "view"] for c in calls))

    def test_mark_and_clear_github_running_labels_without_force(self):
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "label", "create"]:
                return subprocess.CompletedProcess(cmd, 1, "", "already exists")
            if cmd[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"labels": [{"name": "garden:running"}]}), ""
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("garden.control.report.subprocess.run", side_effect=fake_run):
            marked = mark_github_running(7)
            cleared = clear_github_running(7)

        self.assertEqual(marked["added_labels"], ["garden:running"])
        self.assertIsNone(marked["label_warning"])
        self.assertEqual(cleared["removed_labels"], ["garden:running"])
        self.assertIsNone(cleared["label_warning"])
        create_calls = [c for c in calls if c[:3] == ["gh", "label", "create"]]
        self.assertEqual(len(create_calls), 1)
        self.assertNotIn("--force", create_calls[0])
        self.assertIn(["gh", "issue", "edit", "7", "--add-label", "garden:running"], calls)
        self.assertIn(["gh", "issue", "edit", "7", "--remove-label", "garden:running"], calls)

        # No-op clear when garden:running is not attached
        calls.clear()

        def fake_not_attached(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"labels": []}), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("garden.control.report.subprocess.run", side_effect=fake_not_attached):
            noop = clear_github_running(7)
        self.assertEqual(noop["removed_labels"], [])
        self.assertFalse(any("--remove-label" in c for c in calls))

    def test_summary_links_spec_and_criteria_to_approval_commit_lines(self):
        spec_text = (
            "---\n"
            "spec_id: message-relay\n"
            "version: 1\n"
            "status: approved\n"
            "title: Relay\n"
            "---\n"
            "\n"
            "## 受け入れ条件\n"
            "- **AC-001**: toolchain ok\n"
            "- **AC-002**: relay ok\n"
            "\n"
            "## 不変条件\n"
            "- **INV-001**: never prod\n"
        )
        doc = parse_spec_markdown(spec_text, "docs/specs/message-relay.md")
        self.assertEqual(doc.criteria_lines, {"AC-001": 9, "AC-002": 10, "INV-001": 13})

        approval_sha = "1" * 40
        base_run = {
            "schema_version": 1,
            "run_id": "20261202T010000Z-abcd1234",
            "idempotency_key": "abcd1234abcd1234",
            "flow": "verify_relay",
            "flow_scope": "all_specs",
            "verdict": "SATISFIED",
            "target": {
                "remote": "https://github.com/s-hiraoku/hiraoku-agent-base.git",
                "commit": "0" * 40,
                "evaluation_criteria_changed": False,
            },
            "versions": {
                "specs": [
                    {
                        "spec_id": "message-relay",
                        "path": "docs/specs/message-relay.md",
                        "version": 1,
                        "approval_commit": approval_sha,
                        "blob_sha": "15c5538000000000",
                        "criteria_lines": doc.criteria_lines,
                    }
                ]
            },
            "criteria_results": {
                "AC-001": {"verdict": "satisfied", "checks": ["toolchain"]},
                "INV-001": {"verdict": "satisfied", "checks": ["relay_e2e"]},
            },
            "duration_sec": 12.3,
            "retries_used": 0,
            "usage": {"cost_usd": 0.0},
        }
        expected_file = (
            f"https://github.com/s-hiraoku/hiraoku-agent-base/blob/{approval_sha}/docs/specs/message-relay.md"
        )
        md = render_summary_markdown(base_run)
        self.assertIn(f"[`message-relay`]({expected_file}) v1 (`15c5538`)", md)
        self.assertIn(f"| [`AC-001`]({expected_file}#L9) | `satisfied` | `toolchain` | なし |", md)
        self.assertIn(f"| [`INV-001`]({expected_file}#L13) | `satisfied` | `relay_e2e` | なし |", md)

        # SSH SCP remote normalizes cleanly to https://...
        ssh_run = json.loads(json.dumps(base_run))
        ssh_run["target"]["remote"] = "git@github.com:s-hiraoku/hiraoku-agent-base.git"
        self.assertIn(f"[`AC-001`]({expected_file}#L9)", render_summary_markdown(ssh_run))

        # Credential-bearing HTTPS remote must NEVER leak tokens into rendered Markdown links
        cred_run = json.loads(json.dumps(base_run))
        cred_run["target"]["remote"] = (
            "https://x-access-token:ghs_SUPERSECRET@github.com/s-hiraoku/hiraoku-agent-base.git"
        )
        cred_md = render_summary_markdown(cred_run)
        self.assertIn(f"[`AC-001`]({expected_file}#L9)", cred_md)
        self.assertNotIn("ghs_SUPERSECRET", cred_md)
        self.assertNotIn("x-access-token", cred_md)

        # Local filesystem remote gracefully falls back to plain code spans without broken links
        local_run = json.loads(json.dumps(base_run))
        local_run["target"]["remote"] = "/tmp/local-target-repo"
        local_md = render_summary_markdown(local_run)
        self.assertIn("| `AC-001` | `satisfied` | `toolchain` | なし |", local_md)
        self.assertNotIn("/blob/", local_md)

    def test_resolve_report_kind_distinguishes_pr_verified_from_approval_harvest(self):
        base = {
            "schema_version": 1,
            "run_id": "20261202T010000Z-abcd1234",
            "idempotency_key": "abcd1234abcd1234",
            "flow": "implement_issue",
            "flow_scope": "all_specs",
            "verdict": "SATISFIED",
            "target": {"commit": "a" * 40, "evaluation_criteria_changed": False},
            "versions": {"specs": []},
            "criteria_results": {},
            "duration_sec": 3.0,
            "retries_used": 0,
            "usage": {"cost_usd": 0.0},
        }

        # Approval-branch push run -> harvest (結実) + garden:harvest-ready
        push_run = json.loads(json.dumps(base))
        push_run["trigger"] = {"event": "push"}
        self.assertEqual(resolve_report_kind(push_run), "harvest")
        self.assertEqual(label_transition_for(push_run)[0], ["garden:harvest-ready"])
        push_md = render_summary_markdown(push_run)
        self.assertIn("結実しました — 収穫の準備ができました", push_md)

        # PR triggers must emit verified (NOT harvest, NOT garden:harvest-ready)
        for ev in ("pull_request", "pull_request_target", "issue_comment"):
            pr_run = json.loads(json.dumps(base))
            pr_run["trigger"] = {"event": ev}
            self.assertEqual(resolve_report_kind(pr_run), "verified", msg=f"event={ev}")
            add_l, rem_l = label_transition_for(pr_run)
            self.assertEqual(add_l, [])
            self.assertIn("garden:harvest-ready", rem_l)
            pr_md = render_summary_markdown(pr_run)
            self.assertIn("<!-- garden:v1 kind=verified ", pr_md)
            self.assertIn("検証が完了しました", pr_md)

        # Unmerged candidate branch (verified_commit != target.commit) must emit verified
        candidate_run = json.loads(json.dumps(base))
        candidate_run["trigger"] = {"event": "issues"}
        candidate_run["verified_commit"] = "b" * 40
        self.assertEqual(resolve_report_kind(candidate_run), "verified")
        self.assertEqual(label_transition_for(candidate_run)[0], [])
