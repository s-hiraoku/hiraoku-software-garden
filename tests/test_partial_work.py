"""Unfinished changes of a stopped run are kept, and the next run of the Issue resumes them."""

from __future__ import annotations

import os
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from garden.control.partial_work_store import GitPartialWorkStore
from garden.control.state_store import GitBranchStateStore, StateStoreError
from garden.control.worker import WorkerTarget, poll_worker_once
from garden.core.definition import DelegationConfig
from garden.core.engine import EngineRunResult, run_flow
from garden.core.git_utils import git_output
from garden.core.partial_work import (
    PartialWorkRefused,
    capture_partial_patch,
    keep_partial_work,
    resume_partial_work,
)
from tests.test_agent_fallback import (
    _git,
    _init_repo_with_claude_and_gemini,
    _write_claude_rate_limit_stub,
    _write_gemini_success_stub,
)


PRELUDE = "import json, os, sys, time\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"
HALF_DONE = (
    PRELUDE
    + "Path('src/new.py').write_text('X = 1\\n')\n"
    + "Path('src/app.py').write_text(\"VALUE = 'half'\\n\")\n"
)
HANG = "time.sleep(60)\n"


def _answer(outcome: str = "completed") -> str:
    return (
        "inner = '```json\\n' + json.dumps({'schema_version': 1, "
        f"'outcome': {outcome!r}, 'summary': 's', 'changed_files': [], "
        "'question': {'prompt': 'which?'}}) + '\\n```'\n"
        "print(json.dumps({'type': 'result', 'result': inner, 'model': 'm', "
        "'total_cost_usd': 0.1, 'usage': {'input_tokens': 5, 'output_tokens': 5}}))\n"
    )


FINISH_THE_REST = (
    PRELUDE
    + "assert 'Unfinished Work From An Earlier Run' in prompt\n"
    + "assert Path('src/new.py').read_text() == 'X = 1\\n'\n"
    + "Path('src/app.py').write_text(\"VALUE = 'after'\\n\")\n"
    + _answer()
)
FROM_SCRATCH = (
    PRELUDE
    + "assert 'Unfinished Work' not in prompt and not Path('src/new.py').exists()\n"
    + "Path('src/app.py').write_text(\"VALUE = 'after'\\n\")\n"
    + _answer()
)


class MemoryStore:
    def __init__(self) -> None:
        self.work: bytes | None = None

    def load(self) -> bytes | None:
        return self.work

    def save(self, patch: bytes) -> None:
        self.work = patch

    def clear(self) -> None:
        self.work = None


class BrokenStore(MemoryStore):
    def load(self) -> bytes | None:
        raise StateStoreError("down")

    def save(self, patch: bytes) -> None:
        raise StateStoreError("down")


class ResumePartialWorkTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.claude = self.tmp / "claude.py"
        self.gemini = self.tmp / "gemini.py"
        _write_gemini_success_stub(self.gemini)
        self.store = MemoryStore()
        self.attempt = 0
        self.repo = self._repo("repo", fallback_agents=[])

    def _repo(self, name: str, *, fallback_agents: list[str]) -> Path:
        return _init_repo_with_claude_and_gemini(
            self.tmp / name,
            claude_script=self.claude,
            gemini_script=self.gemini,
            fallback_agents=fallback_agents,
        )

    def _use_short_time_limit(self) -> None:
        repo = self.repo
        toml = repo / ".garden" / "garden.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                "max_duration_sec = 120", "max_duration_sec = 2"
            ),
            encoding="utf-8",
        )
        _git(repo, "commit", "-qam", "short time limit")

    def _run(self, script: str | None, repo: Path | None = None) -> EngineRunResult:
        if script is not None:
            self.claude.write_text(script, encoding="utf-8")
        root = repo or self.repo
        self.attempt += 1
        # Model separate worker invocations even when the test starts them in one second.
        res = run_flow(
            root, "implement", trigger_id=f"test-attempt-{self.attempt}",
            force=True, partial_work=self.store,
        )
        self.assertEqual(list((root / ".garden" / "worktrees").iterdir()), [])
        return res

    def _stop_half_done(self) -> None:
        # Most resume tests only need an unfinished checkpoint, not a real timeout.
        self.assertEqual(self._run(HALF_DONE + _answer(outcome="failed")).verdict, "NEEDS_HUMAN")
        self.assertIsNotNone(self.store.work)

    def test_timeout_keeps_the_changes_and_the_next_run_finishes_them(self) -> None:
        self._use_short_time_limit()
        stopped = self._run(HALF_DONE + HANG)
        self.assertEqual(stopped.verdict, "NEEDS_HUMAN")
        self.assertIn("timed out", stopped.run_data["escalation"]["detail"])
        self.assertEqual(stopped.run_data["partial_work"], "saved")
        assert stopped.run_dir is not None
        self.assertIn("続きから", (stopped.run_dir / "summary.md").read_text(encoding="utf-8"))

        done = self._run(FINISH_THE_REST)
        self.assertEqual(done.verdict, "SATISFIED", done.run_data)
        self.assertEqual(done.run_data["partial_work"], "resumed")
        self.assertEqual(done.run_data["agent_changed_files"], ["src/app.py", "src/new.py"])
        commit = done.run_data["verified_commit"]
        self.assertEqual(_git(self.repo, "show", f"{commit}:src/new.py"), "X = 1")

    def test_the_time_limit_covers_every_attempt_together(self) -> None:
        self._use_short_time_limit()
        started = time.monotonic()
        res = self._run(PRELUDE + "time.sleep(1.2)\n" + _answer())
        self.assertIn("timed out", res.run_data["escalation"]["detail"])
        # One attempt fits into the 2 seconds; the retry only gets what is left of them.
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(res.run_data["retries_used"], 1)
        self.assertIsNone(res.run_data["usage"]["cost_usd"])

    def test_question_keeps_the_changes(self) -> None:
        res = self._run(HALF_DONE + _answer(outcome="needs_spec_decision"))
        self.assertEqual(res.run_data["escalation"]["reason"], "needs_spec_decision")
        self.assertIsNotNone(self.store.work)

    def test_resumed_changes_that_fail_the_checks_are_dropped(self) -> None:
        self._stop_half_done()
        res = self._run(PRELUDE + _answer())
        self.assertEqual(res.verdict, "UNSATISFIED")
        self.assertEqual(res.run_data["partial_work"], "discarded")
        self.assertIsNone(self.store.work)
        self.assertEqual(self._run(FROM_SCRATCH).verdict, "SATISFIED")

    def test_resumed_changes_are_dropped_when_the_failed_check_aborts_the_flow(self) -> None:
        toml = self.repo / ".garden" / "garden.toml"
        with toml.open("a", encoding="utf-8") as file:
            file.write(
                '\n[flows.implement]\nscope = "all_specs"\n'
                '[[flows.implement.steps]]\nid = "implement"\ntype = "agent"\n'
                'agent = "claude"\npurpose = "implement"\n'
                '[[flows.implement.steps]]\nid = "verify"\ntype = "check"\n'
                'check = "verify_app"\non_fail = "abort"\n'
            )
        _git(self.repo, "commit", "-qam", "abort on a failed check")
        self._stop_half_done()
        res = self._run(PRELUDE + _answer())
        self.assertEqual(res.verdict, "ABORTED", res.run_data)
        self.assertEqual(res.run_data["partial_work"], "discarded")
        self.assertIsNone(self.store.work)

    def test_a_resumed_run_that_times_out_saves_its_progress(self) -> None:
        self._use_short_time_limit()
        self._stop_half_done()
        res = self._run(PRELUDE + "Path('src/more.py').write_text('')\n" + HANG)
        self.assertEqual(res.run_data["partial_work"], "saved")
        assert self.store.work is not None
        for name in (b"src/new.py", b"src/more.py"):
            self.assertIn(name, self.store.work)

    def test_resumed_changes_the_agent_took_back_are_dropped(self) -> None:
        self._stop_half_done()
        undo = "Path('src/new.py').unlink()\nPath('src/app.py').write_text(\"VALUE = 'before'\\n\")\n"
        res = self._run(PRELUDE + undo + _answer(outcome="failed"))
        self.assertEqual(res.run_data["partial_work"], "discarded")
        self.assertIsNone(self.store.work)

    def test_usage_limit_keeps_the_same_changes(self) -> None:
        self._stop_half_done()
        patch = self.store.work
        _write_claude_rate_limit_stub(self.claude)
        for _ in range(3):
            result = self._run(None)
            self.assertEqual(result.verdict, "INCONCLUSIVE")
            self.assertEqual(result.run_data["escalation"]["reason"], "usage_limit")
            self.assertEqual(self.store.work, patch)

    def test_resumed_changes_do_not_block_the_fallback_agent(self) -> None:
        repo = self._repo("with-fallback", fallback_agents=["gemini"])
        self._stop_half_done()
        _write_claude_rate_limit_stub(self.claude)
        res = self._run(None, repo)
        self.assertEqual(res.verdict, "SATISFIED", res.run_data)

    def test_conflict_with_the_current_target_starts_over(self) -> None:
        self._stop_half_done()
        (self.repo / "src" / "app.py").write_text("VALUE = 'moved'\n", encoding="utf-8")
        _git(self.repo, "commit", "-qam", "moved")
        res = self._run(FROM_SCRATCH)
        self.assertEqual(res.verdict, "SATISFIED", res.run_data)
        self.assertNotIn("partial_work", res.run_data)

    def test_changes_outside_the_delegation_are_not_kept(self) -> None:
        res = self._run(
            HALF_DONE + "Path('docs/specs/app.md').write_text('x')\n" + _answer(outcome="failed")
        )
        self.assertEqual(res.run_data["partial_work"], "refused")
        self.assertIsNone(self.store.work)

    def test_a_refused_attempt_leaves_the_earlier_changes(self) -> None:
        self._stop_half_done()
        patch = self.store.work
        self._run(PRELUDE + "Path('docs/specs/app.md').write_text('x')\n" + _answer())
        self.assertEqual(self.store.work, patch)

    def test_secrets_are_not_kept(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "local-value-1234"}):
            for body in (
                "Path('src/new.bin').write_bytes(b'\\0' + os.environ['CLAUDE_CODE_OAUTH_TOKEN'].encode())\n",
                "Path('src/new.py').write_text('ghp_' + 'a' * 36)\n",
            ):
                with self.subTest(body):
                    res = self._run(PRELUDE + body + _answer(outcome="failed"))
                    self.assertEqual(res.run_data["partial_work"], "refused")
                    self.assertIsNone(self.store.work)

    def test_an_unreachable_store_does_not_change_the_verdict(self) -> None:
        self.store = BrokenStore()
        res = self._run(HALF_DONE + _answer(outcome="failed"))
        self.assertEqual(res.run_data["escalation"]["reason"], "agent_failed")
        self.assertEqual(res.run_data["partial_work"], "failed")
        done = self._run(FROM_SCRATCH)
        self.assertEqual(done.verdict, "SATISFIED", done.run_data)

    def test_nothing_the_agent_started_writes_after_the_timeout(self) -> None:
        self._use_short_time_limit()
        late = self.tmp / "late"
        child = f"import time; time.sleep(4); open({str(late)!r}, 'w')"
        self._run(
            PRELUDE + f"import subprocess\nsubprocess.Popen([{sys.executable!r}, '-c', {child!r}])\n" + HANG
        )
        time.sleep(3)
        self.assertFalse(late.exists())


class CapturePartialPatchTests(unittest.TestCase):
    DELEGATION = DelegationConfig("propose_pr", ("**",), (), 0, 60)
    SECRET = b"local-test-value-2813"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "Garden Test")
        _git(self.repo, "config", "user.email", "test@example.invalid")

    def _commit_fixture(self, content: bytes) -> str:
        (self.repo / "fixture").write_bytes(content)
        _git(self.repo, "add", "fixture")
        _git(self.repo, "commit", "-qm", "Fixture")
        return _git(self.repo, "rev-parse", "HEAD")

    def test_deleted_text_and_binary_preimages_are_screened(self) -> None:
        for prefix in (b"config=", b"\0"):
            with (
                self.subTest(prefix=prefix),
                mock.patch.dict(os.environ, {"EXAMPLE_TOKEN": self.SECRET.decode()}),
            ):
                base = self._commit_fixture(prefix + self.SECRET)
                _git(self.repo, "rm", "-q", "fixture")
                with self.assertRaisesRegex(PartialWorkRefused, "contains_secret"):
                    capture_partial_patch(self.repo, base, self.DELEGATION)
                _git(self.repo, "reset", "-q", "--hard", base)
                (self.repo / "fixture").write_bytes(prefix + b"clean")
                with self.assertRaisesRegex(PartialWorkRefused, "contains_secret"):
                    capture_partial_patch(self.repo, base, self.DELEGATION)

    def test_snapshot_ignores_a_staged_edit_already_reverted_in_the_worktree(self) -> None:
        base = self._commit_fixture(b"original\n")
        (self.repo / "fixture").write_text("staged version\n")
        _git(self.repo, "add", "fixture")
        (self.repo / "fixture").write_text("original\n")
        (self.repo / "new").write_text("keep me\n")

        patch = capture_partial_patch(self.repo, base, self.DELEGATION)

        self.assertIn(b"+keep me", patch)
        self.assertNotIn(b"staged version", patch)
        self.assertEqual(_git(self.repo, "show", ":fixture"), "staged version")

    def test_capture_checks_and_saves_the_same_tree_if_worktree_changes(self) -> None:
        base = self._commit_fixture(b"original\n")
        (self.repo / "fixture").write_text("snapshot\n")

        def change_after_snapshot(repo, *args, **kwargs):
            result = git_output(repo, *args, **kwargs)
            if args[0] == "write-tree":
                (self.repo / "fixture").write_text("later change\n")
            return result

        with mock.patch("garden.core.partial_work.git_output", side_effect=change_after_snapshot):
            patch = capture_partial_patch(self.repo, base, self.DELEGATION)
        self.assertIn(b"+snapshot", patch)
        self.assertNotIn(b"later change", patch)

    def test_restore_keeps_ignored_addition_visible_and_rolls_it_back_when_forbidden(self) -> None:
        base = self._commit_fixture(b"original\n")
        new = self.repo / "new"
        new.write_text("keep me\n")
        patch = capture_partial_patch(self.repo, base, self.DELEGATION)
        new.unlink()
        (self.repo / ".gitignore").write_text("/new\n")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-qm", "Ignore fixture output")
        updated_base = _git(self.repo, "rev-parse", "HEAD")
        denied = DelegationConfig("propose_pr", ("**",), ("new",), 0, 60)
        store = MemoryStore()
        store.work = patch
        self.assertEqual(resume_partial_work(store, self.repo, updated_base, denied), ())
        self.assertFalse(new.exists())

        paths = resume_partial_work(store, self.repo, updated_base, self.DELEGATION)
        self.assertEqual(paths, ("new",))
        self.assertEqual(_git(self.repo, "diff", "--name-only", updated_base), "new")

    def test_already_staged_or_committed_deletions_can_be_resumed(self) -> None:
        base = self._commit_fixture(b"remove me\n")
        for commit_deletion in (False, True):
            with self.subTest(committed=commit_deletion):
                _git(self.repo, "rm", "-q", "fixture")
                if commit_deletion:
                    _git(self.repo, "commit", "-qm", "Remove fixture")
                (self.repo / "new").write_text("keep me\n")
                store = MemoryStore()
                kept = keep_partial_work(
                    store, self.repo, base, self.DELEGATION, resumed=False, checks_failed=False
                )
                self.assertEqual(kept, "saved")
                _git(self.repo, "reset", "-q", "--hard", base)
                (self.repo / "new").unlink()
                paths = resume_partial_work(store, self.repo, base, self.DELEGATION)
                self.assertCountEqual(paths, ("fixture", "new"))
                self.assertFalse((self.repo / "fixture").exists())
                self.assertEqual((self.repo / "new").read_text(), "keep me\n")
                _git(self.repo, "reset", "-q", "--hard", base)
                self.assertFalse((self.repo / "new").exists())


class PartialWorkStoreTests(unittest.TestCase):
    PATCH = b"diff \xff\r\n binary\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bare = Path(tmp.name) / "state.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare)], check=True)

    def _store(self, number: int, ensure_private: mock.Mock | None = None) -> GitPartialWorkStore:
        return GitPartialWorkStore(
            str(self.bare),
            f"partial-work/hub/app/issue-{number}",
            ensure_private=ensure_private or mock.Mock(),
        )

    def test_round_trip_per_issue_leaves_the_worker_state_alone(self) -> None:
        state = GitBranchStateStore(str(self.bare), "garden-state", hub_id="hub")
        version = state.write(state.read().data, expected_version=None)
        store = self._store(7)
        self.assertIsNone(store.load())
        store.clear()
        store.save(b"older")
        store.save(self.PATCH)
        self.assertEqual(self._store(7).load(), self.PATCH)
        self.assertIsNone(self._store(8).load())
        self.assertEqual(state.read().version, version)
        store.clear()
        self.assertIsNone(store.load())

    def test_store_writes_a_private_patch(self) -> None:
        store = self._store(7)
        original_git = store._run_git

        def inspect_patch(args, *, cwd, **kwargs):
            if args[0] == "add":
                self.assertEqual(stat.S_IMODE((cwd / "work.patch").stat().st_mode), 0o600)
            return original_git(args, cwd=cwd, **kwargs)

        with mock.patch.object(store, "_run_git", side_effect=inspect_patch):
            store.save(self.PATCH)

    def test_nothing_is_pushed_unless_the_repository_is_private(self) -> None:
        refuse = mock.Mock(side_effect=StateStoreError("public"))
        with self.assertRaisesRegex(StateStoreError, "public"):
            self._store(7, refuse).save(self.PATCH)
        self.assertEqual(_git(self.bare, "for-each-ref"), "")


class WorkerPartialWorkTests(unittest.TestCase):
    def _poll(self, work_res: dict, store: MemoryStore) -> mock.Mock:
        issue = {
            "number": 7, "title": "t", "body": "", "url": "u", "state": "OPEN",
            "createdAt": "2026-12-08T11:00:00Z", "labels": [{"name": "garden:ready"}],
        }
        prefix = "garden.control.worker."
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch(prefix + "_fetch_open_linked_issue_numbers", return_value=(set(), True, None)),
            mock.patch(prefix + "_fetch_ready_issues", return_value=([issue], True, None)),
            mock.patch(prefix + "_verify_ready_label_authorized", return_value=(True, "ok", False)),
            mock.patch(prefix + "_fetch_issue_claim_comments", return_value=[]),
            mock.patch(prefix + "_admit_issue_for_launch", return_value=(True, "admitted", False)),
            mock.patch(prefix + "_remove_ready_label", return_value=None),
            mock.patch(prefix + "work_issue", return_value=work_res) as work,
        ):
            poll_worker_once(
                [WorkerTarget("app", Path(tmp), "github.com/org/app", "org/app")],
                watch=False,
                open_partial_work=lambda repo, number: store,
            )
        return work

    def test_store_is_handed_over_and_emptied_once_a_pr_exists(self) -> None:
        for work_res, kept in (
            ({"verdict": "NEEDS_HUMAN", "exit_code": 4}, True),
            ({"verdict": "SATISFIED", "exit_code": 0, "pr_number": 9}, False),
        ):
            with self.subTest(work_res["verdict"]):
                store = MemoryStore()
                store.save(b"p")
                work = self._poll(work_res, store)
                self.assertIs(work.call_args.kwargs["partial_work"], store)
                self.assertEqual(store.work is not None, kept)


if __name__ == "__main__":
    unittest.main()
