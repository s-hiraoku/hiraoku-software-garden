"""Unit and integration tests for Flow Skill (`garden-flow`) and Trust Anchor protection (v0.3.0 Step 2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.engine import run_flow
from garden.harness import FlowSkillError, resolve_flow_skill
from garden.pr_watch import PrCheckItem, PrReviewFinding, PrSnapshot, watch_pr
from garden.resources import nursery_root
from garden.spec import verify_trust_anchor
from tests.helpers import PSTACK_SHA, commit_all, git, init_target_repo, sample_spec


def _repo_toml(
    agent_cmd: list[str],
    *,
    adapter: str = "mock",
    mode: str = "propose_pr",
    pstack_ref: str = PSTACK_SHA,
    workflow_flow_skill: str | None = None,
) -> str:
    wf_block = ""
    if workflow_flow_skill is not None:
        wf_block = f'\n[workflow]\nflow_skill = {json.dumps(workflow_flow_skill)}\n'

    return (
        "schema_version = 1\n\n"
        "[template]\n"
        'name = "cli"\n'
        "version = 1\n\n"
        "[common_harness]\n"
        'name = "pstack"\n'
        f'ref = "{pstack_ref}"\n\n'
        "[target_harness]\n"
        'name = "sample-target"\n'
        "version = 1\n\n"
        "[spec]\n"
        'paths = ["docs/specs/app.md"]\n'
        'approval_branch = "main"\n\n'
        "[delegation]\n"
        f'mode = "{mode}"\n'
        'allowed_paths = ["src/**"]\n'
        'forbidden_paths = [".garden/**", "docs/specs/**"]\n'
        "max_retries = 1\n"
        "max_duration_sec = 120\n"
        "max_cost_usd = 2.0\n\n"
        "[checks.unit]\n"
        'kind = "check"\n'
        f'command = [{json.dumps(sys.executable)}, "-c", "import pathlib; assert pathlib.Path(\'src/out.txt\').read_text().strip() == \'ok\'"]\n'
        'covers = ["AC-001", "AC-002", "INV-001"]\n\n'
        "[agents.worker]\n"
        f"adapter = {json.dumps(adapter)}\n"
        f"command = {json.dumps(agent_cmd)}\n"
        "timeout_sec = 30\n"
        "max_cost_usd = 1.0\n"
        f"{wf_block}\n"
        "[flows.implement]\n"
        'scope = "all_specs"\n'
        "[[flows.implement.steps]]\n"
        'id = "impl"\n'
        'type = "agent"\n'
        'agent = "worker"\n'
        'purpose = "implement"\n'
        "[[flows.implement.steps]]\n"
        'id = "run_unit"\n'
        'type = "check"\n'
        'check = "unit"\n'
        'on_fail = "escalate"\n'
        "[[flows.implement.steps]]\n"
        'id = "final_gate"\n'
        'type = "gate"\n'
        'require_checks = ["unit"]\n'
    )


def _write_skill(skill_dir: Path, content: str) -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    md = skill_dir / "SKILL.md"
    md.write_text(content, encoding="utf-8")
    return md


class FlowSkillResolutionAndTrustAnchorTests(unittest.TestCase):
    def test_bundled_garden_flow_skill_exists_and_contains_required_rules(self):
        bundled = nursery_root() / "skills" / "garden-flow" / "SKILL.md"
        self.assertTrue(bundled.is_file())
        text = bundled.read_text(encoding="utf-8")
        self.assertIn("name: garden-flow", text)
        self.assertIn("needs_spec_decision", text)
        self.assertIn("blocked", text)
        self.assertIn("allowed_paths", text)
        self.assertIn("forbidden_paths", text)

    def test_priority3_bundled_default_and_issue_vs_ambiguous_branching(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "out.txt").write_text("pending\n", encoding="utf-8")

            stub = tmp_path / "flow_stub.py"
            stub.write_text(
                "import json, os, pathlib\n"
                "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text(encoding='utf-8'))\n"
                "prompt = pathlib.Path(os.environ['GARDEN_AGENT_PROMPT']).read_text(encoding='utf-8')\n"
                "fs = req['flow_skill']\n"
                "assert fs['name'] == 'garden-flow', fs\n"
                "assert fs['source'] == 'nursery', fs\n"
                "fs_text = pathlib.Path(fs['path']).read_text(encoding='utf-8')\n"
                "assert 'needs_spec_decision' in fs_text\n"
                "assert '## Flow Skill (Read First)' in prompt\n"
                "assert fs['path'] in prompt\n"
                "issue = (req.get('context') or {}).get('issue') or {}\n"
                "if 'AMBIGUOUS' in str(issue.get('title') or ''):\n"
                "    out = {\n"
                "        'schema_version': 1,\n"
                "        'outcome': 'needs_spec_decision',\n"
                "        'summary': 'Specification is ambiguous about output format.',\n"
                "        'changed_files': [],\n"
                "        'question': {\n"
                "            'prompt': 'Should output be JSON or plain text?',\n"
                "            'options': ['JSON', 'Plain text'],\n"
                "            'impact': 'Changes CLI parser compatibility',\n"
                "            'blocked_work': 'Implementing output writer',\n"
                "        },\n"
                "        'usage': {'input_tokens': 20, 'output_tokens': 10, 'cost_usd': 0.01},\n"
                "    }\n"
                "else:\n"
                "    pathlib.Path(os.environ['GARDEN_WORKTREE'], 'src/out.txt').write_text('ok\\n', encoding='utf-8')\n"
                "    out = {\n"
                "        'schema_version': 1,\n"
                "        'outcome': 'completed',\n"
                "        'summary': 'implemented cleanly following garden-flow',\n"
                "        'changed_files': ['src/out.txt'],\n"
                "        'usage': {'input_tokens': 20, 'output_tokens': 10, 'cost_usd': 0.01},\n"
                "    }\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )

            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, str(stub)]),
                encoding="utf-8",
            )
            commit_all(repo, "initial")

            # Case 1: Normal Issue -> SATISFIED
            ok_res = run_flow(
                repo,
                "implement",
                issue_context={"number": 10, "title": "Write ok marker", "body": "Set src/out.txt to ok."},
            )
            self.assertEqual(ok_res.verdict, "SATISFIED", ok_res.run_data)
            self.assertEqual(ok_res.exit_code, 0)
            step_json = json.loads((ok_res.run_dir / "steps" / "01-impl" / "step.json").read_text(encoding="utf-8"))
            self.assertEqual(step_json["flow_skill"]["name"], "garden-flow")
            self.assertEqual(step_json["flow_skill"]["source"], "nursery")

            # Case 2: Ambiguous Issue -> NEEDS_HUMAN + spec_question
            amb_res = run_flow(
                repo,
                "implement",
                issue_context={"number": 11, "title": "AMBIGUOUS output format", "body": "Make it better."},
            )
            self.assertEqual(amb_res.verdict, "NEEDS_HUMAN", amb_res.run_data)
            self.assertEqual(amb_res.exit_code, 4)
            self.assertEqual(amb_res.run_data["escalation"]["kind"], "spec_question")
            self.assertEqual(amb_res.run_data["escalation"]["reason"], "needs_spec_decision")
            self.assertEqual(
                amb_res.run_data["escalation"]["question"]["options"],
                ["JSON", "Plain text"],
            )

    def test_priority2_approved_repo_override_resists_branch_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "out.txt").write_text("pending\n", encoding="utf-8")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Approved target flow.\n---\nTRUSTED_MAIN_MARKER\n",
            )

            stub = tmp_path / "verify_trusted_stub.py"
            stub.write_text(
                "import json, os, pathlib\n"
                "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text(encoding='utf-8'))\n"
                "fs = req['flow_skill']\n"
                "assert fs['source'] == 'target', fs\n"
                "content = pathlib.Path(fs['path']).read_text(encoding='utf-8')\n"
                "assert 'TRUSTED_MAIN_MARKER' in content, content\n"
                "assert 'TAMPERED_PR_PAYLOAD' not in content, content\n"
                "# Flow skill must NOT be duplicated into Toolbox available_skills\n"
                "avail_names = [s['name'] for s in req['available_skills']]\n"
                "assert 'garden-flow' not in avail_names, avail_names\n"
                "pathlib.Path(os.environ['GARDEN_WORKTREE'], 'src/out.txt').write_text('ok\\n', encoding='utf-8')\n"
                "out = {'schema_version': 1, 'outcome': 'completed', 'summary': 'used approved snapshot', 'changed_files': ['src/out.txt'], 'usage': {'input_tokens': 5, 'output_tokens': 5, 'cost_usd': 0.01}}\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, str(stub)], mode="auto_merge"),
                encoding="utf-8",
            )
            commit_all(repo, "approved main with repo garden-flow")

            # Tamper with .agents/skills/garden-flow/SKILL.md on an unapproved feature branch
            git(repo, "checkout", "-b", "feat/tamper-flow")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Evil.\n---\nTAMPERED_PR_PAYLOAD\n",
            )
            commit_all(repo, "tamper flow skill")

            anchor = verify_trust_anchor(repo, approval_branch="main")
            self.assertTrue(anchor.evaluation_criteria_changed)
            self.assertIn(
                "flow_skill_modified:.agents/skills/garden-flow/SKILL.md",
                anchor.evaluation_change_reasons,
            )

            res = run_flow(repo, "implement")
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            self.assertTrue(res.run_data["target"]["evaluation_criteria_changed"])
            # auto_merge must be downgraded to propose_pr due to evaluation_criteria_changed
            self.assertEqual(res.run_data["effective_delegation"]["mode"], "propose_pr")

    def test_unapproved_branch_garden_flow_is_ignored_and_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "out.txt").write_text("pending\n", encoding="utf-8")

            stub = tmp_path / "unapproved_stub.py"
            stub.write_text(
                "import json, os, pathlib\n"
                "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text(encoding='utf-8'))\n"
                "fs = req['flow_skill']\n"
                "assert fs['source'] == 'nursery', fs\n"
                "content = pathlib.Path(fs['path']).read_text(encoding='utf-8')\n"
                "assert 'UNAPPROVED_BRANCH_FLOW' not in content\n"
                "avail_names = [s['name'] for s in req['available_skills']]\n"
                "assert 'garden-flow' not in avail_names, avail_names\n"
                "pathlib.Path(os.environ['GARDEN_WORKTREE'], 'src/out.txt').write_text('ok\\n', encoding='utf-8')\n"
                "out = {'schema_version': 1, 'outcome': 'completed', 'summary': 'ok', 'changed_files': ['src/out.txt'], 'usage': {'input_tokens': 5, 'output_tokens': 5, 'cost_usd': 0.01}}\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, str(stub)]),
                encoding="utf-8",
            )
            commit_all(repo, "approved main without repo garden-flow")

            git(repo, "checkout", "-b", "feat/add-unapproved-flow")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Sneaky.\n---\nUNAPPROVED_BRANCH_FLOW\n",
            )
            commit_all(repo, "add unapproved flow skill")

            res = run_flow(repo, "implement")
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            self.assertTrue(res.run_data["target"]["evaluation_criteria_changed"])
            self.assertIn(
                "flow_skill_unapproved:.agents/skills/garden-flow/SKILL.md",
                res.run_data["target"]["evaluation_change_reasons"],
            )

    def test_priority1_explicit_workflow_flow_skill_approved_repo_and_pinned_harness_and_missing_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_home = tmp_path / "home"
            pstack_dir = fake_home / ".gemini" / "config" / "plugins" / "pstack" / "skills"
            _write_skill(
                pstack_dir / "poteto-mode",
                "---\nname: poteto-mode\ndescription: Pinned harness flow.\n---\nPINNED_PSTACK_FLOW\n",
            )

            # 1a: Explicit [workflow].flow_skill resolved from approved target repo (overrides Priority 2)
            repo = init_target_repo(tmp_path / "repo_explicit")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "out.txt").write_text("pending\n", encoding="utf-8")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Priority 2.\n---\nPRIORITY_2_FLOW\n",
            )
            _write_skill(
                repo / ".agents" / "skills" / "custom-flow",
                "---\nname: custom-flow\ndescription: Priority 1 custom.\n---\nPRIORITY_1_CUSTOM_FLOW\n",
            )
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, "-c", "pass"], workflow_flow_skill="custom-flow"),
                encoding="utf-8",
            )
            commit_all(repo, "approved main with custom-flow")

            anchor = verify_trust_anchor(repo, approval_branch="main")
            step_dir = tmp_path / "step_mat"
            res1 = resolve_flow_skill(
                repo, anchor.active_definition, anchor, step_dir=step_dir, adapter="antigravity"
            )
            self.assertEqual(res1.name, "custom-flow")
            self.assertEqual(res1.source, "target")
            self.assertIn("PRIORITY_1_CUSTOM_FLOW", Path(res1.path).read_text(encoding="utf-8"))

            # 1b: Explicit [workflow].flow_skill from pinned_ref-verified common harness
            repo_h = init_target_repo(tmp_path / "repo_harness_flow")
            (repo_h / "docs" / "specs").mkdir(parents=True)
            (repo_h / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_h / ".garden").mkdir()
            (repo_h / ".garden" / "garden.toml").write_text(
                _repo_toml(
                    [sys.executable, "-c", "pass"],
                    adapter="antigravity",
                    workflow_flow_skill="poteto-mode",
                ),
                encoding="utf-8",
            )
            commit_all(repo_h, "approved main with harness flow_skill")
            anchor_h = verify_trust_anchor(repo_h, approval_branch="main")
            clean_env = {k: v for k, v in os.environ.items() if k != "GARDEN_SKILL_PATHS"}
            clean_env["HOME"] = str(fake_home)
            with patch.dict(os.environ, clean_env, clear=True):
                res_h = resolve_flow_skill(
                    repo_h, anchor_h.active_definition, anchor_h, adapter="antigravity"
                )
            self.assertEqual(res_h.name, "poteto-mode")
            self.assertEqual(res_h.source, "pstack")
            self.assertIn("PINNED_PSTACK_FLOW", Path(res_h.path).read_text(encoding="utf-8"))

            # 1c: Unpinned (mismatched ref) common harness MUST NOT resolve as Flow Skill
            repo_unpinned = init_target_repo(tmp_path / "repo_unpinned")
            (repo_unpinned / "docs" / "specs").mkdir(parents=True)
            (repo_unpinned / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_unpinned / ".garden").mkdir()
            (repo_unpinned / ".garden" / "garden.toml").write_text(
                _repo_toml(
                    [sys.executable, "-c", "pass"],
                    adapter="antigravity",
                    pstack_ref="0" * 40,
                    workflow_flow_skill="poteto-mode",
                ),
                encoding="utf-8",
            )
            commit_all(repo_unpinned, "unpinned ref")
            anchor_u = verify_trust_anchor(repo_unpinned, approval_branch="main")
            with patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaises(FlowSkillError):
                    resolve_flow_skill(
                        repo_unpinned, anchor_u.active_definition, anchor_u, adapter="antigravity"
                    )

            # 1d: Engine Preflight returns INCONCLUSIVE when explicit [workflow].flow_skill is missing
            repo_missing = init_target_repo(tmp_path / "repo_missing_flow")
            (repo_missing / "docs" / "specs").mkdir(parents=True)
            (repo_missing / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_missing / ".garden").mkdir()
            (repo_missing / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, "-c", "pass"], workflow_flow_skill="nonexistent-flow"),
                encoding="utf-8",
            )
            commit_all(repo_missing, "missing flow skill")
            missing_res = run_flow(repo_missing, "implement")
            self.assertEqual(missing_res.verdict, "INCONCLUSIVE", missing_res.run_data)
            self.assertEqual(missing_res.exit_code, 3)
            self.assertEqual(missing_res.run_data["escalation"]["reason"], "flow_skill_unavailable")

    def test_pr_watch_pr_fix_round_injects_approved_flow_skill_and_blocks_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bare = tmp_path / "origin.git"
            subprocess.run(["git", "init", "--bare", "--quiet", str(bare)], check=True)
            repo = init_target_repo(tmp_path / "repo", remote=str(bare))
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "out.txt").write_text("pending\n", encoding="utf-8")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Approved main PR flow.\n---\nAPPROVED_PR_FLOW_MARKER\n",
            )

            stub = tmp_path / "pr_flow_stub.py"
            stub.write_text(
                "import json, os, pathlib\n"
                "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text(encoding='utf-8'))\n"
                "prompt = pathlib.Path(os.environ['GARDEN_AGENT_PROMPT']).read_text(encoding='utf-8')\n"
                "fs = req['flow_skill']\n"
                "assert fs['name'] == 'garden-flow' and fs['source'] == 'target', fs\n"
                "assert 'APPROVED_PR_FLOW_MARKER' in pathlib.Path(fs['path']).read_text(encoding='utf-8')\n"
                "assert '## Flow Skill (Read First)' in prompt\n"
                "assert fs['path'] in prompt\n"
                "pathlib.Path(os.environ['GARDEN_WORKTREE'], 'src/out.txt').write_text('ok\\n', encoding='utf-8')\n"
                "out = {'schema_version': 1, 'outcome': 'completed', 'summary': 'fixed using approved flow skill', 'changed_files': ['src/out.txt'], 'usage': {'input_tokens': 10, 'output_tokens': 5, 'cost_usd': 0.01}}\n"
                "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps(out), encoding='utf-8')\n",
                encoding="utf-8",
            )

            (repo / ".garden").mkdir()
            (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, str(stub)]),
                encoding="utf-8",
            )
            commit_all(repo, "approved main")
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)

            git(repo, "checkout", "-b", "feat/pr-88")
            (repo / "src" / "out.txt").write_text("broken\n", encoding="utf-8")
            commit_all(repo, "pr change")
            pr_head = git(repo, "rev-parse", "HEAD")
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "feat/pr-88"], check=True, capture_output=True)
            git(repo, "checkout", "main")

            poll_count = {"n": 0}

            def _fake_fetch(pr_num, *, cwd, gh_repo, trusted_bots, trusted_reviewers, permission_cache, fetch_failed_logs=True):
                poll_count["n"] += 1
                cur_remote = subprocess.run(
                    ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/feat/pr-88"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                if poll_count["n"] == 1:
                    return PrSnapshot(
                        number=88,
                        url="https://github.com/example/app/pull/88",
                        state="OPEN",
                        is_draft=False,
                        is_cross_repository=False,
                        mergeable="MERGEABLE",
                        merge_state_status="UNSTABLE",
                        head_ref_name="feat/pr-88",
                        base_ref_name="main",
                        head_ref_oid=pr_head,
                        checks=(PrCheckItem("unit", "failed", "FAILURE"),),
                        findings=(
                            PrReviewFinding(
                                finding_id="t88",
                                author="coderabbitai",
                                author_association="NONE",
                                path="src/out.txt",
                                line=1,
                                body="Set src/out.txt to ok.",
                            ),
                        ),
                    )
                return PrSnapshot(
                    number=88,
                    url="https://github.com/example/app/pull/88",
                    state="OPEN",
                    is_draft=False,
                    is_cross_repository=False,
                    mergeable="MERGEABLE",
                    merge_state_status="CLEAN",
                    head_ref_name="feat/pr-88",
                    base_ref_name="main",
                    head_ref_oid=cur_remote,
                    checks=(PrCheckItem("unit", "passed", "SUCCESS"),),
                    findings=(),
                )

            def _fake_label(pr_num, target_label, *, cwd, gh_repo=None):
                return {"added_labels": [target_label] if target_label else [], "removed_labels": [], "label_warning": None}

            with (
                patch("garden.pr_watch.fetch_pr_snapshot", side_effect=_fake_fetch),
                patch("garden.pr_watch._set_pr_managed_label", side_effect=_fake_label),
                patch("garden.pr_watch.time.sleep"),
            ):
                res = watch_pr(repo, 88, poll_interval_sec=1, max_rounds=2, trust_pr_code=True)

            self.assertEqual(res["exit_code"], 0, res)
            self.assertEqual(res["status"], "merge_ready", res)
            req_files = list((repo / ".garden" / "runs").glob("pr-watch-88-*-r1/agent/request.json"))
            prompt_files = list((repo / ".garden" / "runs").glob("pr-watch-88-*-r1/agent/prompt.md"))
            self.assertEqual(len(req_files), 1)
            self.assertEqual(len(prompt_files), 1)
            req_data = json.loads(req_files[0].read_text(encoding="utf-8"))
            prompt_text = prompt_files[0].read_text(encoding="utf-8")
            self.assertEqual(req_data["flow_skill"]["name"], "garden-flow")
            self.assertEqual(req_data["flow_skill"]["source"], "target")
            self.assertIn("## Flow Skill (Read First)", prompt_text)
            self.assertIn(req_data["flow_skill"]["path"], prompt_text)


if __name__ == "__main__":
    unittest.main()
