"""The commands and settings printed in the `garden-hub-setup` skill fit what the CLI generates."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest

from garden.cli import main
from garden.core.definition import load_definition

SKILL = Path(__file__).resolve().parents[1] / "skills" / "garden-hub-setup" / "SKILL.md"


def _blocks() -> list[tuple[str, str]]:
    text = SKILL.read_text(encoding="utf-8")
    for name, value in (("OWNER/APP", "me/app"), ("OWNER/STATE", "me/garden-state"), ("HUB_ID", "me")):
        text = text.replace(name, value)
    text = re.sub(r"\bID\b", "app", text).replace("--type TYPE", "--type cli")
    found = re.findall(r"(?ms)^( *)```(\w+)\n(.*?)^\1```$", text)
    return [(lang, textwrap.dedent(body)) for _, lang, body in found]


class GardenHubSetupSkillTests(unittest.TestCase):
    def test_settings_from_the_skill_make_a_valid_control_plane(self) -> None:
        blocks = _blocks()
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            commands = next(body for _, body in blocks if "garden hub init" in body)
            for line in commands.strip().splitlines():
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(shlex.split(line)[1:]), 0, line)
                json.loads(out.getvalue())
            catalog = Path("garden.toml").read_text(encoding="utf-8")
            self.assertIn('repository = "me/garden-state"', catalog)

            definition = Path("gardens/app/garden.toml")
            generated = definition.read_text(encoding="utf-8")
            settings = next(body for lang, body in blocks if lang == "toml")
            definition.write_text(
                generated[: generated.index("[delegation]")] + settings, encoding="utf-8"
            )
            loaded = load_definition(definition)
            self.assertEqual(loaded.delegation.mode, "propose_pr")
            self.assertEqual(loaded.workflow.default_agent, "claude")

            # The step goes into the lane job, between two steps that must exist there.
            workflow = Path(".github/workflows/worker.yml").read_text(encoding="utf-8")
            lane = workflow[workflow.index("\n  lane:\n") : workflow.index("\n  finish:\n")]
            self.assertIn("- name: Sync pinned common harness skills", lane)
            step = next(body for lang, body in blocks if lang == "yaml")
            for name in ("matrix.lane.repo", "vars.GARDEN_WORKER_REPOS", "secrets.GARDEN_TARGET_TOKEN"):
                self.assertIn(name, step)
                self.assertIn(name, lane)

    def test_scripts_in_the_skill_are_valid_shell(self) -> None:
        scripts = [body for lang, body in _blocks() if lang == "sh"]
        self.assertGreater(len(scripts), 5)
        for script in scripts:
            script = re.sub(r"<[A-Z][^>\n]*>", "placeholder", script)
            proc = subprocess.run(["sh", "-n"], input=script, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"{proc.stderr}\n{script}")


if __name__ == "__main__":
    unittest.main()
