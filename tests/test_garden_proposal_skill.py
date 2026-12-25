"""The bundled `garden-proposal` skill's round trip works against a real intake box (MVP-10 Step 3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import unittest

from garden.core.definition import load_definition
from garden.core.harness import build_step_skill_context
from garden.control.intake import check_proposal_file, scan_intake
from tests.test_proposal_intake import _init_control_plane

SKILL = Path(__file__).resolve().parents[1] / "skills" / "garden-proposal" / "SKILL.md"


def _example_proposal() -> str:
    text = SKILL.read_text(encoding="utf-8")
    match = re.search(r"### Example\n\n```markdown\n(.*?)```", text, re.S)
    assert match, "SKILL.md must keep its example proposal block"
    return match.group(1)


class GardenProposalSkillTests(unittest.TestCase):
    def test_skill_frontmatter_names_the_skill(self) -> None:
        head = SKILL.read_text(encoding="utf-8").split("---", 2)[1]
        self.assertIn("name: garden-proposal", head)
        self.assertIn("description:", head)

    def test_skill_is_not_offered_to_workers_as_a_toolbox_skill(self) -> None:
        # The skill is for agents outside the garden; a worker running on the nursery itself must not see it.
        root = SKILL.parents[2]
        definition = load_definition(root / ".garden" / "garden.toml")
        for adapter in ("codex", "claude", "gemini", "antigravity"):
            _, catalog = build_step_skill_context(root, definition, nursery_root=root, adapter=adapter)
            self.assertNotIn("garden-proposal", [entry.name for entry in catalog], adapter)

    def test_example_round_trip_context_proposal_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            box = cp / ".garden" / "intake"
            inbox = box / "inbox" / "signals"
            inbox.mkdir(parents=True)

            # A first scan publishes the context file the skill tells the agent to read.
            scan_intake(catalog, min_age_sec=0)
            ctx = json.loads((box / "context" / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(ctx["schema"], "garden-proposal-context/1")
            spec = ctx["repos"][0]["specs"][0]
            self.assertEqual((ctx["repos"][0]["repo"], spec["spec"]), ("example-app", "notifications"))
            self.assertIn("AC-004", [c["id"] for c in spec["criteria"]])

            # Write under a temporary name, check it, then rename, as the skill says.
            tmp_path = inbox / ".notify-resend-20261207.md.tmp"
            tmp_path.write_text(_example_proposal(), encoding="utf-8")
            final = inbox / "notify-resend-20261207.md"
            os.rename(tmp_path, final)
            checked = check_proposal_file(final, catalog_path=catalog)
            self.assertEqual(checked["exit_code"], 0, checked)

            scan_intake(catalog, min_age_sec=0)
            status = json.loads(
                (box / "status" / "signals" / "notify-resend-20261207.json").read_text(encoding="utf-8")
            )
            self.assertEqual(status["schema"], "garden-proposal-status/1")
            self.assertEqual(status["state"], "open")
            self.assertEqual(status["client_ref"], "round-20261207T0600Z-3")
            self.assertNotIn("報告者", json.dumps(status, ensure_ascii=False))

            ctx = json.loads((box / "context" / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [p["source_keys"] for p in ctx["proposals"]], [["mail:3f2a9c1e", "mail:77b0d412"]]
            )


if __name__ == "__main__":
    unittest.main()
