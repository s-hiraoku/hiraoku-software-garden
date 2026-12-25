"""Tests for the template release gate and release-evidence.json generation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from garden.control.release_gate import run_template_release_gate
from tests.helpers import run_cli


class TemplateReleaseGateTests(unittest.TestCase):
    def test_release_gate_passes_for_all_four_templates_and_writes_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence_path = Path(tmp) / "out" / "release-evidence.json"
            evidence = run_template_release_gate(
                all_templates=True,
                output_path=evidence_path,
            )
            self.assertTrue(evidence["overall_passed"], evidence)
            names = [r["template"] for r in evidence["results"]]
            self.assertEqual(names, ["cli", "http-api", "library", "web-frontend"])

            for item in evidence["results"]:
                self.assertTrue(item["passed"], item)
                self.assertEqual(item["version"], 2)
                self.assertEqual(item["fresh_init"]["doctor_exit_code"], 0)
                self.assertEqual(item["fresh_init"]["verify_flow"], "verify")
                self.assertTrue(item["fresh_init"]["flows_synthesized"])
                self.assertTrue(item["fresh_init"]["triggers_synthesized"])
                self.assertEqual(item["fresh_init"]["pass_verdict"], "SATISFIED")
                self.assertEqual(item["fresh_init"]["fail_verdict"], "UNSATISFIED")
                self.assertEqual(item["upgrade"]["mode"], "real_previous_version")
                self.assertEqual(item["upgrade"]["from_version"], 1)
                self.assertEqual(item["upgrade"]["to_version"], 2)
                self.assertEqual(item["upgrade"]["post_upgrade_verdict"], "SATISFIED")
                self.assertIn(
                    "custom_operator_check", item["upgrade"]["preserved_custom_checks"]
                )

            self.assertTrue(evidence_path.is_file())
            loaded = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema_version"], 1)
            self.assertTrue(loaded["overall_passed"])

    def test_cli_template_gate_single_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "cli-evidence.json"
            proc = run_cli("template-gate", "--type", "cli", "--output", str(out_file))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["overall_passed"])
            self.assertEqual(len(payload["results"]), 1)
            self.assertEqual(payload["results"][0]["version"], 2)
            self.assertTrue(out_file.is_file())

            # Legacy v1 gate also remains verifiable (synthetic next-version upgrade)
            v1_proc = run_cli("template-gate", "--type", "cli", "--version", "1")
            self.assertEqual(v1_proc.returncode, 0, v1_proc.stderr)
            v1_payload = json.loads(v1_proc.stdout)
            self.assertTrue(v1_payload["overall_passed"])
            v1_item = v1_payload["results"][0]
            self.assertEqual(v1_item["version"], 1)
            self.assertEqual(v1_item["fresh_init"]["verify_flow"], "verify_only")
            self.assertFalse(v1_item["fresh_init"]["flows_synthesized"])
            self.assertIn("release_gate_candidate", v1_item["upgrade"]["proposed_new_checks"])
