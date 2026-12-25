"""Unit and integration tests for thin `.garden/garden.toml` flow & trigger synthesis (v0.3.0 Step 3)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.core.definition import DefinitionError, load_definition_bytes
from garden.core.engine import resolve_flow_for_trigger, run_flow
from garden.core.harness import FlowSkillError, resolve_flow_skill
from garden.core.spec import verify_trust_anchor
from garden.control.pr_watch import (
    PrCheckItem,
    PrReviewFinding,
    PrSnapshot,
    _select_flow_and_agent,
    watch_pr,
)
from garden.control.work import _resolve_work_flow_name, work_issue
from garden.control.worker import WorkerTarget, poll_worker_once
from tests.helpers import PSTACK_SHA, commit_all, git, init_target_repo, run_cli, sample_spec


def _thin_toml(
    *,
    mode: str = "propose_pr",
    max_retries: int = 2,
    agent_cmd: list[str] | None = None,
    extra_agents: str = "",
    workflow_block: str = "",
    include_proposed_check: bool = False,
    check_cmd: list[str] | None = None,
) -> str:
    allowed = '["src/**"]' if mode != "observe_only" else "[]"
    chk = check_cmd or [
        sys.executable,
        "-c",
        "import pathlib; assert pathlib.Path('src/app.txt').read_text().splitlines()[0].strip() == 'OK'",
    ]
    agent_section = ""
    if agent_cmd is not None:
        agent_section = (
            "[agents.primary]\n"
            'adapter = "mock"\n'
            f"command = {json.dumps(agent_cmd)}\n"
            "timeout_sec = 30\n"
            "max_cost_usd = 1.0\n"
        )
    proposed_section = (
        '[checks.experimental]\nkind = "check"\nstatus = "proposed"\n'
        f"command = [{json.dumps(sys.executable)}, '-c', 'raise SystemExit(1)']\n"
        'covers = ["AC-001"]\n'
        if include_proposed_check
        else ""
    )
    return (
        "schema_version = 1\n\n"
        "[template]\n"
        'name = "cli"\n'
        "version = 1\n\n"
        "[common_harness]\n"
        'name = "pstack"\n'
        f'ref = "{PSTACK_SHA}"\n\n'
        "[target_harness]\n"
        'name = "thin-target"\n'
        "version = 1\n\n"
        "[spec]\n"
        'paths = ["docs/specs/app.md"]\n'
        'approval_branch = "main"\n\n'
        "[delegation]\n"
        f'mode = "{mode}"\n'
        f"allowed_paths = {allowed}\n"
        'forbidden_paths = [".github/workflows/**"]\n'
        f"max_retries = {max_retries}\n"
        "max_duration_sec = 120\n"
        "max_cost_usd = 2.0\n\n"
        "[checks.unit]\n"
        'kind = "check"\n'
        f"command = {json.dumps(chk)}\n"
        'covers = ["AC-001", "AC-002", "INV-001"]\n\n'
        f"{proposed_section}\n"
        f"{agent_section}\n"
        f"{extra_agents}\n"
        f"{workflow_block}\n"
    )


class ThinTomlSynthesisTests(unittest.TestCase):
    def test_synthesizes_verify_implement_and_default_triggers_when_flows_omitted(self):
        toml_text = _thin_toml(
            mode="propose_pr",
            max_retries=2,
            agent_cmd=[sys.executable, "stub.py"],
            include_proposed_check=True,
        )
        defn = load_definition_bytes(toml_text.encode("utf-8"))
        self.assertTrue(defn.flows_synthesized)
        self.assertTrue(defn.triggers_synthesized)
        self.assertEqual(set(defn.flows.keys()), {"verify", "implement"})

        v_flow = defn.flows["verify"]
        self.assertEqual(v_flow.scope, "all_specs")
        self.assertEqual(v_flow.delegation.mode, "observe_only")
        self.assertEqual(v_flow.delegation.allowed_paths, ())
        self.assertEqual(v_flow.delegation.max_retries, 0)
        self.assertIn(".garden/**", v_flow.delegation.forbidden_paths)
        self.assertIn("docs/specs/app.md", v_flow.delegation.forbidden_paths)
        self.assertEqual(
            [(s.id, s.type) for s in v_flow.steps],
            [("check_unit", "check"), ("final_gate", "gate"), ("report_result", "report")],
        )

        i_flow = defn.flows["implement"]
        self.assertEqual(i_flow.scope, "all_specs")
        self.assertEqual(i_flow.delegation.mode, "propose_pr")
        self.assertEqual(
            [(s.id, s.type, s.run_on_demand) for s in i_flow.steps],
            [
                ("implement", "agent", False),
                ("check_unit", "check", False),
                ("fix_failure", "agent", True),
                ("final_gate", "gate", False),
                ("report_result", "report", False),
            ],
        )
        self.assertEqual(i_flow.steps[0].agent, "primary")
        self.assertEqual(i_flow.steps[1].on_fail, "fix_and_retry")
        self.assertEqual(i_flow.steps[1].fix_step, "fix_failure")
        self.assertEqual(i_flow.steps[1].max_retries, 2)

        # Synthesized triggers route PR, push, and workflow_dispatch to verify
        self.assertEqual(
            resolve_flow_for_trigger(defn, event="pull_request", action="opened"),
            ("default_pr_verify", "verify"),
        )
        self.assertEqual(
            resolve_flow_for_trigger(defn, event="pull_request", action="synchronize"),
            ("default_pr_verify", "verify"),
        )
        self.assertEqual(
            resolve_flow_for_trigger(defn, event="push"),
            ("default_push_verify", "verify"),
        )
        self.assertEqual(
            resolve_flow_for_trigger(defn, event="workflow_dispatch"),
            ("default_dispatch_verify", "verify"),
        )

    def test_zero_retries_omits_fix_failure_and_observe_only_omits_implement(self):
        zero_retry = load_definition_bytes(
            _thin_toml(mode="propose_pr", max_retries=0, agent_cmd=[sys.executable, "a.py"]).encode("utf-8")
        )
        impl = zero_retry.flows["implement"]
        self.assertEqual([s.id for s in impl.steps], ["implement", "check_unit", "final_gate", "report_result"])
        self.assertEqual(impl.steps[1].on_fail, "escalate")

        obs = load_definition_bytes(
            _thin_toml(mode="observe_only", max_retries=0, agent_cmd=[sys.executable, "a.py"]).encode("utf-8")
        )
        self.assertEqual(set(obs.flows.keys()), {"verify"})
        self.assertNotIn("implement", obs.flows)

    def test_multiple_agents_require_workflow_default_agent_when_flows_omitted(self):
        extra = (
            "[agents.secondary]\n"
            'adapter = "mock"\n'
            'command = ["python3", "b.py"]\n'
        )
        with self.assertRaisesRegex(DefinitionError, "workflow.default_agent"):
            load_definition_bytes(
                _thin_toml(
                    mode="propose_pr",
                    agent_cmd=[sys.executable, "a.py"],
                    extra_agents=extra,
                ).encode("utf-8")
            )

        defn = load_definition_bytes(
            _thin_toml(
                mode="propose_pr",
                agent_cmd=[sys.executable, "a.py"],
                extra_agents=extra,
                workflow_block='[workflow]\ndefault_agent = "secondary"\n',
            ).encode("utf-8")
        )
        self.assertEqual(defn.flows["implement"].steps[0].agent, "secondary")
        _, _, pr_agent = _select_flow_and_agent(defn, flow_name=None, agent_name=None)
        self.assertEqual(pr_agent.name, "secondary")

    def test_rejects_thin_toml_with_no_active_checks(self):
        bad = _thin_toml(mode="observe_only", max_retries=0).replace(
            '[checks.unit]\nkind = "check"\n',
            '[checks.unit]\nkind = "check"\nstatus = "proposed"\n',
        )
        with self.assertRaisesRegex(DefinitionError, "at least one active check"):
            load_definition_bytes(bad.encode("utf-8"))

    def test_explicit_flows_without_triggers_do_not_synthesize_default_triggers(self):
        explicit_verify = (
            _thin_toml(mode="observe_only", max_retries=0)
            + "\n[flows.verify]\n"
            + 'scope = "all_specs"\n'
            + "[[flows.verify.steps]]\n"
            + 'id = "check_unit"\n'
            + 'type = "check"\n'
            + 'check = "unit"\n'
        )
        defn = load_definition_bytes(explicit_verify.encode("utf-8"))
        self.assertFalse(defn.flows_synthesized)
        self.assertFalse(defn.triggers_synthesized)
        self.assertEqual(defn.triggers, ())

    def test_resolve_flow_skill_does_not_silently_fallback_when_explicit_nursery_lacks_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="observe_only", max_retries=0),
                encoding="utf-8",
            )
            commit_all(repo, "init thin repo for flow skill test")
            anchor = verify_trust_anchor(repo)
            empty_nursery = tmp_path / "empty-nursery"
            empty_nursery.mkdir()
            with self.assertRaises(FlowSkillError):
                resolve_flow_skill(
                    repo,
                    anchor.active_definition,
                    anchor,
                    nursery_root=empty_nursery,
                )


class ThinTomlEndToEndTests(unittest.TestCase):
    def test_doctor_run_verify_implement_work_and_observe_only_safety_on_thin_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.txt").write_text("OK\n", encoding="utf-8")

            # Agent intentionally writes NEEDS_RETRY on first implement call, then fixes to OK on fix_failure
            stub = tmp_path / "stub_agent.py"
            stub.write_text(
                "import json, os, pathlib\n"
                "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text(encoding='utf-8'))\n"
                "wt = pathlib.Path(os.environ['GARDEN_WORKTREE'])\n"
                "if req['purpose'] == 'implement':\n"
                "    (wt / 'src' / 'app.txt').write_text('NEEDS_RETRY\\n', encoding='utf-8')\n"
                "else:\n"
                "    (wt / 'src' / 'app.txt').write_text('OK\\n# verified change\\n', encoding='utf-8')\n"
                "out = {\n"
                "  'schema_version': 1,\n"
                "  'outcome': 'completed',\n"
                "  'summary': f\"step {req['step_id']} done\",\n"
                "  'changed_files': ['src/app.txt'],\n"
                "  'usage': {'input_tokens': 10, 'output_tokens': 5, 'cost_usd': 0.01},\n"
                "}\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )

            (repo / ".garden").mkdir()
            (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
            (repo / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="propose_pr", max_retries=2, agent_cmd=[sys.executable, str(stub)]),
                encoding="utf-8",
            )
            commit_all(repo, "init thin toml repo")

            # 1. garden doctor passes and reports synthesized flows + Flow Skill
            doc_proc = run_cli("doctor", "--target", str(repo), "--skip-network", "--json")
            self.assertEqual(doc_proc.returncode, 0, doc_proc.stdout + doc_proc.stderr)
            doc_items = {it["id"]: it for it in json.loads(doc_proc.stdout)["items"]}
            self.assertEqual(doc_items["garden_definition"]["status"], "ok")
            self.assertIn("(synthesized)", doc_items["garden_definition"]["detail"])
            self.assertIn("triggers=synthesized", doc_items["garden_definition"]["detail"])
            self.assertEqual(doc_items["flow_skill"]["status"], "ok")
            self.assertIn("garden-flow", doc_items["flow_skill"]["detail"])

            # 2. garden run auto on pull_request and push resolves synthesized verify
            pr_res = run_flow(repo, "auto", trigger_event="pull_request", trigger_action="opened")
            self.assertEqual(pr_res.verdict, "SATISFIED", pr_res.run_data)
            self.assertEqual(pr_res.run_data["flow"], "verify")
            self.assertEqual(pr_res.run_data["effective_delegation"]["mode"], "observe_only")
            pr_summary = (pr_res.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertNotIn("結実しました", pr_summary)

            push_res = run_flow(repo, "auto", trigger_event="push", force=True)
            self.assertEqual(push_res.verdict, "SATISFIED", push_res.run_data)
            self.assertEqual(push_res.run_data["flow"], "verify")
            push_summary = (push_res.run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("結実しました", push_summary)

            # 3. garden run implement runs agent -> check fail -> fix_and_retry -> final_gate -> SATISFIED
            impl_res = run_flow(
                repo,
                "implement",
                issue_context={"number": 5, "title": "Update app", "body": "Ensure OK"},
            )
            self.assertEqual(impl_res.verdict, "SATISFIED", impl_res.run_data)
            self.assertEqual(impl_res.run_data["retries_used"], 1)
            self.assertIsNotNone(impl_res.run_data["verified_commit"])

            # 4. garden work offline dry-run automatically selects synthesized implement
            issue_file = tmp_path / "issue.json"
            issue_file.write_text(
                json.dumps({"number": 6, "title": "Thin work issue", "body": "Do work"}),
                encoding="utf-8",
            )
            work_res = work_issue(
                repo,
                issue_file=issue_file,
                watch=False,
                dry_run=True,
                post_issue_updates=False,
            )
            self.assertEqual(work_res["exit_code"], 0, work_res)
            self.assertEqual(work_res["flow"], "implement")
            self.assertEqual(work_res["verdict"], "SATISFIED")

            # 5. Trust Anchor downgrade to observe_only on spec-modifying branch blocks synthesized implement agent
            git(repo, "checkout", "-b", "feat/spec-edit")
            (repo / "docs" / "specs" / "app.md").write_text(
                sample_spec("approved") + "\n<!-- modified -->\n",
                encoding="utf-8",
            )
            commit_all(repo, "modify spec on branch")
            blocked_res = run_flow(repo, "implement", force=True)
            self.assertEqual(blocked_res.verdict, "NEEDS_HUMAN", blocked_res.run_data)
            self.assertEqual(blocked_res.run_data["escalation"]["reason"], "observe_only_agent_disallowed")

    def test_observe_only_thin_toml_blocks_implement_and_garden_work_at_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo_obs")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.txt").write_text("OK\n", encoding="utf-8")
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="observe_only", max_retries=0),
                encoding="utf-8",
            )
            commit_all(repo, "init observe_only thin toml")

            with self.assertRaisesRegex(DefinitionError, "observe_only"):
                run_flow(repo, "implement")

            issue_file = tmp_path / "issue.json"
            issue_file.write_text(
                json.dumps({"number": 7, "title": "Blocked issue", "body": "Should fail fast"}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(DefinitionError, "observe_only"):
                work_issue(repo, issue_file=issue_file, watch=False, dry_run=True, post_issue_updates=False)

            # Explicit --flow implement must also fail BEFORE touching GitHub labels/comments
            with patch("garden.control.work.mark_github_running") as mock_mark:
                with self.assertRaisesRegex(DefinitionError, "observe_only"):
                    work_issue(
                        repo,
                        issue_file=issue_file,
                        flow_name="implement",
                        watch=False,
                        dry_run=False,
                        post_issue_updates=True,
                    )
                mock_mark.assert_not_called()

    def test_worker_skips_observe_only_thin_toml_target_and_runs_propose_pr_thin_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stub = tmp_path / "stub_worker.py"
            stub.write_text("raise SystemExit(0)\n", encoding="utf-8")

            repo_obs = init_target_repo(tmp_path / "repo_obs", remote="https://github.com/example/obs.git")
            (repo_obs / "docs" / "specs").mkdir(parents=True)
            (repo_obs / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_obs / ".garden").mkdir()
            (repo_obs / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="observe_only", max_retries=0),
                encoding="utf-8",
            )
            commit_all(repo_obs, "init observe_only thin repo")

            repo_pr = init_target_repo(tmp_path / "repo_pr", remote="https://github.com/example/pr.git")
            (repo_pr / "docs" / "specs").mkdir(parents=True)
            (repo_pr / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_pr / ".garden").mkdir()
            (repo_pr / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="propose_pr", max_retries=1, agent_cmd=[sys.executable, str(stub)]),
                encoding="utf-8",
            )
            commit_all(repo_pr, "init propose_pr thin repo")

            targets = [
                WorkerTarget(
                    repo_id="repo-obs",
                    root=repo_obs,
                    repo_identity="github.com/example/obs",
                    gh_repo="github.com/example/obs",
                ),
                WorkerTarget(
                    repo_id="repo-pr",
                    root=repo_pr,
                    repo_identity="github.com/example/pr",
                    gh_repo="github.com/example/pr",
                ),
            ]
            polled_repos: list[str] = []
            resolved_flows: list[tuple[str, str]] = []
            failure_state: dict[str, dict[str, float]] = {}

            def _fake_open_prs(target: WorkerTarget):
                polled_repos.append(target.repo_id)
                return set(), True, ""

            def _fake_ready_issues(target: WorkerTarget, *, ready_label: str):
                return [
                    {
                        "number": 42,
                        "title": "Implement feature",
                        "url": "https://github.com/example/pr/issues/42",
                        "state": "OPEN",
                        "createdAt": "2026-12-01T00:00:00Z",
                        "labels": [{"name": ready_label}],
                    }
                ], True, ""

            def _fake_work_issue(target_root: Path, **kwargs):
                flow = _resolve_work_flow_name(
                    target_root,
                    kwargs.get("flow_name"),
                    approval_branch=kwargs.get("approval_branch", "main"),
                )
                resolved_flows.append((target_root.name, flow))
                return {
                    "verdict": "SATISFIED",
                    "pr_number": 99,
                    "pr_url": "https://github.com/example/pr/pull/99",
                    "exit_code": 0,
                }

            with (
                patch("garden.control.worker._fetch_open_linked_issue_numbers", side_effect=_fake_open_prs),
                patch("garden.control.worker._fetch_ready_issues", side_effect=_fake_ready_issues),
                patch("garden.control.worker._admit_issue_for_launch", return_value=(True, "ok", False)),
                patch("garden.control.worker._remove_ready_label", return_value=None),
                patch("garden.control.worker.work_issue", side_effect=_fake_work_issue),
            ):
                res = poll_worker_once(
                    targets,
                    require_authorized_labeler=False,
                    failure_state=failure_state,
                    watch=False,
                )

            self.assertEqual(res["exit_code"], 0, res)
            self.assertEqual(res["repo_errors"], [])
            self.assertEqual(polled_repos, ["repo-pr"])
            self.assertEqual(len(res["skipped_targets"]), 1)
            self.assertEqual(res["skipped_targets"][0]["repo"], "repo-obs")
            self.assertIn("observe_only", res["skipped_targets"][0]["reason"])
            self.assertEqual(failure_state, {})
            self.assertEqual(resolved_flows, [("repo_pr", "implement")])
            self.assertEqual(len(res["processed"]), 1)
            self.assertEqual(res["processed"][0]["repo"], "repo-pr")

    def test_pr_watch_works_with_thin_toml_synthesized_implement_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare = tmp_path / "origin.git"
            subprocess.run(["git", "init", "--bare", "--quiet", str(bare)], check=True)
            repo = init_target_repo(tmp_path / "repo_prw", remote=str(bare))
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.txt").write_text("OK\n", encoding="utf-8")

            fixer = tmp_path / "pr_fixer.py"
            fixer.write_text(
                "import json, os, pathlib\n"
                "pathlib.Path(os.environ['GARDEN_WORKTREE'], 'src/app.txt').write_text('OK\\n', encoding='utf-8')\n"
                "out = {'schema_version': 1, 'outcome': 'completed', 'summary': 'fixed', 'changed_files': ['src/app.txt'], 'usage': {'input_tokens': 5, 'output_tokens': 5, 'cost_usd': 0.01}}\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )

            (repo / ".garden").mkdir()
            (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
            (repo / ".garden" / "garden.toml").write_text(
                _thin_toml(mode="propose_pr", max_retries=1, agent_cmd=[sys.executable, str(fixer)]),
                encoding="utf-8",
            )
            commit_all(repo, "init main")
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)

            git(repo, "checkout", "-b", "feat/pr-91")
            (repo / "src" / "app.txt").write_text("BROKEN\n", encoding="utf-8")
            commit_all(repo, "pr commit")
            pr_head = git(repo, "rev-parse", "HEAD")
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "feat/pr-91"], check=True, capture_output=True)
            git(repo, "checkout", "main")

            poll_count = {"n": 0}

            def _fake_fetch(pr_num, *, cwd, gh_repo, trusted_bots, trusted_reviewers, permission_cache, fetch_failed_logs=True):
                poll_count["n"] += 1
                cur_remote = subprocess.run(
                    ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/feat/pr-91"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                if poll_count["n"] == 1:
                    return PrSnapshot(
                        number=91,
                        url="https://github.com/example/app/pull/91",
                        state="OPEN",
                        is_draft=False,
                        is_cross_repository=False,
                        mergeable="MERGEABLE",
                        merge_state_status="UNSTABLE",
                        head_ref_name="feat/pr-91",
                        base_ref_name="main",
                        head_ref_oid=pr_head,
                        checks=(PrCheckItem("unit", "failed", "FAILURE"),),
                        findings=(
                            PrReviewFinding(
                                finding_id="t91",
                                author="coderabbitai",
                                author_association="NONE",
                                path="src/app.txt",
                                line=1,
                                body="Set app.txt to OK.",
                            ),
                        ),
                    )
                return PrSnapshot(
                    number=91,
                    url="https://github.com/example/app/pull/91",
                    state="OPEN",
                    is_draft=False,
                    is_cross_repository=False,
                    mergeable="MERGEABLE",
                    merge_state_status="CLEAN",
                    head_ref_name="feat/pr-91",
                    base_ref_name="main",
                    head_ref_oid=cur_remote,
                    checks=(PrCheckItem("unit", "passed", "SUCCESS"),),
                    findings=(),
                )

            def _fake_label(pr_num, target_label, *, cwd, gh_repo=None):
                return {"added_labels": [target_label] if target_label else [], "removed_labels": [], "label_warning": None}

            with (
                patch("garden.control.pr_watch.fetch_pr_snapshot", side_effect=_fake_fetch),
                patch("garden.control.pr_watch._set_pr_managed_label", side_effect=_fake_label),
                patch("garden.control.pr_watch.time.sleep"),
            ):
                res = watch_pr(repo, 91, poll_interval_sec=1, max_rounds=2, trust_pr_code=True)

            self.assertEqual(res["exit_code"], 0, res)
            self.assertEqual(res["status"], "merge_ready", res)
            self.assertEqual(res["rounds_used"], 1)


if __name__ == "__main__":
    unittest.main()
