"""Tests for MVP-8 Step 3: deterministic work planning, garden:work markers, worker gates, and CLI."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import garden.cli as cli
import garden.control.worker as worker
from garden.core.engine import run_flow
from garden.control.planner import (
    PlanApplyError,
    PlanValidationError,
    compute_replan_scope,
    materialize_work_plan,
    parse_work_marker,
    render_work_issue_body,
    render_work_marker,
    validate_work_plan,
)
from garden.core.spec import ApprovedSpecRecord, SpecDocument


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_spec_record(
    *,
    spec_id: str = "auth-spec",
    version: int = 1,
    blob_sha: str = "a" * 40,
    criteria_ids: tuple[str, ...] = ("AC-001", "AC-002", "INV-001"),
    tracking_issue: int | None = 42,
) -> ApprovedSpecRecord:
    acs = {c: f"Criterion {c}" for c in criteria_ids if c.startswith("AC-")}
    invs = {c: f"Invariant {c}" for c in criteria_ids if c.startswith("INV-")}
    doc = SpecDocument(
        path=f".garden/specs/{spec_id}.md",
        spec_id=spec_id,
        version=version,
        status="approved",
        title=f"Spec {spec_id}",
        owner="tester",
        acceptance_criteria=acs,
        invariants=invs,
        tracking_issue=tracking_issue,
    )
    return ApprovedSpecRecord(
        spec_id=spec_id,
        path=doc.path,
        version=version,
        status="approved",
        approval_branch="main",
        approval_commit="b" * 40,
        blob_sha=blob_sha,
        modified_in_head=False,
        document=doc,
    )


def _valid_raw_plan(rec: ApprovedSpecRecord) -> dict:
    return {
        "schema_version": 1,
        "spec_id": rec.spec_id,
        "spec_version": rec.version,
        "spec_blob_sha": rec.blob_sha,
        "work_items": [
            {
                "key": "w1",
                "title": "Core model and invariant",
                "criteria": ["AC-001", "INV-001"],
                "depends_on": [],
            },
            {
                "key": "w2",
                "title": "External API",
                "criteria": ["AC-002"],
                "depends_on": ["w1"],
            },
        ],
        "order": ["w1", "w2"],
        "order_rationale": "w1 establishes the core data model that w2 depends on",
        "human_priority_applied": False,
    }


def _init_plan_repo(
    root: Path,
    *,
    mode: str = "observe_only",
    mock_script: str | None = None,
    extra_spec: bool = False,
) -> tuple[str, str]:
    """Create a minimal target repo with an approved spec and a `plan` flow."""
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")

    (root / ".garden" / "specs").mkdir(parents=True)
    for skill_name in (
        "garden-flow",
        "poteto-mode",
        "correct",
        "create-verification-skill",
        "maintain-verification-skill",
    ):
        sdir = root / ".agents" / "skills" / skill_name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: test skill\n---\nTest skill {skill_name}.\n",
            encoding="utf-8",
        )
    (root / ".garden" / "specs" / "main.md").write_text(
        "---\n"
        "spec_id: main-spec\n"
        "version: 1\n"
        "status: approved\n"
        "title: Main Spec\n"
        "tracking_issue: 100\n"
        "---\n\n"
        "# Main Spec\n\n"
        "- **AC-001**: First criterion\n"
        "- **AC-002**: Second criterion\n"
        "- **INV-001**: Safety invariant\n",
        encoding="utf-8",
    )
    spec_paths = '".garden/specs/main.md"'
    if extra_spec:
        (root / ".garden" / "specs" / "secondary.md").write_text(
            "---\n"
            "spec_id: secondary-spec\n"
            "version: 1\n"
            "status: approved\n"
            "title: Secondary Spec\n"
            "tracking_issue: 101\n"
            "---\n\n"
            "# Secondary Spec\n\n"
            "- **AC-001**: Secondary first criterion\n",
            encoding="utf-8",
        )
        spec_paths = '".garden/specs/main.md", ".garden/specs/secondary.md"'

    if mock_script is not None:
        (root / "mock_planner.py").write_text(mock_script, encoding="utf-8")

    agent_block = (
        '[agents.planner]\n'
        'adapter = "custom"\n'
        'command = ["python3", "mock_planner.py"]\n'
        'allow_unknown_cost = true\n'
        if mock_script is not None
        else '[agents.planner]\nadapter = "mock"\ncommand = ["true"]\n'
    )
    allowed = '["src/**"]' if mode != "observe_only" else "[]"

    (root / ".garden" / "garden.toml").write_text(
        "schema_version = 1\n\n"
        '[template]\nname = "cli"\nversion = 2\n\n'
        '[common_harness]\nname = "pstack"\nref = "' + ("0" * 40) + '"\n\n'
        '[target_harness]\nname = "test-harness"\nversion = 1\n\n'
        f'[spec]\npaths = [{spec_paths}]\napproval_branch = "main"\n\n'
        f'[delegation]\nmode = "{mode}"\nallowed_paths = {allowed}\n'
        'forbidden_paths = [".garden/**"]\nmax_retries = 0\n'
        "max_duration_sec = 300\nmax_cost_usd = 5.0\n\n"
        '[checks.unit]\nkind = "check"\ncommand = ["python3", "-c", "print(1)"]\n'
        'covers = ["AC-001", "AC-002", "INV-001"]\n\n'
        f"{agent_block}\n"
        '[flows.plan]\n'
        'description = "Plan work items"\n'
        'scope = "flow_checks"\n\n'
        "[[flows.plan.steps]]\n"
        'id = "plan_work"\n'
        'type = "agent"\n'
        'agent = "planner"\n'
        'purpose = "plan"\n\n'
        "[[flows.plan.steps]]\n"
        'id = "report_plan"\n'
        'type = "report"\n'
        'kind = "auto"\n',
        encoding="utf-8",
    )
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial approved spec and plan flow")
    blob_sha = _git(root, "rev-parse", "main:.garden/specs/main.md")
    commit_sha = _git(root, "rev-parse", "HEAD")
    return blob_sha, commit_sha


class TestValidateWorkPlan(unittest.TestCase):
    def test_valid_plan_passes_and_roundtrips(self) -> None:
        rec = _make_spec_record()
        raw = _valid_raw_plan(rec)
        plan = validate_work_plan(raw, rec)
        self.assertEqual(plan.spec_id, "auth-spec")
        self.assertEqual(plan.order, ("w1", "w2"))
        self.assertEqual(plan.to_dict()["schema_version"], 1)
        self.assertFalse(plan.human_priority_applied)

    def test_rejects_metadata_mismatches(self) -> None:
        rec = _make_spec_record()
        for mutator, expected_msg in [
            (lambda d: d.update({"schema_version": 2}), "schema_version"),
            (lambda d: d.update({"schema_version": True}), "schema_version"),
            (lambda d: d.update({"spec_id": "other"}), "spec_id"),
            (lambda d: d.update({"spec_version": 2}), "spec_version"),
            (lambda d: d.update({"spec_version": True}), "spec_version"),
            (lambda d: d.update({"spec_blob_sha": "c" * 40}), "spec_blob_sha"),
            (lambda d: d.update({"order_rationale": "   "}), "order_rationale"),
            (lambda d: d.update({"human_priority_applied": "yes"}), "human_priority_applied"),
        ]:
            raw = _valid_raw_plan(rec)
            mutator(raw)
            with self.assertRaises(PlanValidationError) as ctx:
                validate_work_plan(raw, rec)
            self.assertIn(expected_msg, str(ctx.exception))

    def test_rejects_missing_or_unknown_or_duplicate_criteria(self) -> None:
        rec = _make_spec_record()

        # Missing INV-001
        raw = _valid_raw_plan(rec)
        raw["work_items"][0]["criteria"] = ["AC-001"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("omits spec criteria", str(ctx.exception))
        self.assertIn("INV-001", str(ctx.exception))

        # Unknown AC-999
        raw = _valid_raw_plan(rec)
        raw["work_items"][1]["criteria"] = ["AC-002", "AC-999"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("unknown criteria", str(ctx.exception))

        # Duplicate criterion inside same item
        raw = _valid_raw_plan(rec)
        raw["work_items"][0]["criteria"] = ["AC-001", "AC-001", "INV-001"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("duplicates criterion", str(ctx.exception))

    def test_rejects_self_dep_unknown_dep_cycles_and_bad_order(self) -> None:
        rec = _make_spec_record()

        # Self dependency
        raw = _valid_raw_plan(rec)
        raw["work_items"][0]["depends_on"] = ["w1"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("depend on itself", str(ctx.exception))

        # Unknown dependency
        raw = _valid_raw_plan(rec)
        raw["work_items"][1]["depends_on"] = ["w999"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("unknown key", str(ctx.exception))

        # 2-node cycle
        raw = _valid_raw_plan(rec)
        raw["work_items"][0]["depends_on"] = ["w2"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("cycle", str(ctx.exception))

        # 3-node cycle
        raw = {
            "schema_version": 1,
            "spec_id": rec.spec_id,
            "spec_version": rec.version,
            "spec_blob_sha": rec.blob_sha,
            "work_items": [
                {"key": "a", "title": "A", "criteria": ["AC-001"], "depends_on": ["c"]},
                {"key": "b", "title": "B", "criteria": ["AC-002"], "depends_on": ["a"]},
                {"key": "c", "title": "C", "criteria": ["INV-001"], "depends_on": ["b"]},
            ],
            "order": ["a", "b", "c"],
            "order_rationale": "cyclic",
            "human_priority_applied": False,
        }
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("cycle", str(ctx.exception))

        # Reversed topological order
        raw = _valid_raw_plan(rec)
        raw["order"] = ["w2", "w1"]
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("before its dependency", str(ctx.exception))

        # Duplicate work_item key
        raw = _valid_raw_plan(rec)
        raw["work_items"][1]["key"] = "w1"
        with self.assertRaises(PlanValidationError) as ctx:
            validate_work_plan(raw, rec)
        self.assertIn("duplicate work_item key", str(ctx.exception))


class TestWorkMarkersAndReplanScope(unittest.TestCase):
    def test_marker_roundtrip(self) -> None:
        m = render_work_marker(
            spec_id="auth-spec",
            spec_version=2,
            criteria=("AC-001", "INV-001"),
            depends_on=(10, 11),
            tracking_issue=42,
            key="w2",
        )
        parsed = parse_work_marker(f"Some intro\n{m}\nMore text")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["spec_id"], "auth-spec")
        self.assertEqual(parsed["spec_version"], 2)
        self.assertEqual(parsed["criteria"], ("AC-001", "INV-001"))
        self.assertEqual(parsed["depends_on"], (10, 11))
        self.assertEqual(parsed["tracking_issue"], 42)
        self.assertEqual(parsed["key"], "w2")

        m_none = render_work_marker(
            spec_id="auth-spec",
            spec_version=1,
            criteria=("AC-001",),
            depends_on=(),
        )
        p_none = parse_work_marker(m_none)
        assert p_none is not None
        self.assertEqual(p_none["depends_on"], ())
        self.assertIsNone(p_none["tracking_issue"])
        self.assertIsNone(parse_work_marker("no marker here"))

    def test_selective_replan_scope_preserves_unaffected_items_and_filters_spec_id(self) -> None:
        issues = [
            {
                "number": 10,
                "title": "Auth core",
                "body": render_work_marker(
                    spec_id="auth-spec",
                    spec_version=1,
                    criteria=("AC-001",),
                    tracking_issue=42,
                    key="w1",
                ),
            },
            {
                "number": 11,
                "title": "Auth session",
                "body": render_work_marker(
                    spec_id="auth-spec",
                    spec_version=1,
                    criteria=("AC-002",),
                    depends_on=(10,),
                    tracking_issue=42,
                    key="w2",
                ),
            },
            {
                "number": 12,
                "title": "Billing core",
                "body": render_work_marker(
                    spec_id="billing-spec",
                    spec_version=1,
                    criteria=("AC-002",),
                    tracking_issue=43,
                    key="b1",
                ),
            },
        ]
        scope = compute_replan_scope(
            issues,
            changed_criteria={"AC-002"},
            added_criteria={"AC-003"},
            spec_id="auth-spec",
        )
        self.assertTrue(scope["needs_replan"])
        self.assertEqual([i["number"] for i in scope["preserved_work_issues"]], [10])
        self.assertEqual([i["number"] for i in scope["replan_work_issues"]], [11])
        self.assertEqual(scope["replan_work_issues"][0]["impacted_criteria"], ["AC-002"])
        self.assertEqual(scope["uncovered_added_criteria"], ["AC-003"])


class TestMaterializeWorkPlan(unittest.TestCase):
    def test_observe_only_dry_run_never_executes_gh_and_execute_comments_tracking_only(self) -> None:
        rec = _make_spec_record()
        plan = validate_work_plan(_valid_raw_plan(rec), rec)

        # dry_run=True -> zero GitHub calls
        with patch("garden.control.planner.subprocess.run") as run_mock:
            res = materialize_work_plan(
                plan,
                tracking_issue=42,
                delegation_mode="observe_only",
                dry_run=True,
            )
        run_mock.assert_not_called()
        self.assertFalse(res["executed"])
        self.assertEqual([i["key"] for i in res["planned_issues"]], ["w1", "w2"])
        self.assertIn("着手順の理由", res["summary_markdown"])

        # observe_only + dry_run=False + tracking_issue -> posts comment ONLY, never creates issues (§4.5 step 4)
        gh_calls: list[list[str]] = []

        def fake_comment(cmd, **kwargs):
            gh_calls.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/o/r/issues/42#issuecomment-9\n", stderr=""
            )

        with patch("garden.control.planner.subprocess.run", side_effect=fake_comment):
            res_exec = materialize_work_plan(
                plan,
                tracking_issue=42,
                delegation_mode="observe_only",
                dry_run=False,
            )
        self.assertTrue(res_exec["executed"])
        self.assertEqual(res_exec["created_issues"], {})
        self.assertEqual(len(gh_calls), 1)
        self.assertEqual(gh_calls[0][:4], ["gh", "issue", "comment", "42"])

    def test_propose_pr_execute_is_idempotent_and_preserves_partial_state_on_failure(self) -> None:
        rec = _make_spec_record()
        plan = validate_work_plan(_valid_raw_plan(rec), rec)
        gh_calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            gh_calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd[:3] == ["gh", "issue", "create"]:
                idx = sum(1 for c in gh_calls if c[:3] == ["gh", "issue", "create"])
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"https://github.com/o/r/issues/{200 + idx}\n", stderr=""
                )
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/o/r/issues/42#issuecomment-1\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch("garden.control.planner._ensure_managed_label") as ensure_lbl,
            patch("garden.control.planner.subprocess.run", side_effect=fake_run),
        ):
            res = materialize_work_plan(
                plan,
                tracking_issue=42,
                delegation_mode="propose_pr",
                dry_run=False,
                previous_order=["w0", "w1"],
            )

        ensure_lbl.assert_called_once()
        self.assertTrue(res["executed"])
        self.assertEqual(res["created_issues"], {"w1": 201, "w2": 202})
        self.assertEqual(res["reused_issues"], {})
        create_calls = [c for c in gh_calls if c[:3] == ["gh", "issue", "create"]]
        self.assertEqual(len(create_calls), 2)
        second_body = create_calls[1][create_calls[1].index("--body") + 1]
        self.assertIn("depends_on=201", second_body)
        self.assertIn("tracking_issue=42", second_body)
        comment_calls = [c for c in gh_calls if c[:3] == ["gh", "issue", "comment"]]
        self.assertEqual(len(comment_calls), 1)
        comment_body = comment_calls[0][comment_calls[0].index("--body") + 1]
        self.assertIn("#201", comment_body)
        self.assertIn("#202", comment_body)
        self.assertIn("再計画前の順序", comment_body)

        # Re-run with w1 already matching (#201) and w2 stale (#202): reuses w1, edits w2, creates 0 duplicates
        w1_exact_body = render_work_issue_body(
            plan, plan.items_by_key()["w1"], tracking_issue=42, dep_issue_numbers=()
        )
        w2_stale_body = render_work_marker(
            spec_id=plan.spec_id,
            spec_version=plan.spec_version,
            criteria=("AC-002",),
            depends_on=(),
            tracking_issue=42,
            key="w2",
        ) + "\nstale body\n"
        rerun_calls: list[list[str]] = []

        def fake_rerun(cmd, **kwargs):
            rerun_calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {"number": 201, "url": "https://github.com/o/r/issues/201", "body": w1_exact_body},
                            {"number": 202, "url": "https://github.com/o/r/issues/202", "body": w2_stale_body},
                        ]
                    ),
                    stderr="",
                )
            if cmd[:3] == ["gh", "issue", "edit"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/o/r/issues/42#issuecomment-2\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected call")

        with (
            patch("garden.control.planner._ensure_managed_label"),
            patch("garden.control.planner.subprocess.run", side_effect=fake_rerun),
        ):
            res2 = materialize_work_plan(
                plan,
                tracking_issue=42,
                delegation_mode="propose_pr",
                dry_run=False,
            )
        self.assertEqual(res2["created_issues"], {})
        self.assertEqual(res2["reused_issues"], {"w1": 201, "w2": 202})
        self.assertEqual(res2["updated_issues"], {"w2": 202})
        self.assertEqual([c for c in rerun_calls if c[:3] == ["gh", "issue", "create"]], [])

        # Partial failure on w2 preserves created_issues={"w1": 201} on PlanApplyError
        fail_calls = 0

        def fake_partial_fail(cmd, **kwargs):
            nonlocal fail_calls
            if cmd[:3] == ["gh", "issue", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd[:3] == ["gh", "issue", "create"]:
                fail_calls += 1
                if fail_calls == 1:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="https://github.com/o/r/issues/201\n", stderr=""
                    )
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="rate limit")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch("garden.control.planner._ensure_managed_label"),
            patch("garden.control.planner.subprocess.run", side_effect=fake_partial_fail),
            self.assertRaises(PlanApplyError) as err_ctx,
        ):
            materialize_work_plan(
                plan,
                tracking_issue=42,
                delegation_mode="propose_pr",
                dry_run=False,
            )
        self.assertEqual(err_ctx.exception.created_issues, {"w1": 201})
        self.assertIn("201", str(err_ctx.exception))


class TestEnginePlanStep(unittest.TestCase):
    def _run_with_empty_home(self, root: Path, flow_name: str):
        with tempfile.TemporaryDirectory() as empty_home:
            with patch.dict(os.environ, {"HOME": empty_home}):
                return run_flow(root, flow_name, force=True, use_worktree=False)

    def test_valid_plan_in_observe_only_succeeds_without_harvest(self) -> None:
        script = (
            "import json, os, pathlib\n"
            "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text())\n"
            "spec = req['specs'][0]\n"
            "plan = {\n"
            "  'schema_version': 1,\n"
            "  'spec_id': spec['spec_id'],\n"
            "  'spec_version': spec['version'],\n"
            "  'spec_blob_sha': spec['blob_sha'],\n"
            "  'work_items': [\n"
            "    {'key': 'w1', 'title': 'Core', 'criteria': ['AC-001', 'INV-001'], 'depends_on': []},\n"
            "    {'key': 'w2', 'title': 'API', 'criteria': ['AC-002'], 'depends_on': ['w1']},\n"
            "  ],\n"
            "  'order': ['w1', 'w2'],\n"
            "  'order_rationale': 'Core precedes API',\n"
            "  'human_priority_applied': False,\n"
            "}\n"
            "pathlib.Path(req['context']['plan_output_path']).write_text(json.dumps(plan))\n"
            "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(\n"
            "  json.dumps({'schema_version': 1, 'outcome': 'completed', 'summary': 'planned', 'usage': {}})\n"
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_plan_repo(root, mode="observe_only", mock_script=script)
            res = self._run_with_empty_home(root, "plan")
            self.assertEqual(res.verdict, "SATISFIED")
            self.assertEqual(res.exit_code, 0)
            self.assertIn("plan", res.run_data)
            self.assertEqual(res.run_data["plan"]["order"], ["w1", "w2"])
            # Plan flow is flow_checks, so spec_results must remain not_evaluated (no harvest)
            self.assertEqual(
                res.run_data["spec_results"]["main-spec"]["verdict"], "not_evaluated"
            )

    def test_invalid_plan_escalates_needs_human_invalid_plan(self) -> None:
        script = (
            "import json, os, pathlib\n"
            "req = json.loads(pathlib.Path(os.environ['GARDEN_AGENT_REQUEST']).read_text())\n"
            "spec = req['specs'][0]\n"
            "plan = {\n"
            "  'schema_version': 1,\n"
            "  'spec_id': spec['spec_id'],\n"
            "  'spec_version': spec['version'],\n"
            "  'spec_blob_sha': spec['blob_sha'],\n"
            "  'work_items': [\n"
            "    {'key': 'w1', 'title': 'Incomplete', 'criteria': ['AC-001'], 'depends_on': []},\n"
            "  ],\n"
            "  'order': ['w1'],\n"
            "  'order_rationale': 'missing criteria',\n"
            "  'human_priority_applied': False,\n"
            "}\n"
            "pathlib.Path(req['context']['plan_output_path']).write_text(json.dumps(plan))\n"
            "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(\n"
            "  json.dumps({'schema_version': 1, 'outcome': 'completed', 'summary': 'planned', 'usage': {}})\n"
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_plan_repo(root, mode="observe_only", mock_script=script)
            res = self._run_with_empty_home(root, "plan")
            self.assertEqual(res.verdict, "NEEDS_HUMAN")
            self.assertEqual(res.exit_code, 4)
            self.assertEqual(res.run_data["escalation"]["reason"], "invalid_plan")
            self.assertNotIn("plan", res.run_data)

    def test_plan_agent_mutating_repo_in_observe_only_hits_delegation_violation(self) -> None:
        script = (
            "import json, os, pathlib\n"
            "pathlib.Path('src/app.py').write_text('VALUE = 999\\n')\n"
            "pathlib.Path(os.environ['GARDEN_AGENT_RESPONSE']).write_text(\n"
            "  json.dumps({'schema_version': 1, 'outcome': 'completed', 'summary': 'mutated', 'usage': {}})\n"
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_plan_repo(root, mode="observe_only", mock_script=script)
            res = self._run_with_empty_home(root, "plan")
            self.assertEqual(res.verdict, "NEEDS_HUMAN")
            self.assertEqual(res.run_data["escalation"]["reason"], "delegation_violation")


class TestWorkerWorkIssueGates(unittest.TestCase):
    def _make_issue(
        self,
        num: int,
        *,
        marker: str | None = None,
        created_at: str = "2026-01-01T00:00:00Z",
    ) -> dict:
        return {
            "number": num,
            "title": f"Work #{num}",
            "url": f"https://github.com/o/r/issues/{num}",
            "state": "OPEN",
            "createdAt": created_at,
            "labels": [{"name": "garden:ready"}, {"name": "garden:work"}],
            "body": marker or "",
        }

    def test_select_candidate_issues_skips_paused_tracking_and_unresolved_deps(self) -> None:
        issues = [
            self._make_issue(
                10,
                marker=render_work_marker(
                    spec_id="s1", spec_version=1, criteria=("AC-001",), tracking_issue=50
                ),
            ),
            self._make_issue(
                11,
                marker=render_work_marker(
                    spec_id="s1",
                    spec_version=1,
                    criteria=("AC-002",),
                    depends_on=(9,),
                    tracking_issue=51,
                ),
            ),
            self._make_issue(
                12,
                marker=render_work_marker(
                    spec_id="s1",
                    spec_version=1,
                    criteria=("AC-003",),
                    depends_on=(8,),
                    tracking_issue=51,
                ),
            ),
        ]
        eligible, skipped = worker.select_candidate_issues(
            issues,
            paused_tracking_issues={50},
            unresolved_dependency_issues={9},
        )
        self.assertEqual([c.number for c in eligible], [12])
        self.assertEqual(
            skipped,
            [
                {"number": 10, "reason": "tracking_issue_paused:#50"},
                {"number": 11, "reason": "waiting_on_dependencies:#9"},
            ],
        )

    def test_inspect_work_issue_gates_live_lookup_and_fail_closed(self) -> None:
        target = worker.WorkerTarget(
            repo_id="demo",
            root=Path("/tmp"),
            repo_identity="github.com/o/r",
            gh_repo="o/r",
        )
        issues = [
            self._make_issue(
                20,
                marker=render_work_marker(
                    spec_id="s1",
                    spec_version=1,
                    criteria=("AC-001",),
                    depends_on=(18, 19),
                    tracking_issue=40,
                ),
            ),
            self._make_issue(
                21,
                marker=render_work_marker(
                    spec_id="s1",
                    spec_version=1,
                    criteria=("AC-002",),
                    depends_on=(17,),
                    tracking_issue=41,
                ),
            ),
            self._make_issue(
                22,
                marker=render_work_marker(
                    spec_id="s1",
                    spec_version=1,
                    criteria=("AC-003",),
                    depends_on=(16,),
                    tracking_issue=41,
                ),
            ),
        ]

        responses = {
            "16": subprocess.CompletedProcess(
                [], 0, stdout=json.dumps({"state": "CLOSED", "stateReason": "NOT_PLANNED", "labels": []}), stderr=""
            ),
            "17": subprocess.CompletedProcess(
                [], 0, stdout=json.dumps({"state": "CLOSED", "stateReason": "COMPLETED", "labels": []}), stderr=""
            ),
            "18": subprocess.CompletedProcess(
                [], 0, stdout=json.dumps({"state": "CLOSED", "stateReason": "COMPLETED", "labels": [{"name": "garden:needs-human"}]}), stderr=""
            ),
            "19": subprocess.CompletedProcess([], 1, stdout="", stderr="network error"),
            "40": subprocess.CompletedProcess([], 0, stdout=json.dumps({"state": "OPEN", "labels": [{"name": "garden:paused"}]}), stderr=""),
            "41": subprocess.CompletedProcess([], 0, stdout=json.dumps({"state": "OPEN", "labels": []}), stderr=""),
        }

        def fake_gh(args, **kwargs):
            issue_num = args[2]
            return responses[issue_num]

        with patch("garden.control.worker._run_gh", side_effect=fake_gh):
            paused_ti, unresolved_deps, errors = worker._inspect_work_issue_gates(
                target, issues, paused_label="garden:paused"
            )

        # #40 has garden:paused; #41 is open and not paused
        self.assertEqual(paused_ti, {40})
        # #16 is CLOSED with NOT_PLANNED -> unresolved!
        # #17 is CLOSED with COMPLETED and without needs-human -> resolved!
        # #18 is CLOSED+COMPLETED but has garden:needs-human -> unresolved!
        # #19 failed lookup -> fail-closed unresolved!
        self.assertEqual(unresolved_deps, {16, 18, 19})
        self.assertEqual(len(errors), 1)
        self.assertIn("#19", errors[0])

        # Independent sibling #21 (tracking #41 unpaused, dep #17 closed) proceeds cleanly!
        eligible, skipped = worker.select_candidate_issues(
            issues,
            paused_tracking_issues=paused_ti,
            unresolved_dependency_issues=unresolved_deps,
        )
        self.assertEqual([c.number for c in eligible], [21])
        self.assertEqual(skipped[0]["number"], 20)


class TestPlanCLI(unittest.TestCase):
    def test_cli_plan_validate_apply_and_replan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob_sha, _ = _init_plan_repo(root, mode="propose_pr", extra_spec=True)

            plan_path = root / "plan.json"
            plan_data = {
                "schema_version": 1,
                "spec_id": "main-spec",
                "spec_version": 1,
                "spec_blob_sha": blob_sha,
                "work_items": [
                    {"key": "w1", "title": "Core", "criteria": ["AC-001", "INV-001"], "depends_on": []},
                    {"key": "w2", "title": "Surface", "criteria": ["AC-002"], "depends_on": ["w1"]},
                ],
                "order": ["w1", "w2"],
                "order_rationale": "Core before surface",
                "human_priority_applied": False,
            }
            plan_path.write_text(json.dumps(plan_data), encoding="utf-8")

            # 1. garden plan validate (valid -> exit 0)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["plan", "validate", "--target", str(root), "--plan-file", str(plan_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out.getvalue())["valid"])

            # 2. garden plan validate (invalid -> exit 4)
            bad_path = root / "bad_plan.json"
            bad_data = dict(plan_data, order=["w2", "w1"])
            bad_path.write_text(json.dumps(bad_data), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["plan", "validate", "--target", str(root), "--plan-file", str(bad_path)])
            self.assertEqual(rc, 4)
            self.assertFalse(json.loads(out.getvalue())["valid"])

            # 3. garden plan apply (dry-run preview with previous plan from older spec version)
            prev_path = root / "prev_plan.json"
            prev_path.write_text(
                json.dumps({"spec_version": 0, "order": ["w0", "w1"]}),
                encoding="utf-8",
            )
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan",
                        "apply",
                        "--target",
                        str(root),
                        "--plan-file",
                        str(plan_path),
                        "--previous-plan-file",
                        str(prev_path),
                    ]
                )
            self.assertEqual(rc, 0)
            applied = json.loads(out.getvalue())
            self.assertFalse(applied["executed"])
            self.assertEqual(applied["tracking_issue"], 100)
            self.assertIn("再計画前の順序", applied["summary_markdown"])

            # 4. garden plan replan: modify AC-001 in main-spec only, verify secondary-spec AC-001 is preserved!
            (root / ".garden" / "specs" / "main.md").write_text(
                "---\n"
                "spec_id: main-spec\n"
                "version: 2\n"
                "status: approved\n"
                "title: Main Spec\n"
                "tracking_issue: 100\n"
                "---\n\n"
                "# Main Spec\n\n"
                "- **AC-001**: Updated first criterion\n"
                "- **AC-002**: Second criterion\n"
                "- **AC-003**: Brand new criterion\n"
                "- **INV-001**: Safety invariant\n",
                encoding="utf-8",
            )
            work_issues_file = root / "work_issues.json"
            work_issues_file.write_text(
                json.dumps(
                    [
                        {
                            "number": 501,
                            "title": "Main Core",
                            "body": render_work_marker(
                                spec_id="main-spec",
                                spec_version=1,
                                criteria=("AC-001", "INV-001"),
                                tracking_issue=100,
                                key="w1",
                            ),
                        },
                        {
                            "number": 502,
                            "title": "Main Surface",
                            "body": render_work_marker(
                                spec_id="main-spec",
                                spec_version=1,
                                criteria=("AC-002",),
                                depends_on=(501,),
                                tracking_issue=100,
                                key="w2",
                            ),
                        },
                        {
                            "number": 503,
                            "title": "Secondary Core",
                            "body": render_work_marker(
                                spec_id="secondary-spec",
                                spec_version=1,
                                criteria=("AC-001",),
                                tracking_issue=101,
                                key="s1",
                            ),
                        },
                    ]
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(
                    [
                        "plan",
                        "replan",
                        "--target",
                        str(root),
                        "--base",
                        "main",
                        "--work-issues-file",
                        str(work_issues_file),
                    ]
                )
            self.assertEqual(rc, 1)
            replan = json.loads(out.getvalue())
            self.assertTrue(replan["needs_replan"])
            # 501 impacted by main-spec AC-001; 502 (main AC-002) and 503 (secondary AC-001) preserved!
            self.assertEqual([i["number"] for i in replan["replan_work_issues"]], [501])
            self.assertEqual(
                sorted(i["number"] for i in replan["preserved_work_issues"]), [502, 503]
            )
            self.assertEqual(replan["uncovered_added_criteria"], ["AC-003"])

    def test_cli_plan_apply_uses_plan_flow_effective_delegation_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob_sha, _ = _init_plan_repo(root, mode="propose_pr")
            # Restrict flows.plan.delegation to observe_only while global delegation stays propose_pr
            toml_path = root / ".garden" / "garden.toml"
            toml_text = toml_path.read_text(encoding="utf-8").replace(
                '[flows.plan]\ndescription = "Plan work items"\nscope = "flow_checks"\n',
                '[flows.plan]\ndescription = "Plan work items"\nscope = "flow_checks"\n\n'
                '[flows.plan.delegation]\nmode = "observe_only"\nallowed_paths = []\n',
            )
            toml_path.write_text(toml_text, encoding="utf-8")
            _git(root, "add", ".garden/garden.toml")
            _git(root, "commit", "-m", "restrict plan flow delegation to observe_only")

            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "spec_id": "main-spec",
                        "spec_version": 1,
                        "spec_blob_sha": blob_sha,
                        "work_items": [
                            {"key": "w1", "title": "Core", "criteria": ["AC-001", "INV-001"], "depends_on": []},
                            {"key": "w2", "title": "Surface", "criteria": ["AC-002"], "depends_on": ["w1"]},
                        ],
                        "order": ["w1", "w2"],
                        "order_rationale": "Core before surface",
                        "human_priority_applied": False,
                    }
                ),
                encoding="utf-8",
            )
            gh_calls: list[list[str]] = []
            real_run = subprocess.run

            def fake_gh(cmd, **kwargs):
                if list(cmd)[:1] != ["gh"]:
                    return real_run(cmd, **kwargs)
                gh_calls.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/o/r/issues/100#issuecomment-5\n", stderr=""
                )

            out = io.StringIO()
            with (
                patch("garden.control.planner.subprocess.run", side_effect=fake_gh),
                redirect_stdout(out),
            ):
                rc = cli.main(
                    [
                        "plan",
                        "apply",
                        "--target",
                        str(root),
                        "--plan-file",
                        str(plan_path),
                        "--execute",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["mode"], "observe_only")
            self.assertEqual(payload["created_issues"], {})
            # Only tracking-issue comment was posted; zero garden:work issues created
            self.assertEqual(len(gh_calls), 1)
            self.assertEqual(gh_calls[0][:4], ["gh", "issue", "comment", "100"])


if __name__ == "__main__":
    unittest.main()
