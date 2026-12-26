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

from garden.control.hub import WorkerStateConfig
from garden.control.partial_work_store import GitPartialWorkStore, partial_work_opener
from garden.control.state_store import GitBranchStateStore, StateStoreError
from garden.control.worker import WorkerTarget, poll_worker_once
from garden.core.definition import DelegationConfig
from garden.core.engine import EngineRunResult, run_flow
from garden.core.git_utils import git_output, git_run
from garden.core.partial_work import (
    PartialWork,
    PartialWorkRefused,
    apply_partial_patch,
    capture_partial_patch,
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


def _answer(cost: float = 0.1, outcome: str = "completed") -> str:
    return (
        "inner = '```json\\n' + json.dumps({'schema_version': 1, "
        f"'outcome': {outcome!r}, 'summary': 's', 'changed_files': [], "
        "'question': {'prompt': 'which?'}}) + '\\n```'\n"
        "print(json.dumps({'type': 'result', 'result': inner, 'model': 'm', "
        f"'total_cost_usd': {cost}, 'usage': {{'input_tokens': 5, 'output_tokens': 5}}}}))\n"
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
        self.work: PartialWork | None = None

    def load(self) -> PartialWork | None:
        return self.work

    def save(self, work: PartialWork) -> None:
        self.work = work

    def clear(self) -> None:
        self.work = None


class BrokenStore(MemoryStore):
    def load(self) -> PartialWork | None:
        raise StateStoreError("down")

    def save(self, work: PartialWork) -> None:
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

    def _use_short_agent_timeout(self) -> None:
        repo = self.repo
        toml = repo / ".garden" / "garden.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                "timeout_sec = 30\nmax_cost_usd", "timeout_sec = 2\nmax_cost_usd"
            ),
            encoding="utf-8",
        )
        _git(repo, "commit", "-qam", "short agent timeout")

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
        self._use_short_agent_timeout()
        stopped = self._run(HALF_DONE + HANG)
        self.assertEqual(stopped.verdict, "NEEDS_HUMAN")
        self.assertIn("timed out", stopped.run_data["escalation"]["detail"])
        self.assertEqual(stopped.run_data["partial_work"], {"save": "saved"})
        assert stopped.run_dir is not None and self.store.work is not None
        self.assertIn("続きから", (stopped.run_dir / "summary.md").read_text(encoding="utf-8"))
        self.assertEqual(self.store.work.stop_reason, "agent_failed")

        done = self._run(FINISH_THE_REST)
        self.assertEqual(done.verdict, "SATISFIED", done.run_data)
        self.assertEqual(done.run_data["partial_work"], {"resume": "resumed"})
        self.assertEqual(done.run_data["agent_changed_files"], ["src/app.py", "src/new.py"])
        commit = done.run_data["verified_commit"]
        self.assertEqual(_git(self.repo, "show", f"{commit}:src/new.py"), "X = 1")

    def test_cost_overrun_and_question_keep_the_changes(self) -> None:
        for script, reason in (
            (HALF_DONE + _answer(cost=1.9), "delegation_violation"),
            (HALF_DONE + _answer(outcome="needs_spec_decision"), "needs_spec_decision"),
        ):
            with self.subTest(reason):
                self.store.clear()
                self._run(script)
                assert self.store.work is not None
                self.assertEqual(self.store.work.stop_reason, reason)

    def test_resumed_changes_still_have_to_pass_the_checks(self) -> None:
        self._stop_half_done()
        self.assertEqual(self._run(PRELUDE + _answer()).verdict, "UNSATISFIED")

    def test_starts_over_after_two_resumed_runs_that_did_not_finish(self) -> None:
        self._stop_half_done()
        self._run(PRELUDE + _answer())
        assert self.store.work is not None
        self.assertEqual(self.store.work.resumed_failures, 1)
        res = self._run(PRELUDE + _answer())
        self.assertEqual(res.run_data["partial_work"], {"resume": "resumed", "save": "discarded"})
        self.assertIsNone(self.store.work)
        self.assertEqual(self._run(FROM_SCRATCH).verdict, "SATISFIED")

    def test_usage_limit_does_not_count_and_keeps_the_same_changes(self) -> None:
        self._stop_half_done()
        assert self.store.work is not None
        patch = self.store.work.patch
        _write_claude_rate_limit_stub(self.claude)
        for _ in range(3):
            self.assertEqual(self._run(None).verdict, "NEEDS_HUMAN")
            assert self.store.work is not None
            self.assertEqual((self.store.work.patch, self.store.work.resumed_failures), (patch, 0))

    def test_provider_limit_without_cost_does_not_discard_resumed_work(self) -> None:
        self._stop_half_done()
        original = self.store.work
        self.assertIsNotNone(original)
        _write_claude_rate_limit_stub(self.claude)
        stub = self.claude.read_text().replace("  'total_cost_usd': 0.0,\n", "")
        self.claude.write_text(stub)
        for _ in range(2):
            result = self._run(None)
            self.assertEqual(result.run_data["escalation"]["reason"], "delegation_violation")
            self.assertIn("cost_unverifiable", result.run_data["escalation"]["detail"])
            self.assertIsNotNone(self.store.work)
            self.assertEqual(self.store.work.patch, original.patch)
            self.assertEqual(self.store.work.resumed_failures, 0)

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
        self.assertEqual(res.run_data["partial_work"], {"resume": "not_applicable"})

    def test_changes_outside_the_delegation_are_not_kept(self) -> None:
        res = self._run(
            HALF_DONE + "Path('docs/specs/app.md').write_text('x')\n" + _answer(outcome="failed")
        )
        self.assertEqual(res.run_data["partial_work"], {"save": "outside_delegation"})
        self.assertIsNone(self.store.work)

    def test_a_refused_attempt_keeps_the_earlier_changes_and_counts(self) -> None:
        self._stop_half_done()
        assert self.store.work is not None
        patch = self.store.work.patch
        self._run(PRELUDE + "Path('docs/specs/app.md').write_text('x')\n" + _answer())
        assert self.store.work is not None
        self.assertEqual((self.store.work.patch, self.store.work.resumed_failures), (patch, 1))

    def test_secrets_are_not_kept(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "local-value-1234"}):
            for body in (
                "Path('src/new.bin').write_bytes(b'\\0' + os.environ['CLAUDE_CODE_OAUTH_TOKEN'].encode())\n",
                "Path('src/new.py').write_text('ghp_' + 'a' * 36)\n",
            ):
                with self.subTest(body):
                    res = self._run(PRELUDE + body + _answer(outcome="failed"))
                    self.assertEqual(res.run_data["partial_work"], {"save": "contains_secret"})
                    self.assertIsNone(self.store.work)

    def test_an_unreachable_store_does_not_change_the_verdict(self) -> None:
        self.store = BrokenStore()
        res = self._run(HALF_DONE + _answer(outcome="failed"))
        self.assertEqual(res.run_data["escalation"]["reason"], "agent_failed")
        self.assertEqual(
            res.run_data["partial_work"], {"resume": "load_failed", "save": "save_failed"}
        )
        done = self._run(FROM_SCRATCH)
        self.assertEqual(done.verdict, "SATISFIED", done.run_data)

    def test_nothing_the_agent_started_writes_after_the_timeout(self) -> None:
        self._use_short_agent_timeout()
        late = self.tmp / "late"
        child = f"import time; time.sleep(4); open({str(late)!r}, 'w')"
        self._run(
            PRELUDE + f"import subprocess\nsubprocess.Popen([{sys.executable!r}, '-c', {child!r}])\n" + HANG
        )
        time.sleep(3)
        self.assertFalse(late.exists())


class CapturePartialPatchTests(unittest.TestCase):
    DELEGATION = DelegationConfig("propose_pr", ("**",), (), 0, 60, 1.0)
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
            with self.subTest(prefix=prefix):
                base = self._commit_fixture(prefix + self.SECRET)
                _git(self.repo, "rm", "-q", "fixture")
                with self.assertRaisesRegex(PartialWorkRefused, "contains_secret"):
                    capture_partial_patch(
                        self.repo, base, self.DELEGATION,
                        environ={"EXAMPLE_TOKEN": self.SECRET.decode()},
                    )
                _git(self.repo, "reset", "-q", "--hard", base)
                (self.repo / "fixture").write_bytes(prefix + b"clean")
                with self.assertRaisesRegex(PartialWorkRefused, "contains_secret"):
                    capture_partial_patch(
                        self.repo, base, self.DELEGATION,
                        environ={"EXAMPLE_TOKEN": self.SECRET.decode()},
                    )

    def test_snapshot_ignores_a_staged_edit_already_reverted_in_the_worktree(self) -> None:
        base = self._commit_fixture(b"original\n")
        (self.repo / "fixture").write_text("staged version\n")
        _git(self.repo, "add", "fixture")
        (self.repo / "fixture").write_text("original\n")
        (self.repo / "new").write_text("keep me\n")

        patch = capture_partial_patch(self.repo, base, self.DELEGATION, environ={})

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
            patch = capture_partial_patch(self.repo, base, self.DELEGATION, environ={})
        self.assertIn(b"+snapshot", patch)
        self.assertNotIn(b"later change", patch)

    def test_restore_keeps_ignored_addition_visible_and_rolls_it_back_when_forbidden(self) -> None:
        base = self._commit_fixture(b"original\n")
        new = self.repo / "new"
        new.write_text("keep me\n")
        patch = capture_partial_patch(self.repo, base, self.DELEGATION, environ={})
        new.unlink()
        (self.repo / ".gitignore").write_text("/new\n")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-qm", "Ignore fixture output")
        updated_base = _git(self.repo, "rev-parse", "HEAD")
        denied = DelegationConfig("propose_pr", ("**",), ("new",), 0, 60, 1.0)
        patch_file = self.repo / "resume.patch"
        paths = apply_partial_patch(self.repo, updated_base, denied, patch, patch_file=patch_file)
        self.assertEqual(paths, ())
        self.assertFalse(new.exists())

        paths = apply_partial_patch(
            self.repo, updated_base, self.DELEGATION, patch, patch_file=patch_file
        )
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
                patch = capture_partial_patch(self.repo, base, self.DELEGATION, environ={})
                self.assertIsNotNone(patch)
                _git(self.repo, "reset", "-q", "--hard", base)
                (self.repo / "new").unlink()
                patch_file = self.repo / "resume.patch"

                def inspect_patch(repo, *args):
                    if args[0] == "apply":
                        self.assertEqual(stat.S_IMODE(patch_file.stat().st_mode), 0o600)
                    return git_run(repo, *args)

                with mock.patch("garden.core.partial_work.git_run", side_effect=inspect_patch):
                    paths = apply_partial_patch(
                        self.repo, base, self.DELEGATION, patch, patch_file=patch_file
                    )
                self.assertCountEqual(paths, ("fixture", "new"))
                self.assertFalse((self.repo / "fixture").exists())
                self.assertEqual((self.repo / "new").read_text(), "keep me\n")
                self.assertFalse(patch_file.exists())
                _git(self.repo, "reset", "-q", "--hard", base)
                self.assertFalse((self.repo / "new").exists())


class PartialWorkStoreTests(unittest.TestCase):
    WORK = PartialWork(b"diff \xff\r\n binary\n", "agent_failed", 1)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _bare(self) -> Path:
        path = self.tmp / "state.git"
        subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
        return path

    def _config(self) -> WorkerStateConfig:
        return WorkerStateConfig(
            backend="git_branch", repository=str(self._bare()), branch="garden-state"
        )

    def test_round_trip_per_issue_leaves_the_worker_state_alone(self) -> None:
        cfg = self._config()
        assert cfg.repository is not None
        state = GitBranchStateStore(cfg.repository, "garden-state", hub_id="hub")
        version = state.write(state.read().data, expected_version=None)
        open_work = partial_work_opener(cfg, hub_id="hub")
        assert open_work is not None
        store = open_work("app", 7)
        self.assertIsNone(store.load())
        store.clear()
        store.save(PartialWork(b"older", "x"))
        store.save(self.WORK)
        self.assertEqual(open_work("app", 7).load(), self.WORK)
        self.assertIsNone(open_work("app", 8).load())
        self.assertEqual(state.read().version, version)
        store.clear()
        self.assertIsNone(store.load())

    def test_store_writes_private_patch_and_metadata(self) -> None:
        store = GitPartialWorkStore(
            str(self._bare()), "partial-work/test", ensure_private=lambda: None
        )
        original_git = store._run_git

        def inspect_state_files(args, *, cwd, **kwargs):
            if args[0] == "add":
                for name in ("work.patch", "work.json"):
                    self.assertEqual(stat.S_IMODE((cwd / name).stat().st_mode), 0o600)
            return original_git(args, cwd=cwd, **kwargs)

        with mock.patch.object(store, "_run_git", side_effect=inspect_state_files):
            store.save(self.WORK)
        self.assertEqual(store.load(), self.WORK)

    def test_damaged_metadata_is_refused(self) -> None:
        cfg = self._config()
        open_work = partial_work_opener(cfg, hub_id="hub")
        assert open_work is not None and cfg.repository is not None
        open_work("app", 7).save(self.WORK)
        clone = self.tmp / "clone"
        branch = "partial-work/hub/app/issue-7"
        subprocess.run(["git", "clone", "-q", "-b", branch, cfg.repository, str(clone)], check=True)
        (clone / "work.json").write_text("{}")
        _git(clone, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "x")
        _git(clone, "push", "-q", "origin", branch)
        with self.assertRaises(StateStoreError):
            open_work("app", 7).load()

    def test_nothing_is_pushed_unless_the_repository_is_private(self) -> None:
        bare = self._bare()
        refuse = mock.Mock(side_effect=StateStoreError("public"))
        with self.assertRaisesRegex(StateStoreError, "public"):
            GitPartialWorkStore(str(bare), "partial-work/x", ensure_private=refuse).save(self.WORK)
        self.assertEqual(_git(bare, "for-each-ref"), "")

    def test_other_backends_turn_the_feature_off(self) -> None:
        cfg = WorkerStateConfig(backend="directory", path=str(self.tmp / "state"))
        self.assertIsNone(partial_work_opener(cfg, hub_id="hub"))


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
                store.save(PartialWork(b"p", "r"))
                work = self._poll(work_res, store)
                self.assertIs(work.call_args.kwargs["partial_work"], store)
                self.assertEqual(store.work is not None, kept)


if __name__ == "__main__":
    unittest.main()
