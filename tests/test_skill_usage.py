"""Tests for recording which skills an agent opened."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from garden.core.adapters.skill_usage import find_opened_skills
from garden.core.definition import AgentConfig
from garden.core.engine import run_flow
from tests.test_agent_fallback import (
    _init_repo_with_claude_and_gemini,
    _write_claude_success_stub,
    _write_gemini_success_stub,
)


PROMPT = "# Garden Agent Task (implement)\n\n- Run ID: `run-1`\n- Step ID: `implement`\n"


def _claude_call(name: str, **args: object) -> dict[str, object]:
    call = {"type": "tool_use", "id": "t1", "name": name, "input": args}
    return {"type": "assistant", "message": {"role": "assistant", "content": [call]}}


def _claude_prompt(text: str = PROMPT) -> dict[str, object]:
    return {"type": "user", "message": {"role": "user", "content": text}}


class FindOpenedSkillsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def _write(self, rel: str, *entries: dict[str, object]) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        return path

    def _find(
        self, adapter: str, since: float = 0.0, env_allow: tuple[str, ...] = ()
    ) -> list[str] | None:
        agent = AgentConfig(
            name=adapter,
            adapter=adapter,
            command=(adapter,),
            env_allow=env_allow,
            env_allow_declared=bool(env_allow),
        )
        return find_opened_skills(agent, run_id="run-1", step_id="implement", since=since)

    def test_claude_counts_opened_files_and_the_skill_tool_only(self) -> None:
        log = self._write(
            ".claude/projects/p/s1.jsonl",
            {"type": "queue-operation", "operation": "dequeue"},
            _claude_prompt(PROMPT + "- `correct`: /s/correct/SKILL.md\n"),
            _claude_call("Read", file_path="/s/garden-flow/SKILL.md"),
            _claude_call("Skill", skill="pstack:poteto-mode"),
            _claude_call("Bash", command="ls /s && cat /s/tdd/SKILL.md | head -5"),
            _claude_call("Bash", command="git add skills/not-read/SKILL.md"),
            _claude_call("Edit", file_path="/s/not-read/SKILL.md"),
            _claude_call("Read", file_path="/s/garden-flow/SKILL.md"),
        )
        self._write(
            ".claude/projects/p/s1/subagents/agent-a.jsonl",
            _claude_call("Read", file_path="/s/how/SKILL.md"),
        )
        with log.open("a", encoding="utf-8") as handle:
            handle.write('{"type": "assist')
        self.assertEqual(self._find("claude"), ["garden-flow", "poteto-mode", "tdd", "how"])

    def test_antigravity_log(self) -> None:
        self._write(
            ".gemini/antigravity-cli/brain/b1/.system_generated/logs/transcript_full.jsonl",
            {"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{PROMPT}"},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/s/poteto-mode/SKILL.md"}},
                    {"name": "run_command", "args": {"CommandLine": "cat /s/correct/SKILL.md"}},
                ],
            },
        )
        self.assertEqual(self._find("antigravity"), ["poteto-mode", "correct"])

    def test_no_skill_opened_differs_from_no_log(self) -> None:
        self.assertIsNone(self._find("claude"))
        self._write(
            ".claude/projects/p/other.jsonl",
            _claude_prompt(PROMPT.replace("run-1", "run-2")),
            _claude_call("Read", file_path="/s/how/SKILL.md"),
        )
        self.assertIsNone(self._find("claude"))
        log = self._write(".claude/projects/p/s1.jsonl", _claude_prompt())
        self.assertEqual(self._find("claude"), [])
        self.assertIsNone(self._find("claude", since=log.stat().st_mtime + 1))
        self.assertIsNone(self._find("codex"))

    def test_claude_config_dir_counts_only_when_the_agent_receives_it(self) -> None:
        self._write(".claude/projects/p/s1.jsonl", _claude_prompt())
        self._write(
            "custom/projects/p/s1.jsonl", _claude_prompt(), _claude_call("Skill", skill="how")
        )
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / "custom")
        self.assertEqual(self._find("claude"), [])
        self.assertEqual(self._find("claude", env_allow=("CLAUDE_CONFIG_DIR",)), ["how"])

    def test_run_json_records_the_skills_of_each_agent_step(self) -> None:
        claude, gemini = self.home / "claude.py", self.home / "gemini.py"
        _write_claude_success_stub(claude)
        _write_gemini_success_stub(gemini)
        source = claude.read_text(encoding="utf-8").replace(
            "_ = sys.stdin.read()\n",
            "prompt = sys.stdin.read()\n"
            "log = Path.home() / '.claude/projects/p/s1.jsonl'\n"
            "log.parent.mkdir(parents=True)\n"
            "log.write_text(json.dumps({'message': {'content': prompt}}) + '\\n' + "
            f"{json.dumps(_claude_call('Skill', skill='poteto-mode'))!r})\n",
        )
        claude.write_text(source, encoding="utf-8")
        repo = _init_repo_with_claude_and_gemini(
            self.home / "repo", claude_script=claude, gemini_script=gemini
        )
        result = run_flow(repo, "implement", force=True)
        self.assertEqual(result.verdict, "SATISFIED", result.run_data)
        assert result.run_dir is not None
        saved = json.loads((result.run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(
            saved["skills_opened"],
            [{"step_id": "implement", "agent": "claude", "skills": ["poteto-mode"]}],
        )


if __name__ == "__main__":
    unittest.main()
