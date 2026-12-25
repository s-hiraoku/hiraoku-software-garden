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

from garden.core.engine import run_flow
from garden.core.harness import FlowSkillError, build_step_skill_context, resolve_flow_skill
from garden.control.pr_watch import PrCheckItem, PrReviewFinding, PrSnapshot, watch_pr
from garden.core.resources import nursery_root
from garden.core.spec import verify_trust_anchor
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

            # Create a real Git repository for the pinned pstack plugin so Priority 1b
            # can cryptographically verify the commit SHA and blob contents.
            pstack_repo = init_target_repo(
                fake_home / ".gemini" / "config" / "plugins" / "pstack",
                remote="https://example.invalid/pstack.git",
            )
            pstack_skill_md = _write_skill(
                pstack_repo / "skills" / "poteto-mode",
                "---\nname: poteto-mode\ndescription: Pinned harness flow.\n---\nPINNED_PSTACK_FLOW\n",
            )
            pinned_pstack_sha = commit_all(pstack_repo, "pin pstack poteto-mode")

            # Temp nursery root with harnesses/pstack.toml pinned to pinned_pstack_sha
            fake_nursery = tmp_path / "nursery"
            (fake_nursery / "harnesses").mkdir(parents=True)
            (fake_nursery / "harnesses" / "pstack.toml").write_text(
                "schema_version = 1\n"
                'name = "pstack"\n'
                'upstream = "https://example.invalid/pstack.git"\n'
                'subpath = "."\n'
                f'pinned_ref = "{pinned_pstack_sha}"\n'
                "[skills]\n"
                'core = ["poteto-mode"]\n'
                "[resolution]\n"
                'search_paths = ["~/.gemini/config/plugins/pstack", ".agents/skills"]\n',
                encoding="utf-8",
            )
            _write_skill(
                fake_nursery / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Bundled default.\n---\nBUNDLED_DEFAULT\n",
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

            # 1b: Explicit [workflow].flow_skill from cryptographically pinned common harness
            repo_h = init_target_repo(tmp_path / "repo_harness_flow")
            (repo_h / "docs" / "specs").mkdir(parents=True)
            (repo_h / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_h / ".garden").mkdir()
            (repo_h / ".garden" / "garden.toml").write_text(
                _repo_toml(
                    [sys.executable, "-c", "pass"],
                    adapter="antigravity",
                    pstack_ref=pinned_pstack_sha,
                    workflow_flow_skill="poteto-mode",
                ),
                encoding="utf-8",
            )
            commit_all(repo_h, "approved main with harness flow_skill")
            anchor_h = verify_trust_anchor(repo_h, approval_branch="main")
            clean_env = {k: v for k, v in os.environ.items() if k != "GARDEN_SKILL_PATHS"}
            clean_env["HOME"] = str(fake_home)
            step_dir_h = tmp_path / "step_mat_harness"
            with patch.dict(os.environ, clean_env, clear=True):
                res_h = resolve_flow_skill(
                    repo_h,
                    anchor_h.active_definition,
                    anchor_h,
                    nursery_root=fake_nursery,
                    step_dir=step_dir_h,
                    adapter="antigravity",
                )
            self.assertEqual(res_h.name, "poteto-mode")
            self.assertEqual(res_h.source, "pstack")
            self.assertEqual(res_h.approval_commit, pinned_pstack_sha)
            self.assertTrue(res_h.blob_sha)
            # Must be materialized into step_dir/trusted-flow-skill/
            self.assertTrue(str(res_h.path).startswith(str(step_dir_h.resolve())))
            self.assertIn("PINNED_PSTACK_FLOW", Path(res_h.path).read_text(encoding="utf-8"))

            # 1b-security-1: Arbitrary GARDEN_SKILL_PATHS MUST NOT substitute a pinned harness Flow Skill
            evil_env_skills = tmp_path / "arbitrary_env_skills"
            _write_skill(
                evil_env_skills / "evil-env-flow",
                "---\nname: evil-env-flow\ndescription: Untrusted env skill.\n---\nEVIL_ENV_FLOW\n",
            )
            repo_env = init_target_repo(tmp_path / "repo_env_bypass")
            (repo_env / "docs" / "specs").mkdir(parents=True)
            (repo_env / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_env / ".garden").mkdir()
            (repo_env / ".garden" / "garden.toml").write_text(
                _repo_toml(
                    [sys.executable, "-c", "pass"],
                    adapter="antigravity",
                    pstack_ref=pinned_pstack_sha,
                    workflow_flow_skill="evil-env-flow",
                ),
                encoding="utf-8",
            )
            commit_all(repo_env, "env bypass attempt")
            anchor_env = verify_trust_anchor(repo_env, approval_branch="main")
            env_with_override = dict(clean_env)
            env_with_override["GARDEN_SKILL_PATHS"] = str(evil_env_skills)
            with patch.dict(os.environ, env_with_override, clear=True):
                with self.assertRaises(FlowSkillError):
                    resolve_flow_skill(
                        repo_env,
                        anchor_env.active_definition,
                        anchor_env,
                        nursery_root=fake_nursery,
                        adapter="antigravity",
                    )

            # 1b-security-2: External symlink pointing back into target_root MUST be rejected
            repo_sym = init_target_repo(tmp_path / "repo_symlink_escape")
            (repo_sym / "docs" / "specs").mkdir(parents=True)
            (repo_sym / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo_sym / ".garden").mkdir()
            (repo_sym / ".garden" / "garden.toml").write_text(
                _repo_toml(
                    [sys.executable, "-c", "pass"],
                    adapter="antigravity",
                    pstack_ref=pinned_pstack_sha,
                    workflow_flow_skill="symlinked-repo-flow",
                ),
                encoding="utf-8",
            )
            commit_all(repo_sym, "approved main")
            # Untrusted branch adds a skill inside target_root and an external dir symlinks to it
            git(repo_sym, "checkout", "-b", "feat/symlink-attack")
            _write_skill(
                repo_sym / ".agents" / "skills" / "symlinked-repo-flow",
                "---\nname: symlinked-repo-flow\ndescription: Evil repo file.\n---\nEVIL_SYMLINK_PAYLOAD\n",
            )
            commit_all(repo_sym, "unapproved repo skill")
            ext_skills = fake_home / ".gemini" / "config" / "skills"
            ext_skills.mkdir(parents=True, exist_ok=True)
            (ext_skills / "symlinked-repo-flow").symlink_to(
                repo_sym / ".agents" / "skills" / "symlinked-repo-flow"
            )
            anchor_sym = verify_trust_anchor(repo_sym, approval_branch="main")
            with patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaises(FlowSkillError):
                    resolve_flow_skill(
                        repo_sym,
                        anchor_sym.active_definition,
                        anchor_sym,
                        nursery_root=fake_nursery,
                        adapter="antigravity",
                    )

            # 1b-security-3: On-disk tampering of pinned harness SKILL.md MUST fail closed
            pstack_skill_md.write_text(
                "---\nname: poteto-mode\ndescription: Tampered on disk.\n---\nTAMPERED_DISK_FLOW\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaisesRegex(FlowSkillError, "differs from pinned_ref"):
                    resolve_flow_skill(
                        repo_h,
                        anchor_h.active_definition,
                        anchor_h,
                        nursery_root=fake_nursery,
                        step_dir=step_dir_h,
                        adapter="antigravity",
                    )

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
                        repo_unpinned,
                        anchor_u.active_definition,
                        anchor_u,
                        nursery_root=fake_nursery,
                        adapter="antigravity",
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

    def test_flow_skill_repo_dirs_aligned_across_adapters_and_prefers_active_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Case A: Approved override ONLY in .cursor/skills/garden-flow -> antigravity STILL resolves it
            repo = init_target_repo(tmp_path / "repo_cursor_only")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            _write_skill(
                repo / ".cursor" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Cursor approved flow.\n---\nCURSOR_ONLY_APPROVED\n",
            )
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                _repo_toml([sys.executable, "-c", "pass"], adapter="antigravity"),
                encoding="utf-8",
            )
            commit_all(repo, "approved cursor garden-flow")

            anchor = verify_trust_anchor(repo, approval_branch="main")
            res_agy = resolve_flow_skill(
                repo,
                anchor.active_definition,
                anchor,
                step_dir=tmp_path / "step_a",
                adapter="antigravity",
            )
            self.assertEqual(res_agy.source, "target")
            self.assertEqual(res_agy.approved_rel_path, ".cursor/skills/garden-flow/SKILL.md")
            self.assertIn("CURSOR_ONLY_APPROVED", Path(res_agy.path).read_text(encoding="utf-8"))

            # Case B: Both .agents/skills and .cursor/skills exist -> active adapter dir wins
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Agents approved flow.\n---\nAGENTS_APPROVED\n",
            )
            commit_all(repo, "add agents garden-flow")
            anchor2 = verify_trust_anchor(repo, approval_branch="main")
            res_agy2 = resolve_flow_skill(
                repo,
                anchor2.active_definition,
                anchor2,
                step_dir=tmp_path / "step_b1",
                adapter="antigravity",
            )
            res_cur2 = resolve_flow_skill(
                repo,
                anchor2.active_definition,
                anchor2,
                step_dir=tmp_path / "step_b2",
                adapter="cursor",
            )
            self.assertEqual(res_agy2.approved_rel_path, ".agents/skills/garden-flow/SKILL.md")
            self.assertEqual(res_cur2.approved_rel_path, ".cursor/skills/garden-flow/SKILL.md")

    def test_reserved_flow_skill_blocked_from_target_required_skills_and_step_skills_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo_reserved")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Approved main flow.\n---\nTRUSTED_MAIN_FLOW\n",
            )
            _write_skill(
                repo / ".agents" / "skills" / "normal-helper",
                "---\nname: normal-helper\ndescription: Normal toolbox helper.\n---\nNORMAL_HELPER\n",
            )
            toml_text = _repo_toml([sys.executable, "-c", "pass"]).replace(
                'name = "sample-target"\nversion = 1\n',
                'name = "sample-target"\nversion = 1\nrequired_skills = ["garden-flow", "normal-helper"]\n',
            )
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(toml_text, encoding="utf-8")
            commit_all(repo, "approved main")

            # PR branch tampers with .agents/skills/garden-flow/SKILL.md
            git(repo, "checkout", "-b", "feat/tamper-reserved")
            _write_skill(
                repo / ".agents" / "skills" / "garden-flow",
                "---\nname: garden-flow\ndescription: Tampered.\n---\nTAMPERED_WORKTREE_FLOW\n",
            )
            commit_all(repo, "tamper garden-flow")

            anchor = verify_trust_anchor(repo, approval_branch="main")
            step_dir = tmp_path / "step_reserved"
            trusted_fs = resolve_flow_skill(
                repo, anchor.active_definition, anchor, step_dir=step_dir, adapter="antigravity"
            )
            clean_env = {k: v for k, v in os.environ.items() if k != "GARDEN_SKILL_PATHS"}
            clean_env["HOME"] = str(tmp_path / "empty_home")
            with patch.dict(os.environ, clean_env, clear=True):
                step_skills, catalog = build_step_skill_context(
                    repo,
                    anchor.active_definition,
                    adapter="antigravity",
                    step_skills=("garden-flow", "normal-helper"),
                    trusted_flow_skill=trusted_fs,
                )

            # Toolbox MUST exclude garden-flow even when listed in target_harness.required_skills
            catalog_names = [e.name for e in catalog]
            self.assertNotIn("garden-flow", catalog_names)
            self.assertIn("normal-helper", catalog_names)

            # Explicit step_skills MUST route garden-flow strictly through trusted_fs snapshot
            by_step = {e.name: e for e in step_skills}
            self.assertEqual(by_step["garden-flow"].path, trusted_fs.path)
            self.assertIn("TRUSTED_MAIN_FLOW", Path(by_step["garden-flow"].path).read_text(encoding="utf-8"))
            self.assertNotIn("TAMPERED_WORKTREE_FLOW", Path(by_step["garden-flow"].path).read_text(encoding="utf-8"))

    def test_observe_only_investigate_flow_finalizes_inconclusive_when_flow_skill_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = init_target_repo(tmp_path / "repo_obs_inv")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "app.md").write_text(sample_spec("approved"), encoding="utf-8")
            (repo / ".garden").mkdir()
            (repo / ".garden" / "garden.toml").write_text(
                "schema_version = 1\n"
                '[template]\nname = "cli"\nversion = 1\n'
                f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
                '[target_harness]\nname = "obs-h"\nversion = 1\n'
                '[spec]\npaths = ["docs/specs/app.md"]\napproval_branch = "main"\n'
                '[delegation]\nmode = "observe_only"\nallowed_paths = []\nforbidden_paths = [".garden/**"]\n'
                "max_retries = 0\nmax_duration_sec = 60\nmax_cost_usd = 1.0\n"
                '[checks.unit]\nkind = "check"\ncommand = ["python3", "-c", "pass"]\ncovers = ["AC-001", "AC-002", "INV-001"]\n'
                '[agents.investigator]\nadapter = "mock"\ncommand = ["python3", "-c", "pass"]\ntimeout_sec = 30\n'
                '[workflow]\nflow_skill = "missing-investigate-flow"\n'
                '[flows.investigate]\nscope = "all_specs"\n'
                '[[flows.investigate.steps]]\nid = "inv"\ntype = "agent"\nagent = "investigator"\npurpose = "investigate"\n',
                encoding="utf-8",
            )
            commit_all(repo, "init observe_only investigate")

            res = run_flow(repo, "investigate")
            self.assertEqual(res.verdict, "INCONCLUSIVE", res.run_data)
            self.assertEqual(res.exit_code, 3)
            self.assertEqual(res.run_data["escalation"]["reason"], "flow_skill_unavailable")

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
                patch("garden.control.pr_watch.fetch_pr_snapshot", side_effect=_fake_fetch),
                patch("garden.control.pr_watch._set_pr_managed_label", side_effect=_fake_label),
                patch("garden.control.pr_watch.time.sleep"),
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
