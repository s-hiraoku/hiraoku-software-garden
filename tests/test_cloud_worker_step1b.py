"""Regression tests for MVP-11 Step 1b: allowlist env sanitization and worker PR-care / --no-watch split."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import garden.control.worker as worker
from garden.core.definition import DefinitionError, load_definition_bytes
from garden.core.engine import run_flow
from garden.core.env_sanitize import PAY_PER_USE_ENV_KEYS, build_allowed_env
from garden.control.work import work_issue
from tests.helpers import commit_all, init_target_repo


_MIN_TOML_PREFIX = """schema_version = 1

[template]
name = "cli"
version = 1

[common_harness]
name = "pstack"
ref = "0000000000000000000000000000000000000000"

[target_harness]
name = "demo"
version = 1

[spec]
paths = ["docs/spec.md"]
approval_branch = "main"

[delegation]
mode = "propose_pr"
allowed_paths = ["src/**"]
forbidden_paths = [".garden/**"]
max_retries = 1
max_duration_sec = 60
"""


class TestEnvAllowDefinitionAndSanitization(unittest.TestCase):
    def test_definition_parses_and_validates_env_allow_for_checks_and_agents(self) -> None:
        raw = (
            _MIN_TOML_PREFIX
            + """
[checks.unit]
kind = "check"
command = ["python3", "-c", "pass"]
covers = ["AC-001"]
env_allow = ["CHECK_FLAG", "CHECK_FLAG", "CUSTOM_PORT"]

[agents.claude]
adapter = "claude"
command = ["claude", "-p", "{prompt}"]
env_allow = ["ANTHROPIC_API_KEY"]

[agents.locked_down]
adapter = "codex"
command = ["codex", "exec"]
env_allow = []

[workflow]
default_agent = "claude"
"""
        )
        defn = load_definition_bytes(raw.encode("utf-8"))
        self.assertEqual(defn.checks["unit"].env_allow, ("CHECK_FLAG", "CUSTOM_PORT"))
        self.assertEqual(defn.agents["claude"].env_allow, ("ANTHROPIC_API_KEY",))
        self.assertTrue(defn.agents["claude"].env_allow_declared)
        self.assertEqual(defn.agents["locked_down"].env_allow, ())
        self.assertTrue(defn.agents["locked_down"].env_allow_declared)

    def test_definition_rejects_invalid_or_forbidden_env_allow_keys(self) -> None:
        bad_snippets = [
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["GH_TOKEN"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["GITHUB_TOKEN"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["GARDEN_TARGET_TOKEN"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["GARDEN_STATE_TOKEN"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["SSH_AUTH_SOCK"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["ANTHROPIC_API_KEY"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["OPENAI_API_KEY"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["GEMINI_API_KEY"]\n',
            '[checks.unit]\ncommand = ["true"]\nenv_allow = ["1INVALID"]\n',
            '[checks.unit]\ncommand = ["true"]\n[agents.a]\nadapter = "claude"\ncommand = ["true"]\nenv_allow = ["GH_TOKEN"]\n',
            '[checks.unit]\ncommand = ["true"]\n[agents.a]\nadapter = "claude"\ncommand = ["true"]\nenv_allow = ["BAD=NAME"]\n',
        ]
        for snippet in bad_snippets:
            with self.assertRaises(DefinitionError, msg=f"expected DefinitionError for:\n{snippet}"):
                load_definition_bytes((_MIN_TOML_PREFIX + "\n" + snippet).encode("utf-8"))

    def test_build_allowed_env_strict_allowlist_and_adapter_fallback(self) -> None:
        fake_env = {
            "PATH": "/usr/bin",
            "HOME": "/home/runner",
            "GH_TOKEN": "ghp_secret",
            "GITHUB_TOKEN": "ghs_secret",
            "GARDEN_TARGET_TOKEN": "target_secret",
            "GARDEN_STATE_TOKEN": "state_secret",
            "AWS_SECRET_ACCESS_KEY": "aws_secret",
            "ANTHROPIC_API_KEY": "sk-ant",
            "CLAUDE_CODE_OAUTH_TOKEN": "subscription",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "OPENAI_API_KEY": "sk-openai",
            "UNLISTED_VAR": "nope",
            "CHECK_OPT": "yes",
        }
        # 1. Check receives ONLY baseline + explicit non-credential env_allow (never provider keys or tokens)
        chk = build_allowed_env(
            kind="check",
            env_allow=("CHECK_OPT", "GH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
            source_env=fake_env,
        )
        self.assertEqual(chk, {"PATH": "/usr/bin", "HOME": "/home/runner", "CHECK_OPT": "yes"})

        # 2. Agent with explicit env_allow gets ONLY those keys + baseline (even omits other adapter defaults)
        ag_explicit = build_allowed_env(
            kind="agent",
            adapter="claude",
            env_allow=("CHECK_OPT",),
            env_allow_declared=True,
            source_env=fake_env,
        )
        self.assertEqual(ag_explicit, {"PATH": "/usr/bin", "HOME": "/home/runner", "CHECK_OPT": "yes"})

        # 3. Agent with explicit empty env_allow = [] gets ZERO provider keys
        ag_empty = build_allowed_env(
            kind="agent",
            adapter="claude",
            env_allow=(),
            env_allow_declared=True,
            source_env=fake_env,
        )
        self.assertEqual(ag_empty, {"PATH": "/usr/bin", "HOME": "/home/runner"})

        # 4. Agent omitting env_allow falls back to its own adapter defaults only
        ag_default = build_allowed_env(
            kind="agent",
            adapter="claude",
            env_allow=(),
            env_allow_declared=False,
            source_env=fake_env,
        )
        self.assertEqual(
            ag_default,
            {"PATH": "/usr/bin", "HOME": "/home/runner", "CLAUDE_CODE_OAUTH_TOKEN": "subscription"},
        )

    def test_pay_per_use_keys_never_reach_a_subprocess_even_when_listed(self) -> None:
        source = {key: "x" for key in PAY_PER_USE_ENV_KEYS} | {"PATH": "/usr/bin"}
        for adapter in ("claude", "codex", "gemini", "antigravity", "custom", "mock"):
            for declared in (True, False):
                with self.subTest(adapter=adapter, declared=declared):
                    env = build_allowed_env(
                        kind="agent",
                        adapter=adapter,
                        env_allow=tuple(PAY_PER_USE_ENV_KEYS) if declared else (),
                        env_allow_declared=declared,
                        source_env=source,
                    )
                    self.assertEqual(env, {"PATH": "/usr/bin"})


class TestRealSubprocessEnvIsolationInWorkAndRun(unittest.TestCase):
    def test_run_flow_strips_write_tokens_from_both_agent_and_check_subprocesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = init_target_repo(Path(tmp) / "app", remote="https://github.com/s-hiraoku/app.git")
            (root / "src").mkdir(parents=True)
            (root / "src" / "flag.txt").write_text("before\n", encoding="utf-8")
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "spec.md").write_text(
                "---\n"
                "spec_id: env-spec\n"
                "version: 1\n"
                "status: approved\n"
                "title: Env Isolation\n"
                "---\n\n"
                "- **AC-001**: Both agent and check run with allowlisted env only.\n",
                encoding="utf-8",
            )
            (root / ".garden").mkdir(parents=True)
            agent_script = root / ".garden" / "fake_agent.py"
            agent_script.write_text(
                "import json, os\n"
                "from pathlib import Path\n"
                "for forbidden in ('GH_TOKEN', 'GITHUB_TOKEN', 'GARDEN_TARGET_TOKEN', 'GARDEN_STATE_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'CHECK_ONLY_FLAG'):\n"
                "    assert forbidden not in os.environ, f'agent leaked {forbidden}'\n"
                "assert os.environ.get('AGENT_ONLY_KEY') == 'agent-ok'\n"
                "Path('src/flag.txt').write_text('after\\n', encoding='utf-8')\n"
                "Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(json.dumps({'schema_version': 1, 'outcome': 'completed', 'summary': 'ok', 'usage': {'cost_usd': 0.01}}), encoding='utf-8')\n",
                encoding="utf-8",
            )
            check_script = root / ".garden" / "fake_check.py"
            check_script.write_text(
                "import os\n"
                "from pathlib import Path\n"
                "for forbidden in ('GH_TOKEN', 'GITHUB_TOKEN', 'GARDEN_TARGET_TOKEN', 'GARDEN_STATE_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'AGENT_ONLY_KEY'):\n"
                "    assert forbidden not in os.environ, f'check leaked {forbidden}'\n"
                "assert os.environ.get('CHECK_ONLY_FLAG') == 'check-ok'\n"
                "assert Path('src/flag.txt').read_text(encoding='utf-8').strip() == 'after'\n",
                encoding="utf-8",
            )
            (root / ".garden" / "garden.toml").write_text(
                _MIN_TOML_PREFIX
                + f"""
[checks.verify_env]
kind = "check"
command = [{json.dumps(sys.executable)}, ".garden/fake_check.py"]
covers = ["AC-001"]
env_allow = ["CHECK_ONLY_FLAG"]

[agents.worker]
adapter = "mock"
command = [{json.dumps(sys.executable)}, ".garden/fake_agent.py"]
env_allow = ["AGENT_ONLY_KEY"]

[flows.implement]
description = "Implement with isolated env"
scope = "all_specs"

[[flows.implement.steps]]
id = "fix"
type = "agent"
agent = "worker"

[[flows.implement.steps]]
id = "check"
type = "check"
check = "verify_env"
on_fail = "escalate"
""",
                encoding="utf-8",
            )
            commit_all(root, "init env isolation test repo")

            secret_env = {
                "GH_TOKEN": "ghp_super_secret",
                "GITHUB_TOKEN": "ghs_super_secret",
                "GARDEN_TARGET_TOKEN": "target_write_secret",
                "GARDEN_STATE_TOKEN": "state_store_secret",
                "AWS_SECRET_ACCESS_KEY": "aws_secret",
                "AGENT_ONLY_KEY": "agent-ok",
                "CHECK_ONLY_FLAG": "check-ok",
            }
            with patch.dict(os.environ, secret_env, clear=False):
                res = run_flow(root, "implement", approval_branch="main")
            self.assertEqual(res.verdict, "SATISFIED", res.run_data.get("escalation"))
            self.assertEqual(res.exit_code, 0)


class TestCloudWorkerPrCareAndNoWatchSplit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = init_target_repo(
            Path(self._tmp.name) / "app", remote="https://github.com/s-hiraoku/app.git"
        )
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        commit_all(self.repo, "init")
        self.target = worker.WorkerTarget(
            repo_id="app",
            root=self.repo,
            repo_identity="github.com/s-hiraoku/app",
            gh_repo="s-hiraoku/app",
            hub_id="personal-hub",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cloud_mode_runs_pr_care_before_issue_pickup_respects_cap_and_filters_owners(self) -> None:
        call_order: list[tuple[str, int, bool]] = []

        open_prs = [
            # Eligible oldest (#101)
            {
                "number": 101,
                "url": "https://github.com/s-hiraoku/app/pull/101",
                "created_at": "2026-12-01T01:00:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [11],
            },
            # Eligible 2nd (#102) -> exceeds max_prs_per_run=1, deferred!
            {
                "number": 102,
                "url": "https://github.com/s-hiraoku/app/pull/102",
                "created_at": "2026-12-01T02:00:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [12],
            },
            # Already garden:pr-ready -> skipped
            {
                "number": 103,
                "url": "https://github.com/s-hiraoku/app/pull/103",
                "created_at": "2026-12-01T00:10:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": ("garden:pr-ready",),
                "linked_issues": [13],
            },
            # Human whose username collides with app slug (NOT Bot!) -> skipped
            {
                "number": 104,
                "url": "https://github.com/s-hiraoku/app/pull/104",
                "created_at": "2026-12-01T00:20:00Z",
                "author": {"login": "garden-runner", "__typename": "User"},
                "labels": (),
                "linked_issues": [14],
            },
            # Different hub_id on work_pr_created marker -> skipped
            {
                "number": 105,
                "url": "https://github.com/s-hiraoku/app/pull/105",
                "created_at": "2026-12-01T00:30:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [15],
            },
            # Forged work_pr_created marker by untrusted outsider -> skipped
            {
                "number": 106,
                "url": "https://github.com/s-hiraoku/app/pull/106",
                "created_at": "2026-12-01T00:40:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [16],
            },
        ]

        issue_comments_by_num = {
            11: [
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": "<!-- garden:v1 kind=work_pr_created run_id=r1 pr=101 hub=personal-hub -->\n",
                }
            ],
            12: [
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": "<!-- garden:v1 kind=work_pr_created run_id=r2 pr=102 hub=personal-hub -->\n",
                }
            ],
            15: [
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": "<!-- garden:v1 kind=work_pr_created run_id=r5 pr=105 hub=other-hub -->\n",
                }
            ],
            13: [
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": "<!-- garden:v1 kind=work_pr_created run_id=r3 pr=103 hub=personal-hub -->\n",
                }
            ],
            16: [
                {
                    "author": {"login": "outsider", "is_bot": False},
                    "authorAssociation": "NONE",
                    "body": "<!-- garden:v1 kind=work_pr_created run_id=r6 pr=106 hub=personal-hub -->\n",
                }
            ],
            20: [],
        }

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            if args[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, json.dumps({"state": "OPEN", "labels": []}), ""
                )
            if args[:2] == ["issue", "view"]:
                num = int(args[2])
                payload = {
                    "state": "OPEN",
                    "labels": [{"name": "garden:ready"}],
                    "comments": issue_comments_by_num.get(num, []),
                }
                return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(payload), "")
            raise AssertionError(f"unexpected gh call: {args}")

        def fake_watch_pr(root, pr_number, *, once=False, dry_run=False, **kwargs):
            if not dry_run:
                call_order.append(("pr_watch", pr_number, once))
            return {
                "pr_number": pr_number,
                "pr_url": f"https://github.com/s-hiraoku/app/pull/{pr_number}",
                "status": "merge_ready",
                "reasons": [],
                "rounds_used": 0,
                "exit_code": 0,
            }

        work_kwargs_seen: list[dict] = []

        def fake_work_issue(root, *, issue_number, watch=True, **kwargs):
            call_order.append(("work_issue", issue_number, watch))
            work_kwargs_seen.append({"issue_number": issue_number, "watch": watch, **kwargs})
            return {
                "verdict": "SATISFIED",
                "pr_number": 200,
                "pr_url": "https://github.com/s-hiraoku/app/pull/200",
                "exit_code": 0,
            }

        ready_issues = [
            {
                "number": 20,
                "title": "New ready issue",
                "url": "https://github.com/s-hiraoku/app/issues/20",
                "state": "OPEN",
                "createdAt": "2026-12-01T05:00:00Z",
                "labels": [{"name": "garden:ready"}],
            }
        ]

        with (
            patch("garden.control.worker._fetch_open_prs_for_care", return_value=(open_prs, True, None)),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=({11, 12, 13, 14, 15, 16}, True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=(ready_issues, True, None)),
            patch("garden.control.worker._verify_ready_label_authorized", return_value=(True, "authorized:owner(admin)", False)),
            patch("garden.control.worker._run_gh", side_effect=fake_run_gh),
            patch("garden.control.worker.post_github_claim_marker", return_value=("url", 1000)),
            patch("garden.control.worker.watch_pr", side_effect=fake_watch_pr),
            patch("garden.control.worker.work_issue", side_effect=fake_work_issue),
            patch("garden.control.worker._remove_ready_label", return_value=None),
        ):
            res = worker.poll_worker_once(
                [self.target],
                runner_id="cloud-ci",
                watch=True,  # Cloud mode MUST override to watch=False on work_issue!
                max_issues=1,
                max_prs_per_run=1,
                own_pr_authors=frozenset({"garden-runner[bot]"}),
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
            )

        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["status"], "processed")
        # PR care ran STRICTLY BEFORE work_issue, with once=True; work_issue ran with watch=False!
        self.assertEqual(
            call_order,
            [
                ("pr_watch", 101, True),
                ("work_issue", 20, False),
            ],
        )
        # hub_id forwarded into work_issue so even in_repo targets emit hub=personal-hub!
        self.assertEqual(work_kwargs_seen[0]["hub_id"], "personal-hub")

        pr_care = res["pr_care"]
        self.assertEqual([p["pr_number"] for p in pr_care["processed"]], [101])
        skip_reasons = {s["pr_number"]: s["reason"] for s in pr_care["skipped"]}
        self.assertEqual(skip_reasons[102], "max_prs_per_run_reached")
        self.assertEqual(skip_reasons[103], "pr_blocked_by_labels:garden:pr-ready")
        self.assertEqual(skip_reasons[104], "pr_author_not_own_machine_identity")
        self.assertEqual(skip_reasons[105], "pr_missing_trusted_work_pr_marker")
        self.assertEqual(skip_reasons[106], "pr_missing_trusted_work_pr_marker")

    def test_pr_created_by_interrupted_run_is_picked_up_by_next_cloud_cycle(self) -> None:
        # Cycle 1 created PR #301 for Issue #30 (with work_pr_created marker), then stopped.
        # Cycle 2 (fresh cloud runner) finds Issue #30 has open PR #301 -> skips Issue pickup,
        # and PR care drives PR #301 to merge_ready!
        open_prs = [
            {
                "number": 301,
                "url": "https://github.com/s-hiraoku/app/pull/301",
                "created_at": "2026-12-01T06:00:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [30],
            }
        ]
        issue_30_comments = [
            {
                "author": {"login": "garden-runner", "is_bot": True},
                "authorAssociation": "NONE",
                "body": "<!-- garden:v1 kind=work_pr_created run_id=r30 pr=301 hub=personal-hub -->\n",
            }
        ]
        watched: list[int] = []

        ready_issue_30 = {
            "number": 30,
            "title": "Issue 30 whose PR 301 is already open",
            "url": "https://github.com/s-hiraoku/app/issues/30",
            "state": "OPEN",
            "createdAt": "2026-12-01T05:00:00Z",
            "labels": [{"name": "garden:ready"}],
        }

        def fake_run_gh_30(args, *, cwd, gh_repo=None, timeout=30):
            if args[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, json.dumps({"state": "OPEN", "labels": []}), ""
                )
            return subprocess.CompletedProcess(
                ["gh", *args], 0, json.dumps({"comments": issue_30_comments}), ""
            )

        with (
            patch("garden.control.worker._fetch_open_prs_for_care", return_value=(open_prs, True, None)),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=({30}, True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([ready_issue_30], True, None)),
            patch("garden.control.worker._run_gh", side_effect=fake_run_gh_30),
            patch(
                "garden.control.worker.watch_pr",
                side_effect=lambda root, num, **kw: watched.append(num)
                or {"pr_number": num, "pr_url": "u", "status": "merge_ready", "reasons": [], "rounds_used": 0, "exit_code": 0},
            ),
            patch("garden.control.worker.work_issue") as mock_work,
        ):
            res = worker.poll_worker_once(
                [self.target],
                runner_id="cloud-ci",
                own_pr_authors=frozenset({"garden-runner[bot]"}),
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
            )

        self.assertEqual(watched, [301])
        mock_work.assert_not_called()
        self.assertIn(
            {"repo": "app", "number": 30, "reason": "open_pr_exists"},
            res["skipped_issues"],
        )
        self.assertEqual(res["status"], "processed")
        self.assertEqual(res["pr_care"]["processed"][0]["status"], "merge_ready")

    def test_pr_care_fails_closed_when_self_login_is_unknown_and_supports_dry_run(self) -> None:
        with (
            patch("garden.control.worker._fetch_open_prs_for_care") as mock_fetch_prs,
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
        ):
            res = worker.poll_worker_once(
                [self.target],
                runner_id="cloud-ci",
                own_pr_authors=frozenset(),
            )
        mock_fetch_prs.assert_not_called()
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["pr_care"]["skipped"][0]["reason"], "pr_care_unknown_self_login")

        # Dry-run lists selected PRs without invoking watch_pr
        open_prs = [
            {
                "number": 401,
                "url": "https://github.com/s-hiraoku/app/pull/401",
                "created_at": "2026-12-01T07:00:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [40],
            }
        ]
        issue_40_comments = [
            {
                "author": {"login": "garden-runner", "is_bot": True},
                "authorAssociation": "NONE",
                "body": "<!-- garden:v1 kind=work_pr_created run_id=r40 pr=401 hub=personal-hub -->\n",
            }
        ]
        with (
            patch("garden.control.worker._fetch_open_prs_for_care", return_value=(open_prs, True, None)),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=({40}, True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
            patch(
                "garden.control.worker._run_gh",
                return_value=subprocess.CompletedProcess(
                    ["gh"], 0, json.dumps({"comments": issue_40_comments}), ""
                ),
            ),
            patch("garden.control.worker.watch_pr") as mock_watch,
        ):
            def preview(**kwargs):
                return worker.poll_worker_once(
                    [self.target],
                    runner_id="cloud-ci",
                    dry_run=True,
                    own_pr_authors=frozenset({"garden-runner[bot]"}),
                    claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                    **kwargs,
                )

            dry_res = preview()
            mock_watch.assert_not_called()
            # A plan leaves out a PR that only waits, so that it does not start a lane.
            planned = []
            for status in ("waiting", "needs_fix"):
                mock_watch.return_value = {"status": status, "reasons": ["checks_pending"]}
                planned.append(preview(planning_only=True)["pr_care"])
            self.assertTrue(all(c.kwargs["dry_run"] for c in mock_watch.call_args_list))
        self.assertEqual(dry_res["status"], "dry_run")
        self.assertEqual([p["pr_number"] for p in dry_res["pr_care"]["selected"]], [401])
        self.assertEqual(planned[0]["selected"], [])
        self.assertEqual(planned[0]["skipped"][0]["reason"], "pr_waiting:checks_pending")
        self.assertEqual([p["pr_number"] for p in planned[1]["selected"]], [401])

    def test_work_issue_emits_explicit_hub_id_on_in_repo_work_pr_created_marker(self) -> None:
        posted_notes: list[str] = []
        fake_run_res = type(
            "R",
            (),
            {
                "verdict": "SATISFIED",
                "run_id": "20261207T000000Z-12345678",
                "run_dir": self.repo / ".garden" / "runs" / "r1",
                "run_data": {"flow": "implement", "worktree_branch": "garden/r1"},
                "skipped_duplicate": False,
                "exit_code": 0,
            },
        )()

        with (
            patch("garden.control.work.fetch_github_issue", return_value={"number": 55, "title": "t", "body": "## 完了条件\n- b"}),
            patch("garden.control.work._resolve_work_flow_name", return_value="implement"),
            patch("garden.control.work.mark_github_running"),
            patch("garden.control.work.clear_github_running", return_value={"label_warning": None}),
            patch("garden.control.work.run_flow", return_value=fake_run_res),
            patch("garden.control.work._find_existing_open_pr", return_value=None),
            patch(
                "garden.control.work.reflect_run",
                return_value={
                    "allowed_action": "propose_pr",
                    "executed": True,
                    "pr_url": "https://github.com/s-hiraoku/app/pull/555",
                },
            ),
            patch(
                "garden.control.work._post_issue_note",
                side_effect=lambda num, body, **kw: posted_notes.append(body) or None,
            ),
        ):
            res = work_issue(
                self.repo,
                issue_number=55,
                watch=False,
                hub_id="inrepo-hub",
            )
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(len(posted_notes), 1)
        self.assertIn("kind=work_pr_created", posted_notes[0])
        self.assertIn("pr=555", posted_notes[0])
        self.assertIn("hub=inrepo-hub", posted_notes[0])

    def test_work_issue_returns_the_labels_its_report_put_on_the_issue(self) -> None:
        run = type(
            "R",
            (),
            {
                "verdict": "NEEDS_HUMAN",
                "run_id": "20261207T000000Z-12345678",
                "run_dir": self.repo / ".garden" / "runs" / "r1",
                "run_data": {"flow": "implement"},
                "skipped_duplicate": False,
                "exit_code": 4,
            },
        )()
        report = {"added_labels": ["garden:needs-human"]}
        with (
            patch("garden.control.work.fetch_github_issue", return_value={"number": 55, "title": "t", "body": "## 完了条件\n- b"}),
            patch("garden.control.work._resolve_work_flow_name", return_value="implement"),
            patch("garden.control.work.mark_github_running"),
            patch("garden.control.work.run_flow", return_value=run),
            patch("garden.control.work.post_github_report", return_value=report),
        ):
            res = work_issue(self.repo, issue_number=55, watch=False)
        self.assertEqual((res["exit_code"], res["issue_report"]), (4, report))

    def test_stateless_pr_watch_once_persists_rounds_and_addressed_findings_across_runs(self) -> None:
        from garden.control.pr_watch import PrCheckItem, PrReviewFinding, PrSnapshot, watch_pr

        pr_comments: list[dict] = []
        finding = PrReviewFinding(
            finding_id="PRRT_1",
            author="coderabbitai",
            author_association="NONE",
            body="Please handle edge case",
            path="src/app.py",
            line=10,
        )

        pr_commits: list[dict] = []

        def fake_post_comment(pr_num, body, *, cwd, gh_repo=None):
            pr_comments.append(
                {
                    "author": {"login": "garden-runner", "is_bot": True},
                    "authorAssociation": "NONE",
                    "body": body,
                }
            )
            return "https://github.com/s-hiraoku/app/pull/77#c"

        def fake_run_gh(args, *, cwd, gh_repo=None, timeout=30):
            if args[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    ["gh", *args],
                    0,
                    json.dumps({"comments": list(pr_comments), "commits": list(pr_commits)}),
                    "",
                )
            # Progress labels (`garden:fixing`, `garden:ci-pending`).
            if args[:2] == ["issue", "view"]:
                return subprocess.CompletedProcess(["gh", *args], 0, '{"labels": []}', "")
            if args[:2] in (["issue", "edit"], ["label", "create"]):
                return subprocess.CompletedProcess(["gh", *args], 0, "", "")
            raise AssertionError(f"unexpected gh call: {args}")

        snap_needs_fix = PrSnapshot(
            number=77,
            url="https://github.com/s-hiraoku/app/pull/77",
            state="OPEN",
            is_draft=False,
            is_cross_repository=False,
            head_ref_name="garden/r1",
            head_ref_oid="a" * 40,
            base_ref_name="main",
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
            checks=(PrCheckItem(name="ci", status="failed", conclusion="FAILURE"),),
            findings=(finding,),
        )
        snap_ci_green_unresolved_finding = PrSnapshot(
            number=77,
            url="https://github.com/s-hiraoku/app/pull/77",
            state="OPEN",
            is_draft=False,
            is_cross_repository=False,
            head_ref_name="garden/r1",
            head_ref_oid="b" * 40,
            base_ref_name="main",
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
            checks=(PrCheckItem(name="ci", status="passed", conclusion="SUCCESS"),),
            findings=(finding,),
        )

        round_calls: list[int] = []

        def fake_round(root, snap, *, round_num, **kwargs):
            round_calls.append(round_num)
            return {
                "outcome": "pushed",
                "pushed": True,
                "delivered_finding_versions": [finding.version_key],
            }

        # Run 0: no agent has usage left -> waits, without a round, a comment or a label
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_needs_fix),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch(
                "garden.control.pr_watch._run_pr_fix_round",
                return_value={"outcome": "waiting", "reason": "usage_limit", "pushed": False},
            ),
            patch("garden.control.pr_watch._post_pr_comment", side_effect=fake_post_comment),
            patch("garden.control.pr_watch._set_pr_managed_label") as set_label,
        ):
            r0 = watch_pr(
                self.repo,
                77,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        self.assertEqual((r0["status"], r0["reasons"], r0["exit_code"]), ("waiting", ["usage_limit"], 0))
        self.assertEqual(pr_comments, [])
        set_label.assert_not_called()

        # Run 1 (once=True, max_rounds=1): executes round 1 and posts pr_watch_round marker
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_needs_fix),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch("garden.control.pr_watch._run_pr_fix_round", side_effect=fake_round),
            patch("garden.control.pr_watch._post_pr_comment", side_effect=fake_post_comment),
            patch("garden.control.pr_watch._set_pr_managed_label", return_value={"added_labels": []}),
        ):
            r1 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=1,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        self.assertEqual(r1["status"], "fix_pushed")
        self.assertEqual(r1["rounds_used"], 1)
        self.assertEqual(len(pr_comments), 1)
        self.assertIn("kind=pr_watch_round", pr_comments[0]["body"])
        self.assertIn("round=1", pr_comments[0]["body"])

        # Run 2 (fresh once=True, CI green but thread still unresolved): hydrates addressed -> awaiting_review_thread_resolution!
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_ci_green_unresolved_finding),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch("garden.control.pr_watch._run_pr_fix_round") as mock_round2,
            patch("garden.control.pr_watch._post_pr_comment", side_effect=fake_post_comment),
            patch("garden.control.pr_watch._set_pr_managed_label", return_value={"added_labels": ["garden:needs-human"]}),
        ):
            r2 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=3,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        mock_round2.assert_not_called()
        self.assertEqual(r2["status"], "needs_human")
        self.assertEqual(r2["reasons"], ["awaiting_review_thread_resolution"])

        # Run 3 (fresh once=True, CI still failing on new head 'b'*40, max_rounds=1): hydrates round=1 -> hits max_rounds_exceeded!
        snap_needs_fix_new_head = PrSnapshot(
            number=77,
            url="https://github.com/s-hiraoku/app/pull/77",
            state="OPEN",
            is_draft=False,
            is_cross_repository=False,
            head_ref_name="garden/r1",
            head_ref_oid="b" * 40,
            base_ref_name="main",
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
            checks=(PrCheckItem(name="ci", status="failed", conclusion="FAILURE"),),
            findings=(finding,),
        )
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_needs_fix_new_head),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch("garden.control.pr_watch._run_pr_fix_round") as mock_round3,
            patch("garden.control.pr_watch._post_pr_comment", side_effect=fake_post_comment),
            patch("garden.control.pr_watch._set_pr_managed_label", return_value={"added_labels": ["garden:needs-human"]}),
        ):
            r3 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=1,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        mock_round3.assert_not_called()
        self.assertEqual(r3["status"], "needs_human")
        self.assertIn("max_rounds_exceeded", r3["reasons"])

        # Run 4 (stale head 'a'*40 from prev_head in marker): skips agent and returns waiting!
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_needs_fix),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch("garden.control.pr_watch._run_pr_fix_round") as mock_round4,
        ):
            r4 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=3,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        mock_round4.assert_not_called()
        self.assertEqual(r4["status"], "waiting")
        self.assertEqual(r4["reasons"], ["awaiting_refresh_after_push"])

        # Run 5: hydration lookup failure fails closed with INCONCLUSIVE (never resets to 0!)
        with (
            patch(
                "garden.control.pr_watch._run_gh",
                return_value=subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502"),
            ),
            patch("garden.control.pr_watch._run_pr_fix_round") as mock_round5,
        ):
            r5 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=1,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        mock_round5.assert_not_called()
        self.assertEqual(r5["status"], "inconclusive")
        self.assertEqual(r5["reasons"], ["pr_watch_round_hydration_failed"])

        # Run 6: crash after push (0 markers, but pushed commit has "(round 1)") STILL enforces max_rounds=1!
        pr_comments.clear()
        pr_commits.append(
            {"messageHeadline": "fix(garden): address PR #77 CI/review feedback (round 1)"}
        )
        with (
            patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snap_needs_fix_new_head),
            patch("garden.control.pr_watch._run_gh", side_effect=fake_run_gh),
            patch("garden.control.pr_watch._run_pr_fix_round") as mock_round6,
            patch("garden.control.pr_watch._post_pr_comment", side_effect=fake_post_comment),
            patch("garden.control.pr_watch._set_pr_managed_label", return_value={"added_labels": ["garden:needs-human"]}),
        ):
            r6 = watch_pr(
                self.repo,
                77,
                once=True,
                max_rounds=1,
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                hub_id="personal-hub",
            )
        mock_round6.assert_not_called()
        self.assertEqual(r6["status"], "needs_human")
        self.assertIn("max_rounds_exceeded", r6["reasons"])

    def test_pr_care_rotates_overflow_prs_rechecks_paused_and_keeps_failed_handoff_retryable(self) -> None:
        # 1. Rotation across 3 PRs with max_prs_per_run=2: cycle 1 picks #1,#2; cycle 2 picks #3 first!
        open_prs = [
            {
                "number": n,
                "url": f"https://github.com/s-hiraoku/app/pull/{n}",
                "created_at": f"2026-12-01T0{n}:00:00Z",
                "author": {"login": "garden-runner", "__typename": "Bot"},
                "labels": (),
                "linked_issues": [n],
            }
            for n in (1, 2, 3)
        ]
        pr_labels_live = {1: [], 2: [], 3: []}
        care_state: dict[str, float] = {}
        now = [1000.0]
        watched_cycles: list[list[int]] = []

        def fake_gh_rot(args, *, cwd, gh_repo=None, timeout=30):
            if args[:2] == ["pr", "view"]:
                num = int(args[2])
                return subprocess.CompletedProcess(
                    ["gh", *args],
                    0,
                    json.dumps({"state": "OPEN", "labels": [{"name": l} for l in pr_labels_live[num]]}),
                    "",
                )
            num = int(args[2])
            body = f"<!-- garden:v1 kind=work_pr_created run_id=r{num} pr={num} hub=personal-hub -->\n"
            return subprocess.CompletedProcess(
                ["gh", *args],
                0,
                json.dumps(
                    {
                        "comments": [
                            {"author": {"login": "garden-runner", "is_bot": True}, "authorAssociation": "NONE", "body": body}
                        ]
                    }
                ),
                "",
            )

        for _ in range(2):
            cycle_watched: list[int] = []
            now[0] += 10.0
            with (
                patch("garden.control.worker._fetch_open_prs_for_care", return_value=(open_prs, True, None)),
                patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=({1, 2, 3}, True, None)),
                patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
                patch("garden.control.worker._run_gh", side_effect=fake_gh_rot),
                patch(
                    "garden.control.worker.watch_pr",
                    side_effect=lambda root, num, **kw: cycle_watched.append(num)
                    or {"pr_number": num, "pr_url": "u", "status": "waiting", "reasons": ["ci_pending"], "rounds_used": 0, "exit_code": 0},
                ),
            ):
                worker.poll_worker_once(
                    [self.target],
                    runner_id="cloud-ci",
                    max_prs_per_run=2,
                    own_pr_authors=frozenset({"garden-runner[bot]"}),
                    claim_trusted_bots=frozenset({"garden-runner[bot]"}),
                    pr_care_state=care_state,
                    clock=lambda: now[0],
                )
            watched_cycles.append(cycle_watched)
        self.assertEqual(watched_cycles[0], [1, 2])
        self.assertEqual(watched_cycles[1][0], 3)

        # 2. Pre-dispatch pause check stops watch_pr if PR is paused mid-cycle
        pr_labels_live[3] = ["garden:paused"]
        with (
            patch("garden.control.worker._fetch_open_prs_for_care", return_value=([open_prs[2]], True, None)),
            patch("garden.control.worker._fetch_open_linked_issue_numbers", return_value=({3}, True, None)),
            patch("garden.control.worker._fetch_ready_issues", return_value=([], True, None)),
            patch("garden.control.worker._run_gh", side_effect=fake_gh_rot),
            patch("garden.control.worker.watch_pr") as mock_watch_paused,
        ):
            res_paused = worker.poll_worker_once(
                [self.target],
                runner_id="cloud-ci",
                own_pr_authors=frozenset({"garden-runner[bot]"}),
                claim_trusted_bots=frozenset({"garden-runner[bot]"}),
            )
        mock_watch_paused.assert_not_called()
        self.assertTrue(
            any(
                s["pr_number"] == 3 and s["reason"] == "pr_pre_exec_blocked_by_labels:garden:paused"
                for s in res_paused["pr_care"]["skipped"]
            )
        )

        # 3. Failed work_pr_created handoff in --no-watch mode returns exit_code=1 and repairs on resume
        fake_run_res = type(
            "R",
            (),
            {
                "verdict": "SATISFIED",
                "run_id": "20261207T000000Z-12345678",
                "run_dir": self.repo / ".garden" / "runs" / "r1",
                "run_data": {"flow": "implement", "worktree_branch": "garden/r1"},
                "skipped_duplicate": False,
                "exit_code": 0,
            },
        )()
        with (
            patch("garden.control.work.fetch_github_issue", return_value={"number": 60, "title": "t", "body": "## 完了条件\n- b"}),
            patch("garden.control.work._resolve_work_flow_name", return_value="implement"),
            patch("garden.control.work.mark_github_running"),
            patch("garden.control.work.clear_github_running", return_value={"label_warning": None}),
            patch("garden.control.work.run_flow", return_value=fake_run_res),
            patch("garden.control.work._find_existing_open_pr", return_value=None),
            patch(
                "garden.control.work.reflect_run",
                return_value={
                    "allowed_action": "propose_pr",
                    "executed": True,
                    "pr_url": "https://github.com/s-hiraoku/app/pull/600",
                },
            ),
            patch("garden.control.work._post_issue_note", return_value="HTTP 502 comment failed"),
        ):
            fail_handoff = work_issue(
                self.repo, issue_number=60, watch=False, hub_id="personal-hub"
            )
        self.assertEqual(fail_handoff["exit_code"], 1)
        self.assertEqual(fail_handoff["issue_note_warning"], "HTTP 502 comment failed")

        # On resume of existing PR #600 with missing marker, work_issue repairs the marker!
        repaired_notes: list[str] = []
        with (
            patch("garden.control.work.fetch_github_issue", return_value={"number": 60, "title": "t", "body": "## 完了条件\n- b"}),
            patch("garden.control.work._resolve_work_flow_name", return_value="implement"),
            patch("garden.control.work.mark_github_running"),
            patch("garden.control.work.clear_github_running", return_value={"label_warning": None}),
            patch("garden.control.work.run_flow", return_value=fake_run_res),
            patch("garden.control.work._find_existing_open_pr", return_value=(600, "https://github.com/s-hiraoku/app/pull/600")),
            patch("garden.control.work.fetch_github_issue_comments", return_value=[]),
            patch("garden.control.work._post_issue_note", side_effect=lambda num, body, **kw: repaired_notes.append(body) or None),
        ):
            res_repaired = work_issue(
                self.repo, issue_number=60, watch=False, hub_id="personal-hub"
            )
        self.assertEqual(res_repaired["exit_code"], 0)
        self.assertEqual(len(repaired_notes), 1)
        self.assertIn("kind=work_pr_created", repaired_notes[0])
        self.assertIn("pr=600", repaired_notes[0])
        self.assertIn("hub=personal-hub", repaired_notes[0])

    def test_pr_author_bot_user_parity_and_review_bots_excluded_from_claim_trust(self) -> None:
        # Bot/User parity in _pr_author_matches_self
        self.assertTrue(
            worker._pr_author_matches_self(
                {"login": "garden-app", "__typename": "Bot"},
                frozenset({"garden-app[bot]"}),
            )
        )
        self.assertFalse(
            worker._pr_author_matches_self(
                {"login": "garden-app", "__typename": "User"},
                frozenset({"garden-app[bot]"}),
            )
        )
        self.assertTrue(
            worker._pr_author_matches_self(
                {"login": "garden-machine", "__typename": "User"},
                frozenset({"garden-machine"}),
            )
        )
        self.assertFalse(
            worker._pr_author_matches_self(
                {"login": "garden-machine", "__typename": "Bot"},
                frozenset({"garden-machine"}),
            )
        )
        # Forbidden env vars are stripped even when passed directly in env_override to run_check
        from garden.core.checks import run_check
        from garden.core.definition import CheckConfig

        chk = CheckConfig(
            name="c",
            kind="check",
            command=(
                sys.executable,
                "-c",
                "import os; assert 'GH_ENTERPRISE_TOKEN' not in os.environ and 'GIT_HTTP_EXTRAHEADER' not in os.environ and 'ACTIONS_RUNTIME_TOKEN' not in os.environ",
            ),
        )
        res = run_check(
            chk,
            worktree=self.repo,
            run_id="r1",
            step_id="s1",
            step_dir=Path(self._tmp.name) / "step-env",
            env_override={
                "PATH": os.environ.get("PATH", ""),
                "GH_ENTERPRISE_TOKEN": "ghe-secret",
                "GIT_HTTP_EXTRAHEADER": "Authorization: basic xxx",
                "ACTIONS_RUNTIME_TOKEN": "rt-secret",
            },
        )
        self.assertEqual(res.status, "passed", res.detail)


if __name__ == "__main__":
    unittest.main()
