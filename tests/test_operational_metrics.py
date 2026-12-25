import json
import tempfile
import unittest
from pathlib import Path

from garden.core.feedback import add_intervention
from tests.helpers import run_cli


class OperationalMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.garden = self.root / "external"

    def run_record(self, name, **data):
        path = self.garden / "runs" / name
        path.mkdir(parents=True)
        record = dict(schema_version=1, run_id=name, **data)
        (path / "run.json").write_text(json.dumps(record), encoding="utf-8")

    def metrics(self, *args):
        result = run_cli("metrics", "--garden-dir", str(self.garden), *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_unevaluated_conditions_and_windowed_interventions(self):
        for name in ["a", "b", "c"]:
            self.run_record(
                name,
                criteria_results={
                    "AC-1": {
                        "verdict": "not_evaluated",
                        "note": "outside flow scope (flow_checks)",
                    },
                    "AC-2": {
                        "verdict": "not_evaluated",
                        "note": "not executed because an earlier step halted the flow",
                    },
                    "AC-3": {"verdict": "unsatisfied"},
                    "AC-4": {"verdict": "inconclusive"},
                },
            )
        for name in ["a", "c", "missing"]:
            add_intervention(
                self.root,
                garden_dir=self.garden,
                run_id=name,
                category="flaky_env",
                summary=name,
            )
        result = self.metrics("--limit", "2")
        self.assertEqual(
            result["criteria_non_satisfied_counts"], {"AC-3": 2, "AC-4": 2}
        )
        self.assertEqual(
            result["criteria_not_evaluated_counts"],
            {
                "outside_scope": {"AC-1": 2},
                "halted": {"AC-2": 2},
                "unknown": {},
            },
        )
        self.assertEqual(result["criteria_verdict_counts"]["AC-4"], {"inconclusive": 2})
        self.assertEqual(result["interventions"]["total"], 1)
        self.assertEqual(result["interventions"]["by_category"], {"flaky_env": 1})
        self.assertEqual(self.metrics()["interventions"]["total"], 3)

    def test_observe_rechecks_never_skip_or_mix_flows_or_repositories(self):
        for name, flow, remote, verdict in [
            ("a", "verify", "x", "SATISFIED"),
            ("b", "other", "x", "UNSATISFIED"),
            ("c", "verify", "y", "SATISFIED"),
            ("d", "verify", "x", "INCONCLUSIVE"),
            ("e", "verify", "x", "SATISFIED"),
            ("f", "verify", "y", "SATISFIED"),
        ]:
            self.run_record(
                name,
                target={"remote": remote, "commit": "abcdef"},
                flow=flow,
                trigger={"event": "schedule"},
                verdict=verdict,
                duration_sec=3,
                versions={"cli": "v1" if name == "a" else "v2"},
            )
        result = self.metrics()["scheduled_rechecks"]
        self.assertEqual(result["same_commit"], 3)
        self.assertEqual(result["previously_satisfied"], 2)
        self.assertEqual(result["still_satisfied_duration_sec"], 3)
        self.assertEqual(
            result["regressions"],
            [
                {
                    "previous_run_id": "a",
                    "run_id": "d",
                    "verdict": "INCONCLUSIVE",
                    "versions_changed": True,
                }
            ],
        )
        self.assertEqual(
            self.metrics("--limit", "2")["scheduled_rechecks"]["same_commit"], 0
        )

    def test_work_items_include_unstarted_unknown_and_child_runs(self):
        for name, number in [("a", 1), ("b", 2), ("c", 3), ("d", 4), ("x", 99)]:
            self.run_record(
                name,
                trigger={"event": "issues", "issue_or_pr": number},
                target={"remote": "owner/project"},
                verdict="SATISFIED",
                finished_at="2026-12-01T20:00:00Z",
                usage={"cost_usd": None if name == "b" else 2.0},
            )
        path, rec = add_intervention(
            self.root,
            garden_dir=self.garden,
            run_id="b",
            category="flaky_env",
            summary="diagnose",
        )
        rec["recorded_at"] = "2026-12-01T21:00:00Z"
        path.write_text(json.dumps(rec))
        manifest = self.root / "work.json"
        due = "2026-12-02T00:00:00Z"
        manifest.write_text(
            json.dumps(
                {
                    "remote": "owner/project",
                    "as_of": "2026-12-03T00:00:00Z",
                    "items": [
                        {
                            "recurrence": True,
                            "issue": 1,
                            "related": [2],
                            "due_at": due,
                            "completed_at": due,
                            "extra_decisions": 0,
                            "human_minutes": 7,
                        },
                        {
                            "recurrence": False,
                            "issue": 3,
                            "due_at": due,
                            "completed_at": due,
                            "extra_decisions": 0,
                        },
                        {"issue": 4, "due_at": due, "completed_at": due},
                        {"issue": 5, "due_at": due},
                        {"issue": 6, "due_at": "2026-12-04T00:00:00Z"},
                    ],
                }
            )
        )
        report = self.metrics("--work-items", str(manifest))["work_items"]
        self.assertEqual(report["due"], 4)
        self.assertEqual(report["recurrence"]["rate"], 0.5)
        self.assertIsNone(report["rework_within_7d"]["rate"])
        self.assertEqual(report["completed"], 3)
        self.assertEqual(report["unassisted_on_time_rate"], 0.25)
        self.assertEqual(report["items"][0]["run_ids"], ["a", "b"])
        self.assertEqual(report["items"][0]["interventions"], 1)
        self.assertEqual(report["items"][3]["run_ids"], [])
        self.assertEqual(report["known_cost_usd_per_completion"], 2)
        self.assertEqual(report["unknown_cost_runs"], 1)
        self.assertEqual(report["unmatched_runs"], 1)
        self.assertEqual(report["human_minutes_recorded"], 7)
        self.assertEqual(report["items_with_human_minutes"], 1)

    def test_work_items_reject_double_counting_and_conflicting_options(self):
        p = self.root / "work.json"
        item = {"issue": 1, "due_at": "2026-12-02T00:00:00Z"}
        p.write_text(
            json.dumps(
                {"remote": "x", "as_of": "2026-12-03T00:00:00Z", "items": [item, item]}
            )
        )
        for options in [(), ("--limit", "1"), ("--proposals",)]:
            result = run_cli("metrics", "--work-items", str(p), *options)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Traceback", result.stderr)

    def test_late_or_unsuccessful_run_cannot_prove_completion(self):
        manifest = self.root / "work.json"
        due = "2026-12-02T00:00:00Z"
        manifest.write_text(
            json.dumps(
                {
                    "remote": "project",
                    "as_of": "2026-12-03T00:00:00Z",
                    "items": [
                        {
                            "issue": n,
                            "due_at": due,
                            "completed_at": due,
                            "extra_decisions": 0,
                        }
                        for n in range(1, 5)
                    ],
                }
            )
        )
        for n, (verdict, finished) in enumerate(
            [
                ("NEEDS_HUMAN", due),
                ("SATISFIED", "2026-12-02T01:00:00Z"),
                ("SATISFIED", "2026-12-03T01:00:00Z"),
                ("SATISFIED", None),
            ],
            1,
        ):
            self.run_record(
                str(n),
                trigger={"event": "issues", "issue_or_pr": n},
                target={"remote": "project"},
                verdict=verdict,
                finished_at=finished,
                usage={"cost_usd": 1},
            )
        report = self.metrics("--work-items", str(manifest))["work_items"]
        self.assertEqual(report["unassisted_on_time"], 0)
        self.assertEqual(report["known_cost_usd_per_completion"], 0.5)
        self.assertEqual(report["unmatched_runs"], 1)

    def test_post_completion_feedback_and_future_invalid_observation(self):
        done = "2026-12-09T00:00:00Z"
        self.run_record(
            "record",
            trigger={"event": "issues", "issue_or_pr": 1},
            target={"remote": "project"},
            verdict="SATISFIED",
            finished_at=done,
        )
        path, record = add_intervention(
            self.root,
            garden_dir=self.garden,
            run_id="record",
            category="flaky_env",
            summary="investigate",
        )
        record["recorded_at"] = "2026-12-11T00:00:00Z"
        path.write_text(json.dumps(record))
        manifest = self.root / "work.json"
        cohort = {
            "remote": "project",
            "as_of": "2026-12-12T00:00:00Z",
            "items": [
                {
                    "issue": 1,
                    "completed_at": done,
                    "due_at": done,
                    "extra_decisions": 0,
                },
            ],
        }
        manifest.write_text(json.dumps(cohort))
        self.assertEqual(
            self.metrics("--work-items", str(manifest))["work_items"][
                "unassisted_on_time"
            ],
            1,
        )
        record.pop("recorded_at")
        path.write_text(json.dumps(record))
        self.assertEqual(
            self.metrics("--work-items", str(manifest))["work_items"][
                "unassisted_on_time"
            ],
            0,
        )
        cohort["items"].append(
            {"issue": 2, "due_at": "2026-12-20T00:00:00Z", "recurrence": "yes"}
        )
        manifest.write_text(json.dumps(cohort))
        result = run_cli("metrics", "--work-items", str(manifest))
        self.assertEqual(result.returncode, 2)
        self.assertIn("recurrence must be", result.stderr)
