"""Proposal Store persistence: atomic commit points, append-only events.jsonl, and locking (MVP-10).

The Proposal Store stays strictly outside Git (enforced by caller via `git check-ignore`),
contains private proposal data, and never imports GitHub APIs.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Iterator, Sequence

from garden.core.fs_utils import (
    atomic_write_private_bytes,
    ensure_no_symlink_subpath,
    is_strict_int,
)
from garden.core.proposal import (
    PROPOSAL_ID_RE,
    ParsedProposal,
    build_transcribed_body,
    compute_summary_sha,
    format_public_result,
)


REJECTED_INPUT_RETENTION_DAYS = 30
CLOSED_PROPOSAL_CONTEXT_DAYS = 30
MAX_SIGNAL_EVENT_BYTES = 4096


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_ymd() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def utc_today_iso_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def receipt_key(sender: str, key_id: str, *, kind: str = "ref") -> tuple[str, str]:
    """Always encode the namespace of a raw receipt key (separate from already-encoded stored keys)."""
    prefix = "ref:" if kind == "ref" else "file:"
    return (sender, f"{prefix}{key_id}")


@dataclass(frozen=True)
class ReceiptRecord:
    sender: str
    key_id: str
    file_name: str
    client_ref: str | None
    proposal_id: str | None
    state: str
    reason: str | None
    at: str
    reopen: bool = False


@dataclass(frozen=True)
class AdoptionRecord:
    decision_id: str
    verb: str
    summary_sha: str
    decided_by: str
    handoff: str  # "required" | "none"
    at: str
    adapter: str | None = None
    work_ref: str | None = None


@dataclass(frozen=True)
class ProposalSnapshot:
    proposal_id: str
    sender: str
    repo: str
    kind: str
    title: str
    spec: str | None
    criteria: tuple[str, ...]
    source_keys: tuple[str, ...]
    state: str
    reason: str | None
    summary_sha: str
    transcribed_body: str
    public_summary: str
    private_sections: tuple[tuple[str, str], ...]
    received_at: str
    updated_at: str
    closed_at: str | None = None
    is_digest: bool = False
    digest_date: str | None = None
    signal_count: int = 0
    reopen_count: int = 0
    files: tuple[tuple[str, str | None], ...] = ()  # (file_name, client_ref)
    adoptions: tuple[AdoptionRecord, ...] = ()
    outcome: str | None = None
    links: tuple[str, ...] = ()
    public_result: str | None = None
    events: tuple[dict[str, Any], ...] = ()

    @property
    def latest_adoption(self) -> AdoptionRecord | None:
        return self.adoptions[-1] if self.adoptions else None

    @property
    def pending_handoff(self) -> bool:
        latest = self.latest_adoption
        return (
            self.state == "adopted"
            and latest is not None
            and latest.handoff == "required"
            and latest.work_ref is None
        )


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _scan_jsonl_valid_prefix(raw_bytes: bytes) -> tuple[list[dict[str, Any]], int]:
    """Parse JSONL bytes, preserving committed prefix if only the final trailing line is partial.

    Raises `json.JSONDecodeError` / `UnicodeDecodeError` on corruption in any non-final line.
    Returns `(records, valid_byte_end)` where `valid_byte_end` is the exact byte offset after the
    last complete valid JSONL line (including its terminating LF).
    """
    records: list[dict[str, Any]] = []
    if not raw_bytes:
        return records, 0
    lines = raw_bytes.splitlines(keepends=True)
    # Re-split strictly on LF (`\n`) so Unicode line separators inside UTF-8 JSON strings never split lines.
    lf_chunks: list[bytes] = []
    start = 0
    while start < len(raw_bytes):
        nl = raw_bytes.find(b"\n", start)
        if nl == -1:
            lf_chunks.append(raw_bytes[start:])
            break
        lf_chunks.append(raw_bytes[start : nl + 1])
        start = nl + 1

    valid_end = 0
    last_idx = len(lf_chunks) - 1
    for idx, chunk in enumerate(lf_chunks):
        has_lf = chunk.endswith(b"\n")
        body = chunk[:-1] if has_lf else chunk
        if not body.strip():
            if has_lf:
                valid_end += len(chunk)
            continue
        try:
            obj = json.loads(body.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("JSONL entry must be a JSON object")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            if idx == last_idx and not has_lf:
                # Unterminated trailing append (interrupted write before LF) — ignore tail without losing history.
                break
            raise
        if not has_lf and idx == last_idx:
            # Unterminated trailing record (partial publish) — treat as incomplete tail.
            break
        records.append(obj)
        valid_end += len(chunk)
    return records, valid_end


def _append_jsonl_line_atomic(path: Path, event: dict[str, Any]) -> None:
    """Append a single JSONL line safely: recover any partial tail first and rollback on short write."""
    if path.is_symlink():
        raise ValueError(f"refusing to append to symlink: {path}")
    raw = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    if len(raw) > MAX_SIGNAL_EVENT_BYTES:
        raise ValueError(
            f"event line exceeds {MAX_SIGNAL_EVENT_BYTES} bytes ({len(raw)} bytes)"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        existing_size = os.fstat(fd).st_size
        if existing_size > 0:
            os.lseek(fd, 0, os.SEEK_SET)
            existing_bytes = b""
            while len(existing_bytes) < existing_size:
                chunk = os.read(fd, existing_size - len(existing_bytes))
                if not chunk:
                    break
                existing_bytes += chunk
            _, valid_end = _scan_jsonl_valid_prefix(existing_bytes)
            if valid_end < len(existing_bytes):
                os.ftruncate(fd, valid_end)
                os.fsync(fd)
                existing_size = valid_end
        os.lseek(fd, existing_size, os.SEEK_SET)
        try:
            written = os.write(fd, raw)
            if written != len(raw):
                raise OSError(f"short append write to {path}: {written}/{len(raw)}")
            os.fsync(fd)
        except OSError:
            try:
                os.ftruncate(fd, existing_size)
                os.fsync(fd)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    raw_bytes = path.read_bytes()
    records, _ = _scan_jsonl_valid_prefix(raw_bytes)
    return records


def fold_proposal_events(
    proposal_id: str,
    events: Sequence[dict[str, Any]],
    *,
    private_sections: tuple[tuple[str, str], ...] = (),
) -> ProposalSnapshot | None:
    """Fold append-only `events.jsonl` from start to end into current ProposalSnapshot (§6)."""
    if not events:
        return None
    first = events[0]
    if first.get("type") != "received":
        return None

    sender = str(first.get("sender") or "")
    repo = str(first.get("repo") or "")
    kind = str(first.get("kind") or "")
    title = str(first.get("title") or "")
    spec = first.get("spec") if isinstance(first.get("spec"), str) else None
    criteria = tuple(str(c) for c in (first.get("criteria") or ()))
    public_summary = str(first.get("public_summary") or "")
    transcribed_body = str(
        first.get("transcribed_body")
        or build_transcribed_body(title, public_summary, spec, criteria)
    )
    summary_sha = str(first.get("summary_sha") or compute_summary_sha(transcribed_body))
    is_digest = bool(first.get("is_digest", False))
    digest_date = first.get("digest_date") if isinstance(first.get("digest_date"), str) else None
    received_at = str(first.get("at") or "")
    updated_at = received_at

    source_keys: list[str] = []
    seen_sk: set[str] = set()
    for sk in first.get("source_keys") or ():
        s = str(sk)
        if s and s not in seen_sk:
            seen_sk.add(s)
            source_keys.append(s)

    file_refs: dict[str, str | None] = {}
    first_file = str(first.get("file") or "")
    first_ref = first.get("client_ref") if isinstance(first.get("client_ref"), str) else None
    if first_file:
        file_refs[first_file] = first_ref

    state = "open"
    reason: str | None = None
    closed_at: str | None = None
    signal_count = 0
    reopen_count = 0
    adoptions: list[AdoptionRecord] = []
    outcome: str | None = None
    links: tuple[str, ...] = ()
    public_result: str | None = None

    for ev in events[1:]:
        ev_type = ev.get("type")
        ev_at = str(ev.get("at") or updated_at)

        if ev_type == "previewed":
            # Viewing a proposal must not bump updated_at or closed_at (keeps 30-day context cutoff accurate).
            continue

        updated_at = ev_at

        if ev_type == "signal":
            signal_count += 1
            for sk in ev.get("source_keys") or ():
                s = str(sk)
                if s and s not in seen_sk:
                    seen_sk.add(s)
                    source_keys.append(s)
            sig_file = str(ev.get("file") or "")
            sig_ref = ev.get("client_ref") if isinstance(ev.get("client_ref"), str) else None
            if sig_file:
                file_refs[sig_file] = sig_ref
            if bool(ev.get("reopen")):
                state = "reopened"
                reason = None
                outcome = None
                links = ()
                public_result = None
                closed_at = None
                reopen_count += 1
        elif ev_type == "reopened":
            state = "reopened"
            reason = None
            outcome = None
            links = ()
            public_result = None
            closed_at = None
            reopen_count += 1
        elif ev_type == "adopted":
            state = "adopted"
            reason = None
            outcome = None
            links = ()
            public_result = None
            closed_at = None
            adoptions.append(
                AdoptionRecord(
                    decision_id=str(ev.get("decision_id") or ""),
                    verb=str(ev.get("verb") or ""),
                    summary_sha=str(ev.get("summary_sha") or ""),
                    decided_by=str(ev.get("decided_by") or ""),
                    handoff=str(ev.get("handoff") or "none"),
                    at=ev_at,
                )
            )
        elif ev_type == "handed_off":
            dec_id = str(ev.get("decision_id") or "")
            adapter = str(ev.get("adapter") or "")
            work_ref = str(ev.get("work_ref") or "")
            for idx in range(len(adoptions) - 1, -1, -1):
                if adoptions[idx].decision_id == dec_id:
                    cur = adoptions[idx]
                    adoptions[idx] = AdoptionRecord(
                        decision_id=cur.decision_id,
                        verb=cur.verb,
                        summary_sha=cur.summary_sha,
                        decided_by=cur.decided_by,
                        handoff=cur.handoff,
                        at=cur.at,
                        adapter=adapter,
                        work_ref=work_ref,
                    )
                    break
        elif ev_type == "rejected":
            state = "rejected"
            reason = str(ev.get("reason") or "") or None
            outcome = None
            links = ()
            public_result = None
            closed_at = ev_at
        elif ev_type == "resolved":
            state = "resolved"
            outcome = str(ev.get("outcome") or "completed")
            links = tuple(str(u) for u in (ev.get("links") or ()))
            closed_at = ev_at
            verb = adoptions[-1].verb if adoptions else None
            public_result = str(
                ev.get("public_result")
                or format_public_result(
                    title=title,
                    verb=verb,
                    outcome="dropped" if outcome == "dropped" else "completed",
                )
            )

    return ProposalSnapshot(
        proposal_id=proposal_id,
        sender=sender,
        repo=repo,
        kind=kind,
        title=title,
        spec=spec,
        criteria=criteria,
        source_keys=tuple(source_keys),
        state=state,
        reason=reason,
        summary_sha=summary_sha,
        transcribed_body=transcribed_body,
        public_summary=public_summary,
        private_sections=private_sections,
        received_at=received_at,
        updated_at=updated_at,
        closed_at=closed_at,
        is_digest=is_digest,
        digest_date=digest_date,
        signal_count=signal_count,
        reopen_count=reopen_count,
        files=tuple(file_refs.items()),
        adoptions=tuple(adoptions),
        outcome=outcome,
        links=links,
        public_result=public_result,
        events=tuple(events),
    )


class ProposalStore:
    """File-backed Proposal Store with atomic commit points and rebuildable receipt cache."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    @property
    def lock_path(self) -> Path:
        return self.root / "state.lock"

    @property
    def receipts_path(self) -> Path:
        return self.root / "receipts.jsonl"

    @property
    def rejected_inputs_dir(self) -> Path:
        return self.root / "rejected_inputs"

    @property
    def tracked_blobs_path(self) -> Path:
        return self.root / "tracked_blobs.jsonl"

    @contextmanager
    def lock(self, *, blocking: bool = True, shared: bool = False) -> Iterator[bool]:
        """Acquire plane-local lock (`state.lock`) via fcntl.flock (shared for readers, exclusive for writers)."""
        if fcntl is None:
            raise RuntimeError(
                "fcntl is unavailable on this platform; refusing unlocked ProposalStore access"
            )
        if shared and not self.lock_path.is_file():
            # Writers always create `state.lock` before committing; if it does not exist yet,
            # avoid creating files on read-only paths and let callers treat the store as empty.
            yield False
            return
        self.root.mkdir(parents=True, exist_ok=True)
        if self.lock_path.is_symlink():
            raise ValueError(f"refusing to lock symlink: {self.lock_path}")
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            base_flag = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            flags = base_flag if blocking else (base_flag | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
                acquired = True
            except BlockingIOError:
                acquired = False
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def _proposal_dir(self, proposal_id: str) -> Path:
        if not PROPOSAL_ID_RE.match(proposal_id):
            raise ValueError(f"invalid proposal_id: {proposal_id!r}")
        return self.root / proposal_id

    def _next_proposal_id(self, ymd: str) -> str:
        prefix = f"P-{ymd}-"
        max_seq = 0
        if self.root.is_dir():
            for entry in self.root.iterdir():
                if entry.is_dir() and entry.name.startswith(prefix):
                    suffix = entry.name[len(prefix) :]
                    if suffix.isdigit():
                        max_seq = max(max_seq, int(suffix))
        return f"{prefix}{max_seq + 1:04d}"

    def _load_private_sections_from_proposal_md(
        self, proposal_dir: Path
    ) -> tuple[tuple[str, str], ...]:
        md_path = proposal_dir / "proposal.md"
        if not md_path.is_file():
            return ()
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ()
        from garden.core.proposal import _parse_body_sections, _split_frontmatter_and_body

        _, body = _split_frontmatter_and_body(text)
        if body is None:
            return ()
        _, private_sections, _ = _parse_body_sections(body)
        return tuple(private_sections)

    def load_proposal(
        self, proposal_id: str, *, include_private: bool = False
    ) -> ProposalSnapshot | None:
        pdir = self._proposal_dir(proposal_id)
        events_path = pdir / "events.jsonl"
        if not events_path.is_file():
            return None
        events = _read_jsonl(events_path)
        priv = (
            self._load_private_sections_from_proposal_md(pdir)
            if include_private
            else ()
        )
        return fold_proposal_events(proposal_id, events, private_sections=priv)

    def list_proposals(
        self,
        *,
        sender: str | None = None,
        state: str | None = None,
        include_private: bool = False,
    ) -> list[ProposalSnapshot]:
        if not self.root.is_dir():
            return []
        snapshots: list[ProposalSnapshot] = []
        for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or not PROPOSAL_ID_RE.match(entry.name):
                continue
            snap = self.load_proposal(entry.name, include_private=include_private)
            if snap is None:
                continue
            if sender is not None and snap.sender != sender:
                continue
            if state is not None and snap.state != state:
                continue
            snapshots.append(snap)
        return snapshots

    def list_rejected_inputs(
        self, *, sender: str | None = None
    ) -> list[dict[str, Any]]:
        if not self.rejected_inputs_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for date_dir in sorted(self.rejected_inputs_dir.iterdir(), key=lambda p: p.name):
            if not date_dir.is_dir():
                continue
            for fpath in sorted(date_dir.iterdir(), key=lambda p: p.name):
                if not fpath.is_file() or fpath.suffix != ".json":
                    continue
                try:
                    rec = json.loads(fpath.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                if sender is not None and rec.get("sender") != sender:
                    continue
                items.append(rec)
        return items

    def prune_rejected_inputs(self, *, now: datetime | None = None) -> int:
        """Delete rejected_inputs/<YYYY-MM-DD>/ older than 30 days (§6)."""
        if not self.rejected_inputs_dir.is_dir():
            return 0
        ref_now = now or datetime.now(timezone.utc)
        cutoff = (ref_now - timedelta(days=REJECTED_INPUT_RETENTION_DAYS)).date()
        removed = 0
        for date_dir in sorted(self.rejected_inputs_dir.iterdir(), key=lambda p: p.name):
            if not date_dir.is_dir():
                continue
            try:
                dir_date = datetime.strptime(date_dir.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if dir_date < cutoff:
                shutil.rmtree(date_dir)
                removed += 1
        return removed

    def _rebuild_receipts_index(
        self, *, persist: bool = True
    ) -> dict[tuple[str, str], ReceiptRecord]:
        """Rebuild receipts index authoritatively from `P-*/events.jsonl` and `rejected_inputs/`."""
        index: dict[tuple[str, str], ReceiptRecord] = {}
        if self.root.is_dir():
            for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not PROPOSAL_ID_RE.match(entry.name):
                    continue
                events_path = entry / "events.jsonl"
                if events_path.is_symlink() or not events_path.is_file():
                    continue
                try:
                    events = _read_jsonl(events_path)
                except (OSError, json.JSONDecodeError):
                    continue
                for ev in events:
                    ev_type = ev.get("type")
                    if ev_type not in ("received", "signal"):
                        continue
                    raw_key = ev.get("key")
                    if not (isinstance(raw_key, list) and len(raw_key) == 2):
                        continue
                    s_id, k_id = str(raw_key[0]), str(raw_key[1])
                    rec_state = str(
                        ev.get("receipt_state")
                        or ("open" if ev_type == "received" else "merged")
                    )
                    index[(s_id, k_id)] = ReceiptRecord(
                        sender=s_id,
                        key_id=k_id,
                        file_name=str(ev.get("file") or ""),
                        client_ref=ev.get("client_ref")
                        if isinstance(ev.get("client_ref"), str)
                        else None,
                        proposal_id=entry.name,
                        state=rec_state,
                        reason=None,
                        at=str(ev.get("at") or ""),
                        reopen=bool(ev.get("reopen", False)),
                    )

        for rej in self.list_rejected_inputs():
            raw_key = rej.get("key")
            if not (isinstance(raw_key, list) and len(raw_key) == 2):
                continue
            s_id, k_id = str(raw_key[0]), str(raw_key[1])
            prior = index.get((s_id, k_id))
            if prior is not None and (
                prior.state != "rejected_input" or prior.at > str(rej.get("at") or "")
            ):
                # An accepted/merged record outranks a rejection of the same key, and among
                # rejections of a resubmitted key only the latest one is kept (records are
                # listed in write order, so a tie on the second goes to the later one).
                continue
            index[(s_id, k_id)] = ReceiptRecord(
                sender=s_id,
                key_id=k_id,
                file_name=str(rej.get("file") or ""),
                client_ref=rej.get("client_ref")
                if isinstance(rej.get("client_ref"), str)
                else None,
                proposal_id=None,
                state="rejected_input",
                reason=str(rej.get("reason") or "") or None,
                at=str(rej.get("at") or ""),
                reopen=False,
            )

        if persist and self.root.is_dir():
            lines = [
                json.dumps(
                    {
                        "key": [r.sender, r.key_id],
                        "file": r.file_name,
                        "client_ref": r.client_ref,
                        "proposal_id": r.proposal_id,
                        "state": r.state,
                        "reason": r.reason,
                        "at": r.at,
                        "reopen": r.reopen,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                for r in index.values()
            ]
            payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
            atomic_write_private_bytes(self.receipts_path, payload)
        return index

    def load_receipts(
        self, *, authoritative: bool = False, persist_on_rebuild: bool = True
    ) -> dict[tuple[str, str], ReceiptRecord]:
        if authoritative or not self.receipts_path.is_file():
            return self._rebuild_receipts_index(persist=persist_on_rebuild)
        try:
            rows = _read_jsonl(self.receipts_path)
            index: dict[tuple[str, str], ReceiptRecord] = {}
            for row in rows:
                raw_key = row.get("key")
                if not (isinstance(raw_key, list) and len(raw_key) == 2):
                    raise ValueError("corrupt receipt key")
                s_id, k_id = str(raw_key[0]), str(raw_key[1])
                index[(s_id, k_id)] = ReceiptRecord(
                    sender=s_id,
                    key_id=k_id,
                    file_name=str(row.get("file") or ""),
                    client_ref=row.get("client_ref")
                    if isinstance(row.get("client_ref"), str)
                    else None,
                    proposal_id=row.get("proposal_id")
                    if isinstance(row.get("proposal_id"), str)
                    else None,
                    state=str(row.get("state") or ""),
                    reason=row.get("reason") if isinstance(row.get("reason"), str) else None,
                    at=str(row.get("at") or ""),
                    reopen=bool(row.get("reopen", False)),
                )
            return index
        except (OSError, ValueError, json.JSONDecodeError):
            return self._rebuild_receipts_index(persist=persist_on_rebuild)

    def _cache_receipt_best_effort(self, rec: ReceiptRecord) -> None:
        """Append to rebuildable receipts.jsonl cache without failing an already-committed operation."""
        try:
            _append_jsonl_line_atomic(
                self.receipts_path,
                {
                    "key": [rec.sender, rec.key_id],
                    "file": rec.file_name,
                    "client_ref": rec.client_ref,
                    "proposal_id": rec.proposal_id,
                    "state": rec.state,
                    "reason": rec.reason,
                    "at": rec.at,
                    "reopen": rec.reopen,
                },
            )
        except (OSError, ValueError):
            pass

    def latest_slot_owners(self) -> dict[tuple[str, str], tuple[str | None, str | None]]:
        """Compute authoritative latest owner `(proposal_id, client_ref)` per `(sender, file_stem)` status slot."""
        best: dict[tuple[str, str], tuple[str, int, str | None, str | None]] = {}
        order = 0
        if self.root.is_dir():
            for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not PROPOSAL_ID_RE.match(entry.name):
                    continue
                events_path = entry / "events.jsonl"
                if events_path.is_symlink() or not events_path.is_file():
                    continue
                try:
                    events = _read_jsonl(events_path)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
                for ev in events:
                    if ev.get("type") not in ("received", "signal"):
                        continue
                    fname = str(ev.get("file") or "")
                    if not fname:
                        continue
                    raw_key = ev.get("key")
                    sender = (
                        str(raw_key[0])
                        if (isinstance(raw_key, list) and len(raw_key) == 2)
                        else str(ev.get("sender") or "")
                    )
                    if not sender:
                        continue
                    cref = ev.get("client_ref") if isinstance(ev.get("client_ref"), str) else None
                    at = str(ev.get("at") or "")
                    slot = (sender, Path(fname).stem)
                    order += 1
                    prev = best.get(slot)
                    if prev is None or (at, order) >= (prev[0], prev[1]):
                        best[slot] = (at, order, entry.name, cref)
        for rej in self.list_rejected_inputs():
            fname = str(rej.get("file") or "")
            sender = str(rej.get("sender") or "")
            if not fname or not sender:
                continue
            cref = rej.get("client_ref") if isinstance(rej.get("client_ref"), str) else None
            at = str(rej.get("at") or "")
            slot = (sender, Path(fname).stem)
            order += 1
            prev = best.get(slot)
            if prev is None or (at, order) >= (prev[0], prev[1]):
                best[slot] = (at, order, None, cref)
        return {slot: (pid, cref) for slot, (_, _, pid, cref) in best.items()}

    def find_receipt(
        self, key: tuple[str, str], *, persist_on_rebuild: bool = True
    ) -> ReceiptRecord | None:
        index = self.load_receipts(persist_on_rebuild=persist_on_rebuild)
        found = index.get(key)
        if found is not None:
            return found
        rebuilt = self._rebuild_receipts_index(persist=persist_on_rebuild)
        return rebuilt.get(key)

    def load_tracked_blobs(self) -> set[tuple[str, str]]:
        if not self.tracked_blobs_path.is_file():
            return set()
        seen: set[tuple[str, str]] = set()
        try:
            for row in _read_jsonl(self.tracked_blobs_path):
                rel = row.get("path")
                sha = row.get("blob_sha")
                if isinstance(rel, str) and isinstance(sha, str):
                    seen.add((rel, sha))
        except (OSError, json.JSONDecodeError):
            return set()
        return seen

    def record_tracked_blob(self, rel_path: str, blob_sha: str, *, at: str | None = None) -> None:
        _append_jsonl_line_atomic(
            self.tracked_blobs_path,
            {"path": rel_path, "blob_sha": blob_sha, "at": at or utc_now_iso()},
        )

    def count_sender_proposals_on_date(self, sender: str, ymd: str) -> int:
        """Count non-digest proposals created by `sender` on UTC date `YYYYMMDD`."""
        prefix = f"P-{ymd}-"
        count = 0
        for snap in self.list_proposals(sender=sender):
            if not snap.is_digest and snap.proposal_id.startswith(prefix):
                count += 1
        return count

    def find_duplicate_proposal(
        self,
        *,
        sender: str,
        repo: str,
        source_keys: Sequence[str],
        exclude_key: tuple[str, str],
    ) -> ProposalSnapshot | None:
        """Find existing proposal (open or closed) in the SAME sender + SAME repo matching any source_key (§5.2)."""
        sk_set = set(source_keys)
        if not sk_set:
            return None
        target_key = [exclude_key[0], exclude_key[1]]
        for snap in self.list_proposals(sender=sender):
            if snap.is_digest or snap.repo != repo:
                continue
            # Exclude any proposal containing this receipt key in any received/signal event (crash-recovery invariant)
            if any(
                ev.get("type") in ("received", "signal") and ev.get("key") == target_key
                for ev in snap.events
            ):
                continue
            if sk_set.intersection(snap.source_keys):
                return snap
        return None

    def find_cross_sender_related(self, snapshot: ProposalSnapshot) -> list[ProposalSnapshot]:
        """Find proposals from OTHER senders sharing source_keys (display-only in `show`, §5.2)."""
        sk_set = set(snapshot.source_keys)
        if not sk_set:
            return []
        related: list[ProposalSnapshot] = []
        for other in self.list_proposals():
            if other.proposal_id == snapshot.proposal_id or other.sender == snapshot.sender:
                continue
            if sk_set.intersection(other.source_keys):
                related.append(other)
        return related

    def create_proposal(
        self,
        *,
        key: tuple[str, str],
        proposal: ParsedProposal,
        raw_bytes: bytes,
        at: str | None = None,
        ymd: str | None = None,
    ) -> tuple[str, ReceiptRecord]:
        """Atomically commit a new proposal directory via temp dir + rename (§5.1)."""
        self.root.mkdir(parents=True, exist_ok=True)
        ts = at or utc_now_iso()
        day = ymd or utc_today_ymd()
        proposal_id = self._next_proposal_id(day)
        final_dir = self.root / proposal_id

        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{proposal_id}.", dir=str(self.root)))
        try:
            os.chmod(tmp_dir, 0o700)
            atomic_write_private_bytes(tmp_dir / "proposal.md", raw_bytes)
            event = {
                "at": ts,
                "type": "received",
                "key": [key[0], key[1]],
                "file": proposal.file_name,
                "client_ref": proposal.client_ref,
                "sender": proposal.sender,
                "repo": proposal.repo,
                "kind": proposal.kind,
                "title": proposal.title,
                "spec": proposal.spec,
                "criteria": list(proposal.criteria),
                "source_keys": list(proposal.source_keys),
                "public_summary": proposal.public_summary,
                "transcribed_body": proposal.transcribed_body,
                "summary_sha": proposal.summary_sha,
                "receipt_state": "open",
            }
            events_payload = (
                json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            atomic_write_private_bytes(tmp_dir / "events.jsonl", events_payload)
            os.rename(tmp_dir, final_dir)
            _fsync_dir(self.root)
        except Exception:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        rec = ReceiptRecord(
            sender=key[0],
            key_id=key[1],
            file_name=proposal.file_name,
            client_ref=proposal.client_ref,
            proposal_id=proposal_id,
            state="open",
            reason=None,
            at=ts,
        )
        self._cache_receipt_best_effort(rec)
        return proposal_id, rec

    def get_or_create_digest_proposal(
        self,
        *,
        sender: str,
        repo: str,
        ymd: str,
        at: str | None = None,
    ) -> str:
        """Find or atomically create today's digest proposal for OverLimit signals (§5.1)."""
        for snap in self.list_proposals(sender=sender):
            if snap.is_digest and snap.digest_date == ymd and snap.repo == repo:
                return snap.proposal_id

        self.root.mkdir(parents=True, exist_ok=True)
        ts = at or utc_now_iso()
        proposal_id = self._next_proposal_id(ymd)
        final_dir = self.root / proposal_id
        title = f"{sender} のまとめ提案（{ymd}）"
        public_summary = (
            f"{ymd}（UTC）に送り手 {sender} の1日あたり上限を超えた提案をまとめた受け口です。"
        )
        transcribed_body = build_transcribed_body(title, public_summary, None, ())
        summary_sha = compute_summary_sha(transcribed_body)

        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{proposal_id}.", dir=str(self.root)))
        try:
            os.chmod(tmp_dir, 0o700)
            atomic_write_private_bytes(
                tmp_dir / "proposal.md", (transcribed_body + "\n").encode("utf-8")
            )
            event = {
                "at": ts,
                "type": "received",
                "sender": sender,
                "repo": repo,
                "kind": "investigate",
                "title": title,
                "spec": None,
                "criteria": [],
                "source_keys": [],
                "public_summary": public_summary,
                "transcribed_body": transcribed_body,
                "summary_sha": summary_sha,
                "is_digest": True,
                "digest_date": ymd,
            }
            events_payload = (
                json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            atomic_write_private_bytes(tmp_dir / "events.jsonl", events_payload)
            os.rename(tmp_dir, final_dir)
            _fsync_dir(self.root)
        except Exception:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        return proposal_id

    def append_signal(
        self,
        *,
        proposal_id: str,
        key: tuple[str, str],
        proposal: ParsedProposal,
        raw_bytes: bytes,
        receipt_state: str,  # "merged" | "digested"
        at: str | None = None,
    ) -> tuple[bool, ReceiptRecord]:
        """Append a signal file and single-line O_APPEND event (reopening if closed, §5.1)."""
        snap = self.load_proposal(proposal_id)
        if snap is None:
            raise ValueError(f"proposal not found: {proposal_id}")
        pdir = self._proposal_dir(proposal_id)
        ts = at or utc_now_iso()

        # Store raw signal copy before the atomic events.jsonl commit point
        signals_dir = ensure_no_symlink_subpath(pdir, "signals")
        signals_dir.mkdir(parents=True, exist_ok=True)
        digest_tag = hashlib.sha256(
            f"{key[0]}:{key[1]}:{proposal.file_name}".encode("utf-8")
        ).hexdigest()[:8]
        sig_dest = ensure_no_symlink_subpath(
            signals_dir, f"{snap.signal_count + 1:04d}-{digest_tag}-{proposal.file_name}"
        )
        atomic_write_private_bytes(sig_dest, raw_bytes)

        reopen = snap.state in ("rejected", "resolved")
        event = {
            "at": ts,
            "type": "signal",
            "key": [key[0], key[1]],
            "file": proposal.file_name,
            "client_ref": proposal.client_ref,
            "source_keys": list(proposal.source_keys),
            "reopen": reopen,
            "receipt_state": receipt_state,
        }
        _append_jsonl_line_atomic(pdir / "events.jsonl", event)

        rec = ReceiptRecord(
            sender=key[0],
            key_id=key[1],
            file_name=proposal.file_name,
            client_ref=proposal.client_ref,
            proposal_id=proposal_id,
            state=receipt_state,
            reason=None,
            at=ts,
            reopen=reopen,
        )
        self._cache_receipt_best_effort(rec)
        return reopen, rec

    def record_rejected_input(
        self,
        *,
        key: tuple[str, str],
        file_name: str,
        client_ref: str | None,
        reason: str,
        raw_bytes: bytes,
        at: str | None = None,
        iso_date: str | None = None,
        placement_id: str | None = None,
    ) -> ReceiptRecord:
        """Atomically record a rejected input under rejected_inputs/<YYYY-MM-DD>/ (§5.1).

        Each rejected placement gets its own record, so a key rejected twice keeps both
        records (and both reasons) for the input-error rate. A retry of the same placement
        (``placement_id`` unchanged, e.g. a claim left over after a failed status write)
        rewrites its existing record instead of adding one.
        """
        ts = at or utc_now_iso()
        day = iso_date or utc_today_iso_date()
        rec_hash = hashlib.sha256(f"{key[0]}\0{key[1]}".encode("utf-8")).hexdigest()[:16]
        placement_tag = (
            hashlib.sha256(placement_id.encode("utf-8")).hexdigest()[:16]
            if placement_id
            else os.urandom(8).hex()
        )
        rec_path: Path | None = None
        if placement_id and self.rejected_inputs_dir.is_dir():
            existing = sorted(self.rejected_inputs_dir.glob(f"*/{rec_hash}-*-{placement_tag}.json"))
            if existing:
                rec_path = existing[-1]
        if rec_path is None:
            day_dir = self.rejected_inputs_dir / day
            day_dir.mkdir(parents=True, exist_ok=True)
            # The nanosecond part makes name order follow write order, so the newest
            # rejection of a key sorts last within a day.
            rec_path = day_dir / f"{rec_hash}-{time.time_ns():020d}-{placement_tag}.json"
        record = {
            "at": ts,
            "key": [key[0], key[1]],
            "sender": key[0],
            "file": file_name,
            "client_ref": client_ref,
            "reason": reason,
            "size_bytes": len(raw_bytes),
        }
        atomic_write_private_bytes(
            rec_path,
            (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        rec = ReceiptRecord(
            sender=key[0],
            key_id=key[1],
            file_name=file_name,
            client_ref=client_ref,
            proposal_id=None,
            state="rejected_input",
            reason=reason,
            at=ts,
        )
        self._cache_receipt_best_effort(rec)
        return rec

    def append_event(self, proposal_id: str, event: dict[str, Any]) -> None:
        pdir = self._proposal_dir(proposal_id)
        if not (pdir / "events.jsonl").is_file():
            raise ValueError(f"proposal not found: {proposal_id}")
        _append_jsonl_line_atomic(pdir / "events.jsonl", event)

    def sender_proposals_for_context(
        self, sender: str, *, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Return sender's open/reopened/adopted + recently closed (<=30d) proposals (§4.4)."""
        ref_now = now or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(days=CLOSED_PROPOSAL_CONTEXT_DAYS)
        out: list[dict[str, Any]] = []
        for snap in self.list_proposals(sender=sender):
            if snap.state in ("open", "reopened", "adopted"):
                include = True
            else:
                closed_dt = parse_iso_utc(snap.closed_at or snap.updated_at)
                include = closed_dt is not None and closed_dt >= cutoff
            if include:
                out.append(
                    {
                        "proposal_id": snap.proposal_id,
                        "repo": snap.repo,
                        "kind": snap.kind,
                        "state": snap.state,
                        "source_keys": list(snap.source_keys),
                    }
                )
        return out
