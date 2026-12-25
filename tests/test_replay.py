"""Unit, CLI, and 1-cycle E2E tests for `garden.core.replay` (`garden-replay/1`, MVP-13 Phase 4)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

from garden.core.lessons import collect_lessons, find_promotion_candidates
from garden.core.replay import (
    REPLAY_SCHEMA,
    ReplayCase,
    evaluate_replay_gate,
    load_replay_spec,
    run_replay,
)
from tests.helpers import commit_all, git, init_target_repo, run_cli


def _create_history_repo(root: Path) -> tuple[str, str]:
    """Create a disposable Git repo with a buggy commit (bad_sha) and fixed commit (good_sha)."""
    init_target_repo(root)
    (root / "app.py").write_text("def check_val(x):\n    return isinstance(x, int)\n", encoding="utf-8")
    bad_sha = commit_all(root, "bug: unguarded isinstance(x, int)")

    (root / "app.py").write_text(
        "def check_val(x):\n    return not isinstance(x, bool) and isinstance(x, int)\n",
        encoding="utf-8",
    )
    (root / "check_rule.py").write_text(
        "import pathlib, sys\n"
        "src = pathlib.Path('app.py').read_text(encoding='utf-8')\n"
        "if 'isinstance(x, int)' in src and 'isinstance(x, bool)' not in src:\n"
        "    print('unguarded isinstance(x, int) found', file=sys.stderr)\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    good_sha = commit_all(root, "fix: guard bool and add static check")
    return bad_sha, good_sha


class ReplayGateTests(unittest.TestCase):
    def test_gate_soundness_rejects_empty_missed_false_positive_and_inconclusive(self) -> None:
        # Empty command / fail_cases / pass_cases -> never passed
        self.assertEqual(evaluate_replay_gate([], [], check_command=[])[0], "inconclusive")
        self.assertEqual(
            evaluate_replay_gate([], [{"outcome": "passed"}], check_command=["true"])[0],
            "inconclusive",
        )
        self.assertEqual(
            evaluate_replay_gate([{"outcome": "detected"}], [], check_command=["true"])[0],
            "inconclusive",
        )
        # Missed failure -> failed
        self.assertEqual(
            evaluate_replay_gate(
                [{"outcome": "missed"}], [{"outcome": "passed"}], check_command=["true"]
            )[0],
            "failed",
        )
        # False positive -> failed
        self.assertEqual(
            evaluate_replay_gate(
                [{"outcome": "detected"}],
                [{"outcome": "false_positive"}],
                check_command=["true"],
            )[0],
            "failed",
        )
        # Any inconclusive -> inconclusive (even if others passed)
        self.assertEqual(
            evaluate_replay_gate(
                [{"outcome": "detected"}, {"outcome": "inconclusive"}],
                [{"outcome": "passed"}],
                check_command=["true"],
            )[0],
            "inconclusive",
        )
        # All fail detected & all pass passed -> passed
        self.assertEqual(
            evaluate_replay_gate(
                [{"outcome": "detected"}], [{"outcome": "passed"}], check_command=["true"]
            ),
            ("passed", "all_cases_verified"),
        )

    def test_git_ref_replay_with_overlay_passes_and_writes_0600_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            bad_sha, good_sha = _create_history_repo(repo)
            evidence_path = Path(tmp) / "out" / "replay-evidence.json"

            res = run_replay(
                repo,
                check_command=[sys.executable, "check_rule.py"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha, label="buggy")],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha, label="fixed")],
                overlay_paths=["check_rule.py"],
                evidence_out=evidence_path,
            )
            self.assertEqual(res["schema"], REPLAY_SCHEMA)
            self.assertEqual(res["verdict"], "passed")
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["summary"]["fail_detected"], 1)
            self.assertEqual(res["summary"]["pass_passed"], 1)
            self.assertEqual(res["fail_cases"][0]["resolved_commit"], bad_sha)
            self.assertEqual(res["pass_cases"][0]["resolved_commit"], good_sha)

            self.assertTrue(evidence_path.is_file())
            mode = stat.S_IMODE(os.stat(evidence_path).st_mode)
            self.assertEqual(mode, 0o600)
            saved = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["verdict"], "passed")

            # Target repository working tree stays completely clean.
            status = git(repo, "status", "--porcelain")
            self.assertEqual(status.strip(), "")

    def test_missed_failure_and_false_positive_return_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            bad_sha, good_sha = _create_history_repo(repo)

            # A check that always exits 0 misses the bad commit -> failed (exit 1).
            res_miss = run_replay(
                repo,
                check_command=[sys.executable, "-c", "raise SystemExit(0)"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
            )
            self.assertEqual(res_miss["verdict"], "failed")
            self.assertEqual(res_miss["exit_code"], 1)
            self.assertEqual(res_miss["summary"]["fail_missed"], 1)

            # A check that always exits 1 causes a false positive on good_sha -> failed (exit 1).
            res_fp = run_replay(
                repo,
                check_command=[sys.executable, "-c", "raise SystemExit(1)"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
            )
            self.assertEqual(res_fp["verdict"], "failed")
            self.assertEqual(res_fp["exit_code"], 1)
            self.assertEqual(res_fp["summary"]["pass_false_positive"], 1)

    def test_inconclusive_on_exit_75_unknown_ref_and_missing_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            bad_sha, good_sha = _create_history_repo(repo)

            res_75 = run_replay(
                repo,
                check_command=[sys.executable, "-c", "raise SystemExit(75)"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
            )
            self.assertEqual(res_75["verdict"], "inconclusive")
            self.assertEqual(res_75["exit_code"], 3)

            res_ref = run_replay(
                repo,
                check_command=[sys.executable, "check_rule.py"],
                fail_cases=[ReplayCase(kind="git_ref", ref="nonexistent-ref-xyz")],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
                overlay_paths=["check_rule.py"],
            )
            self.assertEqual(res_ref["verdict"], "inconclusive")
            self.assertEqual(res_ref["exit_code"], 3)

            res_cmd = run_replay(
                repo,
                check_command=["__nonexistent_garden_replay_binary__"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
            )
            self.assertEqual(res_cmd["verdict"], "inconclusive")
            self.assertEqual(res_cmd["exit_code"], 3)

    def test_cli_one_cycle_lesson_collect_candidates_to_replay_passed(self) -> None:
        """End-to-end 1-cycle proof: lesson collect -> candidates -> garden replay -> passed."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            bad_sha, good_sha = _create_history_repo(repo)

            # Simulate two failed runs recorded against bad_sha (matching engine.py artifact format).
            for run_id in ("run-1", "run-2"):
                run_dir = repo / ".garden" / "runs" / run_id
                step_file = run_dir / "steps" / "01_unit" / "step.json"
                step_file.parent.mkdir(parents=True, exist_ok=True)
                step_file.write_text(
                    json.dumps(
                        {"step_id": "unit", "type": "check", "check": "bool_guard", "status": "failed"}
                    ),
                    encoding="utf-8",
                )
                (run_dir / "run.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "run_id": run_id,
                            "verdict": "UNSATISFIED",
                            "flow": "verify",
                            "target": {"commit": bad_sha, "evaluation_criteria_changed": False},
                            "steps": ["steps/01_unit/step.json"],
                        }
                    ),
                    encoding="utf-8",
                )

            collect_lessons(repo)
            cands = find_promotion_candidates(repo)
            self.assertEqual(len(cands), 1)
            repro_bad = cands[0]["reproduction"]["bad_ref"]
            self.assertEqual(repro_bad, bad_sha)

            evidence_file = Path(tmp) / "replay-evidence.json"
            proc = run_cli(
                "replay",
                "--target",
                str(repo),
                "--fail-ref",
                repro_bad,
                "--pass-ref",
                good_sha,
                "--overlay",
                "check_rule.py",
                "--evidence-out",
                str(evidence_file),
                "--json",
                "--",
                sys.executable,
                "check_rule.py",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "passed")
            self.assertTrue(evidence_file.is_file())

    def test_directory_overlay_rejects_descendant_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.txt"
            outside.write_text("ORIGINAL_OUTSIDE", encoding="utf-8")

            repo = Path(tmp) / "repo"
            init_target_repo(repo)
            (repo / "checks").mkdir()
            (repo / "checks" / "rule.py").symlink_to(outside)
            bad_sha = commit_all(repo, "bad: symlink inside checks/")

            (repo / "checks" / "rule.py").unlink()
            (repo / "checks" / "rule.py").write_text("print('overlaid')\n", encoding="utf-8")
            good_sha = commit_all(repo, "good: regular file inside checks/")

            res = run_replay(
                repo,
                check_command=[sys.executable, "checks/rule.py"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
                overlay_paths=["checks"],
            )
            self.assertEqual(res["verdict"], "inconclusive")
            self.assertEqual(outside.read_text(encoding="utf-8"), "ORIGINAL_OUTSIDE")

    def test_overlay_replaces_existing_directory_at_file_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            init_target_repo(repo)
            (repo / "check_rule.py").mkdir()
            (repo / "check_rule.py" / "nested.txt").write_text("old dir", encoding="utf-8")
            (repo / "state.txt").write_text("BAD", encoding="utf-8")
            bad_sha = commit_all(repo, "bad: directory at check_rule.py")

            import shutil

            shutil.rmtree(repo / "check_rule.py")
            (repo / "check_rule.py").write_text(
                "import pathlib, sys\n"
                "raise SystemExit(0 if pathlib.Path('state.txt').read_text() == 'GOOD' else 1)\n",
                encoding="utf-8",
            )
            (repo / "state.txt").write_text("GOOD", encoding="utf-8")
            good_sha = commit_all(repo, "good: file at check_rule.py")

            res = run_replay(
                repo,
                check_command=[sys.executable, "check_rule.py"],
                fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
                overlay_paths=["check_rule.py"],
            )
            self.assertEqual(res["verdict"], "passed")

    def test_preserves_empty_args_rejects_crash_exit_and_evidence_symlink_and_invalid_spec_kind(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "bad"
            good_dir = Path(tmp) / "good"
            bad_dir.mkdir()
            good_dir.mkdir()
            (bad_dir / "flag.txt").write_text("BAD", encoding="utf-8")
            (good_dir / "flag.txt").write_text("GOOD", encoding="utf-8")

            # Empty-string argument is preserved and reaches the subprocess.
            res_empty_arg = run_replay(
                Path(tmp),
                check_command=[
                    sys.executable,
                    "-c",
                    "import pathlib, sys; assert sys.argv[1] == ''; "
                    "raise SystemExit(0 if pathlib.Path('flag.txt').read_text() == 'GOOD' else 1)",
                    "",
                ],
                fail_cases=[ReplayCase(kind="directory", ref=str(bad_dir))],
                pass_cases=[ReplayCase(kind="directory", ref=str(good_dir))],
            )
            self.assertEqual(res_empty_arg["verdict"], "passed")

            # Shell crash/not-found exit code (127) on fail case -> inconclusive, not detected.
            res_crash = run_replay(
                Path(tmp),
                check_command=[sys.executable, "-c", "raise SystemExit(127)"],
                fail_cases=[ReplayCase(kind="directory", ref=str(bad_dir))],
                pass_cases=[ReplayCase(kind="directory", ref=str(good_dir))],
            )
            self.assertEqual(res_crash["verdict"], "inconclusive")

            # Symlink inside directory fixture -> inconclusive (not silently dropped).
            sym_dir = Path(tmp) / "sym_bad"
            sym_dir.mkdir()
            (sym_dir / "link.txt").symlink_to(bad_dir / "flag.txt")
            res_sym = run_replay(
                Path(tmp),
                check_command=[sys.executable, "-c", "raise SystemExit(1)"],
                fail_cases=[ReplayCase(kind="directory", ref=str(sym_dir))],
                pass_cases=[ReplayCase(kind="directory", ref=str(good_dir))],
            )
            self.assertEqual(res_sym["verdict"], "inconclusive")

            # Final-component symlink for evidence_out is rejected without overwriting target.
            victim = Path(tmp) / "victim.txt"
            victim.write_text("KEEP", encoding="utf-8")
            ev_link = Path(tmp) / "evidence.json"
            ev_link.symlink_to(victim)
            with self.assertRaises(ValueError):
                run_replay(
                    Path(tmp),
                    check_command=[
                        sys.executable,
                        "-c",
                        "import pathlib; raise SystemExit(0 if pathlib.Path('flag.txt').read_text() == 'GOOD' else 1)",
                    ],
                    fail_cases=[ReplayCase(kind="directory", ref=str(bad_dir))],
                    pass_cases=[ReplayCase(kind="directory", ref=str(good_dir))],
                    evidence_out=ev_link,
                )
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP")

            # Invalid case kind in replay spec raises ValueError (exit 2 at CLI).
            spec_path = Path(tmp) / "bad-spec.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "check_command": ["true"],
                        "fail_cases": [{"kind": "git_reff", "ref": "HEAD"}],
                        "pass_cases": [{"kind": "git_ref", "ref": "HEAD"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_replay_spec(spec_path)

    def test_git_discovery_ignores_inherited_git_dir_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            bad_sha, good_sha = _create_history_repo(repo)
            other = Path(tmp) / "other"
            init_target_repo(other)
            (other / "x.txt").write_text("other", encoding="utf-8")
            commit_all(other, "other")

            old_git_dir = os.environ.get("GIT_DIR")
            os.environ["GIT_DIR"] = str(other / ".git")
            try:
                res = run_replay(
                    repo,
                    check_command=[sys.executable, "check_rule.py"],
                    fail_cases=[ReplayCase(kind="git_ref", ref=bad_sha)],
                    pass_cases=[ReplayCase(kind="git_ref", ref=good_sha)],
                    overlay_paths=["check_rule.py"],
                )
            finally:
                if old_git_dir is None:
                    os.environ.pop("GIT_DIR", None)
                else:
                    os.environ["GIT_DIR"] = old_git_dir
            self.assertEqual(res["verdict"], "passed")


if __name__ == "__main__":
    unittest.main()
