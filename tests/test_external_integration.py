"""End-to-end tests for MVP-9 Step 3: full External Control Plane integration across CLI commands."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.core.artifacts import (
    render_spec_harvest_markdown,
    resolve_spec_harvest_decisions,
)
from garden.cli import main as cli_main
from garden.core.engine import run_flow
from garden.core.feedback import add_intervention, summarize_interventions, update_intervention
from garden.control.fleet import collect_fleet_status
from garden.control.hub import add_hub_target, init_hub
from garden.control.metrics import collect_garden_metrics
from garden.control.pr_watch import PrCheckItem, PrSnapshot, _run_pr_fix_round, watch_pr
from garden.control.report import (
    commit_status_context,
    commit_status_state_for_verdict,
    post_github_commit_status,
)
from garden.core.spec import verify_trust_anchor
from garden.core.spec_diff import analyze_spec_diff


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path, *, initial_file: tuple[str, str] = ("README.md", "hello\n")) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    rel, content = initial_file
    target_file = path / rel
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD")


def _write_external_spec_and_def(
    hub: Path,
    gdir: Path,
    *,
    spec_text: str | None = None,
    garden_toml: str | None = None,
) -> None:
    specs_dir = gdir / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "main.md").write_text(
        spec_text
        or (
            "---\n"
            "spec_id: ext-app\n"
            "title: External App\n"
            "version: 1\n"
            "status: approved\n"
            "approval_branch: main\n"
            "---\n\n"
            "# External App Spec\n\n"
            "## Acceptance Criteria\n"
            "- **AC-001**: README exists in target repository\n"
        ),
        encoding="utf-8",
    )
    harness_dir = gdir / "harness"
    harness_dir.mkdir(parents=True, exist_ok=True)
    check_script = harness_dir / "check.py"
    check_script.write_text(
        "import os, pathlib, sys\n"
        "assert os.environ.get('GARDEN_DIR'), 'GARDEN_DIR missing'\n"
        "assert pathlib.Path('README.md').is_file(), 'README missing'\n"
        "print('external harness ok')\n",
        encoding="utf-8",
    )
    (gdir / "garden.toml").write_text(
        garden_toml
        or (
            "schema_version = 1\n\n"
            "[template]\n"
            'name = "cli"\n'
            "version = 2\n\n"
            "[common_harness]\n"
            'name = "pstack"\n'
            'ref = "f09950273196c873301500390bc6626a59705779"\n\n'
            '[target_harness]\n'
            'name = "ext-app"\n'
            'version = 1\n\n'
            "[spec]\n"
            'paths = ["specs/main.md"]\n\n'
            "[delegation]\n"
            'mode = "observe_only"\n'
            "max_retries = 0\n"
            "max_duration_sec = 60\n"
            "[checks.ext_check]\n"
            'command = ["python3", "-c", "import os, pathlib; assert os.environ.get(\'GARDEN_DIR\'); assert pathlib.Path(\'README.md\').is_file()"]\n'
            'covers = ["AC-001"]\n'
            'status = "active"\n'
        ),
        encoding="utf-8",
    )
    _git(hub, "add", ".")
    _git(hub, "commit", "-m", "configure external garden")


class TestExternalFeedbackMetricsAndStatus(unittest.TestCase):
    def test_feedback_metrics_and_fleet_status_work_end_to_end_without_polluting_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "control-plane"
            target = tmp_path / "target-app"
            _init_git_repo(hub)
            _init_git_repo(target)

            init_hub(hub, hub_id="hub-ops")
            add_hub_target(
                hub,
                "https://github.com/example/target-app.git",
                repo_id="target-app",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "target-app"
            _write_external_spec_and_def(hub, gdir)

            # 1) Run External flow -> artifacts go to hub/gardens/target-app/runs/, target untouched
            run_res = run_flow(
                target,
                "verify",
                approval_branch="main",
                garden_dir=gdir,
            )
            self.assertEqual(run_res.verdict, "SATISFIED")
            self.assertFalse((target / ".garden").exists())
            self.assertTrue((gdir / "runs" / run_res.run_id / "run.json").is_file())

            # 1b) Real run_flow output -> Commit Status reads control_plane.hub_id accurately!
            status_preview = post_github_commit_status(
                run_res.run_dir,
                gh_repo="example/target-app",
                dry_run=True,
            )
            self.assertEqual(status_preview["hub_id"], "hub-ops")
            self.assertEqual(status_preview["context"], "garden/hub-ops/verify")
            self.assertEqual(status_preview["state"], "success")

            # Also verify work_issue emits `hub=hub-ops` in `work_pr_created` marker from real run_flow output
            from garden.control.work import work_issue

            with mock.patch(
                "garden.control.work.fetch_github_issue",
                return_value={"number": 12, "title": "Test", "body": "", "repository": None},
            ), mock.patch(
                "garden.control.work.mark_github_running",
                return_value={"label_warning": None},
            ), mock.patch(
                "garden.control.work.clear_github_running",
                return_value={"label_warning": None},
            ), mock.patch(
                "garden.control.work.reflect_run",
                return_value={
                    "allowed_action": "propose_pr",
                    "executed": True,
                    "pr_url": "https://github.com/example/target-app/pull/88",
                },
            ), mock.patch(
                "garden.control.work._post_issue_note",
                return_value=None,
            ) as mock_note:
                wres = work_issue(
                    target,
                    issue_number=12,
                    flow_name="verify",
                    watch=False,
                    dry_run=False,
                    force=True,
                    garden_dir=gdir,
                )
            self.assertEqual(wres["pr_number"], 88)
            note_body = mock_note.call_args.args[1]
            self.assertIn("kind=work_pr_created", note_body)
            self.assertIn("hub=hub-ops", note_body)

            # 2) Record, update, and summarize intervention via CLI --garden-dir
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "feedback",
                        "add",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                        "--run-id",
                        run_res.run_id,
                        "--category",
                        "harness_bug",
                        "--summary",
                        "Missing env var in external check",
                    ]
                )
            self.assertEqual(rc, 0)
            added = json.loads(buf.getvalue())
            int_id = added["record"]["intervention_id"]
            self.assertTrue(Path(added["path"]).is_relative_to(gdir.resolve() / "interventions"))
            self.assertFalse((target / ".garden").exists())

            # `from-comment` with --garden-dir also writes only to hub
            buf_cmt = io.StringIO()
            with contextlib.redirect_stdout(buf_cmt):
                rc_cmt = cli_main(
                    [
                        "feedback",
                        "from-comment",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                        "--run-id",
                        run_res.run_id,
                        "--body",
                        "/garden feedback spec_gap Clarify exit code",
                    ]
                )
            self.assertEqual(rc_cmt, 0)
            self.assertFalse((target / ".garden").exists())

            # `update` marks first intervention verified
            _, updated = update_intervention(
                target, int_id, status="verified", garden_dir=gdir
            )
            self.assertEqual(updated["status"], "verified")

            # `summary` sees both interventions under gdir, 0 under target
            summary = summarize_interventions(target, garden_dir=gdir)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["by_status"].get("verified"), 1)
            self.assertEqual(summary["by_status"].get("open"), 1)
            self.assertEqual(summarize_interventions(target)["total"], 0)

            # 3) `garden metrics --garden-dir` aggregates External runs + interventions
            buf_met = io.StringIO()
            with contextlib.redirect_stdout(buf_met):
                rc_met = cli_main(
                    [
                        "metrics",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                    ]
                )
            self.assertEqual(rc_met, 0)
            met = json.loads(buf_met.getvalue())
            self.assertEqual(met["total_runs_recorded"], 2)
            self.assertEqual(met["rates"]["satisfied"], 1.0)
            self.assertEqual(met["interventions"]["total"], 2)
            self.assertEqual(met["interventions"]["open_count"], 1)
            self.assertEqual(met["interventions"]["verified_count"], 1)
            self.assertEqual(met["garden_dir"], str(gdir.resolve()))

            # 4) `collect_fleet_status` inspects External entry with full doctor + metrics + latest_run
            fleet = collect_fleet_status(
                hub / "garden.toml",
                tmp_path,
                include_self=False,
                skip_network=True,
            )
            self.assertEqual(fleet["total_gardens"], 1)
            entry = fleet["gardens"][0]
            self.assertEqual(entry["repo"], "target-app")
            self.assertEqual(entry["mode"], "external")
            self.assertEqual(entry["hub_id"], "hub-ops")
            # No local target checkout path configured -> target commit/dirty are None,
            # while Control Plane commit/dirty are reported under dedicated keys.
            self.assertIsNone(entry["commit"])
            self.assertIsNone(entry["dirty"])
            self.assertTrue(entry["control_plane_commit"])
            self.assertEqual(entry["doctor"]["exit_code"], 0)
            self.assertEqual(entry["latest_run"]["verdict"], "SATISFIED")
            self.assertEqual(entry["metrics_summary"]["total_runs"], 2)
            self.assertEqual(entry["metrics_summary"]["open_interventions"], 1)
            # Open intervention elevates health to "warn"
            self.assertEqual(entry["health"], "warn")
            self.assertFalse(fleet["has_errors"])

    def test_pathless_external_fleet_status_warns_not_errors_on_target_relative_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "hub"
            _init_git_repo(hub)
            init_hub(hub, hub_id="hub-remote")
            add_hub_target(
                hub,
                "https://github.com/example/remote-app.git",
                repo_id="remote-app",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "remote-app"
            _write_external_spec_and_def(
                hub,
                gdir,
                garden_toml=(
                    "schema_version = 1\n\n"
                    "[template]\n"
                    'name = "cli"\n'
                    "version = 2\n\n"
                    "[common_harness]\n"
                    'name = "pstack"\n'
                    'ref = "f09950273196c873301500390bc6626a59705779"\n\n'
                    "[target_harness]\n"
                    'name = "remote-app"\n'
                    "version = 1\n\n"
                    "[spec]\n"
                    'paths = ["specs/main.md"]\n\n'
                    "[delegation]\n"
                    'mode = "observe_only"\n'
                    "max_retries = 0\n"
                    "max_duration_sec = 60\n"
                    "[checks.target_script]\n"
                    'command = ["./scripts/verify.sh"]\n'
                    'covers = ["AC-001"]\n'
                    'status = "active"\n'
                ),
            )
            fleet = collect_fleet_status(
                hub / "garden.toml",
                tmp_path,
                include_self=False,
                skip_network=True,
            )
            self.assertFalse(fleet["has_errors"], msg=fleet)
            entry = fleet["gardens"][0]
            self.assertEqual(entry["doctor"]["exit_code"], 0)
            self.assertIn("check_commands", entry["doctor"]["warnings"])
            self.assertEqual(entry["health"], "warn")


class TestExternalSpecDiffAndPlan(unittest.TestCase):
    def test_spec_diff_and_plan_validate_work_against_external_garden_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "hub"
            target = tmp_path / "target"
            _init_git_repo(hub)
            _init_git_repo(target)

            init_hub(hub, hub_id="hub-spec")
            add_hub_target(
                hub,
                "https://github.com/example/target.git",
                repo_id="target",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "target"
            _write_external_spec_and_def(hub, gdir)

            # Validate a work plan against the External approved spec on Control Plane `main`
            spec_blob = _git(hub, "rev-parse", "main:gardens/target/specs/main.md")
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "spec_id": "ext-app",
                        "spec_version": 1,
                        "spec_blob_sha": spec_blob,
                        "work_items": [
                            {
                                "key": "item-1",
                                "title": "Implement README contract",
                                "criteria": ["AC-001"],
                                "depends_on": [],
                            }
                        ],
                        "order": ["item-1"],
                        "order_rationale": "Single work item covering AC-001",
                        "human_priority_applied": False,
                    }
                ),
                encoding="utf-8",
            )
            buf_plan = io.StringIO()
            with contextlib.redirect_stdout(buf_plan):
                rc_plan = cli_main(
                    [
                        "plan",
                        "validate",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                        "--plan-file",
                        str(plan_file),
                    ]
                )
            self.assertEqual(rc_plan, 0)
            self.assertTrue(json.loads(buf_plan.getvalue())["valid"])

            # `plan apply --garden-dir` with --target pointing at hub (no --gh-repo) fails closed
            err_apply = io.StringIO()
            with contextlib.redirect_stderr(err_apply):
                rc_apply_hub = cli_main(
                    [
                        "plan",
                        "apply",
                        "--target",
                        str(hub),
                        "--garden-dir",
                        str(gdir),
                        "--plan-file",
                        str(plan_file),
                    ]
                )
            self.assertEqual(rc_apply_hub, 2)
            self.assertIn("Control Plane", err_apply.getvalue())

            # With distinct --target checkout, `plan apply` passes target root as cwd (not hub!)
            buf_apply = io.StringIO()
            with mock.patch(
                "garden.cli.materialize_work_plan",
                return_value={"executed": False, "created_issues": []},
            ) as mock_mat, contextlib.redirect_stdout(buf_apply):
                rc_apply_ok = cli_main(
                    [
                        "plan",
                        "apply",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                        "--plan-file",
                        str(plan_file),
                    ]
                )
            self.assertEqual(rc_apply_ok, 0)
            self.assertEqual(mock_mat.call_args.kwargs["cwd"], target.resolve())

            # Edit External spec in Control Plane working tree -> add uncovered AC-2
            spec_path = gdir / "specs" / "main.md"
            spec_path.write_text(
                spec_path.read_text(encoding="utf-8") + "- **AC-002**: Supports --version flag\n",
                encoding="utf-8",
            )

            diff_res = analyze_spec_diff(target, base_ref="main", garden_dir=gdir)
            self.assertTrue(diff_res["has_spec_changes"])
            self.assertEqual(diff_res["summary"]["added_count"], 1)
            self.assertEqual(diff_res["impact"]["uncovered_added_criteria"], ["AC-002"])
            self.assertTrue(diff_res["impact"]["requires_garden_update"])
            self.assertEqual(diff_res["garden_dir"], str(gdir.resolve()))

            # CLI `garden spec-diff --garden-dir` returns exit code 1 when garden update needed
            buf_diff = io.StringIO()
            with contextlib.redirect_stdout(buf_diff):
                rc_diff = cli_main(
                    [
                        "spec-diff",
                        "--target",
                        str(target),
                        "--garden-dir",
                        str(gdir),
                    ]
                )
            self.assertEqual(rc_diff, 1)
            self.assertFalse((target / ".garden").exists())


class TestExternalPrWatchAndCommitStatus(unittest.TestCase):
    def test_pr_watch_external_mode_keeps_target_clean_and_verifies_via_control_plane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare = tmp_path / "origin.git"
            target = tmp_path / "target"
            hub = tmp_path / "hub"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(bare), str(target)], check=True, capture_output=True)
            _git(target, "config", "user.email", "t@example.com")
            _git(target, "config", "user.name", "T")
            (target / "README.md").write_text("v1\n", encoding="utf-8")
            (target / "app.txt").write_text("ok\n", encoding="utf-8")
            _git(target, "add", ".")
            _git(target, "commit", "-m", "initial")
            _git(target, "push", "-u", "origin", "main")

            # Create PR branch with a change on app.txt
            _git(target, "checkout", "-b", "fix-pr")
            (target / "app.txt").write_text("needs-fix\n", encoding="utf-8")
            _git(target, "add", "app.txt")
            _git(target, "commit", "-m", "pr change")
            pr_head = _git(target, "rev-parse", "HEAD")
            _git(target, "push", "-u", "origin", "fix-pr")
            _git(target, "checkout", "main")

            # Set up External Control Plane with a mock agent + External GARDEN_DIR check
            _init_git_repo(hub)
            init_hub(hub, hub_id="hub-watch")
            add_hub_target(
                hub,
                str(bare),
                repo_id="target",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "target"
            _write_external_spec_and_def(
                hub,
                gdir,
                garden_toml=(
                    "schema_version = 1\n\n"
                    "[template]\n"
                    'name = "cli"\n'
                    "version = 2\n\n"
                    "[common_harness]\n"
                    'name = "pstack"\n'
                    'ref = "f09950273196c873301500390bc6626a59705779"\n\n'
                    '[target_harness]\n'
                    'name = "ext-app"\n'
                    'version = 1\n\n'
                    "[spec]\n"
                    'paths = ["specs/main.md"]\n\n'
                    "[delegation]\n"
                    'mode = "propose_pr"\n'
                    'allowed_paths = ["app.txt"]\n'
                    "max_retries = 1\n"
                    "max_duration_sec = 60\n"
                    "[agents.mock_fixer]\n"
                    'adapter = "mock"\n'
                    'command = ["python3", "-c", "import json, os, pathlib; p = pathlib.Path(\'app.txt\'); p.write_text(p.read_text() + \'fixed-by-external-pr-watch\\\\n\'); pathlib.Path(os.environ[\'GARDEN_AGENT_RESPONSE\']).write_text(json.dumps({\'schema_version\': 1, \'outcome\': \'completed\', \'summary\': \'fixed app.txt\', \'changed_files\': [\'app.txt\'], \'usage\': {\'cost_usd\': 0.01}}))"]\n'
                    "timeout_sec = 30\n"
                    "[checks.ext_check]\n"
                    'command = ["python3", "-c", "import os, pathlib; assert os.environ.get(\'GARDEN_DIR\'); assert \'fixed\' in pathlib.Path(\'app.txt\').read_text()"]\n'
                    'covers = ["AC-001"]\n'
                    'status = "active"\n\n'
                    "[flows.implement]\n"
                    'scope = "all_specs"\n'
                    "[[flows.implement.steps]]\n"
                    'id = "impl"\n'
                    'type = "agent"\n'
                    'agent = "mock_fixer"\n'
                    'purpose = "implement"\n'
                    "[[flows.implement.steps]]\n"
                    'id = "verify"\n'
                    'type = "check"\n'
                    'check = "ext_check"\n'
                ),
            )

            snapshot = PrSnapshot(
                number=7,
                url="https://github.com/example/target/pull/7",
                state="OPEN",
                is_draft=False,
                is_cross_repository=False,
                mergeable="MERGEABLE",
                merge_state_status="UNSTABLE",
                head_ref_name="fix-pr",
                base_ref_name="main",
                head_ref_oid=pr_head,
                checks=(
                    PrCheckItem(
                        name="ci",
                        status="failed",
                        conclusion="FAILURE",
                        details_url="",
                    ),
                ),
                findings=(),
            )

            res = _run_pr_fix_round(
                target,
                snapshot,
                round_num=1,
                flow_name="implement",
                agent_name="mock_fixer",
                approval_branch="main",
                unaddressed_findings=[],
                trust_pr_code=True,
                garden_dir=gdir,
            )
            self.assertEqual(res["outcome"], "pushed", msg=res)
            self.assertTrue(res["pushed"])
            self.assertEqual(res["changed_files"], ["app.txt"])
            # Target repository must remain completely unpolluted (no .garden/)!
            self.assertFalse((target / ".garden").exists())
            # Run artifacts live inside the Control Plane repo!
            pr_runs = list((gdir / "runs").glob("pr-watch-7-*"))
            self.assertTrue(pr_runs)
            # External PR-fix agent received approved spec snapshot path & content in request/prompt!
            req_json = json.loads((pr_runs[0] / "agent" / "request.json").read_text(encoding="utf-8"))
            self.assertTrue(req_json["specs"][0].get("resolved_path"))
            self.assertTrue(Path(req_json["specs"][0]["resolved_path"]).is_file())
            self.assertIn("AC-001", req_json["specs"][0].get("content", ""))
            prompt_md = (pr_runs[0] / "agent" / "prompt.md").read_text(encoding="utf-8")
            self.assertIn("Approved Specification Snapshots", prompt_md)
            self.assertIn("AC-001", prompt_md)

            def run_round(head_oid: str, round_num: int, edit_hub=None) -> dict:
                """Run a round; `edit_hub` commits to the Control Plane while the agent works."""
                calls = 0

                def verify(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2 and edit_hub is not None:
                        edit_hub()
                        _git(hub, "commit", "-am", "advance control plane main mid-round")
                    return verify_trust_anchor(*args, **kwargs)

                with mock.patch("garden.control.pr_watch.verify_trust_anchor", side_effect=verify):
                    return _run_pr_fix_round(
                        target,
                        dataclasses.replace(snapshot, head_ref_oid=head_oid),
                        round_num=round_num,
                        flow_name="implement",
                        agent_name="mock_fixer",
                        approval_branch="main",
                        unaddressed_findings=[],
                        trust_pr_code=True,
                        garden_dir=gdir,
                    )

            def append(path: Path) -> None:
                path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

            # A Control Plane commit that leaves this garden's criteria alone must not stop the round.
            unrelated = hub / "garden.toml"
            res_other = run_round(res["new_head_oid"], 2, lambda: append(unrelated))
            self.assertEqual(res_other["outcome"], "pushed", msg=res_other)

            # New criteria for this garden: nothing is pushed, and the next run starts over by itself.
            definition = gdir / "garden.toml"
            res_moved = run_round(res_other["new_head_oid"], 3, lambda: append(definition))
            self.assertEqual(res_moved["outcome"], "waiting", msg=res_moved)
            self.assertEqual(res_moved["reason"], "approved_criteria_moved")
            self.assertTrue(res_moved["agent_invoked"])
            self.assertFalse(res_moved["pushed"])
            res_retry = run_round(res_other["new_head_oid"], 3)
            self.assertEqual(res_retry["outcome"], "pushed", msg=res_retry)

            # A Control Plane checkout that differs from the approved criteria never starts the agent.
            append(definition)
            res_stale = run_round(res_retry["new_head_oid"], 4)
            self.assertEqual(res_stale["reason"], "approved_criteria_moved", msg=res_stale)
            self.assertFalse(res_stale["agent_invoked"])
            _git(hub, "checkout", "--", ".")

            # Also verify watch_pr includes hub=<hub_id> in marker comments on max_rounds cap
            with (
                mock.patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                mock.patch(
                    "garden.control.pr_watch._hydrate_pr_watch_round_state",
                    return_value=(0, set(), None, True, None),
                ),
                mock.patch("garden.control.pr_watch._fetch_authenticated_pr_watch_login", return_value=None),
                mock.patch(
                    "garden.control.pr_watch._set_pr_managed_label", return_value={"label_warning": None}
                ),
                mock.patch("garden.control.pr_watch._post_pr_comment") as mock_cmt,
            ):
                watch_res = watch_pr(
                    target,
                    7,
                    max_rounds=0,
                    once=True,
                    garden_dir=gdir,
                )
            self.assertEqual(watch_res["status"], "needs_human")
            posted_body = mock_cmt.call_args.args[1]
            self.assertIn("hub=hub-watch", posted_body)

    def test_commit_status_context_dry_run_and_api_post(self) -> None:
        self.assertEqual(commit_status_context("verify", hub_id="hub-prod"), "garden/hub-prod/verify")
        self.assertEqual(commit_status_context("verify", hub_id=None), "garden/verify")
        self.assertEqual(commit_status_context("verify", hub_id="INVALID HUB!"), "garden/verify")
        self.assertEqual(commit_status_state_for_verdict("SATISFIED"), "success")
        self.assertEqual(commit_status_state_for_verdict("UNSATISFIED"), "failure")
        self.assertEqual(commit_status_state_for_verdict("INCONCLUSIVE"), "error")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-1"
            run_dir.mkdir()
            sha = "a" * 40
            (run_dir / "run.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "run-1",
                        "flow": "verify",
                        "verdict": "SATISFIED",
                        "control_plane": {
                            "mode": "external",
                            "hub_id": "hub-prod",
                        },
                        "artifacts_url": "https://github.com/example/app/actions/runs/99",
                        "target": {
                            "commit": sha,
                            "approval_commit": sha,
                        },
                        "trigger": {"event": "pull_request"},
                    }
                ),
                encoding="utf-8",
            )

            # Dry-run via CLI does not invoke gh
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "report",
                        str(run_dir),
                        "--post-commit-status",
                        "--repo",
                        "example/app",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            preview = json.loads(buf.getvalue())
            self.assertEqual(preview["state"], "success")
            self.assertEqual(preview["context"], "garden/hub-prod/verify")
            self.assertEqual(preview["commit"], sha)
            self.assertTrue(preview["dry_run"])
            self.assertFalse(preview["posted"])

            # Real post pins --hostname on enterprise hosts and calls Statuses API
            fake_proc = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps({"url": "https://ghe.example.com/api/v3/repos/example/app/statuses/1"}),
                stderr="",
            )
            with mock.patch("garden.control.report.subprocess.run", return_value=fake_proc) as mock_run:
                posted = post_github_commit_status(
                    run_dir,
                    gh_repo="ghe.example.com/example/app",
                    dry_run=False,
                )
            self.assertTrue(posted["posted"])
            called_cmd = mock_run.call_args.args[0]
            self.assertIn("--hostname", called_cmd)
            self.assertIn("ghe.example.com", called_cmd)
            self.assertIn(f"repos/example/app/statuses/{sha}", called_cmd)
            self.assertIn("context=garden/hub-prod/verify", called_cmd)

            # NEEDS_HUMAN maps to error state with explicit human-decision description
            nh_dir = Path(tmp) / "run-nh"
            nh_dir.mkdir()
            (nh_dir / "run.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "run-nh",
                        "flow": "verify",
                        "verdict": "NEEDS_HUMAN",
                        "control_plane": {"mode": "external", "hub_id": "hub-prod"},
                        "target": {"commit": sha, "approval_commit": sha},
                    }
                ),
                encoding="utf-8",
            )
            nh_preview = post_github_commit_status(nh_dir, gh_repo="example/app", dry_run=True)
            self.assertEqual(nh_preview["state"], "error")
            self.assertIn("human decision required", nh_preview["description"])

            # Inferred from run.json target.remote (without --repo) pins --hostname github.com!
            remote_dir = Path(tmp) / "run-remote"
            remote_dir.mkdir()
            (remote_dir / "run.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "run-remote",
                        "flow": "verify",
                        "verdict": "SATISFIED",
                        "control_plane": {"mode": "external", "hub_id": "hub-prod"},
                        "target": {
                            "commit": sha,
                            "approval_commit": sha,
                            "remote": "https://github.com/example/my.app.git",
                        },
                    }
                ),
                encoding="utf-8",
            )
            fake_gh_proc = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps({"url": "https://api.github.com/s/1"}), stderr=""
            )
            with mock.patch("garden.control.report.subprocess.run", return_value=fake_gh_proc) as mock_gh_run:
                res_rem = post_github_commit_status(remote_dir, dry_run=False)
            self.assertTrue(res_rem["posted"])
            self.assertEqual(res_rem["repository"], "github.com/example/my.app")
            rem_cmd = mock_gh_run.call_args.args[0]
            self.assertIn("--hostname", rem_cmd)
            self.assertIn("github.com", rem_cmd)
            self.assertIn(f"repos/example/my.app/statuses/{sha}", rem_cmd)

            # Invalid repo selectors (path traversal / flag-like hostname) fail closed
            with self.assertRaises(ValueError):
                post_github_commit_status(run_dir, gh_repo="../evil", dry_run=True)
            with self.assertRaises(ValueError):
                post_github_commit_status(run_dir, gh_repo="-evil.com/example/app", dry_run=True)


class TestExternalHarvestAndSpecLinks(unittest.TestCase):
    def test_external_harvest_on_integrated_base_and_blocked_on_feature_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "control-plane"
            target = tmp_path / "target-app"
            _init_git_repo(hub)
            target_main_sha = _init_git_repo(target)

            init_hub(hub, hub_id="hub-harvest")
            add_hub_target(
                hub,
                "https://github.com/example/target-app.git",
                repo_id="target-app",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "target-app"
            _write_external_spec_and_def(
                hub,
                gdir,
                spec_text=(
                    "---\n"
                    "spec_id: ext-app\n"
                    "title: External App\n"
                    "version: 1\n"
                    "status: approved\n"
                    "approval_branch: main\n"
                    "tracking_issue: 7\n"
                    "---\n\n"
                    "# External App Spec\n\n"
                    "## Acceptance Criteria\n"
                    "- **AC-001**: README exists in target repository\n"
                ),
            )
            cp_main_sha = _git(hub, "rev-parse", "HEAD")

            # 1) Target on integrated `main` -> External harvest is allowed!
            res_main = run_flow(target, "verify", approval_branch="main", garden_dir=gdir)
            self.assertEqual(res_main.verdict, "SATISFIED")
            self.assertEqual(res_main.run_data["target"]["base_commit"], target_main_sha)
            self.assertEqual(res_main.run_data["control_plane"]["approval_commit"], cp_main_sha)
            summary_main = (res_main.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("kind=harvest", summary_main)
            decisions_main = resolve_spec_harvest_decisions(res_main.run_data)
            self.assertEqual(decisions_main["ext-app"]["action"], "harvest")

            # 2) Target on unmerged feature branch -> harvest MUST be blocked (kind=verified)
            _git(target, "checkout", "-b", "feat/unmerged")
            (target / "README.md").write_text("hello from feature\n", encoding="utf-8")
            _git(target, "add", "README.md")
            _git(target, "commit", "-m", "feature commit")
            target_feat_sha = _git(target, "rev-parse", "HEAD")
            self.assertNotEqual(target_feat_sha, target_main_sha)

            res_feat = run_flow(target, "verify", approval_branch="main", garden_dir=gdir)
            self.assertEqual(res_feat.verdict, "SATISFIED")
            self.assertEqual(res_feat.run_data["target"]["commit"], target_feat_sha)
            self.assertEqual(res_feat.run_data["target"]["base_commit"], target_main_sha)
            summary_feat = (res_feat.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("kind=verified", summary_feat)
            self.assertNotIn("kind=harvest", summary_feat)
            decisions_feat = resolve_spec_harvest_decisions(res_feat.run_data)
            self.assertEqual(decisions_feat["ext-app"]["action"], "none")

            # 3) Target whose default branch is `master` (via origin/HEAD) while Control Plane uses `main`
            bare_master = tmp_path / "target-master.git"
            _git(tmp_path, "init", "--bare", "-b", "master", str(bare_master))
            seed_master = tmp_path / "seed-master"
            seed_master.mkdir()
            _git(seed_master, "init", "-b", "master")
            _git(seed_master, "config", "user.email", "test@example.com")
            _git(seed_master, "config", "user.name", "Test User")
            (seed_master / "README.md").write_text("master target\n", encoding="utf-8")
            _git(seed_master, "add", ".")
            _git(seed_master, "commit", "-m", "initial master")
            _git(seed_master, "remote", "add", "origin", str(bare_master))
            _git(seed_master, "push", "-u", "origin", "master")

            cloned_master = tmp_path / "cloned-master"
            _git(tmp_path, "clone", str(bare_master), str(cloned_master))
            master_sha = _git(cloned_master, "rev-parse", "HEAD")

            res_master = run_flow(
                cloned_master, "verify", approval_branch="main", garden_dir=gdir, force=True
            )
            self.assertEqual(res_master.verdict, "SATISFIED")
            self.assertEqual(res_master.run_data["target"]["base_commit"], master_sha)
            summary_master = (res_master.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("kind=harvest", summary_master)

    def test_external_spec_links_use_control_plane_remote_and_never_target_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "control-plane"
            target = tmp_path / "target-app"
            _init_git_repo(hub)
            _init_git_repo(target)
            _git(target, "remote", "add", "origin", "https://github.com/example/target-app.git")

            init_hub(hub, hub_id="hub-links")
            add_hub_target(
                hub,
                "https://github.com/example/target-app.git",
                repo_id="target-app",
                template_type="cli",
                mode="external",
                force=True,
            )
            gdir = hub / "gardens" / "target-app"
            _write_external_spec_and_def(hub, gdir)
            cp_sha = _git(hub, "rev-parse", "HEAD")

            # Case A: Control Plane has NO remote -> plain text spec name, NEVER 404 target.remote link
            res_no_remote = run_flow(target, "verify", approval_branch="main", garden_dir=gdir)
            self.assertIsNone(res_no_remote.run_data["control_plane"]["remote"])
            summary_no_remote = (res_no_remote.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertNotIn("https://github.com/example/target-app/blob/", summary_no_remote)
            self.assertIn("`ext-app`", summary_no_remote)
            harvest_md_no_remote = render_spec_harvest_markdown(
                res_no_remote.run_data, "ext-app", action="harvest"
            )
            self.assertNotIn("https://github.com/example/target-app/blob/", harvest_md_no_remote)

            # Case B: Control Plane has GitHub origin remote -> links point to Control Plane repo!
            _git(hub, "remote", "add", "origin", "https://github.com/example/my-control-plane.git")
            res_with_remote = run_flow(
                target, "verify", approval_branch="main", garden_dir=gdir, force=True
            )
            self.assertEqual(
                res_with_remote.run_data["control_plane"]["remote"],
                "https://github.com/example/my-control-plane.git",
            )
            expected_blob = (
                f"https://github.com/example/my-control-plane/blob/{cp_sha}/"
                "gardens/target-app/specs/main.md"
            )
            summary_with_remote = (res_with_remote.run_dir / "summary.md").read_text(
                encoding="utf-8"
            )
            self.assertIn(f"[`ext-app`]({expected_blob})", summary_with_remote)
            self.assertIn(f"[`AC-001`]({expected_blob}#L", summary_with_remote)
            self.assertNotIn("https://github.com/example/target-app/blob/", summary_with_remote)

            harvest_md = render_spec_harvest_markdown(
                res_with_remote.run_data, "ext-app", action="harvest"
            )
            self.assertIn(f"[`ext-app`]({expected_blob})", harvest_md)
            self.assertIn(f"[`AC-001`]({expected_blob}#L", harvest_md)
            self.assertNotIn("https://github.com/example/target-app/blob/", harvest_md)


if __name__ == "__main__":
    unittest.main()
