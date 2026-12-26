"""Unfinished changes of a stopped run are kept, and the next run of the Issue resumes them."""

from __future__ import annotations

import os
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
from garden.core.engine import EngineRunResult, run_flow
from garden.core.partial_work import PartialWork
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
        self.repo = self._repo("repo", fallback_agents=[])

    def _repo(self, name: str, *, fallback_agents: list[str]) -> Path:
        repo = _init_repo_with_claude_and_gemini(
            self.tmp / name,
            claude_script=self.claude,
            gemini_script=self.gemini,
            fallback_agents=fallback_agents,
        )
        toml = repo / ".garden" / "garden.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                "timeout_sec = 30\nmax_cost_usd", "timeout_sec = 2\nmax_cost_usd"
            ),
            encoding="utf-8",
        )
        _git(repo, "commit", "-qam", "short agent timeout")
        return repo

    def _run(self, script: str | None, repo: Path | None = None) -> EngineRunResult:
        if script is not None:
            self.claude.write_text(script, encoding="utf-8")
        root = repo or self.repo
        res = run_flow(root, "implement", force=True, partial_work=self.store)
        self.assertEqual(list((root / ".garden" / "worktrees").iterdir()), [])
        return res

    def _stop_half_done(self) -> None:
        self.assertEqual(self._run(HALF_DONE + HANG).verdict, "NEEDS_HUMAN")
        self.assertIsNotNone(self.store.work)

    def test_timeout_keeps_the_changes_and_the_next_run_finishes_them(self) -> None:
        stopped = self._run(HALF_DONE + HANG)
        self.assertEqual(stopped.verdict, "NEEDS_HUMAN")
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
        res = self._run(HALF_DONE + "Path('docs/specs/app.md').write_text('x')\n" + HANG)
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
                    res = self._run(PRELUDE + body + HANG)
                    self.assertEqual(res.run_data["partial_work"], {"save": "contains_secret"})
                    self.assertIsNone(self.store.work)

    def test_an_unreachable_store_does_not_change_the_verdict(self) -> None:
        self.store = BrokenStore()
        res = self._run(HALF_DONE + HANG)
        self.assertEqual(res.run_data["escalation"]["reason"], "agent_failed")
        self.assertEqual(
            res.run_data["partial_work"], {"resume": "load_failed", "save": "save_failed"}
        )
        self.assertEqual(self._run(FROM_SCRATCH).verdict, "SATISFIED")

    def test_nothing_the_agent_started_writes_after_the_timeout(self) -> None:
        late = self.tmp / "late"
        child = f"import time; time.sleep(4); open({str(late)!r}, 'w')"
        self._run(
            PRELUDE + f"import subprocess\nsubprocess.Popen([{sys.executable!r}, '-c', {child!r}])\n" + HANG
        )
        time.sleep(3)
        self.assertFalse(late.exists())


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
