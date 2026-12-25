"""`[checks.*].verifies` and `[verification]`: what doctor reports as missing."""

from __future__ import annotations

import unittest

from garden.core.definition import DefinitionError, load_definition_bytes
from garden.control.doctor import _verification_coverage_item
from tests.helpers import PSTACK_SHA


def _definition(checks: str, *, template: str = "cli", verification: str = ""):
    text = f"""
schema_version = 1
[template]
name = "{template}"
version = 2
[common_harness]
name = "pstack"
ref = "{PSTACK_SHA}"
[target_harness]
name = "h"
version = 1
[spec]
paths = ["docs/specs/app.md"]
[delegation]
mode = "observe_only"
max_retries = 0
max_duration_sec = 60
max_cost_usd = 0.0
{checks}
{verification}
"""
    return load_definition_bytes(text.encode("utf-8"), "garden.toml")


def _check(name: str, extra: str = "") -> str:
    return f'[checks.{name}]\ncommand = ["true"]\ncovers = ["AC-001"]\n{extra}\n'


class VerificationCoverageTests(unittest.TestCase):
    def _missing(self, definition) -> list[str]:
        item = _verification_coverage_item(definition)
        if item.status == "ok":
            return []
        self.assertEqual(item.status, "warn")
        return item.detail.split(": ", 1)[1].split(". ", 1)[0].split(", ")

    def test_undeclared_kinds_are_reported(self):
        self.assertEqual(
            self._missing(_definition(_check("a", 'verifies = ["types", "tests"]'))),
            ["lint", "mutation", "formal"],
        )

    def test_ui_is_expected_only_where_there_is_a_screen(self):
        self.assertNotIn("ui", self._missing(_definition(_check("a"))))
        self.assertIn("ui", self._missing(_definition(_check("a"), template="web-frontend")))
        self.assertIn("ui", self._missing(_definition(_check("a"), verification="[verification]\nhas_ui = true")))
        self.assertNotIn(
            "ui",
            self._missing(
                _definition(_check("a"), template="web-frontend", verification="[verification]\nhas_ui = false")
            ),
        )

    def test_formal_check_counts_and_not_applicable_is_silent(self):
        formal = _check(
            "f",
            'kind = "formal_check"\ntool = "python-exhaustive"\nmodel_path = "m.py"\ninvariants = ["INV-001"]',
        )
        definition = _definition(
            _check("a", 'verifies = ["types", "tests"]') + formal,
            verification='[verification]\nnot_applicable = ["lint", "mutation"]',
        )
        self.assertEqual(self._missing(definition), [])

    def test_proposed_checks_do_not_count(self):
        definition = _definition(_check("a") + _check("b", 'verifies = ["lint"]\nstatus = "proposed"'))
        self.assertIn("lint", self._missing(definition))

    def test_invalid_declarations_are_rejected(self):
        for checks, verification in (
            (_check("a", 'verifies = ["typo"]'), ""),
            (_check("a"), '[verification]\nnot_applicable = ["typo"]'),
            (_check("a"), "[verification]\nhas_ui = 1"),
            (_check("a"), "[verification]\nhas_uis = true"),
        ):
            with self.subTest(checks=checks, verification=verification):
                with self.assertRaises(DefinitionError):
                    _definition(checks, verification=verification)


if __name__ == "__main__":
    unittest.main()
