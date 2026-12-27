"""Stop diagnosis of `garden:needs-human`: what is published, kept and uploaded (#181)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from garden.control.hub import _render_hub_watch_workflow, _render_hub_worker_workflow
from garden.control.pr_watch import PrCheckItem, PrSnapshot, watch_pr
from garden.control.report import (
    DIAGNOSTICS_FILENAME,
    MAX_DIAGNOSTICS_BYTES,
    AgentStop,
    build_diagnosis,
    post_github_report,
    render_diagnosis_markdown,
    write_diagnostics,
)
from garden.control.work import work_issue
from garden.core.env_sanitize import public_detail
from tests.helpers import commit_all
from tests.test_pr_watch_and_work import _setup_repo_with_bare_origin


SECRET = "ghp_" + "a" * 36
ENV_SECRET = "very-secret-env-value-1234"
ACTIONS_ENV = {
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_REPOSITORY": "example/hub",
    "GITHUB_RUN_ID": "4242",
    "TEST_AGENT_TOKEN": ENV_SECRET,
}
RUN_URL = "https://github.com/example/hub/actions/runs/4242"


def _slow_agent(path: Path, *, partial_output: bool) -> Path:
    say = f"print({SECRET!r} + {ENV_SECRET!r}, flush=True)\n" if partial_output else ""
    path.write_text(f"import time\n{say}time.sleep(30)\n", encoding="utf-8")
    return path


def _short_timeout(repo: Path, seconds: int = 2) -> None:
    definition = repo / ".garden" / "garden.toml"
    text = definition.read_text(encoding="utf-8")
    definition.write_text(
        text.replace("max_duration_sec = 120", f"max_duration_sec = {seconds}"), encoding="utf-8"
    )
    commit_all(repo, "short timeout")
    subprocess.run(["git", "-C", str(repo), "push", "origin", "main"], check=True, capture_output=True)


def _assert_no_secret(case: unittest.TestCase, *texts: str) -> None:
    for text in texts:
        case.assertNotIn(SECRET, text)
        case.assertNotIn(ENV_SECRET, text)


class IssueTimeoutTests(unittest.TestCase):
    def _run(self, *, partial_output: bool = False, script: str | None = None, missing: bool = False):
        """`work_issue` as the worker runs it, with every `gh` call recorded instead of made."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        agent = _slow_agent(base / "slow.py", partial_output=partial_output)
        if script is not None:
            agent.write_text(script, encoding="utf-8")
        repo, _ = _setup_repo_with_bare_origin(base, agent_script=agent)
        if missing:
            definition = repo / ".garden" / "garden.toml"
            text = definition.read_text(encoding="utf-8")
            definition.write_text(
                text.replace(json.dumps(sys.executable), '"/nonexistent/agent-cli"'),
                encoding="utf-8",
            )
            commit_all(repo, "missing agent")
        _short_timeout(repo)
        issue = {"number": 181, "title": "t", "body": "## 受け入れ条件\n- [ ] works\n"}
        comments: list[str] = []
        real_run = subprocess.run

        def fake_gh(args, *rest, **kwargs):
            if args[0] != "gh":
                return real_run(args, *rest, **kwargs)
            if args[1:3] == ["issue", "comment"]:
                comments.append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(args, 0, "{}", "")

        with (
            patch.dict(os.environ, ACTIONS_ENV),
            patch("subprocess.run", side_effect=fake_gh),
            patch("garden.control.work.fetch_github_issue", return_value=issue),
        ):
            result = work_issue(repo, issue_number=181, watch=False)
        run_dir = Path(result["run_dir"])
        self.assertEqual(len(comments), 1, result)
        (comment,) = comments
        return (
            result,
            comment,
            (run_dir / "summary.md").read_text(encoding="utf-8"),
            (run_dir / "run.json").read_text(encoding="utf-8"),
            run_dir / DIAGNOSTICS_FILENAME,
        )

    def test_notice_leads_to_the_record_and_says_what_is_unknown(self) -> None:
        res, comment, summary, run_json, path = self._run(partial_output=False)
        record = path.read_text(encoding="utf-8")
        run_id = res["run_id"]

        self.assertEqual(res["verdict"], "NEEDS_HUMAN")
        self.assertEqual(comment, summary)
        for expected in (
            "**停止した工程**: `impl`",
            "**構造化された理由**: `agent_failed`（原因: `timeout`）",
            f"**実行 ID**: `{run_id}`",
            f"`runs/{run_id}/{DIAGNOSTICS_FILENAME}`",
            f"]({RUN_URL})",
            "エージェント: mock_fixer（種別 mock）",
            "上限 2 秒に対して経過",
            "応答ファイル: なし",
            "何の処理で止まったかは不明",
            "途中出力は取得できなかった（0 bytes）",
            "未実行の後続チェック: verify_ready",
            "再試行: 0 回",
            "**観測した事実**",
            "**推定**",
            "**不明な情報**",
            "**次に確認すること**",
        ):
            self.assertIn(expected, comment)
        data = json.loads(record)
        self.assertEqual(data["run_id"], run_id)
        self.assertTrue(data["agent"]["process"]["timed_out"])
        self.assertEqual(data["log_url"], RUN_URL)
        self.assertEqual(json.loads(run_json)["diagnosis"], data)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_partial_output_is_counted_but_never_published_or_kept(self) -> None:
        _, comment, summary, run_json, path = self._run(partial_output=True)
        record = path.read_text(encoding="utf-8")

        self.assertIn("途中出力はあったが", comment)
        self.assertNotIn("途中出力は取得できなかった", comment)
        self.assertGreater(json.loads(record)["agent"]["process"]["stdout_bytes"], 0)
        _assert_no_secret(self, comment, summary, run_json, record)

    def test_guard_violation_and_start_failure_name_what_to_check(self) -> None:
        _, guard, *_ = self._run(script="open('README.md', 'w').write('outside')\n")
        self.assertIn("**構造化された理由**: `delegation_violation`", guard)
        self.assertIn("許可パス", guard)
        self.assertIn("未実行の後続チェック: verify_ready", guard)

        _, start, *_ = self._run(missing=True)
        self.assertIn("原因: `agent_unavailable`", start)
        self.assertIn("起動できなかった", start)
        self.assertIn("garden doctor", start)


class PrTimeoutTests(unittest.TestCase):
    def test_review_fix_timeout_is_explained_on_the_pr_and_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            agent = _slow_agent(base / "slow.py", partial_output=True)
            repo, _ = _setup_repo_with_bare_origin(base, agent_script=agent)
            _short_timeout(repo)
            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/slow"], check=True, capture_output=True)
            (repo / "src" / "app.txt").write_text("BAD\n", encoding="utf-8")
            head = commit_all(repo, "pr commit")
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "feat/slow"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
            snapshot = PrSnapshot(
                number=7,
                url="https://github.com/example/app/pull/7",
                state="OPEN",
                is_draft=False,
                is_cross_repository=False,
                mergeable="MERGEABLE",
                merge_state_status="UNSTABLE",
                head_ref_name="feat/slow",
                base_ref_name="main",
                head_ref_oid=head,
                checks=(PrCheckItem("verify_ready", "failed", "FAILURE"),),
                findings=(),
            )
            comments: list[str] = []
            with (
                patch.dict(os.environ, ACTIONS_ENV),
                patch("garden.control.pr_watch.fetch_pr_snapshot", return_value=snapshot),
                patch("garden.control.pr_watch._set_pr_managed_label", return_value={}),
                patch(
                    "garden.control.pr_watch._hydrate_pr_watch_round_state",
                    return_value=(0, set(), None, True, None),
                ),
                patch("garden.control.pr_watch._fetch_authenticated_pr_watch_login", return_value=None),
                patch(
                    "garden.control.pr_watch._post_pr_comment",
                    side_effect=lambda _number, body, **_: comments.append(body),
                ),
            ):
                result = watch_pr(repo, 7, poll_interval_sec=1, once=True, trust_pr_code=True)

            self.assertEqual(result["status"], "needs_human", result)
            (comment,) = comments
            (path,) = (repo / ".garden" / "runs").glob(f"pr-watch-7-*/{DIAGNOSTICS_FILENAME}")
            record = path.read_text(encoding="utf-8")
            for expected in (
                "**停止した工程**: `agent`",
                "原因: `timeout`",
                f"`runs/{path.parent.name}/{DIAGNOSTICS_FILENAME}`",
                f"]({RUN_URL})",
                "途中出力はあったが",
                "自動修正ラウンド: 1 回",
                "未実行の後続チェック: verify_ready",
            ):
                self.assertIn(expected, comment)
            _assert_no_secret(self, comment, record)


class DiagnosisTests(unittest.TestCase):
    def _agent(self, name: str, failure: str | None = None, **facts: object) -> AgentStop:
        attempt_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, attempt_dir)
        base = {
            "started": True,
            "timed_out": False,
            "limit_sec": 600.0,
            "elapsed_sec": 1.0,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
        }
        (attempt_dir / "process.json").write_text(json.dumps({**base, **facts}), encoding="utf-8")
        return AgentStop(name, name, attempt_dir, failure=failure)

    def _render(self, **kwargs: object) -> str:
        diagnosis = build_diagnosis(source="issue", run_id="r1", stage="impl", **kwargs)  # type: ignore[arg-type]
        return "\n".join(render_diagnosis_markdown(diagnosis, saved=True))

    def test_each_kind_of_stop_names_the_next_check(self) -> None:
        start = self._render(reason="agent_failed", agent=self._agent("claude", started=False))
        self.assertIn("起動できなかった", start)
        self.assertIn("GARDEN_AGENT_NPM_PACKAGES", start)

        auth = self._render(
            reason="agent_failed",
            agent=self._agent("claude", "auth_error", exit_code=1),
            fallbacks=[("codex", "timeout")],
        )
        inferred = auth.split("**推定**")[1].split("**不明な情報**")[0]
        self.assertIn("auth_error", inferred)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", auth)
        self.assertIn("codex（timeout）", auth)

        guard = self._render(reason="delegation_violation", unrun_checks=["verify"])
        self.assertIn("許可パス", guard)
        self.assertIn("未実行の後続チェック: verify", guard)

        fix = self._render(reason="local_check_failed:verify", rounds_used=3)
        self.assertIn("失敗したチェックを手元で実行", fix)
        self.assertIn("自動修正ラウンド: 3 回", fix)

    def test_provider_output_quoted_by_the_adapter_is_dropped(self) -> None:
        detail = "claude adapter did not emit a valid Garden JSON response (exit_code=1): raw log"
        self.assertNotIn("raw log", public_detail(detail))
        self.assertIn("exit_code=1", public_detail(detail))

    def test_record_stays_within_the_size_limit(self) -> None:
        diagnosis = build_diagnosis(source="issue", run_id="r1", stage="impl", reason="x")
        diagnosis["observed"] = ["x" * MAX_DIAGNOSTICS_BYTES]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(write_diagnostics(Path(tmp), diagnosis))
            payload = (Path(tmp) / DIAGNOSTICS_FILENAME).read_bytes()
        self.assertLessEqual(len(payload), MAX_DIAGNOSTICS_BYTES)
        self.assertTrue(json.loads(payload)["truncated"])

    def test_notice_remains_when_the_diagnosis_cannot_be_read_or_saved(self) -> None:
        run_data = {
            "schema_version": 1,
            "run_id": "r1",
            "idempotency_key": "k",
            "verdict": "NEEDS_HUMAN",
            "escalation": {"reason": "agent_failed", "detail": f"token {SECRET}"},
        }
        posted: list[str] = []

        def fake_gh(args, **_):
            if args[1:3] == ["issue", "comment"]:
                posted.append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(args, 0, "{}", "")

        for steps, expected in (
            ([], "保存できませんでした"),
            (["../outside/step.json"], "診断情報を取得できませんでした"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / DIAGNOSTICS_FILENAME).mkdir()
                (Path(tmp) / "run.json").write_text(
                    json.dumps({**run_data, "steps": steps}), encoding="utf-8"
                )
                (Path(tmp) / "summary.md").write_text(f"token {SECRET}\n", encoding="utf-8")
                with patch("subprocess.run", side_effect=fake_gh):
                    post_github_report(Path(tmp), 181)
            self.assertIn(expected, posted[-1])
            _assert_no_secret(self, posted[-1])

    def test_generated_workflows_upload_the_record_for_thirty_days(self) -> None:
        for text in (
            _render_hub_watch_workflow("v1.0.0"),
            _render_hub_worker_workflow(hub_id="h", nursery_ref="v1.0.0"),
        ):
            upload = text[text.index(f"gardens/*/runs/*/{DIAGNOSTICS_FILENAME}") :]
            self.assertIn("retention-days: 30", upload)


if __name__ == "__main__":
    unittest.main()
