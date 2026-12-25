"""Unit and CLI tests for `garden.core.lessons` (`garden-lesson/1`, MVP-13 Phase 3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest

from garden.core.feedback import add_intervention
from garden.core.lessons import (
    LESSON_SCHEMA,
    collect_lessons,
    find_promotion_candidates,
    list_lessons,
    promote_lesson,
    render_lessons_markdown,
)
from tests.helpers import run_cli
from tests.test_engine import _build_fixture_repo


def _write_engine_run(
    target_root: Path,
    run_id: str,
    *,
    verdict: str,
    flow: str = "verify",
    commit: str = "abc1234",
    guard_violations: list[str] | None = None,
    retries_used: int = 0,
    failed_check: str | None = None,
    escalation_reason: str | None = None,
    escalation_detail: str | None = None,
    evaluation_criteria_changed: bool = False,
    garden_dir: Path | None = None,
) -> Path:
    """Write a run.json + steps/*/step.json matching `engine.py`'s real artifact schema."""
    base = garden_dir.resolve() if garden_dir is not None else target_root / ".garden"
    run_dir = base / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    step_refs: list[str] = []
    idx = 1
    if guard_violations:
        rel = f"steps/{idx:02d}_agent_fix/step.json"
        step_path = run_dir / rel
        step_path.parent.mkdir(parents=True, exist_ok=True)
        step_path.write_text(
            json.dumps(
                {
                    "step_id": "agent_fix",
                    "type": "agent",
                    "outcome": "completed",
                    "guard_ok": False,
                    "guard_violations": list(guard_violations),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        step_refs.append(rel)
        idx += 1
    if failed_check:
        rel = f"steps/{idx:02d}_run_{failed_check}/step.json"
        step_path = run_dir / rel
        step_path.parent.mkdir(parents=True, exist_ok=True)
        step_path.write_text(
            json.dumps(
                {
                    "step_id": f"run_{failed_check}",
                    "type": "check",
                    "check": failed_check,
                    "kind": "check",
                    "status": "inconclusive" if verdict == "INCONCLUSIVE" else "failed",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        step_refs.append(rel)
    data = {
        "schema_version": 1,
        "run_id": run_id,
        "verdict": verdict,
        "flow": flow,
        "retries_used": retries_used,
        "target": {
            "commit": commit,
            "evaluation_criteria_changed": evaluation_criteria_changed,
        },
        "steps": step_refs,
    }
    if escalation_reason:
        data["escalation"] = {"reason": escalation_reason}
        if escalation_detail is not None:
            data["escalation"]["detail"] = escalation_detail
    path = run_dir / "run.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class LessonCollectionTests(unittest.TestCase):
    def test_single_medium_failure_not_candidate_until_second_occurrence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample-app"
            repo.mkdir()
            _write_engine_run(repo, "run-1", verdict="UNSATISFIED", failed_check="unit_test")

            res1 = collect_lessons(repo)
            self.assertEqual(res1["created"], 1)
            self.assertEqual(res1["updated"], 0)
            self.assertEqual(find_promotion_candidates(repo), [])

            # Re-collecting the same run is idempotent (no double-count).
            res_dup = collect_lessons(repo)
            self.assertEqual(res_dup["created"], 0)
            self.assertEqual(res_dup["updated"], 0)
            self.assertEqual(res_dup["skipped_seen"], 1)
            self.assertEqual(find_promotion_candidates(repo), [])

            # A second occurrence of the same failure promotes it to a candidate.
            _write_engine_run(repo, "run-2", verdict="UNSATISFIED", failed_check="unit_test")
            res2 = collect_lessons(repo)
            self.assertEqual(res2["created"], 0)
            self.assertEqual(res2["updated"], 1)

            candidates = find_promotion_candidates(repo)
            self.assertEqual(len(candidates), 1)
            rec = candidates[0]
            self.assertEqual(rec["schema"], LESSON_SCHEMA)
            self.assertEqual(rec["occurrences"], 2)
            self.assertEqual(rec["signal_fingerprint"], "run:unsatisfied:unit_test")

            # Lesson file is written with 0600 permissions.
            lesson_file = repo / ".garden" / "lessons" / f"{rec['lesson_id']}.json"
            mode = stat.S_IMODE(os.stat(lesson_file).st_mode)
            self.assertEqual(mode, 0o600)

    def test_different_failed_checks_in_same_flow_do_not_collapse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "checks-app"
            repo.mkdir()
            _write_engine_run(repo, "run-a", verdict="UNSATISFIED", failed_check="check_alpha")
            _write_engine_run(repo, "run-b", verdict="UNSATISFIED", failed_check="check_beta")

            res = collect_lessons(repo)
            self.assertEqual(res["created"], 2)
            self.assertEqual(res["updated"], 0)
            self.assertEqual(find_promotion_candidates(repo), [])
            fps = {r["signal_fingerprint"] for r in list_lessons(repo)}
            self.assertEqual(fps, {"run:unsatisfied:check_alpha", "run:unsatisfied:check_beta"})

    def test_guard_violations_from_step_json_and_eval_changed_are_high_severity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sec-app"
            repo.mkdir()
            _write_engine_run(
                repo,
                "run-sec-1",
                verdict="NEEDS_HUMAN",
                guard_violations=[
                    "forbidden path .garden/garden.toml modified with token ghp_1234567890abcdef123456"
                ],
                evaluation_criteria_changed=True,
            )
            collect_lessons(repo)
            candidates = find_promotion_candidates(repo)
            sources = {c["source"]: c for c in candidates}
            self.assertIn("guard_violation", sources)
            self.assertIn("run_failure", sources)
            guard_rec = sources["guard_violation"]
            self.assertEqual(guard_rec["severity"], "high")
            self.assertEqual(guard_rec["target_ladder_level"], 2)
            self.assertNotIn("ghp_1234567890abcdef123456", guard_rec["summary"])
            self.assertIn("[REDACTED]", guard_rec["summary"])
            self.assertEqual(sources["run_failure"]["severity"], "high")

    def test_guard_violations_survive_without_step_json(self) -> None:
        violations = [
            "forbidden_path_violation: 'docs/a; b.md' matches forbidden pattern 'docs/**'",
            "allowed_path_violation: 'Package.swift' is outside allowed_paths",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "cloud-app"
            repo.mkdir()
            run_json = _write_engine_run(
                repo,
                "run-cloud-1",
                verdict="NEEDS_HUMAN",
                guard_violations=violations,
                escalation_reason="delegation_violation",
                escalation_detail="; ".join(violations),
            )

            def guard_lessons() -> dict[str, dict]:
                return {
                    rec["signal_fingerprint"]: rec
                    for rec in list_lessons(repo)
                    if rec["source"] == "guard_violation"
                }

            collect_lessons(repo)
            with_steps = guard_lessons()
            shutil.rmtree(run_json.parent / "steps")
            shutil.rmtree(repo / ".garden" / "lessons")
            collect_lessons(repo)
            without_steps = guard_lessons()

            self.assertEqual(len(with_steps), 2)
            self.assertEqual(set(without_steps), set(with_steps))
            self.assertEqual({r["severity"] for r in without_steps.values()}, {"high"})
            self.assertEqual({r["occurrences"] for r in without_steps.values()}, {1})

    def test_other_escalation_details_are_not_guard_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "blocked-app"
            repo.mkdir()
            _write_engine_run(
                repo,
                "run-blocked-1",
                verdict="NEEDS_HUMAN",
                escalation_reason="agent_blocked",
                escalation_detail="note: the agent stopped",
            )
            collect_lessons(repo)
            self.assertEqual([r["source"] for r in list_lessons(repo)], ["run_failure"])

    def test_non_ascii_interventions_preserve_distinct_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "jp-app"
            repo.mkdir()
            add_intervention(
                repo,
                run_id="run-1",
                category="code_defect",
                summary="テストの期待値が誤っている",
            )
            add_intervention(
                repo,
                run_id="run-2",
                category="code_defect",
                summary="認証の設定を修正した",
            )
            res1 = collect_lessons(repo)
            self.assertEqual(res1["created"], 2)
            self.assertEqual(res1["updated"], 0)
            self.assertEqual(find_promotion_candidates(repo), [])

            # Repeating the same Japanese summary increments occurrences to 2 -> candidate.
            add_intervention(
                repo,
                run_id="run-3",
                category="code_defect",
                summary="テストの期待値が誤っている",
            )
            res2 = collect_lessons(repo)
            self.assertEqual(res2["created"], 0)
            self.assertEqual(res2["updated"], 1)
            cands = find_promotion_candidates(repo)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["occurrences"], 2)
            self.assertIn("テストの期待値が誤っている", cands[0]["summary"])

    def test_collects_from_real_engine_run_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_fixture_repo(Path(tmp) / "real-repo", app_value="BROKEN")
            proc = run_cli("run", "full_verify", "--target", str(repo), "--json")
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            res = collect_lessons(repo)
            self.assertEqual(res["created"], 1)
            recs = list_lessons(repo)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["source"], "run_failure")
            self.assertEqual(recs[0]["signal_fingerprint"], "run:unsatisfied:unit")

    def test_manual_promote_and_intervention_collection_in_external_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target-repo"
            target.mkdir()
            gdir = Path(tmp) / "hub" / "gardens" / "target-repo"
            gdir.mkdir(parents=True)

            _write_engine_run(target, "run-r1", verdict="SATISFIED", retries_used=2, garden_dir=gdir)
            add_intervention(
                target,
                run_id="run-r1",
                category="harness_bug",
                summary="Node version mismatch https://user:secretpass@example.com/repo",
                preventive_check_ref="check-toolchain",
                garden_dir=gdir,
            )

            summary = collect_lessons(target, garden_dir=gdir)
            self.assertEqual(summary["created"], 2)

            all_recs = list_lessons(target, garden_dir=gdir)
            self.assertEqual(len(all_recs), 2)
            retry_rec = next(r for r in all_recs if r["source"] == "retry")
            int_rec = next(r for r in all_recs if r["source"] == "intervention")

            self.assertNotIn("secretpass", int_rec["summary"])
            cands_before = find_promotion_candidates(target, garden_dir=gdir)
            self.assertEqual([c["lesson_id"] for c in cands_before], [int_rec["lesson_id"]])

            _, promoted = promote_lesson(
                target,
                retry_rec["lesson_id"],
                target_layer="nursery",
                target_ladder_level=2,
                garden_dir=gdir,
            )
            self.assertTrue(promoted["manually_promoted"])
            self.assertEqual(promoted["promotion"]["target_layer"], "nursery")
            self.assertEqual(promoted["target_ladder_level"], 2)

            cands_after = find_promotion_candidates(target, garden_dir=gdir)
            self.assertEqual(len(cands_after), 2)
            md = render_lessons_markdown(cands_after, title="Promotion Candidates")
            self.assertIn(retry_rec["lesson_id"], md)
            self.assertIn("`nursery`", md)

    def test_cli_lesson_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "cli-app"
            repo.mkdir()
            _write_engine_run(repo, "run-a", verdict="INCONCLUSIVE", failed_check="toolchain")
            _write_engine_run(repo, "run-b", verdict="INCONCLUSIVE", failed_check="toolchain")

            p_col = run_cli("lesson", "collect", "--target", str(repo), "--json")
            self.assertEqual(p_col.returncode, 0, p_col.stderr)
            col_data = json.loads(p_col.stdout)
            self.assertEqual(col_data["created"], 1)
            self.assertEqual(col_data["updated"], 1)

            p_cand = run_cli("lesson", "candidates", "--target", str(repo), "--format", "json")
            self.assertEqual(p_cand.returncode, 0, p_cand.stderr)
            cands = json.loads(p_cand.stdout)
            self.assertEqual(len(cands), 1)
            lid = cands[0]["lesson_id"]

            p_md = run_cli("lesson", "candidates", "--target", str(repo), "--format", "md")
            self.assertEqual(p_md.returncode, 0, p_md.stderr)
            self.assertIn(lid, p_md.stdout)

            p_prom = run_cli(
                "lesson",
                "promote",
                lid,
                "--target",
                str(repo),
                "--target-layer",
                "control_plane",
                "--target-ladder",
                "2",
                "--json",
            )
            self.assertEqual(p_prom.returncode, 0, p_prom.stderr)
            prom_data = json.loads(p_prom.stdout)
            self.assertEqual(prom_data["record"]["promotion"]["target_layer"], "control_plane")

            p_list = run_cli("lesson", "list", "--target", str(repo), "--json")
            self.assertEqual(p_list.returncode, 0, p_list.stderr)
            listed = json.loads(p_list.stdout)
            self.assertEqual(len(listed), 1)


if __name__ == "__main__":
    unittest.main()
