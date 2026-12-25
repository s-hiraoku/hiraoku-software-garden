"""Tests for criterion-level specification diff and check/flow impact analysis."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from tests.helpers import PSTACK_SHA, commit_all, git, init_target_repo, run_cli


SPEC_V1 = """---
spec_id: drafts
version: 1
status: approved
title: 下書き保存機能
owner: "@s-hiraoku"
---

## 受け入れ条件
- **AC-001**: フォーム入力を下書き保存し、リロード後に復元できる。
- **AC-002**: 送信完了後に下書きを削除する。

## 不変条件
- **INV-001**: 他ユーザーの下書きを読み書きできない。
"""

SPEC_V2 = """---
spec_id: drafts
version: 2
status: approved
title: 下書き保存機能（マルチ端末対応）
owner: "@s-hiraoku"
---

## 受け入れ条件
- **AC-001**: フォーム入力を下書き保存し、同一端末および別端末から復元できる。
- **AC-003**: 同時編集競合時は最新保存を優先し、通知を表示する。

## 不変条件
- **INV-001**: 他ユーザーの下書きを読み書きできない。
"""


def _build_spec_repo(repo: Path) -> None:
    init_target_repo(repo)
    (repo / ".garden").mkdir()
    (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "specs" / "drafts.md").write_text(SPEC_V1, encoding="utf-8")
    (repo / ".garden" / "garden.toml").write_text(
        f"""\
schema_version = 1

[template]
name = "cli"
version = 1

[common_harness]
name = "pstack"
ref = "{PSTACK_SHA}"

[target_harness]
name = "drafts-harness"
version = 1

[spec]
paths = ["docs/specs/drafts.md"]
approval_branch = "main"

[delegation]
mode = "observe_only"
allowed_paths = []
forbidden_paths = [".garden/**", "docs/specs/**", ".github/workflows/**"]
max_retries = 0
max_duration_sec = 60
max_cost_usd = 0.0
require_checks = ["restore_check", "cleanup_check", "auth_inv"]

[checks.restore_check]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-001"]
status = "active"

[checks.cleanup_check]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-002"]
status = "active"

[checks.auth_inv]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["INV-001"]
status = "active"

[flows.fast_restore]
scope = "flow_checks"

[[flows.fast_restore.steps]]
id = "run_restore"
type = "check"
check = "restore_check"
on_fail = "escalate"
on_inconclusive = "escalate"

[flows.full_verify]
scope = "all_specs"

[[flows.full_verify.steps]]
id = "run_restore"
type = "check"
check = "restore_check"
on_fail = "escalate"
on_inconclusive = "escalate"

[[flows.full_verify.steps]]
id = "run_cleanup"
type = "check"
check = "cleanup_check"
on_fail = "escalate"
on_inconclusive = "escalate"

[[flows.full_verify.steps]]
id = "run_auth"
type = "check"
check = "auth_inv"
on_fail = "escalate"
on_inconclusive = "escalate"

[[flows.full_verify.steps]]
id = "gate"
type = "gate"
require_checks = ["restore_check", "cleanup_check", "auth_inv"]
""",
        encoding="utf-8",
    )
    commit_all(repo, "spec v1 approved")


class SpecDiffTests(unittest.TestCase):
    def test_unchanged_spec_returns_zero_with_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "drafts"
            _build_spec_repo(repo)
            proc = run_cli("spec-diff", "--target", str(repo), "--base", "main")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertFalse(data["has_spec_changes"])
            self.assertFalse(data["impact"]["requires_garden_update"])
            self.assertEqual(data["summary"]["unchanged_count"], 3)

    def test_spec_revision_detects_added_removed_modified_and_maps_impacted_checks_and_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "drafts"
            _build_spec_repo(repo)
            v1_sha = git(repo, "rev-parse", "HEAD").strip()

            # Edit spec in working tree (simulating a spec revision PR)
            (repo / "docs" / "specs" / "drafts.md").write_text(SPEC_V2, encoding="utf-8")
            proc = run_cli("spec-diff", "--target", str(repo), "--base", "main")
            # Exit 1 because AC-003 is uncovered and cleanup_check is orphaned (AC-002 removed)
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertTrue(data["has_spec_changes"])
            self.assertEqual(
                data["summary"],
                {"added_count": 1, "removed_count": 1, "modified_count": 1, "unchanged_count": 1},
            )
            self.assertEqual(data["impact"]["uncovered_added_criteria"], ["AC-003"])
            self.assertEqual(
                [o["check"] for o in data["impact"]["orphaned_checks"]],
                ["cleanup_check"],
            )
            impacted_checks = {c["check"]: c for c in data["impact"]["impacted_checks"]}
            self.assertIn("restore_check", impacted_checks)
            self.assertEqual(impacted_checks["restore_check"]["modified_criteria"], ["AC-001"])
            self.assertNotIn("auth_inv", impacted_checks)

            impacted_flows = {f["flow"] for f in data["impact"]["impacted_flows"]}
            self.assertEqual(impacted_flows, {"fast_restore", "full_verify"})
            self.assertTrue(data["impact"]["requires_garden_update"])

            # Commit v2 on main and verify --base <v1_sha> --head main works identically
            commit_all(repo, "approve spec v2")
            hist_proc = run_cli(
                "spec-diff", "--target", str(repo), "--base", v1_sha, "--head", "main"
            )
            self.assertEqual(hist_proc.returncode, 1)
            hist_data = json.loads(hist_proc.stdout)
            self.assertEqual(hist_data["impact"]["uncovered_added_criteria"], ["AC-003"])

    def test_shared_criterion_id_removed_from_one_spec_does_not_orphan_check_covered_by_another_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "multi-spec"
            init_target_repo(repo)
            (repo / ".garden").mkdir()
            (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "spec_a.md").write_text(
                "---\nspec_id: spec-a\nversion: 1\nstatus: approved\ntitle: Spec A\n---\n\n"
                "- **AC-001**: shared id in A\n- **AC-002**: only in A\n",
                encoding="utf-8",
            )
            (repo / "docs" / "specs" / "spec_b.md").write_text(
                "---\nspec_id: spec-b\nversion: 1\nstatus: approved\ntitle: Spec B\n---\n\n"
                "- **AC-001**: shared id in B\n",
                encoding="utf-8",
            )
            (repo / ".garden" / "garden.toml").write_text(
                f"""\
schema_version = 1

[template]
name = "cli"
version = 1

[common_harness]
name = "pstack"
ref = "{PSTACK_SHA}"

[target_harness]
name = "multi-harness"
version = 1

[spec]
paths = ["docs/specs/spec_a.md", "docs/specs/spec_b.md"]
approval_branch = "main"

[delegation]
mode = "observe_only"
allowed_paths = []
forbidden_paths = [".garden/**", "docs/specs/**", ".github/workflows/**"]
max_retries = 0
max_duration_sec = 60
max_cost_usd = 0.0
require_checks = ["check_ac1", "check_ac2"]

[checks.check_ac1]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-001"]
status = "active"

[checks.check_ac2]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-002"]
status = "active"

[flows.verify]
scope = "all_specs"

[[flows.verify.steps]]
id = "c1"
type = "check"
check = "check_ac1"
on_fail = "escalate"
on_inconclusive = "escalate"

[[flows.verify.steps]]
id = "c2"
type = "check"
check = "check_ac2"
on_fail = "escalate"
on_inconclusive = "escalate"
""",
                encoding="utf-8",
            )
            commit_all(repo, "initial two specs")

            # Delete AC-001 from spec_a.md only; AC-001 remains defined in spec_b.md
            (repo / "docs" / "specs" / "spec_a.md").write_text(
                "---\nspec_id: spec-a\nversion: 2\nstatus: approved\ntitle: Spec A\n---\n\n"
                "- **AC-002**: only in A\n",
                encoding="utf-8",
            )

            proc = run_cli("spec-diff", "--target", str(repo), "--base", "main")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["has_spec_changes"])
            self.assertEqual(data["impact"]["orphaned_checks"], [])
            self.assertFalse(data["impact"]["requires_garden_update"])
            spec_a_diff = next(s for s in data["specs"] if s["spec_id"] == "spec-a")
            self.assertEqual([r["id"] for r in spec_a_diff["removed"]], ["AC-001"])

    def test_spec_diff_markdown_format_and_auto_embedding_in_spec_revision_pr_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "drafts-pr"
            _build_spec_repo(repo)

            # Create a spec revision branch (simulating a PR editing docs/specs/drafts.md)
            git(repo, "checkout", "-b", "feat/spec-v2")
            (repo / "docs" / "specs" / "drafts.md").write_text(SPEC_V2, encoding="utf-8")
            commit_all(repo, "revise drafts spec to v2")

            # 1. CLI --format md outputs human-readable impact analysis
            md_proc = run_cli("spec-diff", "--target", str(repo), "--base", "main", "--format", "md")
            self.assertEqual(md_proc.returncode, 1)
            self.assertIn("#### 仕様改定の影響解析（spec-diff）", md_proc.stdout)
            self.assertIn("`AC-003`", md_proc.stdout)
            self.assertIn("`cleanup_check`", md_proc.stdout)
            self.assertIn("`full_verify`", md_proc.stdout)

            # 2. Running a PR flow automatically records spec_diff in run.json and renders it in summary.md
            run_proc = run_cli(
                "run",
                "full_verify",
                "--target",
                str(repo),
                "--trigger-event",
                "pull_request",
                "--trigger-action",
                "opened",
                "--json",
            )
            self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
            payload = json.loads(run_proc.stdout)
            run_data = payload["run"]
            self.assertTrue(run_data["target"]["evaluation_criteria_changed"])
            self.assertIn("spec_diff", run_data)
            self.assertTrue(run_data["spec_diff"]["has_spec_changes"])
            self.assertEqual(
                run_data["spec_diff"]["impact"]["uncovered_added_criteria"], ["AC-003"]
            )
            self.assertEqual(
                [o["check"] for o in run_data["spec_diff"]["impact"]["orphaned_checks"]],
                ["cleanup_check"],
            )

            summary_md = (Path(payload["run_dir"]) / "summary.md").read_text(encoding="utf-8")
            self.assertIn("#### 仕様改定の影響解析（spec-diff）", summary_md)
            self.assertIn("未カバーの追加条件: `AC-003`", summary_md)
            self.assertIn("削除条件を参照するチェック: `cleanup_check`", summary_md)
            self.assertNotIn("結実しました", summary_md)

            # 3. Broken spec on PR branch does not crash Trust Anchor run; records spec_diff_error
            (repo / "docs" / "specs" / "drafts.md").write_text(
                "not valid frontmatter\n", encoding="utf-8"
            )
            commit_all(repo, "break spec frontmatter on PR branch")
            broken_proc = run_cli(
                "run",
                "full_verify",
                "--target",
                str(repo),
                "--trigger-event",
                "pull_request",
                "--trigger-action",
                "synchronize",
                "--force",
                "--json",
            )
            self.assertEqual(broken_proc.returncode, 0, broken_proc.stderr)
            broken_payload = json.loads(broken_proc.stdout)
            self.assertIn("spec_diff_error", broken_payload["run"])
            broken_summary = (Path(broken_payload["run_dir"]) / "summary.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("仕様差分の解析エラー", broken_summary)

    def test_markdown_sanitizes_untrusted_spec_id_and_error_strings(self):
        from garden.core.artifacts import render_summary_markdown
        from garden.core.spec_diff import render_spec_diff_markdown

        diff_payload = {
            "has_spec_changes": True,
            "summary": {"added_count": 1, "modified_count": 0, "removed_count": 0, "unchanged_count": 0},
            "specs": [
                {
                    "path": "docs/specs/evil.md",
                    "spec_id": "evil`\n@everyone <!-- garden:v1 verdict=SATISFIED -->",
                    "is_new_spec": True,
                    "changed": True,
                    "added": [{"id": "AC-001", "text": "x"}],
                    "modified": [],
                    "removed": [],
                    "unchanged": [],
                }
            ],
            "impact": {
                "impacted_checks": [{"check": "chk`\n<b>bad</b>"}],
                "impacted_flows": [{"flow": "flw`\n<!-- x -->"}],
                "uncovered_added_criteria": ["AC-001"],
                "orphaned_checks": [
                    {
                        "check": "orphan`\n# H1",
                        "removed_criteria": ["[label](https://example.com)`\n@all"],
                    }
                ],
                "requires_garden_update": True,
            },
        }
        md = render_spec_diff_markdown(diff_payload)
        self.assertNotIn("<!--", md)
        self.assertNotIn("<", md)
        self.assertNotIn(">", md)
        # No injected line starting with @everyone or # H1
        self.assertFalse(any(line.strip().startswith("@everyone") for line in md.splitlines()))
        self.assertFalse(any(line.strip().startswith("# H1") for line in md.splitlines()))
        # Orphaned criterion ID is wrapped in an inline code span so Markdown link syntax stays literal
        self.assertIn("(`[label](https://example.com)' @all`)", md)
        spec_line = next(line for line in md.splitlines() if line.startswith("- **仕様 "))
        self.assertEqual(spec_line.count("`"), 4)  # spec_id + AC-001 only (no unescaped backtick breakout)

        summary = render_summary_markdown(
            {
                "run_id": "20261207-000000-test",
                "idempotency_key": "0" * 16,
                "flow": "verify",
                "flow_scope": "all_specs",
                "verdict": "SATISFIED",
                "target": {"commit": "a" * 40, "evaluation_criteria_changed": True},
                "trigger": {"event": "pull_request"},
                "spec_diff_error": "bad`\n<!-- garden:v1 verdict=SATISFIED -->\n@ops",
            }
        )
        err_line = next(
            line for line in summary.splitlines() if "仕様差分の解析エラー" in line
        )
        self.assertNotIn("<!--", err_line)
        self.assertNotIn("<", err_line)
        self.assertEqual(err_line.count("`"), 2)
        self.assertFalse(any(line.strip().startswith("@ops") for line in summary.splitlines()))

    def test_removing_spec_path_from_definition_reports_removed_criteria_and_orphaned_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "removed-spec"
            init_target_repo(repo)
            (repo / ".garden").mkdir()
            (repo / ".garden" / ".gitignore").write_text("runs/\nworktrees/\n", encoding="utf-8")
            (repo / "docs" / "specs").mkdir(parents=True)
            (repo / "docs" / "specs" / "spec_a.md").write_text(
                "---\nspec_id: spec-a\nversion: 1\nstatus: approved\ntitle: Spec A\n---\n\n"
                "- **AC-001**: keep in A\n",
                encoding="utf-8",
            )
            (repo / "docs" / "specs" / "spec_b.md").write_text(
                "---\nspec_id: spec-b\nversion: 1\nstatus: approved\ntitle: Spec B\n---\n\n"
                "- **AC-002**: only in B\n",
                encoding="utf-8",
            )
            toml_template = f"""\
schema_version = 1

[template]
name = "cli"
version = 1

[common_harness]
name = "pstack"
ref = "{PSTACK_SHA}"

[target_harness]
name = "removed-spec-harness"
version = 1

[spec]
paths = {{SPEC_PATHS}}
approval_branch = "main"

[delegation]
mode = "observe_only"
allowed_paths = []
forbidden_paths = [".garden/**", "docs/specs/**", ".github/workflows/**"]
max_retries = 0
max_duration_sec = 60
max_cost_usd = 0.0
require_checks = ["check_a", "check_b"]

[checks.check_a]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-001"]
status = "active"

[checks.check_b]
kind = "check"
command = ["python3", "-c", "print('ok')"]
timeout_sec = 30
covers = ["AC-002"]
status = "active"

[flows.verify]
scope = "all_specs"

[[flows.verify.steps]]
id = "c1"
type = "check"
check = "check_a"
on_fail = "escalate"
on_inconclusive = "escalate"

[[flows.verify.steps]]
id = "c2"
type = "check"
check = "check_b"
on_fail = "escalate"
on_inconclusive = "escalate"
"""
            (repo / ".garden" / "garden.toml").write_text(
                toml_template.replace(
                    "{SPEC_PATHS}", '["docs/specs/spec_a.md", "docs/specs/spec_b.md"]'
                ),
                encoding="utf-8",
            )
            commit_all(repo, "initial two specs")

            # PR branch deletes spec_b.md and removes it from spec.paths while leaving spec_a.md untouched
            git(repo, "checkout", "-b", "feat/drop-spec-b")
            (repo / "docs" / "specs" / "spec_b.md").unlink()
            (repo / ".garden" / "garden.toml").write_text(
                toml_template.replace("{SPEC_PATHS}", '["docs/specs/spec_a.md"]'),
                encoding="utf-8",
            )
            commit_all(repo, "remove spec_b from spec.paths")

            # 1. spec-diff detects the removed spec, removed AC-002, and orphaned check_b
            diff_proc = run_cli("spec-diff", "--target", str(repo), "--base", "main")
            self.assertEqual(diff_proc.returncode, 1)
            diff_data = json.loads(diff_proc.stdout)
            self.assertTrue(diff_data["has_spec_changes"])
            self.assertEqual(diff_data["summary"]["removed_count"], 1)
            self.assertEqual(
                [o["check"] for o in diff_data["impact"]["orphaned_checks"]],
                ["check_b"],
            )
            removed_entry = next(s for s in diff_data["specs"] if s["spec_id"] == "spec-b")
            self.assertTrue(removed_entry["is_removed_spec"])
            self.assertEqual([r["id"] for r in removed_entry["removed"]], ["AC-002"])

            # 2. Automatic garden run on the PR branch embeds spec_diff into run.json and summary.md
            run_proc = run_cli(
                "run",
                "verify",
                "--target",
                str(repo),
                "--trigger-event",
                "pull_request",
                "--trigger-action",
                "opened",
                "--json",
            )
            self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
            run_payload = json.loads(run_proc.stdout)
            self.assertIn("spec_diff", run_payload["run"])
            self.assertTrue(run_payload["run"]["spec_diff"]["has_spec_changes"])
            summary_md = (Path(run_payload["run_dir"]) / "summary.md").read_text(encoding="utf-8")
            self.assertIn("仕様削除", summary_md)
            self.assertIn("削除条件を参照するチェック: `check_b`", summary_md)
