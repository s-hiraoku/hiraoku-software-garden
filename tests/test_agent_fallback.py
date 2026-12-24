"""Tests for multi-agent worker defaults (claude/gemini) and automatic rate-limit fallback."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from garden import __version__
from garden.adapters import (
    AgentResponse,
    AgentUsage,
    classify_agent_fallback_reason,
    resolve_agent_candidates,
)
from garden.definition import DefinitionError, load_definition_bytes
from garden.doctor import run_cloud_worker_doctor
from garden.engine import run_flow
from garden.hub import _render_hub_worker_workflow, init_hub, read_worker_config
from garden.pr_watch import PrCheckItem, PrSnapshot, _run_pr_fix_round
from garden.work import work_issue
from garden.worker import run_worker


PSTACK_SHA = "7a583913eb1b8d1a0ee76753d1a2cf072e7b54f9"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_repo_with_claude_and_gemini(
    repo_dir: Path,
    *,
    claude_script: Path,
    gemini_script: Path,
    default_agent: str = "claude",
    fallback_agents: list[str] | None = None,
    claude_executable: str | None = None,
    gemini_executable: str | None = None,
) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "config", "user.email", "test@example.com")

    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "app.py").write_text("VALUE = 'before'\n", encoding="utf-8")

    (repo_dir / "docs" / "specs").mkdir(parents=True)
    (repo_dir / "docs" / "specs" / "app.md").write_text(
        "---\n"
        "spec_id: app\n"
        "version: 1\n"
        "status: approved\n"
        "title: App Spec\n"
        'owner: "@tester"\n'
        "---\n\n"
        "## Acceptance Criteria\n"
        "- **AC-001**: VALUE is updated to 'after'.\n",
        encoding="utf-8",
    )

    check_script = repo_dir / "check_app.py"
    check_script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "text = Path('src/app.py').read_text(encoding='utf-8')\n"
        "sys.exit(0 if \"VALUE = 'after'\" in text else 1)\n",
        encoding="utf-8",
    )

    claude_cmd = (
        [claude_executable]
        if claude_executable is not None
        else [sys.executable, str(claude_script)]
    )
    gemini_cmd = (
        [gemini_executable]
        if gemini_executable is not None
        else [sys.executable, str(gemini_script)]
    )
    fb_list = ["gemini"] if fallback_agents is None else fallback_agents

    (repo_dir / ".garden").mkdir()
    (repo_dir / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
    (repo_dir / ".garden" / "garden.toml").write_text(
        "schema_version = 1\n\n"
        "[template]\n"
        'name = "cli"\n'
        "version = 2\n\n"
        "[common_harness]\n"
        'name = "pstack"\n'
        f'ref = "{PSTACK_SHA}"\n\n'
        "[target_harness]\n"
        'name = "app-harness"\n'
        "version = 1\n\n"
        "[spec]\n"
        'paths = ["docs/specs/app.md"]\n'
        'approval_branch = "main"\n\n'
        "[delegation]\n"
        'mode = "propose_pr"\n'
        'allowed_paths = ["src/**"]\n'
        'forbidden_paths = [".garden/**", "docs/specs/**"]\n'
        "max_retries = 1\n"
        "max_duration_sec = 120\n"
        "max_cost_usd = 2.0\n\n"
        "[checks.verify_app]\n"
        'kind = "check"\n'
        f"command = {json.dumps([sys.executable, 'check_app.py'])}\n"
        'covers = ["AC-001"]\n'
        'status = "active"\n\n'
        "[agents.claude]\n"
        'adapter = "claude"\n'
        f"command = {json.dumps(claude_cmd)}\n"
        "timeout_sec = 30\n"
        "max_cost_usd = 1.5\n\n"
        "[agents.gemini]\n"
        'adapter = "gemini"\n'
        f"command = {json.dumps(gemini_cmd)}\n"
        "timeout_sec = 30\n"
        "allow_unknown_cost = true\n\n"
        "[workflow]\n"
        f"default_agent = {json.dumps(default_agent)}\n"
        f"fallback_agents = {json.dumps(fb_list)}\n",
        encoding="utf-8",
    )

    # Install pstack core skills in both claude & gemini project-local skill dirs
    for rel_root in (".claude/skills", ".gemini/skills", ".agents/skills"):
        for skill_name in (
            "poteto-mode",
            "correct",
            "create-verification-skill",
            "maintain-verification-skill",
        ):
            sdir = repo_dir / rel_root / skill_name
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(
                f"---\nname: {skill_name}\ndescription: test skill\n---\n# {skill_name}\n",
                encoding="utf-8",
            )

    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial approved repo")
    return repo_dir


def _write_claude_rate_limit_stub(path: Path) -> None:
    path.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({\n"
        "  'type': 'result',\n"
        "  'subtype': 'error_during_execution',\n"
        "  'is_error': True,\n"
        "  'result': \"You've hit your limit · resets 5pm (UTC)\",\n"
        "  'total_cost_usd': 0.0,\n"
        "  'usage': {'input_tokens': 0, 'output_tokens': 0},\n"
        "}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )


def _write_gemini_success_stub(path: Path, marker_file: Path | None = None) -> None:
    marker_code = (
        f"Path({str(marker_file)!r}).write_text('gemini_ran', encoding='utf-8')\n"
        if marker_file is not None
        else ""
    )
    path.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "_ = sys.stdin.read()\n"
        f"{marker_code}"
        "Path('src/app.py').write_text(\"VALUE = 'after'\\n\", encoding='utf-8')\n"
        "inner = '```json\\n' + json.dumps({\n"
        "  'schema_version': 1,\n"
        "  'outcome': 'completed',\n"
        "  'summary': 'gemini updated VALUE',\n"
        "  'changed_files': ['src/app.py'],\n"
        "}) + '\\n```'\n"
        "print(json.dumps({\n"
        "  'session_id': 'gem-1',\n"
        "  'response': inner,\n"
        "  'stats': {'models': {'gemini-2.5-pro': {'tokens': {'prompt': 200, 'candidates': 50}}}},\n"
        "}))\n",
        encoding="utf-8",
    )


def _write_claude_success_stub(path: Path, marker_file: Path | None = None) -> None:
    marker_code = (
        f"Path({str(marker_file)!r}).write_text('claude_ran', encoding='utf-8')\n"
        if marker_file is not None
        else ""
    )
    path.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "_ = sys.stdin.read()\n"
        f"{marker_code}"
        "Path('src/app.py').write_text(\"VALUE = 'after'\\n\", encoding='utf-8')\n"
        "inner = '```json\\n' + json.dumps({\n"
        "  'schema_version': 1,\n"
        "  'outcome': 'completed',\n"
        "  'summary': 'claude updated VALUE',\n"
        "  'changed_files': ['src/app.py'],\n"
        "}) + '\\n```'\n"
        "print(json.dumps({\n"
        "  'type': 'result',\n"
        "  'result': inner,\n"
        "  'model': 'claude-sonnet',\n"
        "  'total_cost_usd': 0.12,\n"
        "  'usage': {'input_tokens': 150, 'output_tokens': 60},\n"
        "}))\n",
        encoding="utf-8",
    )


def _write_gemini_rate_limit_stub(path: Path) -> None:
    path.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'Quota exceeded'}}))\n"
        "sys.stderr.write('RetryableQuotaError: 429 RESOURCE_EXHAUSTED\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )


class FallbackClassifierUnitTests(unittest.TestCase):
    def test_classifies_provider_rate_limit_overloaded_auth_unavailable_timeout(self) -> None:
        claude_rl = AgentResponse(
            outcome="failed",
            summary="claude adapter did not emit a valid Garden JSON response (exit_code=1): You've hit your limit",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="claude",
                response=claude_rl,
                exit_code=1,
                stdout='{"type":"result","is_error":true,"result":"You\'ve hit your limit"}',
            ),
            "rate_limit",
        )

        gemini_rl = AgentResponse(
            outcome="failed",
            summary="gemini adapter did not emit a valid Garden JSON response (exit_code=1)",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="gemini",
                response=gemini_rl,
                exit_code=1,
                stderr="Error 429 RESOURCE_EXHAUSTED: Quota exceeded for model",
            ),
            "rate_limit",
        )

        overloaded = AgentResponse(
            outcome="failed",
            summary="claude adapter did not emit a valid Garden JSON response (exit_code=1)",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="claude",
                response=overloaded,
                exit_code=1,
                stderr='API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}',
            ),
            "service_overloaded",
        )

        auth_err = AgentResponse(
            outcome="failed",
            summary="claude adapter did not emit a valid Garden JSON response (exit_code=1)",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="claude",
                response=auth_err,
                exit_code=1,
                stderr="Error: OAuth token has expired. Please run /login.",
            ),
            "auth_error",
        )

        gemini_oauth_err = AgentResponse(
            outcome="failed",
            summary="gemini adapter did not emit a valid Garden JSON response (exit_code=1)",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="gemini",
                response=gemini_oauth_err,
                exit_code=1,
                stderr="Error: invalid_grant: Token has been expired or revoked.",
            ),
            "auth_error",
        )

        missing_cli = AgentResponse(
            outcome="failed",
            summary="agent command unavailable: [Errno 2] No such file or directory: 'claude'",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="claude", response=missing_cli, exit_code=None
            ),
            "agent_unavailable",
        )

        timed_out = AgentResponse(
            outcome="failed",
            summary="agent command timed out after 300s",
        )
        self.assertEqual(
            classify_agent_fallback_reason(
                adapter="claude", response=timed_out, exit_code=None
            ),
            "timeout",
        )

    def test_never_falls_back_on_structured_task_failure_or_spec_decision(self) -> None:
        # Agent returned a valid Garden JSON response mentioning "rate limit" in its summary
        structured_fail = AgentResponse(
            outcome="failed",
            summary="could not fix test_rate_limit_handler because fixture is broken",
        )
        self.assertIsNone(
            classify_agent_fallback_reason(
                adapter="claude",
                response=structured_fail,
                exit_code=0,
                stdout='{"schema_version":1,"outcome":"failed","summary":"rate limit test failed"}',
            )
        )

        for outcome in ("completed", "needs_spec_decision", "blocked"):
            resp = AgentResponse(outcome=outcome, summary="rate limit mentioned")
            self.assertIsNone(
                classify_agent_fallback_reason(
                    adapter="claude",
                    response=resp,
                    exit_code=0,
                    stderr="429 rate limit",
                )
            )

        tamper = AgentResponse(
            outcome="failed",
            summary="refusing symlinked agent step artifact: rate limit",
        )
        self.assertIsNone(
            classify_agent_fallback_reason(
                adapter="claude", response=tamper, exit_code=1, stderr="429"
            )
        )


class ConfigAndCandidateResolutionTests(unittest.TestCase):
    def _sample_definition(self, extra_workflow: str = "") -> object:
        raw = (
            "schema_version = 1\n"
            '[template]\nname = "cli"\nversion = 2\n'
            f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
            '[target_harness]\nname = "h"\nversion = 1\n'
            '[spec]\npaths = ["docs/specs/app.md"]\napproval_branch = "main"\n'
            '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
            "forbidden_paths = []\nmax_retries = 1\nmax_duration_sec = 60\nmax_cost_usd = 2.0\n"
            '[checks.c1]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-001"]\n'
            '[agents.claude_cli]\nadapter = "claude"\ncommand = ["claude", "-p", "{prompt}"]\n'
            '[agents.gemini_cli]\nadapter = "gemini"\ncommand = ["gemini", "-p", "go"]\nallow_unknown_cost = true\n'
            f"{extra_workflow}\n"
        )
        return load_definition_bytes(raw.encode("utf-8"))

    def test_workflow_fallback_agents_validated_and_deduped(self) -> None:
        defn = self._sample_definition(
            '[workflow]\ndefault_agent = "claude_cli"\nfallback_agents = ["gemini_cli", "gemini_cli"]\n'
        )
        self.assertEqual(defn.workflow.default_agent, "claude_cli")
        self.assertEqual(defn.workflow.fallback_agents, ("gemini_cli",))

        with self.assertRaisesRegex(DefinitionError, "workflow.fallback_agents: unknown agent 'nope'"):
            self._sample_definition(
                '[workflow]\ndefault_agent = "claude_cli"\nfallback_agents = ["nope"]\n'
            )

    def test_resolve_candidates_supports_adapter_matching_and_configurable_default(self) -> None:
        defn = self._sample_definition(
            '[workflow]\ndefault_agent = "claude_cli"\nfallback_agents = ["gemini_cli"]\n'
        )
        # Worker default = "claude" matches adapter="claude" -> claude_cli, fallback "gemini" -> gemini_cli
        cands = resolve_agent_candidates(
            defn,
            worker_default_agent="claude",
            fallback_refs=("gemini",),
            strict_primary=False,
        )
        self.assertEqual([c.name for c in cands], ["claude_cli", "gemini_cli"])

        # Switching default to "gemini" with fallback "claude" flips order cleanly
        cands_flipped = resolve_agent_candidates(
            defn,
            worker_default_agent="gemini",
            fallback_refs=("claude",),
            strict_primary=False,
        )
        self.assertEqual([c.name for c in cands_flipped], ["gemini_cli", "claude_cli"])

        # Strict CLI override rejects unknown agent
        with self.assertRaisesRegex(ValueError, "unknown agent 'ghost'"):
            resolve_agent_candidates(defn, primary_ref="ghost", strict_primary=True)

    def test_worker_config_reads_default_agent_and_fallback_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            init_hub(
                hub_dir,
                hub_id="agent-hub",
                nursery_ref=f"v{__version__}",
                with_worker_workflow=True,
            )
            cfg = read_worker_config(hub_dir / "garden.toml")
            self.assertEqual(cfg.default_agent, "gemini")
            self.assertEqual(cfg.fallback_agents, ("claude",))

            # Workflow supports multi-adapter pstack sync, Gemini OAuth restore, GOOGLE_CLOUD_PROJECT, and agent overrides
            wf = _render_hub_worker_workflow(hub_id="agent-hub", nursery_ref=f"v{__version__}")
            self.assertIn("for ad in \"${ADAPTERS[@]}\"; do", wf)
            self.assertIn("Restore Gemini OAuth credentials", wf)
            self.assertIn("GEMINI_OAUTH_CREDS_JSON: ${{ secrets.GEMINI_OAUTH_CREDS_JSON }}", wf)
            self.assertIn("GOOGLE_CLOUD_PROJECT: ${{ vars.GOOGLE_CLOUD_PROJECT }}", wf)
            self.assertIn("GOOGLE_API_KEY: ${{ secrets.GOOGLE_API_KEY }}", wf)
            self.assertIn("WORKER_AGENT: ${{ inputs.agent || vars.GARDEN_WORKER_AGENT }}", wf)
            self.assertIn("WORKER_FALLBACK_AGENTS: ${{ vars.GARDEN_WORKER_FALLBACK_AGENTS }}", wf)
            self.assertIn("@google/gemini-cli", wf)

            # Verify the embedded Gemini OAuth restore script writes 0600 oauth_creds.json and preserves settings.json
            marker = "          python3 - <<'PY'\n"
            start = wf.index(marker) + len(marker)
            end = wf.index("\n          PY\n", start)
            restore_script = "\n".join(
                line[10:] if line.startswith("          ") else line
                for line in wf[start:end].splitlines()
            )
            fake_home = Path(tmp) / "fake-home"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".gemini" / "settings.json").write_text(
                json.dumps({"mcpServers": {"playwright": {"command": "npx"}}}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-c", restore_script],
                env={
                    "HOME": str(fake_home),
                    "GEMINI_OAUTH_CREDS_JSON": json.dumps({"refresh_token": "rt-test", "access_token": "at-test"}),
                    "GEMINI_GOOGLE_ACCOUNTS_JSON": json.dumps({"active": "user@example.com"}),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            creds_file = fake_home / ".gemini" / "oauth_creds.json"
            self.assertTrue(creds_file.is_file())
            self.assertEqual(creds_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(creds_file.read_text(encoding="utf-8"))["refresh_token"], "rt-test")
            acct_file = fake_home / ".gemini" / "google_accounts.json"
            self.assertEqual(acct_file.stat().st_mode & 0o777, 0o600)
            restored_settings = json.loads((fake_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(restored_settings["security"]["auth"]["selectedType"], "oauth-personal")
            self.assertIn("playwright", restored_settings["mcpServers"])

            # Empty default_agent rejected
            bad = hub_dir / "bad.toml"
            bad.write_text('[worker]\ndefault_agent = "  "\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "default_agent"):
                read_worker_config(bad)


class EngineAndPrWatchFallbackTests(unittest.TestCase):
    def test_engine_falls_back_from_claude_rate_limit_to_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_rl.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            gemini_marker = tmp_path / "gemini.ran"
            _write_claude_rate_limit_stub(claude_stub)
            _write_gemini_success_stub(gemini_stub, marker_file=gemini_marker)

            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
                default_agent="claude",
                fallback_agents=["gemini"],
            )
            res = run_flow(repo, "implement", force=True)
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            self.assertTrue(gemini_marker.is_file())
            assert res.run_dir is not None
            step_json = json.loads(
                (res.run_dir / "steps" / "01-implement" / "step.json").read_text(encoding="utf-8")
            )
            self.assertEqual(step_json["agent"], "gemini")
            self.assertEqual(step_json["adapter"], "gemini")
            self.assertEqual(step_json["primary_agent"], "claude")
            self.assertTrue(step_json["fallback_used"])
            self.assertEqual(len(step_json["fallback_attempts"]), 1)
            self.assertEqual(step_json["fallback_attempts"][0]["agent"], "claude")
            self.assertEqual(step_json["fallback_attempts"][0]["fallback_reason"], "rate_limit")

    def test_engine_configurable_default_gemini_falls_back_to_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_ok.py"
            gemini_stub = tmp_path / "gemini_rl.py"
            claude_marker = tmp_path / "claude.ran"
            _write_claude_success_stub(claude_stub, marker_file=claude_marker)
            _write_gemini_rate_limit_stub(gemini_stub)

            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
                default_agent="claude",
                fallback_agents=["gemini"],
            )
            # Override default to gemini and fallback to claude
            res = run_flow(
                repo,
                "implement",
                force=True,
                agent_name="gemini",
                fallback_agents=("claude",),
                fallback_agents_strict=True,
            )
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            self.assertTrue(claude_marker.is_file())
            assert res.run_dir is not None
            step_json = json.loads(
                (res.run_dir / "steps" / "01-implement" / "step.json").read_text(encoding="utf-8")
            )
            self.assertEqual(step_json["agent"], "claude")
            self.assertEqual(step_json["primary_agent"], "gemini")
            self.assertEqual(step_json["fallback_attempts"][0]["fallback_reason"], "rate_limit")
            # Zero-token failed gemini attempt must not poison claude's known cost
            self.assertAlmostEqual(res.run_data["usage"]["cost_usd"], 0.12)
            self.assertFalse(res.run_data["usage"]["cost_unknown"])

    def test_engine_falls_back_when_claude_cli_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "unused.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            _write_gemini_success_stub(gemini_stub)

            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
                claude_executable="garden-nonexistent-claude-bin-xyz",
            )
            res = run_flow(repo, "implement", force=True)
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            assert res.run_dir is not None
            step_json = json.loads(
                (res.run_dir / "steps" / "01-implement" / "step.json").read_text(encoding="utf-8")
            )
            self.assertEqual(step_json["agent"], "gemini")
            self.assertEqual(
                step_json["fallback_attempts"][0]["fallback_reason"], "agent_unavailable"
            )

    def test_engine_falls_back_when_claude_skills_missing_but_gemini_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_ok.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            gemini_marker = tmp_path / "gemini_harness.ran"
            _write_claude_success_stub(claude_stub)
            _write_gemini_success_stub(gemini_stub, marker_file=gemini_marker)

            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
            )
            # Remove claude skills while keeping gemini skills intact
            shutil.rmtree(repo / ".claude")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "remove claude skills")

            res = run_flow(repo, "implement", force=True)
            self.assertEqual(res.verdict, "SATISFIED", res.run_data)
            self.assertTrue(gemini_marker.is_file())
            assert res.run_dir is not None
            step_json = json.loads(
                (res.run_dir / "steps" / "01-implement" / "step.json").read_text(encoding="utf-8")
            )
            self.assertEqual(step_json["agent"], "gemini")
            self.assertEqual(
                step_json["fallback_attempts"][0]["fallback_reason"],
                "harness_requirements_missing",
            )

    def test_engine_does_not_fall_back_on_spec_decision_or_dirty_worktree_or_guard_violation(self) -> None:
        # 1) needs_spec_decision -> must NOT invoke gemini
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_nsd.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            gemini_marker = tmp_path / "gemini.ran"
            claude_stub.write_text(
                "import json, sys\n"
                "_ = sys.stdin.read()\n"
                "inner = '```json\\n' + json.dumps({\n"
                "  'schema_version': 1, 'outcome': 'needs_spec_decision',\n"
                "  'summary': 'ambiguous', 'question': {'prompt': 'A or B?'}\n"
                "}) + '\\n```'\n"
                "print(json.dumps({'type': 'result', 'result': inner, 'total_cost_usd': 0.01}))\n",
                encoding="utf-8",
            )
            _write_gemini_success_stub(gemini_stub, marker_file=gemini_marker)
            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo1", claude_script=claude_stub, gemini_script=gemini_stub
            )
            res = run_flow(repo, "implement", force=True)
            self.assertEqual(res.verdict, "NEEDS_HUMAN")
            self.assertFalse(gemini_marker.exists())

        # 2) Claude mutates worktree THEN fails with 429 -> must NOT fall back on dirty worktree
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_dirty_rl.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            gemini_marker = tmp_path / "gemini.ran"
            claude_stub.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "_ = sys.stdin.read()\n"
                "Path('src/app.py').write_text(\"VALUE = 'partial'\\n\", encoding='utf-8')\n"
                "print(json.dumps({'type': 'result', 'is_error': True, 'result': '429 rate limit exceeded'}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            _write_gemini_success_stub(gemini_stub, marker_file=gemini_marker)
            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo2", claude_script=claude_stub, gemini_script=gemini_stub
            )
            res = run_flow(repo, "implement", force=True)
            self.assertEqual(res.verdict, "NEEDS_HUMAN")
            self.assertFalse(gemini_marker.exists())

        # 3) Budget gate blocks -> must NOT fall back
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_ok.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            gemini_marker = tmp_path / "gemini.ran"
            _write_claude_success_stub(claude_stub)
            _write_gemini_success_stub(gemini_stub, marker_file=gemini_marker)
            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo3", claude_script=claude_stub, gemini_script=gemini_stub
            )
            res = run_flow(
                repo,
                "implement",
                force=True,
                before_agent_step=lambda _info: (False, "daily_cost_exceeded"),
            )
            self.assertEqual(res.verdict, "NEEDS_HUMAN")
            self.assertFalse(gemini_marker.exists())

    def test_pr_watch_fix_round_falls_back_from_claude_rate_limit_to_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_rl.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            _write_claude_rate_limit_stub(claude_stub)
            # Keep the stub's writes strictly inside the PR worktree so it works under
            # Linux bwrap (--ro-bind / /) as well as macOS sandbox-exec.
            _write_gemini_success_stub(gemini_stub)

            origin = tmp_path / "origin.git"
            _git(tmp_path, "init", "--bare", str(origin))

            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
            )
            _git(repo, "remote", "add", "origin", str(origin))
            _git(repo, "push", "-u", "origin", "main")
            _git(repo, "checkout", "-b", "garden/pr-fix-test")
            (repo / "src" / "app.py").write_text("VALUE = 'broken'\n", encoding="utf-8")
            _git(repo, "add", "src/app.py")
            _git(repo, "commit", "-m", "pr commit")
            pr_head = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "-u", "origin", "garden/pr-fix-test")
            _git(repo, "checkout", "main")

            snapshot = PrSnapshot(
                number=7,
                url="https://github.com/org/repo/pull/7",
                state="OPEN",
                is_draft=False,
                is_cross_repository=False,
                head_ref_name="garden/pr-fix-test",
                head_ref_oid=pr_head,
                base_ref_name="main",
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
                review_decision="",
                checks=(
                    PrCheckItem(
                        name="ci-test",
                        status="failed",
                        conclusion="FAILURE",
                        details_url="",
                        log_excerpt="AssertionError: expected after",
                    ),
                ),
                findings=(),
                review_pending=False,
                review_threads_complete=True,
            )
            round_res = _run_pr_fix_round(
                repo,
                snapshot,
                round_num=1,
                flow_name="implement",
                agent_name=None,
                approval_branch="main",
                cumulative_cost_known=0.0,
                unaddressed_findings=[],
                trust_pr_code=True,
                worker_default_agent="claude",
                fallback_agents=("gemini",),
            )
            self.assertEqual(round_res["outcome"], "pushed", round_res)
            self.assertEqual(
                _git(origin, "show", "garden/pr-fix-test:src/app.py"),
                "VALUE = 'after'",
            )
            pr_runs = list((repo / ".garden" / "runs").glob("pr-watch-7-*"))
            self.assertTrue(pr_runs)
            fb_response = pr_runs[0] / "agent" / "fallback-01-gemini" / "response.json"
            self.assertTrue(fb_response.is_file())
            self.assertEqual(round_res["agent"], "gemini")
            self.assertEqual(round_res["primary_agent"], "claude")
            self.assertTrue(round_res["fallback_used"])
            self.assertEqual(round_res["fallback_attempts"][0]["fallback_reason"], "rate_limit")


class WorkerDoctorAndWiringTests(unittest.TestCase):
    def test_cloud_doctor_warns_when_only_fallback_or_primary_is_available_and_errors_when_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tmp_path / "hub"
            hub.mkdir()
            state_dir = tmp_path / "state"
            state_dir.mkdir()
            garden_dir = hub / "gardens" / "app"
            garden_dir.mkdir(parents=True)
            (garden_dir / "specs").mkdir()
            (garden_dir / "specs" / "app.md").write_text(
                "---\nspec_id: app\nversion: 1\nstatus: approved\ntitle: App\nowner: '@t'\n---\n- **AC-001**: ok\n",
                encoding="utf-8",
            )
            python_bin = Path(sys.executable).name
            (garden_dir / "garden.toml").write_text(
                "schema_version = 1\n"
                '[template]\nname = "cli"\nversion = 2\n'
                f'[common_harness]\nname = "pstack"\nref = "{PSTACK_SHA}"\n'
                '[target_harness]\nname = "h"\nversion = 1\n'
                '[spec]\npaths = ["specs/app.md"]\napproval_branch = "main"\n'
                '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
                "forbidden_paths = []\nmax_retries = 1\nmax_duration_sec = 60\nmax_cost_usd = 2.0\n"
                '[checks.c1]\nkind = "check"\ncommand = ["true"]\ncovers = ["AC-001"]\n'
                f'[agents.claude]\nadapter = "claude"\ncommand = [{json.dumps(python_bin)}, "-c", "pass"]\n'
                f'[agents.gemini]\nadapter = "gemini"\ncommand = [{json.dumps(python_bin)}, "-c", "pass"]\nallow_unknown_cost = true\n'
                '[workflow]\ndefault_agent = "claude"\nfallback_agents = ["gemini"]\n',
                encoding="utf-8",
            )
            catalog = hub / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "doc-hub"\n\n'
                '[worker]\nrunner_id = "cloud-ci"\n'
                'default_agent = "claude"\nfallback_agents = ["gemini"]\n\n'
                f'[worker.state]\nbackend = "directory"\npath = {json.dumps(str(state_dir))}\n\n'
                '[repositories.app]\nmode = "external"\n'
                'remote = "https://github.com/org/app.git"\n'
                'description = "Example app"\n'
                'garden_dir = "gardens/app"\n',
                encoding="utf-8",
            )
            _git(hub, "init", "-b", "main")
            _git(hub, "config", "user.name", "Test")
            _git(hub, "config", "user.email", "t@example.com")
            _git(hub, "add", ".")
            _git(hub, "commit", "-m", "init hub")

            base_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY")
            }
            clean_home = tmp_path / "clean-home"
            clean_home.mkdir()
            base_env["HOME"] = str(clean_home)

            with (
                mock.patch("garden.doctor._check_gh_version", return_value=(True, "gh 2.60.0")),
                mock.patch("garden.doctor._check_cloud_machine_identity", return_value=("bot", None)),
            ):
                # 1) Both Claude and Gemini auth present -> ok
                with mock.patch.dict(
                    os.environ,
                    {**base_env, "CLAUDE_CODE_OAUTH_TOKEN": "tok", "GEMINI_API_KEY": "gkey"},
                    clear=True,
                ):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 0, [i.to_dict() for i in items])
                self.assertEqual(by_id["agent_env_allow"].status, "ok")

                # 1b) Gemini subscription OAuth file (~/.gemini/oauth_creds.json) with NO GEMINI_API_KEY -> ok!
                oauth_home = tmp_path / "oauth-home"
                (oauth_home / ".gemini").mkdir(parents=True)
                (oauth_home / ".gemini" / "oauth_creds.json").write_text(
                    json.dumps({"refresh_token": "rt-sub"}), encoding="utf-8"
                )
                with mock.patch.dict(
                    os.environ,
                    {**base_env, "HOME": str(oauth_home), "CLAUDE_CODE_OAUTH_TOKEN": "tok"},
                    clear=True,
                ):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 0, [i.to_dict() for i in items])
                self.assertEqual(by_id["agent_env_allow"].status, "ok")

                # 1c) Only Gemini subscription OAuth (no Claude auth, no GEMINI_API_KEY) -> warn, exit 0
                with mock.patch.dict(
                    os.environ,
                    {**base_env, "HOME": str(oauth_home)},
                    clear=True,
                ):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 0, [i.to_dict() for i in items])
                self.assertEqual(by_id["agent_env_allow"].status, "warn")
                self.assertIn("fallback/alternate agent ready: gemini", by_id["agent_env_allow"].detail)

                # 2) Only Gemini auth present (Claude missing) -> warn, exit 0
                with mock.patch.dict(
                    os.environ,
                    {**base_env, "GEMINI_API_KEY": "gkey"},
                    clear=True,
                ):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 0, [i.to_dict() for i in items])
                self.assertEqual(by_id["agent_env_allow"].status, "warn")
                self.assertIn("fallback/alternate agent ready: gemini", by_id["agent_env_allow"].detail)

                # 2b) Only Claude auth present (Gemini fallback missing) -> warn, exit 0
                with mock.patch.dict(
                    os.environ,
                    {**base_env, "CLAUDE_CODE_OAUTH_TOKEN": "tok"},
                    clear=True,
                ):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 0, [i.to_dict() for i in items])
                self.assertEqual(by_id["agent_env_allow"].status, "warn")
                self.assertIn("fallback/alternate agent ready: claude", by_id["agent_env_allow"].detail)

                # 3) Neither Claude nor Gemini auth present -> error, exit 1
                with mock.patch.dict(os.environ, base_env, clear=True):
                    code, items = run_cloud_worker_doctor(catalog, skip_network=False)
                by_id = {i.id: i for i in items}
                self.assertEqual(code, 1)
                self.assertEqual(by_id["agent_env_allow"].status, "error")

    def test_work_issue_and_worker_forward_default_and_fallback_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_stub = tmp_path / "claude_rl.py"
            gemini_stub = tmp_path / "gemini_ok.py"
            _write_claude_rate_limit_stub(claude_stub)
            _write_gemini_success_stub(gemini_stub)
            repo = _init_repo_with_claude_and_gemini(
                tmp_path / "repo",
                claude_script=claude_stub,
                gemini_script=gemini_stub,
                default_agent="claude",
                fallback_agents=[],
            )
            issue_file = tmp_path / "issue.json"
            issue_file.write_text(
                json.dumps(
                    {
                        "number": 9,
                        "title": "Test fallback via work_issue",
                        "body": "Update VALUE",
                        "url": "https://github.com/org/repo/issues/9",
                        "labels": ["garden:ready"],
                        "comments": [],
                    }
                ),
                encoding="utf-8",
            )
            # Target definition has fallback_agents=[], so fallback MUST come from work_issue arg
            res = work_issue(
                repo,
                issue_file=issue_file,
                worker_default_agent="claude",
                fallback_agents=("gemini",),
                watch=False,
                dry_run=True,
                post_issue_updates=False,
            )
            self.assertEqual(res["verdict"], "SATISFIED", res)

            # Verify run_worker reads [worker].default_agent & fallback_agents and passes them to poll_worker_once
            hub_dir = tmp_path / "hub"
            hub_dir.mkdir()
            catalog = hub_dir / "garden.toml"
            catalog.write_text(
                '[hub]\nid = "w-hub"\n\n'
                '[worker]\ndefault_agent = "claude"\nfallback_agents = ["gemini"]\n\n'
                '[repositories]\n',
                encoding="utf-8",
            )
            _git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
            captured: dict[str, object] = {}

            def _fake_poll(*args, **kwargs):
                captured.update(kwargs)
                return {
                    "status": "idle",
                    "dry_run": True,
                    "targets_checked": ["repo"],
                    "skipped_targets": [],
                    "eligible_count": 0,
                    "processed": [],
                    "skipped_issues": [],
                    "repo_errors": [],
                    "stop_requested": False,
                    "exit_code": 0,
                }

            with mock.patch("garden.worker.poll_worker_once", side_effect=_fake_poll):
                run_worker(
                    targets=[repo],
                    catalog_path=catalog,
                    dry_run=True,
                    once=True,
                    lock_file=tmp_path / "worker.lock",
                )
            self.assertEqual(captured.get("worker_default_agent"), "claude")
            self.assertEqual(captured.get("fallback_agents"), ("gemini",))

    def test_gemini_oauth_secrets_excluded_from_env_and_sandboxed_from_checks(self) -> None:
        from garden.env_sanitize import build_allowed_env
        from garden.pr_watch import _resolve_pr_sandbox_prefix

        src = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/h",
            "GEMINI_OAUTH_CREDS_JSON": '{"refresh_token":"secret"}',
            "GEMINI_GOOGLE_ACCOUNTS_JSON": '{"active":"a@b.c"}',
            "GOOGLE_CLOUD_PROJECT": "my-proj",
        }
        agent_env = build_allowed_env(
            kind="agent",
            adapter="gemini",
            env_allow=("GEMINI_OAUTH_CREDS_JSON", "GOOGLE_CLOUD_PROJECT"),
            env_allow_declared=True,
            source_env=src,
        )
        self.assertNotIn("GEMINI_OAUTH_CREDS_JSON", agent_env)
        self.assertNotIn("GEMINI_GOOGLE_ACCOUNTS_JSON", agent_env)
        self.assertEqual(agent_env.get("GOOGLE_CLOUD_PROJECT"), "my-proj")

        check_env = build_allowed_env(
            kind="check",
            env_allow=("GEMINI_OAUTH_CREDS_JSON",),
            source_env=src,
        )
        self.assertNotIn("GEMINI_OAUTH_CREDS_JSON", check_env)

        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            with tempfile.TemporaryDirectory() as tmp:
                wt = Path(tmp) / "wt"
                sd = Path(tmp) / "sd"
                wt.mkdir()
                sd.mkdir()
                chk_sbx = _resolve_pr_sandbox_prefix(wt, sd, allow_network=False)
                assert chk_sbx is not None
                self.assertIn(".gemini/oauth_creds.json", chk_sbx[-1])
                claude_sbx = _resolve_pr_sandbox_prefix(wt, sd, allow_network=True, adapter="claude")
                assert claude_sbx is not None
                self.assertIn(".gemini/oauth_creds.json", claude_sbx[-1])
                gemini_sbx = _resolve_pr_sandbox_prefix(wt, sd, allow_network=True, adapter="gemini")
                assert gemini_sbx is not None
                self.assertNotIn(".gemini/oauth_creds.json", gemini_sbx[-1])


if __name__ == "__main__":
    unittest.main()
