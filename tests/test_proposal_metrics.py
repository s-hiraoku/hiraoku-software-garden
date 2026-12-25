"""Tests for `garden metrics --proposals` (MVP-10 Step 4, external-agent-detailed §10)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from garden.control.intake import reject_proposal, scan_intake
from garden.control.metrics import collect_proposal_metrics
from tests.helpers import run_cli
from tests.test_proposal_intake import _init_control_plane, _make_proposal_md


def _write_events(root: Path, proposal_id: str, events: list[dict]) -> None:
    pdir = root / proposal_id
    pdir.mkdir(parents=True)
    (pdir / "events.jsonl").write_text(
        "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events),
        encoding="utf-8",
    )


def _write_rejected_input(root: Path, day: str, name: str, *, sender: str, reason: str, at: str) -> None:
    ddir = root / "rejected_inputs" / day
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / f"{name}.json").write_text(
        json.dumps({"at": at, "sender": sender, "reason": reason, "file": f"{name}.md"}),
        encoding="utf-8",
    )


def _received(at: str, sender: str, file: str | None = "a.md", **extra) -> dict:
    ev = {"at": at, "type": "received", "sender": sender, "repo": "example-app", "kind": "defect", "title": "t"}
    if file is not None:
        ev["file"] = file
    ev.update(extra)
    return ev


class ProposalMetricsTests(unittest.TestCase):
    def test_counts_rates_and_median_from_events(self) -> None:
        now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proposals"
            root.mkdir()
            (root / "state.lock").touch()

            # signals: adopted after 1h, then completed.
            _write_events(root, "P-20261201-0001", [
                _received("2026-12-01T00:00:00Z", "signals"),
                {"at": "2026-12-01T01:00:00Z", "type": "previewed"},
                {"at": "2026-12-01T01:00:00Z", "type": "adopted", "verb": "fix", "decision_id": "d1"},
                {"at": "2026-12-02T00:00:00Z", "type": "resolved", "outcome": "completed"},
            ])
            # signals: rejected after 3h, a duplicate reopens it, rejected again 2h later.
            _write_events(root, "P-20261201-0002", [
                _received("2026-12-01T00:00:00Z", "signals", file="b.md"),
                {"at": "2026-12-01T03:00:00Z", "type": "rejected", "reason": "noise"},
                {"at": "2026-12-03T00:00:00Z", "type": "signal", "receipt_state": "merged", "reopen": True, "file": "c.md"},
                {"at": "2026-12-03T02:00:00Z", "type": "rejected", "reason": "duplicate"},
            ])
            # signals: a digest proposal is created without a file; its file arrives as a signal.
            _write_events(root, "P-20261201-0003", [
                _received("2026-12-01T00:00:00Z", "signals", file=None, is_digest=True),
                {"at": "2026-12-01T00:00:00Z", "type": "signal", "receipt_state": "digested", "reopen": False, "file": "d.md"},
            ])
            # other-bot: adopted then dropped, decision in 30 minutes.
            _write_events(root, "P-20261201-0004", [
                _received("2026-12-05T00:00:00Z", "other-bot", file="e.md"),
                {"at": "2026-12-05T00:30:00Z", "type": "adopted", "verb": "spec", "decision_id": "d2"},
                {"at": "2026-12-06T00:00:00Z", "type": "resolved", "outcome": "dropped"},
            ])

            # One input error inside the 30-day window, one outside it.
            _write_rejected_input(root, "2026-12-04", "r1", sender="signals", reason="missing_public_summary", at="2026-12-04T00:00:00Z")
            _write_rejected_input(root, "2026-10-01", "r2", sender="signals", reason="schema_mismatch", at="2026-10-01T00:00:00Z")

            out = collect_proposal_metrics(root, now=now)

        sig = out["senders"]["signals"]
        self.assertEqual(sig["receipts"], 4)  # a.md, b.md, c.md (append), d.md (digested)
        self.assertEqual(sig["new_proposals"], 2)
        self.assertEqual(sig["appends"], 1)
        self.assertEqual(sig["digested"], 1)
        self.assertEqual(sig["duplicate_rate"], 0.25)
        self.assertEqual((sig["adopted"], sig["rejected"]), (1, 2))
        self.assertEqual(sig["adoption_rate"], round(1 / 3, 4))
        self.assertEqual(sig["reject_reasons"], {"noise": 1, "duplicate": 1, "out_of_scope": 0, "wont_fix": 0})
        self.assertEqual(sig["reopened"], 1)
        # Decisions took 1h, 3h and 2h (the second rejection is measured from the reopen).
        self.assertEqual(sig["median_decision_seconds"], 7200.0)
        self.assertEqual(sig["completion_rate"], 1.0)
        self.assertEqual(
            sig["input_errors"],
            {"placed_files": 5, "rejected_inputs": 1, "rate": 0.2, "by_reason": {"missing_public_summary": 1}},
        )

        other = out["senders"]["other-bot"]
        self.assertEqual(other["completion_rate"], 0.0)
        self.assertEqual(other["resolved_dropped"], 1)
        self.assertEqual(other["duplicate_rate"], 0.0)
        self.assertEqual(other["median_decision_seconds"], 1800.0)

        total = out["total"]
        self.assertEqual(total["receipts"], 5)
        self.assertEqual(total["adoption_rate"], 0.5)
        self.assertEqual(total["median_decision_seconds"], 5400.0)  # median of 0.5h, 1h, 2h, 3h
        self.assertEqual(out["input_error_window_days"], 30)

    def test_empty_store_reports_no_rates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = collect_proposal_metrics(Path(tmp) / "missing")
        self.assertEqual(out["senders"], {})
        self.assertIsNone(out["total"]["adoption_rate"])
        self.assertIsNone(out["total"]["median_decision_seconds"])

    def test_cli_reads_the_hub_store_and_filters_by_sender(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, second_sender=True)
            inbox = cp / ".garden" / "intake" / "inbox"
            (inbox / "signals").mkdir(parents=True)
            (inbox / "rogue").mkdir(parents=True)
            (inbox / "signals" / "first.md").write_bytes(_make_proposal_md(client_ref="c-1", source_keys="mail:aaa"))
            (inbox / "rogue" / "sneak.md").write_bytes(_make_proposal_md(client_ref="r-1", source_keys="mail:zzz"))
            res = scan_intake(catalog, min_age_sec=0)
            pid = next(r["proposal_id"] for r in res["processed"] if r["sender"] == "signals")
            reject_proposal(catalog, pid, "out_of_scope")

            proc = run_cli("metrics", "--proposals", "--catalog", str(catalog))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["hub_id"], "example-garden-hub")
            self.assertEqual(out["senders"]["signals"]["rejected"], 1)
            self.assertEqual(out["senders"]["signals"]["reject_reasons"]["out_of_scope"], 1)
            self.assertEqual(out["senders"]["rogue"]["input_errors"]["by_reason"], {"sender_not_allowed": 1})
            self.assertEqual(out["total"]["input_errors"]["rate"], 0.5)

            proc = run_cli("metrics", "--proposals", "--sender", "signals", "--catalog", str(catalog))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(sorted(json.loads(proc.stdout)["senders"]), ["signals"])

    def test_counts_signals_written_by_a_real_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, max_per_day=1)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)

            def place(name: str, client_ref: str, key: str) -> list[dict]:
                (inbox / name).write_bytes(_make_proposal_md(client_ref=client_ref, source_keys=key))
                return scan_intake(catalog, min_age_sec=0)["processed"]

            pid = place("first.md", "c-1", "mail:aaa")[0]["proposal_id"]
            reject_proposal(catalog, pid, "noise")
            self.assertTrue(place("dup.md", "c-2", "mail:aaa")[0]["reopened"])
            self.assertEqual(place("over.md", "c-3", "mail:bbb")[0]["state"], "digested")

            out = collect_proposal_metrics(cp / ".garden" / "proposals")

        sig = out["senders"]["signals"]
        self.assertEqual(
            (sig["receipts"], sig["new_proposals"], sig["appends"], sig["digested"], sig["reopened"]),
            (3, 1, 1, 1, 1),
        )
        self.assertEqual(sig["reject_reasons"]["noise"], 1)

    def test_repeated_rejections_of_one_client_ref_are_each_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)

            def place(body: bytes) -> dict:
                (inbox / "retry.md").write_bytes(body)
                return scan_intake(catalog, min_age_sec=0)["processed"][0]

            self.assertEqual(
                place(_make_proposal_md(client_ref="c-1", extra_fm_lines=["oops: 1"]))["state"],
                "rejected_input",
            )
            self.assertEqual(
                place(_make_proposal_md(client_ref="c-1", include_public_heading=False))["state"],
                "rejected_input",
            )
            self.assertEqual(place(_make_proposal_md(client_ref="c-1"))["state"], "open")

            out = collect_proposal_metrics(cp / ".garden" / "proposals")

        errors = out["senders"]["signals"]["input_errors"]
        self.assertEqual((errors["placed_files"], errors["rejected_inputs"]), (3, 2))
        self.assertEqual(sum(errors["by_reason"].values()), 2)
        self.assertEqual(len(errors["by_reason"]), 2, errors["by_reason"])

    def test_retrying_a_leftover_rejected_claim_does_not_add_a_placement(self) -> None:
        import garden.control.intake as intake_mod

        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "bad.md").write_bytes(_make_proposal_md(client_ref="c-1", extra_fm_lines=["oops: 1"]))

            orig_write = intake_mod._write_status_file

            def failing_write(*args, **kwargs):
                raise OSError("status write failed")

            intake_mod._write_status_file = failing_write
            try:
                first = scan_intake(catalog, min_age_sec=0)
            finally:
                intake_mod._write_status_file = orig_write
            self.assertTrue(first["errors"], first)

            # The claim is still there; the next scan retries the same placement.
            self.assertEqual(scan_intake(catalog, min_age_sec=0)["processed"][0]["state"], "rejected_input")
            out = collect_proposal_metrics(cp / ".garden" / "proposals")
            records = list((cp / ".garden" / "proposals" / "rejected_inputs").glob("*/*.json"))

        self.assertEqual(len(records), 1)
        errors = out["senders"]["signals"]["input_errors"]
        self.assertEqual((errors["placed_files"], errors["rejected_inputs"]), (1, 1))

    def test_cli_without_intake_config_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("metrics", "--proposals", "--catalog", str(Path(tmp) / "garden.toml"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("error:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
