"""Tests for MVP-8 Step 1: per-spec `spec_results` and `tracking_issue` harvest notifications (§6.5)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.artifacts import (
    render_spec_harvest_markdown,
    resolve_spec_harvest_decisions,
)
from garden.engine import run_flow
from garden.report import (
    find_spec_harvest_marker,
    notify_tracking_issues,
)
from garden.spec import SpecError, parse_spec_markdown
from tests.helpers import PSTACK_SHA, commit_all, init_target_repo, run_cli


def _make_multi_spec_repo(
    base: Path, *, check_b_passes: bool = True
) -> Path:
    repo = init_target_repo(base / "multi-spec-app", remote="https://github.com/example/app.git")
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "specs" / "alpha.md").write_text(
        "---\n"
        "spec_id: alpha\n"
        "version: 2\n"
        "status: approved\n"
        "title: Alpha Feature\n"
        "tracking_issue: 40\n"
        "---\n\n"
        "- **AC-001**: alpha works\n",
        encoding="utf-8",
    )
    (repo / "docs" / "specs" / "beta.md").write_text(
        "---\n"
        "spec_id: beta\n"
        "version: 1\n"
        "status: approved\n"
        "title: Beta Feature\n"
        "tracking_issue: 41\n"
        "---\n\n"
        "- **AC-002**: beta works\n",
        encoding="utf-8",
    )
    (repo / "docs" / "specs" / "gamma.md").write_text(
        "---\n"
        "spec_id: gamma\n"
        "version: 1\n"
        "status: approved\n"
        "title: Gamma Feature Without Tracking Issue\n"
        "---\n\n"
        "- **AC-003**: gamma works\n",
        encoding="utf-8",
    )
    (repo / ".garden").mkdir()
    (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
    b_cmd = (
        [sys.executable, "-c", "print('beta ok')"]
        if check_b_passes
        else [sys.executable, "-c", "raise SystemExit(1)"]
    )
    (repo / ".garden" / "garden.toml").write_text(
        f"schema_version = 1\n"
        f'[template]\nname = "cli"\nversion = 2\n'
        f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
        f'[target_harness]\nname = "multi"\nversion = 1\n'
        f'[spec]\npaths = ["docs/specs/alpha.md", "docs/specs/beta.md", "docs/specs/gamma.md"]\n'
        f'approval_branch = "main"\n'
        f'[delegation]\nmode = "observe_only"\nallowed_paths = []\nforbidden_paths = []\n'
        f"max_retries = 0\nmax_duration_sec = 60\nmax_cost_usd = 1.0\n"
        f'[checks.alpha_chk]\nkind = "check"\ncommand = {json.dumps([sys.executable, "-c", "print(1)"])}\n'
        f'covers = ["AC-001"]\n'
        f'[checks.beta_chk]\nkind = "check"\ncommand = {json.dumps(b_cmd)}\n'
        f'covers = ["AC-002"]\n'
        f'[checks.gamma_chk]\nkind = "check"\ncommand = {json.dumps([sys.executable, "-c", "print(3)"])}\n'
        f'covers = ["AC-003"]\n',
        encoding="utf-8",
    )
    commit_all(repo, "init multi-spec repo")
    return repo


class SpecTrackingFrontmatterTests(unittest.TestCase):
    def test_parses_optional_tracking_issue_and_rejects_invalid_values(self):
        with_tracking = parse_spec_markdown(
            "---\nspec_id: s1\nversion: 1\nstatus: approved\ntitle: T\ntracking_issue: 42\n---\n- **AC-001**: ok\n",
            "docs/specs/s1.md",
        )
        self.assertEqual(with_tracking.tracking_issue, 42)

        without_tracking = parse_spec_markdown(
            "---\nspec_id: s2\nversion: 1\nstatus: approved\ntitle: T\n---\n- **AC-001**: ok\n",
            "docs/specs/s2.md",
        )
        self.assertIsNone(without_tracking.tracking_issue)

        for bad in ("0", "-5", "abc", "true"):
            with self.assertRaisesRegex(SpecError, "tracking_issue"):
                parse_spec_markdown(
                    f"---\nspec_id: s3\nversion: 1\nstatus: approved\ntitle: T\ntracking_issue: {bad}\n---\n- **AC-001**: ok\n",
                    "docs/specs/s3.md",
                )


class PerSpecHarvestAndNotificationTests(unittest.TestCase):
    def test_integrated_run_records_spec_results_and_notifies_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_multi_spec_repo(Path(tmp), check_b_passes=True)
            res = run_flow(repo, "verify", trigger_event="push", force=True)
            self.assertEqual(res.verdict, "SATISFIED")

            spec_results = res.run_data["spec_results"]
            self.assertEqual(set(spec_results.keys()), {"alpha", "beta", "gamma"})
            self.assertEqual(spec_results["alpha"]["verdict"], "satisfied")
            self.assertEqual(spec_results["alpha"]["tracking_issue"], 40)
            self.assertEqual(spec_results["alpha"]["spec_version"], 2)
            self.assertEqual(spec_results["beta"]["tracking_issue"], 41)
            self.assertIsNone(spec_results["gamma"]["tracking_issue"])

            summary_md = (res.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("`alpha`=`satisfied` / 追跡 Issue #40", summary_md)

            # CLI dry-run preview works offline
            cli_proc = run_cli(
                "report", str(res.run_dir), "--notify-tracking-issues", "--dry-run"
            )
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stderr)
            dry_payload = json.loads(cli_proc.stdout)
            by_spec = {n["spec_id"]: n for n in dry_payload["notifications"]}
            self.assertEqual(by_spec["alpha"]["action"], "harvest")
            self.assertEqual(by_spec["beta"]["action"], "harvest")
            self.assertEqual(by_spec["gamma"]["action"], "artifact_only")

            # Execute notification with mocked gh calls and verify idempotent duplicate skip
            posted_comments: dict[int, list[str]] = {40: [], 41: []}
            issue_labels: dict[int, set[str]] = {40: {"garden:needs-human"}, 41: set()}

            def _fake_subproc(cmd, **kwargs):
                if cmd[:3] == ["gh", "issue", "view"] and "comments" in cmd:
                    num = int(cmd[3])
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {"comments": [{"body": b} for b in posted_comments[num]]}
                        ),
                        stderr="",
                    )
                if cmd[:3] == ["gh", "issue", "view"] and "labels" in cmd:
                    num = int(cmd[3])
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {"labels": [{"name": lbl} for lbl in sorted(issue_labels[num])]}
                        ),
                        stderr="",
                    )
                if cmd[:3] == ["gh", "issue", "comment"]:
                    num = int(cmd[3])
                    body = cmd[cmd.index("--body") + 1]
                    posted_comments[num].append(body)
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=f"https://github.com/example/app/issues/{num}#comment-1\n", stderr=""
                    )
                if cmd[:3] == ["gh", "label", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    i = 4
                    while i < len(cmd):
                        if cmd[i] == "--add-label":
                            issue_labels[num].add(cmd[i + 1])
                            i += 2
                        elif cmd[i] == "--remove-label":
                            issue_labels[num].discard(cmd[i + 1])
                            i += 2
                        else:
                            i += 1
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                raise AssertionError(f"unexpected subprocess call: {cmd}")

            with patch("garden.report.subprocess.run", side_effect=_fake_subproc):
                first = notify_tracking_issues(res.run_dir)
                second = notify_tracking_issues(res.run_dir)

            first_by_spec = {n["spec_id"]: n for n in first["notifications"]}
            self.assertEqual(first_by_spec["alpha"]["action"], "harvest")
            self.assertEqual(first_by_spec["alpha"]["added_labels"], ["garden:harvest-ready"])
            self.assertEqual(first_by_spec["alpha"]["removed_labels"], ["garden:needs-human"])
            self.assertEqual(first_by_spec["beta"]["action"], "harvest")
            self.assertIn("garden:harvest-ready", issue_labels[40])
            self.assertIn("garden:harvest-ready", issue_labels[41])
            self.assertEqual(len(posted_comments[40]), 1)
            self.assertIsNotNone(
                find_spec_harvest_marker(
                    posted_comments[40],
                    spec_id="alpha",
                    spec_version=2,
                    spec_blob=spec_results["alpha"]["blob_sha"],
                    commit=res.run_data["target"]["commit"],
                )
            )

            # Second call with same spec_id/version/blob/commit skips idempotently
            second_by_spec = {n["spec_id"]: n for n in second["notifications"]}
            self.assertEqual(second_by_spec["alpha"]["action"], "skipped_duplicate")
            self.assertEqual(second_by_spec["beta"]["action"], "skipped_duplicate")
            self.assertEqual(len(posted_comments[40]), 1)

    def test_partial_sibling_failure_still_harvests_satisfied_spec_and_withdraws_regressed_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_multi_spec_repo(Path(tmp), check_b_passes=False)
            res = run_flow(repo, "verify", trigger_event="push", force=True)
            self.assertEqual(res.verdict, "UNSATISFIED")

            # alpha passed before beta failed -> alpha is satisfied, beta is unsatisfied
            sr = res.run_data["spec_results"]
            self.assertEqual(sr["alpha"]["verdict"], "satisfied")
            self.assertEqual(sr["beta"]["verdict"], "unsatisfied")

            decisions = resolve_spec_harvest_decisions(res.run_data)
            self.assertEqual(decisions["alpha"]["action"], "harvest")
            self.assertEqual(decisions["beta"]["action"], "withdraw_or_escalate")

            # Simulate: #40 not yet harvested, #41 WAS previously harvested (has garden:harvest-ready)
            posted: dict[int, list[str]] = {40: [], 41: []}
            labels: dict[int, set[str]] = {40: set(), 41: {"garden:harvest-ready"}}

            def _fake_subproc(cmd, **kwargs):
                if cmd[:3] == ["gh", "issue", "view"] and "comments" in cmd:
                    num = int(cmd[3])
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps({"comments": [{"body": b} for b in posted[num]]}), stderr=""
                    )
                if cmd[:3] == ["gh", "issue", "view"] and "labels" in cmd:
                    num = int(cmd[3])
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps({"labels": [{"name": l} for l in sorted(labels[num])]}), stderr=""
                    )
                if cmd[:3] == ["gh", "issue", "comment"]:
                    num = int(cmd[3])
                    posted[num].append(cmd[cmd.index("--body") + 1])
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"url#{num}\n", stderr="")
                if cmd[:3] == ["gh", "label", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:3] == ["gh", "issue", "edit"]:
                    num = int(cmd[3])
                    i = 4
                    while i < len(cmd):
                        if cmd[i] == "--add-label":
                            labels[num].add(cmd[i + 1])
                            i += 2
                        elif cmd[i] == "--remove-label":
                            labels[num].discard(cmd[i + 1])
                            i += 2
                        else:
                            i += 1
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                raise AssertionError(f"unexpected cmd: {cmd}")

            with patch("garden.report.subprocess.run", side_effect=_fake_subproc):
                out = notify_tracking_issues(res.run_dir)

            by_spec = {n["spec_id"]: n for n in out["notifications"]}
            self.assertEqual(by_spec["alpha"]["action"], "harvest")
            self.assertIn("garden:harvest-ready", labels[40])
            self.assertEqual(by_spec["beta"]["action"], "withdrawn")
            self.assertNotIn("garden:harvest-ready", labels[41])
            self.assertIn("garden:needs-human", labels[41])
            self.assertIn("結実を取り下げました", posted[41][0])

            # When #41 is NOT previously harvested, beta skips cleanly without spamming escalation
            posted[41].clear()
            labels[41].clear()
            with patch("garden.report.subprocess.run", side_effect=_fake_subproc):
                out2 = notify_tracking_issues(res.run_dir)
            by_spec2 = {n["spec_id"]: n for n in out2["notifications"]}
            self.assertEqual(by_spec2["beta"]["action"], "skipped")
            self.assertEqual(by_spec2["beta"]["reason"], "not_previously_harvested")
            self.assertEqual(posted[41], [])

    def test_pr_trigger_never_harvests_or_withdraws_tracking_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_multi_spec_repo(Path(tmp), check_b_passes=True)
            res = run_flow(
                repo, "verify", trigger_event="pull_request", trigger_action="opened", force=True
            )
            self.assertEqual(res.verdict, "SATISFIED")
            decisions = resolve_spec_harvest_decisions(res.run_data)
            self.assertEqual(decisions["alpha"]["action"], "none")
            self.assertEqual(decisions["beta"]["action"], "none")

            # Must not touch GitHub even without dry_run
            with patch("garden.report.subprocess.run") as mock_run:
                out = notify_tracking_issues(res.run_dir)
                mock_run.assert_not_called()
            by_spec = {n["spec_id"]: n for n in out["notifications"]}
            self.assertEqual(by_spec["alpha"]["action"], "skipped")
            self.assertEqual(by_spec["alpha"]["reason"], "not_integrated_harvest_run")

            # Rendered harvest markdown includes clickable spec line link
            md = render_spec_harvest_markdown(res.run_data, "alpha", action="harvest")
            self.assertIn("https://github.com/example/app/blob/", md)
            self.assertIn("spec_id=alpha", md)


if __name__ == "__main__":
    unittest.main()
