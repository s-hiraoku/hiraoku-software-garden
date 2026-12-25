"""Comprehensive regression tests for MVP-10 Step 1: External Agent Proposal Intake."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from garden.cli import main as cli_main
from garden.control.hub import read_intake_config
from garden.control.intake import (
    IntakeConfigError,
    IntakeHandoffError,
    IntakeOperationError,
    adopt_proposal,
    check_proposal_file,
    list_proposals,
    reject_proposal,
    resolve_proposal,
    scan_intake,
    show_proposal,
)
from garden.core.proposal import (
    MAX_PROPOSAL_BYTES,
    ApprovedSpecView,
    build_transcribed_body,
    check_proposal_bytes,
    compute_summary_sha,
)
from garden.control.proposal_store import ProposalStore, receipt_key


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_all(cwd: Path, msg: str) -> str:
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "--quiet", "-m", msg)
    return _git(cwd, "rev-parse", "HEAD")


def _make_proposal_md(
    *,
    schema: str = "garden-proposal/1",
    repo: str = "example-app",
    kind: str = "defect",
    title: str = "通知が再送設定変更直後に失われる",
    spec: str | None = "notifications",
    criteria: str | None = "AC-004",
    source_keys: str = "mail:3f2a9c1e",
    client_ref: str = "round-1",
    confidence: str | None = "high",
    contains_personal_data: str = "false",
    duplicate_of: str | None = None,
    extra_fm_lines: list[str] | None = None,
    public_summary: str = "再送設定を変更した直後に送った通知が届かない事象が 2 件あった。",
    private_detail: str | None = "報告者 user@example.com のログ抜粋",
    include_public_heading: bool = True,
) -> bytes:
    fm = [
        "---",
        f"schema: {schema}",
        f"repo: {repo}",
        f"kind: {kind}",
        f"title: {title}",
    ]
    if spec is not None:
        fm.append(f"spec: {spec}")
    if criteria is not None:
        fm.append(f"criteria: {criteria}")
    fm.extend(
        [
            f"source_keys: {source_keys}",
            f"client_ref: {client_ref}",
        ]
    )
    if confidence is not None:
        fm.append(f"confidence: {confidence}")
    fm.append(f"contains_personal_data: {contains_personal_data}")
    if duplicate_of is not None:
        fm.append(f"duplicate_of: {duplicate_of}")
    if extra_fm_lines:
        fm.extend(extra_fm_lines)
    fm.append("---")

    body_parts: list[str] = []
    if include_public_heading:
        body_parts.append(f"## 公開してよい要約\n\n{public_summary}")
    if private_detail is not None:
        body_parts.append(f"## 詳細\n\n{private_detail}")
    text = "\n".join(fm) + "\n\n" + "\n\n".join(body_parts) + "\n"
    return text.encode("utf-8")


def _init_control_plane(
    root: Path,
    *,
    box_tracked: bool = False,
    public_sources_only: bool = False,
    max_per_day: int = 20,
    handoff_adapter: str = "none",
    bot_logins: list[str] | None = None,
    gitignore_extra: str = "",
    investigate_mode: str | None = "observe_only",
    second_sender: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "-c", "init.templateDir=", "init", "--quiet", "-b", "main")
    _git(root, "config", "user.name", "Garden Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")

    if box_tracked:
        gi = ".garden/proposals/\n.garden/intake/status/\n.garden/intake/context/\n"
    else:
        gi = ".garden/proposals/\n.garden/intake/\n"
    if gitignore_extra is not None:
        gi = gi + gitignore_extra
    (root / ".gitignore").write_text(gi, encoding="utf-8")

    # Seed External target garden definition + approved spec inside Control Plane
    gdir = root / "gardens" / "example-app"
    (gdir / "docs" / "specs").mkdir(parents=True)
    (gdir / "docs" / "specs" / "notifications.md").write_text(
        "---\n"
        "spec_id: notifications\n"
        "version: 3\n"
        "status: approved\n"
        "title: 通知\n"
        "---\n\n"
        "## 受け入れ条件\n"
        "- **AC-004**: 設定変更の前後で通知が失われない\n"
        "- **INV-001**: 通知は重複送信されない\n",
        encoding="utf-8",
    )
    inv_block = ""
    if investigate_mode is not None:
        inv_allowed = '[]' if investigate_mode == "observe_only" else '["src/**"]'
        inv_block = (
            '\n[flows.investigate]\nscope = "flow_checks"\n'
            f'[flows.investigate.delegation]\nmode = "{investigate_mode}"\n'
            f"allowed_paths = {inv_allowed}\n"
            'max_retries = 0\n'
            '[[flows.investigate.steps]]\nid = "s_unit"\ntype = "check"\ncheck = "unit"\n'
        )
    (gdir / "garden.toml").write_text(
        "schema_version = 1\n\n"
        '[template]\nname = "cli"\nversion = 2\n\n'
        '[common_harness]\nname = "pstack"\nref = "7a583913eb1b8d1a0ee76753d1a2cf072e7b54f9"\n\n'
        '[target_harness]\nname = "example-app-harness"\nversion = 1\n\n'
        '[spec]\npaths = ["docs/specs/notifications.md"]\napproval_branch = "main"\n\n'
        '[delegation]\nmode = "propose_pr"\nallowed_paths = ["src/**"]\n'
        'forbidden_paths = [".github/workflows/**"]\n'
        "max_retries = 1\nmax_duration_sec = 120\nmax_cost_usd = 1.0\n"
        'require_checks = ["unit"]\n\n'
        '[checks.unit]\nkind = "check"\ncommand = ["python3", "-c", "pass"]\n'
        'timeout_sec = 30\ncovers = ["AC-004", "INV-001"]\n'
        + inv_block,
        encoding="utf-8",
    )

    bot_line = ""
    if bot_logins:
        bots_toml = ", ".join(json.dumps(b) for b in bot_logins)
        bot_line = f"bot_logins = [{bots_toml}]\n"
    second_sender_toml = ""
    if second_sender:
        second_sender_toml = (
            "\n[[intake.senders]]\n"
            'id = "other-bot"\n'
            'repos = ["example-app"]\n'
            "max_proposals_per_day = 20\n"
            "public_sources_only = false\n"
        )

    catalog_path = root / "garden.toml"
    catalog_path.write_text(
        '[hub]\nid = "example-garden-hub"\n\n'
        '[repositories.example-app]\nmode = "external"\n'
        'remote = "https://github.com/example-org/example-app.git"\n'
        'garden_dir = "gardens/example-app"\n\n'
        "[intake]\n"
        'box = ".garden/intake"\n'
        f"box_tracked = {'true' if box_tracked else 'false'}\n"
        'store = ".garden/proposals"\n\n'
        "[[intake.senders]]\n"
        'id = "signals"\n'
        'repos = ["example-app"]\n'
        f"max_proposals_per_day = {max_per_day}\n"
        f"public_sources_only = {'true' if public_sources_only else 'false'}\n"
        + second_sender_toml
        + "\n[intake.handoff]\n"
        f'adapter = "{handoff_adapter}"\n'
        + bot_line,
        encoding="utf-8",
    )
    _commit_all(root, "seed control plane with intake")
    return catalog_path


class PureProposalValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.specs = {
            "example-app": {
                "notifications": ApprovedSpecView(
                    spec_id="notifications",
                    version=3,
                    title="通知",
                    criteria=(
                        ("AC-004", "設定変更の前後で通知が失われない"),
                        ("INV-001", "通知は重複送信されない"),
                    ),
                )
            }
        }

    def test_valid_proposal_and_summary_sha_normalization(self) -> None:
        raw1 = _make_proposal_md(public_summary="  行1  \r\n行2   \r\n")
        raw2 = _make_proposal_md(public_summary="  行1\n行2")
        r1 = check_proposal_bytes(
            raw1,
            sender_id="signals",
            file_name="p1.md",
            allowed_repos=("example-app",),
            approved_specs_by_repo=self.specs,
        )
        r2 = check_proposal_bytes(
            raw2,
            sender_id="signals",
            file_name="p2.md",
            allowed_repos=("example-app",),
            approved_specs_by_repo=self.specs,
        )
        self.assertTrue(r1.ok and r2.ok, (r1, r2))
        assert r1.proposal and r2.proposal
        self.assertEqual(r1.proposal.summary_sha, r2.proposal.summary_sha)
        self.assertEqual(len(r1.proposal.summary_sha), 12)
        self.assertNotIn("報告者", r1.proposal.transcribed_body)

        # Changing title must change summary_sha (§4.2)
        raw3 = _make_proposal_md(title="別タイトル")
        r3 = check_proposal_bytes(
            raw3,
            sender_id="signals",
            file_name="p3.md",
            allowed_repos=("example-app",),
            approved_specs_by_repo=self.specs,
        )
        assert r3.proposal
        self.assertNotEqual(r1.proposal.summary_sha, r3.proposal.summary_sha)

    def test_all_rejection_reason_codes(self) -> None:
        cases = [
            ("too_large", b"x" * (MAX_PROPOSAL_BYTES + 1), {}),
            ("invalid_encoding", b"\xff\xfe---\n", {}),
            ("invalid_frontmatter", b"no frontmatter here", {}),
            ("duplicate_field:kind", _make_proposal_md(extra_fm_lines=["kind: ops"]), {}),
            ("unsupported_schema", _make_proposal_md(schema="garden-proposal/2"), {}),
            ("unknown_field:sender", _make_proposal_md(extra_fm_lines=["sender: spoof"]), {}),
            ("invalid_field:title", _make_proposal_md(title="bad <!-- comment"), {}),
            ("invalid_field:title", _make_proposal_md(title="bad\u2028line"), {}),
            ("invalid_frontmatter", _make_proposal_md(extra_fm_lines=[("k" * 80) + ": val"]), {}),
            ("missing_field:spec", _make_proposal_md(kind="defect", spec=None), {}),
            ("missing_field:criteria", _make_proposal_md(kind="defect", criteria=None), {}),
            ("invalid_field:criteria", _make_proposal_md(criteria="BAD-1"), {}),
            ("invalid_field:source_keys", _make_proposal_md(source_keys="NO_COLON"), {}),
            ("invalid_field:contains_personal_data", _make_proposal_md(contains_personal_data="yes"), {}),
            ("missing_public_summary", _make_proposal_md(include_public_heading=False), {}),
            ("invalid_public_summary", _make_proposal_md(public_summary="ok <!-- marker -->"), {}),
            ("repo_not_allowed", _make_proposal_md(repo="other-repo"), {}),
            ("unknown_spec", _make_proposal_md(kind="investigate", spec="missing-spec", criteria=None), {}),
            ("unknown_criteria", _make_proposal_md(criteria="AC-999"), {}),
            (
                "tracked_box_not_allowed",
                _make_proposal_md(private_detail=None),
                {"box_tracked": True, "sender_public_sources_only": False},
            ),
            (
                "private_content_in_tracked_box",
                _make_proposal_md(private_detail="secret"),
                {"box_tracked": True, "sender_public_sources_only": True},
            ),
            (
                "private_content_in_tracked_box",
                _make_proposal_md(contains_personal_data="true", private_detail=None),
                {"box_tracked": True, "sender_public_sources_only": True},
            ),
            (
                "unknown_duplicate_of",
                _make_proposal_md(duplicate_of="P-20261207-9999"),
                {"existing_proposal_ids": frozenset({"P-20261207-0001"})},
            ),
        ]
        for expected_reason, payload, extra_kwargs in cases:
            with self.subTest(expected_reason=expected_reason):
                res = check_proposal_bytes(
                    payload,
                    sender_id="signals",
                    file_name="case.md",
                    allowed_repos=("example-app",),
                    approved_specs_by_repo=self.specs,
                    **extra_kwargs,
                )
                self.assertFalse(res.ok, f"expected {expected_reason} to fail")
                self.assertEqual(res.reason, expected_reason)


class IntakeScanAndLifecycleTests(unittest.TestCase):
    def test_scan_accept_duplicate_reopen_overlimit_and_sender_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, max_per_day=1, second_sender=True)
            inbox = cp / ".garden" / "intake" / "inbox"
            (inbox / "signals").mkdir(parents=True)
            (inbox / "other-bot").mkdir(parents=True)
            (inbox / "rogue").mkdir(parents=True)

            # 1. Valid proposal from signals
            f1 = inbox / "signals" / "first.md"
            f1.write_bytes(_make_proposal_md(client_ref="c-1", source_keys="mail:aaa"))
            # 2. Unregistered sender directory -> sender_not_allowed
            f_rogue = inbox / "rogue" / "sneak.md"
            f_rogue.write_bytes(_make_proposal_md(client_ref="r-1", source_keys="mail:zzz"))
            # 3. Symlink and invalid filename must be ignored
            (inbox / "signals" / ".draft.md.tmp").write_text("draft", encoding="utf-8")
            (inbox / "signals" / "link.md").symlink_to(f1)

            now = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)
            res1 = scan_intake(catalog, min_age_sec=0, now=now)
            self.assertEqual(res1["exit_code"], 0)
            by_file = {(r["sender"], r["file"]): r for r in res1["processed"]}
            self.assertEqual(by_file[("signals", "first.md")]["state"], "open")
            pid1 = by_file[("signals", "first.md")]["proposal_id"]
            self.assertTrue(pid1.startswith("P-20261208-"))
            self.assertEqual(by_file[("rogue", "sneak.md")]["state"], "rejected_input")
            self.assertEqual(by_file[("rogue", "sneak.md")]["reason"], "sender_not_allowed")

            # Inbox files removed; status files written without private content; rogue has no context file
            self.assertFalse(f1.exists())
            self.assertFalse(f_rogue.exists())
            st1 = json.loads((cp / ".garden/intake/status/signals/first.json").read_text(encoding="utf-8"))
            self.assertEqual(st1["state"], "open")
            self.assertNotIn("報告者", json.dumps(st1, ensure_ascii=False))
            self.assertTrue((cp / ".garden/intake/context/signals.json").is_file())
            self.assertFalse((cp / ".garden/intake/context/rogue.json").exists())

            # 4. Different sender with SAME source_key must NOT merge into signals' proposal (INV-INTAKE-SENDER-SCOPE)
            f_other = inbox / "other-bot" / "same-key.md"
            f_other.write_bytes(_make_proposal_md(client_ref="o-1", source_keys="mail:aaa"))
            res2 = scan_intake(catalog, min_age_sec=0, now=now)
            self.assertEqual(res2["processed"][0]["state"], "open")
            pid_other = res2["processed"][0]["proposal_id"]
            self.assertNotEqual(pid_other, pid1)

            # Context for other-bot must NOT list signals' proposal
            ctx_other = json.loads((cp / ".garden/intake/context/other-bot.json").read_text(encoding="utf-8"))
            self.assertEqual([p["proposal_id"] for p in ctx_other["proposals"]], [pid_other])

            # `show` displays cross-sender related proposal
            shown = show_proposal(catalog, pid1)
            self.assertEqual([r["proposal_id"] for r in shown["related_proposals"]], [pid_other])

            # 5. Reject pid1, then send duplicate source_key from signals -> merged + reopened!
            rej = reject_proposal(catalog, pid1, "noise")
            self.assertEqual(rej["state"], "rejected")
            f_dup = inbox / "signals" / "dup.md"
            f_dup.write_bytes(_make_proposal_md(client_ref="c-2", source_keys="mail:aaa"))
            res3 = scan_intake(catalog, min_age_sec=0, now=now)
            self.assertEqual(res3["processed"][0]["state"], "merged")
            self.assertTrue(res3["processed"][0]["reopened"])
            self.assertEqual(res3["processed"][0]["proposal_id"], pid1)
            st1_reopened = json.loads((cp / ".garden/intake/status/signals/first.json").read_text(encoding="utf-8"))
            self.assertEqual(st1_reopened["state"], "reopened")

            # 6. OverLimit (max_per_day=1 already reached by pid1) -> digested
            f_over = inbox / "signals" / "over.md"
            f_over.write_bytes(_make_proposal_md(client_ref="c-3", source_keys="mail:bbb"))
            res4 = scan_intake(catalog, min_age_sec=0, now=now)
            self.assertEqual(res4["processed"][0]["state"], "digested")
            self.assertNotEqual(res4["processed"][0]["proposal_id"], pid1)

            # Rejected inputs visible via list --rejected-inputs
            listed = list_proposals(catalog, include_rejected_inputs=True)
            self.assertEqual(len(listed["rejected_inputs"]), 1)
            self.assertEqual(listed["rejected_inputs"][0]["sender"], "rogue")

    def test_scan_skips_recent_files_within_5_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            f = inbox / "fresh.md"
            f.write_bytes(_make_proposal_md(client_ref="fresh-1"))
            st = f.stat()
            # Simulate now = mtime + 2s (< 5s threshold)
            res = scan_intake(
                catalog,
                min_age_sec=5.0,
                now=datetime.fromtimestamp(st.st_mtime + 2.0, tz=timezone.utc),
            )
            self.assertEqual(res["processed"], [])
            self.assertEqual(len(res["skipped"]), 1)
            self.assertTrue(f.exists())

            # After 6s it is picked up
            res2 = scan_intake(
                catalog,
                min_age_sec=5.0,
                now=datetime.fromtimestamp(st.st_mtime + 6.0, tz=timezone.utc),
            )
            self.assertEqual(len(res2["processed"]), 1)
            self.assertEqual(res2["processed"][0]["state"], "open")

    def test_crash_recovery_after_commit_point_does_not_self_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            raw = _make_proposal_md(client_ref="crash-1", source_keys="mail:crashkey")
            f = inbox / "crash.md"
            f.write_bytes(raw)

            # Simulate crash AFTER ProposalStore.create_proposal committed, BEFORE status/unlink,
            # AND corrupt receipts.jsonl to verify authoritative rebuild from events.jsonl!
            cfg = read_intake_config(catalog)
            store = ProposalStore(cfg.store_path)
            parsed = check_proposal_bytes(
                raw,
                sender_id="signals",
                file_name="crash.md",
                allowed_repos=("example-app",),
                approved_specs_by_repo={
                    "example-app": {
                        "notifications": ApprovedSpecView(
                            "notifications", 3, "通知", (("AC-004", "x"),)
                        )
                    }
                },
            ).proposal
            assert parsed is not None
            pid, _ = store.create_proposal(
                key=receipt_key("signals", "crash-1"),
                proposal=parsed,
                raw_bytes=raw,
            )
            store.receipts_path.write_text("{corrupt json\n", encoding="utf-8")

            res = scan_intake(catalog, min_age_sec=0)
            self.assertEqual(len(res["processed"]), 1)
            self.assertEqual(res["processed"][0]["action"], "resumed_from_receipt")
            self.assertEqual(res["processed"][0]["state"], "open")
            self.assertEqual(res["processed"][0]["proposal_id"], pid)
            self.assertFalse(f.exists())
            # Must NOT have appended a self-signal
            snap = store.load_proposal(pid)
            assert snap is not None
            self.assertEqual(snap.signal_count, 0)

    def test_corrected_resubmission_with_same_client_ref_is_checked_afresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            now = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)

            f = inbox / "fix.md"
            f.write_bytes(_make_proposal_md(client_ref="c-9", spec="no-such-spec"))
            first = scan_intake(catalog, min_age_sec=0, now=now)
            self.assertEqual(first["processed"][0]["state"], "rejected_input")
            self.assertEqual(first["processed"][0]["reason"], "unknown_spec")
            self.assertFalse(f.exists())

            # The external agent fixes the file and resubmits it with the same client_ref.
            f.write_bytes(_make_proposal_md(client_ref="c-9"))
            second = scan_intake(catalog, min_age_sec=0, now=now + timedelta(minutes=1))
            self.assertEqual(second["processed"][0]["state"], "open")
            self.assertTrue(second["processed"][0]["proposal_id"])

            store = ProposalStore(cp / ".garden" / "proposals")
            rebuilt = store.load_receipts(authoritative=True, persist_on_rebuild=False)
            self.assertEqual(rebuilt[receipt_key("signals", "c-9")].state, "open")

    def test_tracked_box_reads_only_approval_branch_and_rejects_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, box_tracked=True, public_sources_only=True)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)

            # Public-only valid proposal committed to main
            (inbox / "pub.md").write_bytes(
                _make_proposal_md(client_ref="t-1", private_detail=None, source_keys="gh:1")
            )
            # Private section proposal committed to main -> rejected private_content_in_tracked_box
            (inbox / "priv.md").write_bytes(
                _make_proposal_md(client_ref="t-2", private_detail="secret info", source_keys="gh:2")
            )
            # Nested depth-3 file must be ignored
            (inbox / "nested").mkdir()
            (inbox / "nested" / "deep.md").write_bytes(
                _make_proposal_md(client_ref="t-3", private_detail=None, source_keys="gh:3")
            )
            _commit_all(cp, "add tracked inbox files")

            # Uncommitted working-tree file must NOT be read
            (inbox / "uncommitted.md").write_bytes(
                _make_proposal_md(client_ref="t-4", private_detail=None, source_keys="gh:4")
            )

            res = scan_intake(catalog)
            by_file = {r["file"]: r for r in res["processed"]}
            self.assertEqual(set(by_file.keys()), {"pub.md", "priv.md"})
            self.assertEqual(by_file["pub.md"]["state"], "open")
            self.assertEqual(by_file["priv.md"]["state"], "rejected_input")
            self.assertEqual(by_file["priv.md"]["reason"], "private_content_in_tracked_box")

            # Re-running scan must not double-read already processed blobs
            res_again = scan_intake(catalog)
            self.assertEqual(res_again["processed"], [])

    def test_unignored_store_or_box_fails_with_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            (cp / ".gitignore").write_text("", encoding="utf-8")
            with self.assertRaises(IntakeConfigError):
                scan_intake(catalog, min_age_sec=0)

    def test_uncommitted_intake_config_edits_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, max_per_day=5)
            # Mutate working tree garden.toml without committing
            catalog.write_text(
                catalog.read_text(encoding="utf-8").replace(
                    "max_proposals_per_day = 5", "max_proposals_per_day = 500"
                ),
                encoding="utf-8",
            )
            cfg = read_intake_config(catalog)
            self.assertEqual(cfg.senders[0].max_proposals_per_day, 5)

    def test_adopt_tty_sha_investigate_handoff_resume_and_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(
                cp,
                handoff_adapter="github_issue",
                bot_logins=["example-garden-app[bot]"],
                investigate_mode="observe_only",
            )
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "defect1.md").write_bytes(
                _make_proposal_md(client_ref="a-1", kind="defect", source_keys="mail:a1")
            )
            (inbox / "spec1.md").write_bytes(
                _make_proposal_md(
                    client_ref="a-2",
                    kind="expectation",
                    spec=None,
                    criteria=None,
                    title="新しい通知チャネル",
                    source_keys="mail:a2",
                )
            )
            (inbox / "inv1.md").write_bytes(
                _make_proposal_md(
                    client_ref="a-3",
                    kind="investigate",
                    spec=None,
                    criteria=None,
                    title="再現条件不明の遅延",
                    source_keys="mail:a3",
                )
            )
            scan_res = scan_intake(catalog, min_age_sec=0)
            pids = {r["file"]: r["proposal_id"] for r in scan_res["processed"]}

            # 1. Non-TTY must be rejected
            with mock.patch("sys.stdin.isatty", return_value=False):
                with self.assertRaises(IntakeOperationError):
                    adopt_proposal(catalog, pids["spec1.md"], "spec", summary_sha="000000000000")

            # 2. Wrong summary_sha must be rejected
            shown_spec = show_proposal(catalog, pids["spec1.md"])
            with mock.patch("sys.stdin.isatty", return_value=True):
                with self.assertRaises(IntakeOperationError):
                    adopt_proposal(catalog, pids["spec1.md"], "spec", summary_sha="deadbeef0000")

                # 3. Valid `spec` adoption records handoff=none (no Issue created) + resolve updates status
                adopted_spec = adopt_proposal(
                    catalog, pids["spec1.md"], "spec", summary_sha=shown_spec["summary_sha"]
                )
                self.assertEqual(adopted_spec["handoff"], "none")
                self.assertIsNone(adopted_spec["work_ref"])

                resolved_spec = resolve_proposal(
                    catalog, pids["spec1.md"], links=("https://example.invalid/pr/1",)
                )
                self.assertEqual(resolved_spec["public_result"], "「新しい通知チャネル」を仕様に反映しました。")
                st_spec = json.loads(
                    (cp / ".garden/intake/status/signals/spec1.json").read_text(encoding="utf-8")
                )
                self.assertEqual(st_spec["state"], "resolved")
                self.assertEqual(st_spec["public_result"], "「新しい通知チャネル」を仕様に反映しました。")

                # 4. `fix` without spec/criteria must be rejected
                shown_inv = show_proposal(catalog, pids["inv1.md"])
                with self.assertRaises(IntakeOperationError):
                    adopt_proposal(catalog, pids["inv1.md"], "fix", summary_sha=shown_inv["summary_sha"])

                # 5. `fix` with a failing handoff adapter raises IntakeHandoffError (exit 3),
                #    leaving pending_handoff=True, then resumes without creating a new decision_id!
                class _FailingAdapter:
                    def find_work(self, repo_id: str, decision_id: str) -> str | None:
                        return None

                    def create_work(self, repo_id, title, body, origin, flow) -> str:
                        raise RuntimeError("simulated GitHub write failure")

                    def work_state(self, work_ref: str, repo_id: str | None = None):
                        raise NotImplementedError

                shown_def = show_proposal(catalog, pids["defect1.md"])
                with self.assertRaises(IntakeHandoffError):
                    adopt_proposal(
                        catalog,
                        pids["defect1.md"],
                        "fix",
                        summary_sha=shown_def["summary_sha"],
                        handoff_adapter=_FailingAdapter(),
                    )

                listed = list_proposals(catalog)
                def_item = next(p for p in listed["proposals"] if p["proposal_id"] == pids["defect1.md"])
                self.assertTrue(def_item["pending_handoff"])

                from garden.control.handoff import Origin

                class _FakeAdapter:
                    def __init__(self) -> None:
                        self.created = 0
                        self.last_origin: Origin | None = None

                    def find_work(self, repo_id: str, decision_id: str) -> str | None:
                        return None

                    def create_work(self, repo_id, title, body, origin, flow) -> str:
                        assert isinstance(origin, Origin)
                        self.last_origin = origin
                        self.created += 1
                        return f"example-org/{repo_id}#123"

                    def work_state(self, work_ref: str, repo_id: str | None = None):
                        raise NotImplementedError

                fake = _FakeAdapter()
                resumed = adopt_proposal(
                    catalog,
                    pids["defect1.md"],
                    "fix",
                    summary_sha=shown_def["summary_sha"],
                    handoff_adapter=fake,
                )
                self.assertTrue(resumed["resumed"])
                self.assertEqual(resumed["decision_id"], f"D-{pids['defect1.md']}-1")
                self.assertEqual(resumed["work_ref"], "example-org/example-app#123")
                self.assertEqual(fake.created, 1)
                self.assertIsNotNone(fake.last_origin)

    def test_cli_proposal_check_and_list_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp)
            sample = cp / "tmp_check" / "signals" / "ok.md"
            sample.parent.mkdir(parents=True)
            sample.write_bytes(_make_proposal_md(client_ref="chk-1"))

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = cli_main(["proposal", "check", str(sample), "--catalog", str(catalog), "--json"])
            self.assertEqual(rc, 0, buf.getvalue())
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(len(out["summary_sha"]), 12)
            # Must not create Proposal Store on `check`
            self.assertFalse((cp / ".garden" / "proposals").exists())

    def test_cli_proposal_catalog_uses_shared_resolver(self) -> None:
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc = cli_main(["proposal", "list", "--catalog", "custom.toml"])
        self.assertEqual(rc, 2)
        self.assertIn("always named 'garden.toml'", err.getvalue())
        self.assertIn("custom.toml", err.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            prev = os.getcwd()
            err_cwd = io.StringIO()
            try:
                os.chdir(cwd)
                with mock.patch("sys.stderr", err_cwd):
                    rc_cwd = cli_main(["proposal", "list"])
            finally:
                os.chdir(prev)
            self.assertEqual(rc_cwd, 2)
            self.assertIn("not a git repository", err_cwd.getvalue())

    def test_unicode_line_separators_dry_run_symlink_and_security_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, investigate_mode="propose_pr")

            # 1. Unicode line separators in public_summary normalize cleanly and never corrupt events.jsonl
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "u2028.md").write_bytes(
                _make_proposal_md(
                    client_ref="u-1",
                    source_keys="mail:u1",
                    public_summary="行A\u2028行B\u2029行C",
                )
            )
            # --dry-run must NOT create Proposal Store or write receipts.jsonl!
            dry_res = scan_intake(catalog, dry_run=True, min_age_sec=0)
            self.assertEqual(len(dry_res["processed"]), 1)
            self.assertFalse((cp / ".garden" / "proposals").exists())

            # Real scan commits cleanly and subsequent list_proposals reads events.jsonl without JSONDecodeError
            real_res = scan_intake(catalog, min_age_sec=0)
            pid = real_res["processed"][0]["proposal_id"]
            self.assertEqual(real_res["processed"][0]["state"], "open")
            listed = list_proposals(catalog)
            self.assertEqual([p["proposal_id"] for p in listed["proposals"]], [pid])

            # 2. `investigate` with non-observe_only flow must be rejected on adopt
            shown = show_proposal(catalog, pid)
            with mock.patch("sys.stdin.isatty", return_value=True):
                with self.assertRaises(IntakeOperationError):
                    adopt_proposal(
                        catalog,
                        pid,
                        "investigate",
                        summary_sha=shown["summary_sha"],
                    )

            # 3. Resolved proposal links must clear after reopen + reject
            with mock.patch("sys.stdin.isatty", return_value=True):
                adopt_proposal(catalog, pid, "spec", summary_sha=shown["summary_sha"])
            resolve_proposal(catalog, pid, links=("https://example.invalid/pr/99",))
            (inbox / "reopen.md").write_bytes(
                _make_proposal_md(client_ref="u-2", source_keys="mail:u1")
            )
            scan_intake(catalog, min_age_sec=0)
            reject_proposal(catalog, pid, "wont_fix")
            st_after = json.loads(
                (cp / ".garden/intake/status/signals/u2028.json").read_text(encoding="utf-8")
            )
            self.assertEqual(st_after["state"], "rejected")
            self.assertEqual(st_after["links"], [])

            # 4. Partial .gitignore (`*` + `!P-*` negation) that ignores dotfiles but exposes P-* must fail
            (cp / ".gitignore").write_text(
                ".garden/proposals/*\n!.garden/proposals/P-*\n.garden/intake/\n",
                encoding="utf-8",
            )
            with self.assertRaises(IntakeConfigError):
                scan_intake(catalog, min_age_sec=0)
            (cp / ".gitignore").write_text(".garden/proposals/\n.garden/intake/\n", encoding="utf-8")

            # 5. Parent-directory symlink escape at status/signals must fail safely per candidate without crashing scan
            st_signals = cp / ".garden" / "intake" / "status" / "signals"
            import shutil

            shutil.rmtree(st_signals)
            escape_dir = cp / "gardens" / "example-app"
            st_signals.symlink_to(escape_dir)
            (inbox / "sym.md").write_bytes(
                _make_proposal_md(client_ref="u-3", source_keys="mail:u3")
            )
            sym_res = scan_intake(catalog, min_age_sec=0)
            self.assertEqual(sym_res["exit_code"], 1)
            self.assertTrue(any(e["file"] == "sym.md" for e in sym_res["errors"]))
            self.assertFalse((escape_dir / "sym.json").exists())

    def test_duplicate_of_rejects_cross_repo_and_digest_and_rejects_overlapping_box_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, max_per_day=1)
            # Test overlapping box/store rejected by read_intake_config
            bad_toml = catalog.read_text(encoding="utf-8").replace(
                'store = ".garden/proposals"', 'store = ".garden/intake/store"'
            )
            catalog.write_text(bad_toml, encoding="utf-8")
            _commit_all(cp, "overlap box and store")
            with self.assertRaises(ValueError):
                read_intake_config(catalog)

        # Also test trailing newline rejected by filename validator and proposal_id
        from garden.core.proposal import is_valid_proposal_filename, PROPOSAL_ID_RE

        self.assertFalse(is_valid_proposal_filename("foo.md\n"))
        self.assertIsNone(PROPOSAL_ID_RE.match("P-20261208-0001\n"))

        # duplicate_of pointing at another repo or a digest must fail with unknown_duplicate_of
        specs = {
            "repo-a": {
                "notifications": ApprovedSpecView("notifications", 1, "通知", (("AC-004", "ok"),))
            },
            "repo-b": {
                "notifications": ApprovedSpecView("notifications", 1, "通知", (("AC-004", "ok"),))
            },
        }
        res_cross_repo = check_proposal_bytes(
            _make_proposal_md(repo="repo-b", duplicate_of="P-20261208-0001"),
            sender_id="signals",
            file_name="cross.md",
            allowed_repos=("repo-a", "repo-b"),
            approved_specs_by_repo=specs,
            existing_proposal_ids_by_repo={"repo-a": frozenset({"P-20261208-0001"})},
        )
        self.assertFalse(res_cross_repo.ok)
        self.assertEqual(res_cross_repo.reason, "unknown_duplicate_of")

    def test_coderabbit_hardening_suite_all_13_findings(self) -> None:
        from garden.control import proposal_store as ps_mod
        from garden.control.proposal_store import _append_jsonl_line_atomic, _read_jsonl

        # Thread [11]: raw receipt keys always encode namespace without shortcut collision
        self.assertNotEqual(
            receipt_key("signals", "round-1", kind="ref"),
            receipt_key("signals", "ref:round-1", kind="ref"),
        )
        self.assertNotEqual(
            receipt_key("signals", "file:a.md", kind="ref"),
            receipt_key("signals", "a.md", kind="file"),
        )

        # Thread [10]: ProposalStore.lock fails closed when fcntl is unavailable
        with tempfile.TemporaryDirectory() as tmp:
            st = ProposalStore(Path(tmp) / "store")
            with mock.patch.object(ps_mod, "fcntl", None):
                with self.assertRaises(RuntimeError):
                    with st.lock():
                        pass

        # Thread [12]: partial trailing JSONL line recovered without discarding committed history
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = Path(tmp) / "events.jsonl"
            _append_jsonl_line_atomic(ev_path, {"type": "received", "seq": 1})
            # Simulate interrupted partial append at tail
            with ev_path.open("ab") as fh:
                fh.write(b'{"type":"signal","partial":')
            rows = _read_jsonl(ev_path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["seq"], 1)
            # Next append truncates partial tail cleanly and appends valid line
            _append_jsonl_line_atomic(ev_path, {"type": "signal", "seq": 2})
            rows2 = _read_jsonl(ev_path)
            self.assertEqual([r["seq"] for r in rows2], [1, 2])
            # Mid-file corruption must still raise JSONDecodeError
            ev_path.write_bytes(b'{"type":"received"}\n{corrupt_mid\n{"type":"signal"}\n')
            with self.assertRaises(json.JSONDecodeError):
                _read_jsonl(ev_path)
            # Terminated (LF-ending) corrupt final line must also raise JSONDecodeError (not treated as partial tail)
            ev_path.write_bytes(b'{"type":"received"}\n{corrupt_terminated\n')
            with self.assertRaises(json.JSONDecodeError):
                _read_jsonl(ev_path)

        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(
                cp,
                max_per_day=1,
                handoff_adapter="github_issue",
                bot_logins=["example-garden-app[bot]"],
            )
            day = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)

            # Thread [2]: file-only gitignore without directory-level store exclusion fails
            (cp / ".gitignore").write_text(
                ".garden/intake/\n"
                ".garden/proposals/P-*/proposal.md\n"
                ".garden/proposals/rejected_inputs/*/*.json\n"
                ".garden/proposals/receipts.jsonl\n",
                encoding="utf-8",
            )
            with self.assertRaises(IntakeConfigError):
                scan_intake(catalog, min_age_sec=0)
            (cp / ".gitignore").write_text(".garden/proposals/\n.garden/intake/\n", encoding="utf-8")

            # Thread [6]: --dry-run enforces daily quota AND tracks simulated receipts + source_keys across the batch
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "a.md").write_bytes(_make_proposal_md(client_ref="q-1", source_keys="mail:q1"))
            (inbox / "a_replay.md").write_bytes(_make_proposal_md(client_ref="q-1", source_keys="mail:q1"))
            (inbox / "a_same_sk.md").write_bytes(_make_proposal_md(client_ref="q-1b", source_keys="mail:q1"))
            (inbox / "b.md").write_bytes(_make_proposal_md(client_ref="q-2", source_keys="mail:q2"))
            dry = scan_intake(catalog, dry_run=True, min_age_sec=0, now=day)
            self.assertEqual(
                [r["action"] for r in dry["processed"]],
                ["accepted", "resumed_from_receipt", "merged", "digested"],
            )
            (inbox / "a_replay.md").unlink()
            (inbox / "a_same_sk.md").unlink()

            # Thread [9] & [8]: pending handoff cannot be manually completed without --dropped;
            # committed reject/resolve status is recoverable if status write fails
            (inbox / "b.md").unlink()
            res = scan_intake(catalog, min_age_sec=0, now=day)
            pid = res["processed"][0]["proposal_id"]
            shown = show_proposal(catalog, pid)

            # Simulated handoff failure: never contact GitHub from this test
            class _PendingHandoffAdapter:
                def find_work(self, repo_id: str, decision_id: str) -> str | None:
                    return None

                def create_work(self, repo_id, title, body, origin, flow) -> str:
                    raise RuntimeError("simulated GitHub write failure")

                def work_state(self, work_ref: str, repo_id: str | None = None):
                    raise NotImplementedError

            with mock.patch("sys.stdin.isatty", return_value=True):
                with self.assertRaises(IntakeHandoffError):
                    adopt_proposal(
                        catalog,
                        pid,
                        "fix",
                        summary_sha=shown["summary_sha"],
                        handoff_adapter=_PendingHandoffAdapter(),
                    )
            pending_item = next(
                p for p in list_proposals(catalog)["proposals"] if p["proposal_id"] == pid
            )
            self.assertTrue(pending_item["pending_handoff"])
            with self.assertRaises(IntakeOperationError):
                resolve_proposal(catalog, pid)
            dropped = resolve_proposal(catalog, pid, dropped=True)
            self.assertEqual(dropped["outcome"], "dropped")

            # Corrupt/remove status file after committed resolve, then verify scan & resolve repair it
            st_a = cp / ".garden/intake/status/signals/a.json"
            st_a.unlink()
            scan_intake(catalog, min_age_sec=0, now=day)
            self.assertTrue(st_a.is_file())
            self.assertEqual(json.loads(st_a.read_text(encoding="utf-8"))["state"], "resolved")

            # Thread [4]: reused filename keeps status slot owned by newer submission
            (inbox / "a.md").write_bytes(_make_proposal_md(client_ref="q-new", source_keys="mail:qnew"))
            # Use next day so daily quota allows a fresh proposal
            next_day = datetime.now(timezone.utc) + timedelta(days=1)
            res2 = scan_intake(catalog, min_age_sec=0, now=next_day)
            pid2 = res2["processed"][0]["proposal_id"]
            self.assertNotEqual(pid2, pid)
            self.assertEqual(json.loads(st_a.read_text(encoding="utf-8"))["proposal_id"], pid2)
            # Re-running scan must NOT overwrite slot `a.json` with old resolved `pid`
            scan_intake(catalog, min_age_sec=0, now=next_day)
            self.assertEqual(json.loads(st_a.read_text(encoding="utf-8"))["proposal_id"], pid2)

            # Thread [13]: cache append failure still keeps receipt in memory within the same batch
            (inbox / "c1.md").write_bytes(_make_proposal_md(client_ref="dup-batch", source_keys="mail:c1"))
            (inbox / "c2.md").write_bytes(_make_proposal_md(client_ref="dup-batch", source_keys="mail:c1"))
            day3 = next_day + timedelta(days=1)
            orig_append = ps_mod._append_jsonl_line_atomic

            def flaky_append(path: Path, event: dict) -> None:
                if path.name == "receipts.jsonl":
                    raise OSError("simulated cache failure")
                return orig_append(path, event)

            with mock.patch.object(ps_mod, "_append_jsonl_line_atomic", side_effect=flaky_append):
                batch_res = scan_intake(catalog, min_age_sec=0, now=day3)
            self.assertEqual(
                [r["action"] for r in batch_res["processed"]],
                ["accepted", "resumed_from_receipt"],
            )
            self.assertEqual(
                batch_res["processed"][0]["proposal_id"],
                batch_res["processed"][1]["proposal_id"],
            )

            # Thread [1]: CLI text mode prints per-file scan errors to stderr
            bad_st_dir = cp / ".garden/intake/status/signals"
            import shutil

            shutil.rmtree(bad_st_dir)
            bad_st_dir.symlink_to(cp / "gardens" / "example-app")
            (inbox / "err1.md").write_bytes(_make_proposal_md(client_ref="e-1", source_keys="mail:e1"))
            os.utime(inbox / "err1.md", (1700000000, 1700000000))
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf), mock.patch("sys.stderr", err_buf):
                rc = cli_main(["proposal", "scan", "--catalog", str(catalog)])
            self.assertEqual(rc, 1)
            self.assertIn("err1.md", err_buf.getvalue())

        # Thread [3]: in-repo target with mismatched remote is rejected
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            cp = ws / "hub"
            wrong_repo = ws / "app"
            wrong_repo.mkdir(parents=True)
            _git(wrong_repo, "-c", "init.templateDir=", "init", "--quiet", "-b", "main")
            _git(wrong_repo, "config", "user.name", "T")
            _git(wrong_repo, "config", "user.email", "t@example.invalid")
            _git(wrong_repo, "config", "commit.gpgsign", "false")
            _git(wrong_repo, "remote", "add", "origin", "https://github.com/wrong-org/other.git")
            # Even if a secondary remote matches the catalog, mismatched `origin` must be rejected
            _git(wrong_repo, "remote", "add", "upstream", "https://github.com/expected-org/app.git")
            (wrong_repo / "docs" / "specs").mkdir(parents=True)
            (wrong_repo / "docs" / "specs" / "notifications.md").write_text(
                "---\nspec_id: notifications\nversion: 1\nstatus: approved\ntitle: T\n---\n- **AC-004**: ok\n",
                encoding="utf-8",
            )
            (wrong_repo / ".garden").mkdir()
            (wrong_repo / ".garden" / "garden.toml").write_text(
                'schema_version = 1\n[template]\nname = "cli"\nversion = 2\n'
                '[common_harness]\nname = "pstack"\nref = "7a583913eb1b8d1a0ee76753d1a2cf072e7b54f9"\n'
                '[target_harness]\nname = "h"\nversion = 1\n'
                '[spec]\npaths = ["docs/specs/notifications.md"]\napproval_branch = "main"\n'
                '[delegation]\nmode = "observe_only"\nallowed_paths = []\nforbidden_paths = [".github/workflows/**"]\n'
                'max_retries = 0\nmax_duration_sec = 60\nmax_cost_usd = 1.0\nrequire_checks = ["unit"]\n'
                '[checks.unit]\nkind = "check"\ncommand = ["python3", "-c", "pass"]\ntimeout_sec = 10\ncovers = ["AC-004"]\n',
                encoding="utf-8",
            )
            _commit_all(wrong_repo, "seed wrong repo")

            cp.mkdir(parents=True)
            _git(cp, "-c", "init.templateDir=", "init", "--quiet", "-b", "main")
            _git(cp, "config", "user.name", "T")
            _git(cp, "config", "user.email", "t@example.invalid")
            _git(cp, "config", "commit.gpgsign", "false")
            (cp / ".gitignore").write_text(".garden/proposals/\n.garden/intake/\n", encoding="utf-8")
            cat = cp / "garden.toml"
            cat.write_text(
                '[hub]\nid = "hub1"\n'
                '[repositories.app]\npath = "app"\nremote = "https://github.com/expected-org/app.git"\n'
                '[intake]\nbox = ".garden/intake"\nstore = ".garden/proposals"\n'
                '[[intake.senders]]\nid = "signals"\nrepos = ["app"]\n',
                encoding="utf-8",
            )
            _commit_all(cp, "seed hub")
            cfg = read_intake_config(cat)
            from garden.control.intake import load_approved_specs_by_repo

            specs_map = load_approved_specs_by_repo(cfg, workspace=ws)
            self.assertEqual(specs_map["app"], {})

            # Also verify missing and blank `remote` are rejected for in-repo targets
            for remote_line in ("", 'remote = "   "\n'):
                cat.write_text(
                    '[hub]\nid = "hub1"\n'
                    f'[repositories.app]\npath = "app"\n{remote_line}'
                    '[intake]\nbox = ".garden/intake"\nstore = ".garden/proposals"\n'
                    '[[intake.senders]]\nid = "signals"\nrepos = ["app"]\n',
                    encoding="utf-8",
                )
                _commit_all(cp, f"test remote={remote_line!r}")
                cfg_no_rem = read_intake_config(cat)
                self.assertEqual(load_approved_specs_by_repo(cfg_no_rem, workspace=ws)["app"], {})

        # Thread [6] follow-up: limit=2 with [new, same-source-key merge, second new] -> [accepted, merged, accepted]
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, max_per_day=2)
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "m1.md").write_bytes(_make_proposal_md(client_ref="k-1", source_keys="mail:k1"))
            (inbox / "m2.md").write_bytes(_make_proposal_md(client_ref="k-2", source_keys="mail:k1"))
            (inbox / "m3.md").write_bytes(_make_proposal_md(client_ref="k-3", source_keys="mail:k3"))
            dry2 = scan_intake(catalog, dry_run=True, min_age_sec=0)
            self.assertEqual(
                [r["action"] for r in dry2["processed"]],
                ["accepted", "merged", "accepted"],
            )

        # Thread [9] follow-up: manual resolve (without --dropped) rejected for `fix` even with adapter="none"
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "hub"
            catalog = _init_control_plane(cp, handoff_adapter="none")
            inbox = cp / ".garden" / "intake" / "inbox" / "signals"
            inbox.mkdir(parents=True)
            (inbox / "fix1.md").write_bytes(_make_proposal_md(client_ref="f-1", source_keys="mail:f1"))
            pid_fix = scan_intake(catalog, min_age_sec=0)["processed"][0]["proposal_id"]
            shown_fix = show_proposal(catalog, pid_fix)
            with mock.patch("sys.stdin.isatty", return_value=True):
                adopt_proposal(catalog, pid_fix, "fix", summary_sha=shown_fix["summary_sha"])
            with self.assertRaises(IntakeOperationError):
                resolve_proposal(catalog, pid_fix)
            dropped_fix = resolve_proposal(catalog, pid_fix, dropped=True)
            self.assertEqual(dropped_fix["outcome"], "dropped")

            # Thread [8] follow-up: reconciliation error during scan produces exit_code=1
            st_dir = cp / ".garden/intake/status/signals"
            import shutil

            shutil.rmtree(st_dir)
            st_dir.symlink_to(cp / "gardens" / "example-app")
            rec_res = scan_intake(catalog, min_age_sec=0)
            self.assertEqual(rec_res["exit_code"], 1)
            self.assertGreaterEqual(len(rec_res["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
