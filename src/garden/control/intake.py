"""External Agent Intake orchestration: scan, check, list, show, adopt, reject, resolve, sync (MVP-10).

This module deliberately knows nothing about GitHub APIs. External work creation
and completion polling are delegated strictly through HandoffAdapter (`garden.control.handoff`).
"""

from __future__ import annotations

import functools

from dataclasses import dataclass
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path, PurePosixPath
import sys
import time
from typing import Any, Literal, Mapping

from garden.core.definition import (
    GARDEN_DEF_REL_PATH,
    DefinitionError,
    GardenDefinition,
    load_definition_bytes,
)
from garden.core.fs_utils import atomic_write_private_bytes, ensure_no_symlink_subpath
from garden.core.git_utils import (
    GitError,
    git_run,
    list_remotes,
    read_file_at,
    resolve_branch_commit,
    try_git_output,
)
from garden.control.handoff import HandoffAdapter, Origin, create_handoff_adapter
from garden.control.hub import (
    IntakeConfig,
    IntakeSenderConfig,
    ensure_path_git_ignored,
    read_intake_config,
)
from garden.control.issues import parse_repo_identity
from garden.core.proposal import (
    MAX_PROPOSAL_BYTES,
    VALID_ADOPT_VERBS,
    VALID_REJECT_REASONS,
    ApprovedSpecView,
    build_context_payload,
    build_status_payload,
    check_proposal_bytes,
    compute_summary_sha,
    extract_client_ref_best_effort,
    format_public_result,
    is_valid_proposal_filename,
)
from garden.control.proposal_store import (
    ProposalSnapshot,
    ProposalStore,
    ReceiptRecord,
    receipt_key,
    utc_now_iso,
    utc_today_iso_date,
    utc_today_ymd,
)
from garden.control.proposal_store_sync import ProposalStoreSyncError, synced_proposal_store
from garden.core.spec import SpecError, parse_spec_markdown


DEFAULT_MIN_FILE_AGE_SEC = 5.0


class IntakeConfigError(ValueError):
    """Raised when [intake] configuration or Git-ignore safety invariants fail (exit code 2)."""


class IntakeOperationError(RuntimeError):
    """Raised when an intake operation violates state/precondition rules (exit code 1)."""


class IntakeHandoffError(RuntimeError):
    """Raised when external handoff fails after adoption is recorded (exit code 3)."""


def _store_synced(write: bool | str):
    """Pull (and for writes, push) the Proposal Store mirrored in the state store (MVP-11 Step 3).

    `write` is a bool, or the name of a `dry_run` keyword: writes happen only when it is false.
    For `[intake].store_backend = "local"` this adds nothing. A state store that cannot be
    read raises `IntakeConfigError`, so callers fail closed (no proposal-origin work starts).
    """

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            catalog_path = kwargs.get("catalog_path")
            if catalog_path is None:
                catalog_path = args[0]
            approval_branch = kwargs.get("approval_branch", "main")
            try:
                cfg = read_intake_config(Path(catalog_path), approval_branch=approval_branch)
            except (ValueError, GitError):
                return fn(*args, **kwargs)  # the function reports the config error itself
            if cfg.store_backend != "state_store":
                return fn(*args, **kwargs)
            # Check the configured paths before any state store access (fail closed).
            _validate_intake_git_safety(cfg)
            does_write = (not kwargs.get(write, False)) if isinstance(write, str) else write
            try:
                with synced_proposal_store(cfg, write=does_write):
                    return fn(*args, **kwargs)
            except ProposalStoreSyncError as exc:
                raise IntakeConfigError(f"Proposal Store unavailable: {exc}") from exc

        return wrapper

    return deco


def _default_handoff_adapter(cfg: IntakeConfig) -> HandoffAdapter | None:
    try:
        return create_handoff_adapter(cfg)
    except ValueError as exc:
        raise IntakeConfigError(str(exc)) from exc


def validate_intake_git_safety(cfg: IntakeConfig) -> None:
    """Enforce §3 / §5.3 / §11 Git-ignore and anti-symlink boundaries before any read/write."""
    _validate_intake_git_safety(cfg)


def _validate_intake_git_safety(cfg: IntakeConfig) -> None:
    """Enforce §3 / §5.3 / §11 Git-ignore and anti-symlink boundaries before any read/write."""
    try:
        ensure_no_symlink_subpath(cfg.control_plane_root, cfg.store)
        ensure_no_symlink_subpath(cfg.control_plane_root, cfg.box)
        ensure_path_git_ignored(
            cfg.control_plane_root,
            cfg.store,
            label="[intake].store",
            approval_commit=cfg.approval_commit,
            probe_children=(
                "P-00000000-0000/proposal.md",
                "P-00000000-0000/events.jsonl",
                "P-00000000-0000/signals/probe.md",
                "rejected_inputs/2000-01-01/probe.json",
                "receipts.jsonl",
            ),
        )
        if not cfg.box_tracked:
            ensure_path_git_ignored(
                cfg.control_plane_root,
                cfg.box,
                label="[intake].box",
                approval_commit=cfg.approval_commit,
                probe_children=(
                    "inbox/probe/probe.md",
                    "status/probe/probe.json",
                    "context/probe.json",
                ),
            )
        else:
            ensure_no_symlink_subpath(cfg.control_plane_root, f"{cfg.box}/status")
            ensure_no_symlink_subpath(cfg.control_plane_root, f"{cfg.box}/context")
            ensure_path_git_ignored(
                cfg.control_plane_root,
                f"{cfg.box}/status",
                label="[intake].box/status",
                approval_commit=cfg.approval_commit,
                probe_children=("probe/probe.json",),
            )
            ensure_path_git_ignored(
                cfg.control_plane_root,
                f"{cfg.box}/context",
                label="[intake].box/context",
                approval_commit=cfg.approval_commit,
                probe_children=("probe.json",),
            )
    except ValueError as exc:
        raise IntakeConfigError(str(exc)) from exc


def _normalize_rel_posix_dir(raw: str) -> str:
    parts = [p for p in PurePosixPath(raw.strip().replace("\\", "/")).parts if p not in ("", ".")]
    return "/".join(parts)


def _load_approved_definition_for_repo(
    cfg: IntakeConfig,
    repo_id: str,
    *,
    workspace: Path | None = None,
    target_root: Path | None = None,
) -> tuple[GardenDefinition | None, Path | None, str | None, str]:
    """Load the approved GardenDefinition for `repo_id` from its Trust Anchor branch.

    Returns `(definition, git_repo_root, approval_commit, spec_base_rel_dir)`.
    """
    entry = cfg.repositories.get(repo_id)
    if not isinstance(entry, dict):
        return None, None, None, ""
    mode = str(entry.get("mode") or "").strip().lower()
    raw_garden_dir = entry.get("garden_dir")

    if mode == "external" or raw_garden_dir:
        gdir_rel = _normalize_rel_posix_dir(str(raw_garden_dir or f"gardens/{repo_id}"))
        def_rel = f"{gdir_rel}/garden.toml" if gdir_rel else "garden.toml"
        raw = read_file_at(cfg.control_plane_root, cfg.approval_commit, def_rel)
        if raw is None:
            return None, cfg.control_plane_root, cfg.approval_commit, gdir_rel
        try:
            defn = load_definition_bytes(raw, source=f"{cfg.approval_branch}:{def_rel}")
        except DefinitionError:
            return None, cfg.control_plane_root, cfg.approval_commit, gdir_rel
        return defn, cfg.control_plane_root, cfg.approval_commit, gdir_rel

    raw_path = entry.get("path")
    expected_remote = str(entry.get("remote") or "").strip()
    if not expected_remote:
        return None, None, None, ""
    expected_ident = parse_repo_identity(expected_remote)
    candidates: list[Path] = []
    if target_root is not None:
        candidates.append(target_root.resolve())
    if isinstance(raw_path, str) and raw_path.strip():
        if workspace is not None:
            ws_cand = (workspace / raw_path).resolve()
            if ws_cand not in candidates:
                candidates.append(ws_cand)
        cp_cand = (cfg.control_plane_root / raw_path).resolve()
        if cp_cand not in candidates:
            candidates.append(cp_cand)
        parent_cand = (cfg.control_plane_root.parent / raw_path).resolve()
        if parent_cand not in candidates:
            candidates.append(parent_cand)
    for cand in candidates:
        if not cand.is_dir():
            continue
        try:
            remotes = list_remotes(cand)
        except GitError:
            continue
        origin_url = (remotes.get("origin") or "").strip()
        if not origin_url:
            continue
        if expected_ident is not None:
            if parse_repo_identity(origin_url) != expected_ident:
                continue
        elif origin_url != expected_remote:
            continue
        try:
            _, branch_sha = resolve_branch_commit(cand, cfg.approval_branch)
        except GitError:
            continue
        raw = read_file_at(cand, branch_sha, GARDEN_DEF_REL_PATH)
        if raw is None:
            continue
        try:
            defn = load_definition_bytes(
                raw, source=f"{cfg.approval_branch}:{GARDEN_DEF_REL_PATH}"
            )
        except DefinitionError:
            continue
        return defn, cand, branch_sha, ""
    return None, None, None, ""


def load_approved_specs_by_repo(
    cfg: IntakeConfig, *, workspace: Path | None = None
) -> dict[str, dict[str, ApprovedSpecView]]:
    """Load approved specifications from each target repository's Trust Anchor branch."""
    result: dict[str, dict[str, ApprovedSpecView]] = {}
    for repo_id in sorted(cfg.repositories.keys()):
        defn, git_root, commit_sha, spec_base = _load_approved_definition_for_repo(
            cfg, repo_id, workspace=workspace
        )
        repo_specs: dict[str, ApprovedSpecView] = {}
        if defn is not None and git_root is not None and commit_sha is not None:
            for sp in defn.spec.paths:
                rel = (
                    PurePosixPath(spec_base, sp).as_posix()
                    if spec_base
                    else PurePosixPath(sp).as_posix()
                )
                raw = read_file_at(git_root, commit_sha, rel)
                if raw is None:
                    continue
                try:
                    doc = parse_spec_markdown(raw.decode("utf-8"), rel)
                except (UnicodeDecodeError, SpecError):
                    continue
                if doc.status != "approved":
                    continue
                criteria_pairs = tuple(doc.acceptance_criteria.items()) + tuple(
                    doc.invariants.items()
                )
                repo_specs[doc.spec_id] = ApprovedSpecView(
                    spec_id=doc.spec_id,
                    version=doc.version,
                    title=doc.title,
                    criteria=criteria_pairs,
                )
        result[repo_id] = repo_specs
    return result


def _status_file_path(cfg: IntakeConfig, sender_id: str, file_name: str) -> Path:
    if (
        not sender_id
        or "/" in sender_id
        or "\\" in sender_id
        or "\x00" in sender_id
        or sender_id in (".", "..")
    ):
        raise ValueError(f"unsafe sender_id for status path: {sender_id!r}")
    if not is_valid_proposal_filename(file_name):
        raise ValueError(f"unsafe file_name for status path: {file_name!r}")
    stem = Path(file_name).stem
    box_safe = ensure_no_symlink_subpath(cfg.control_plane_root, cfg.box)
    return ensure_no_symlink_subpath(box_safe, Path("status") / sender_id / f"{stem}.json")


def _write_status_file(
    cfg: IntakeConfig,
    *,
    sender_id: str,
    file_name: str,
    client_ref: str | None,
    proposal_id: str | None,
    state: str,
    reason: str | None = None,
    public_result: str | None = None,
    links: tuple[str, ...] = (),
    updated_at: str | None = None,
) -> Path:
    payload = build_status_payload(
        file_name=file_name,
        client_ref=client_ref,
        proposal_id=proposal_id,
        state=state,
        reason=reason,
        public_result=public_result,
        links=links,
        updated_at=updated_at or utc_now_iso(),
    )
    dest = _status_file_path(cfg, sender_id, file_name)
    atomic_write_private_bytes(
        dest,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return dest


def _slot_belongs_to_proposal(
    slot_owners: Mapping[tuple[str, str], tuple[str | None, str | None]],
    *,
    sender: str,
    file_name: str,
    proposal_id: str | None,
    client_ref: str | None,
) -> bool:
    owner = slot_owners.get((sender, Path(file_name).stem))
    if owner is None:
        return True
    owner_pid, owner_cref = owner
    return owner_pid == proposal_id and owner_cref == client_ref


def _sync_proposal_status_files(
    cfg: IntakeConfig,
    snap: ProposalSnapshot,
    *,
    store: ProposalStore | None = None,
    slot_owners: Mapping[tuple[str, str], tuple[str | None, str | None]] | None = None,
    updated_at: str | None = None,
) -> list[str]:
    owners = (
        slot_owners
        if slot_owners is not None
        else (store.latest_slot_owners() if store is not None else {})
    )
    written: list[str] = []
    ts = updated_at or snap.updated_at or utc_now_iso()
    for fname, cref in snap.files:
        if not fname:
            continue
        if owners and not _slot_belongs_to_proposal(
            owners,
            sender=snap.sender,
            file_name=fname,
            proposal_id=snap.proposal_id,
            client_ref=cref,
        ):
            continue
        p = _write_status_file(
            cfg,
            sender_id=snap.sender,
            file_name=fname,
            client_ref=cref,
            proposal_id=snap.proposal_id,
            state=snap.state,
            reason=snap.reason,
            public_result=snap.public_result,
            links=snap.links,
            updated_at=ts,
        )
        written.append(str(p))
    return written


def _status_file_matches_snapshot(
    cfg: IntakeConfig, snap: ProposalSnapshot, fname: str, cref: str | None
) -> bool:
    try:
        path = _status_file_path(cfg, snap.sender, fname)
    except ValueError:
        return False
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return (
        data.get("proposal_id") == snap.proposal_id
        and data.get("client_ref") == cref
        and data.get("state") == snap.state
        and data.get("reason") == snap.reason
        and data.get("public_result") == snap.public_result
        and list(data.get("links") or ()) == list(snap.links)
    )


def _needs_status_repair(
    cfg: IntakeConfig,
    snap: ProposalSnapshot,
    slot_owners: Mapping[tuple[str, str], tuple[str | None, str | None]],
) -> bool:
    for fname, cref in snap.files:
        if not fname:
            continue
        if slot_owners and not _slot_belongs_to_proposal(
            slot_owners,
            sender=snap.sender,
            file_name=fname,
            proposal_id=snap.proposal_id,
            client_ref=cref,
        ):
            continue
        if not _status_file_matches_snapshot(cfg, snap, fname, cref):
            return True
    return False


def _reconcile_committed_statuses(
    cfg: IntakeConfig,
    store: ProposalStore,
    *,
    updated_at: str,
    exclude_proposal_ids: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[str], list[dict[str, Any]]]:
    """Repair any missing or stale owned status files from committed proposal history."""
    owners = store.latest_slot_owners()
    repaired: list[str] = []
    reconcile_errors: list[dict[str, Any]] = []
    for snap in store.list_proposals():
        if snap.proposal_id in exclude_proposal_ids:
            continue
        if snap.state not in ("adopted", "rejected", "resolved", "reopened"):
            continue
        if _needs_status_repair(cfg, snap, owners):
            try:
                repaired.extend(
                    _sync_proposal_status_files(
                        cfg, snap, slot_owners=owners, updated_at=updated_at
                    )
                )
            except (OSError, ValueError) as exc:
                reconcile_errors.append(
                    {
                        "sender": snap.sender,
                        "file": snap.files[0][0] if snap.files else snap.proposal_id,
                        "proposal_id": snap.proposal_id,
                        "error": str(exc),
                    }
                )
    return repaired, reconcile_errors


def _write_context_files_if_changed(
    cfg: IntakeConfig,
    store: ProposalStore,
    approved_specs_by_repo: Mapping[str, Mapping[str, ApprovedSpecView]],
    *,
    now: datetime | None = None,
) -> list[str]:
    """Write `context/<sender>.json` for registered senders only when content changed (§4.4)."""
    ref_now = now or datetime.now(timezone.utc)
    ts = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated: list[str] = []
    box_safe = ensure_no_symlink_subpath(cfg.control_plane_root, cfg.box)
    context_dir = ensure_no_symlink_subpath(box_safe, "context")
    for sender in cfg.senders:
        sender_props = store.sender_proposals_for_context(sender.id, now=ref_now)
        payload = build_context_payload(
            hub_id=cfg.effective_hub_id,
            generated_at=ts,
            approval_commit=cfg.approval_commit[:12],
            allowed_repos=sender.repos,
            approved_specs_by_repo=approved_specs_by_repo,
            sender_proposals=sender_props,
        )
        dest = ensure_no_symlink_subpath(context_dir, f"{sender.id}.json")
        if dest.is_file():
            try:
                existing = json.loads(dest.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    cmp_old = dict(existing)
                    cmp_new = dict(payload)
                    cmp_old.pop("generated_at", None)
                    cmp_new.pop("generated_at", None)
                    if cmp_old == cmp_new:
                        continue
            except (OSError, json.JSONDecodeError):
                pass
        atomic_write_private_bytes(
            dest,
            (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        updated.append(str(dest))
    return updated


@dataclass(frozen=True)
class _InboxCandidate:
    sender_dir: str
    file_name: str
    raw_bytes: bytes | None  # None indicates pre-checked too_large (or read_error)
    local_path: Path | None = None
    tracked_rel_path: str | None = None
    tracked_blob_sha: str | None = None
    read_error: str | None = None
    file_identity: str | None = None  # stat identity of a local file; survives the claim rename

    @property
    def placement_id(self) -> str | None:
        """Identify this placement across scan retries (a leftover claim, an unrecorded blob).

        A sender re-placing the file creates a new file (or a new blob), so a genuine
        re-placement gets a new identity even when it reuses the client_ref.
        """
        if self.tracked_rel_path and self.tracked_blob_sha:
            return f"blob:{self.tracked_rel_path}:{self.tracked_blob_sha}"
        if self.file_identity:
            return f"file:{self.sender_dir}/{self.file_name}:{self.file_identity}"
        return None


def _read_candidate_path(
    sender_dir: str, file_name: str, path: Path
) -> _InboxCandidate | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _InboxCandidate(
            sender_dir=sender_dir,
            file_name=file_name,
            raw_bytes=None,
            local_path=path,
            read_error=str(exc),
        )
    identity = f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"
    if st.st_size > MAX_PROPOSAL_BYTES:
        return _InboxCandidate(
            sender_dir=sender_dir,
            file_name=file_name,
            raw_bytes=None,
            local_path=path,
            file_identity=identity,
        )
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _InboxCandidate(
            sender_dir=sender_dir,
            file_name=file_name,
            raw_bytes=None,
            local_path=path,
            read_error=str(exc),
        )
    return _InboxCandidate(
        sender_dir=sender_dir,
        file_name=file_name,
        raw_bytes=raw,
        local_path=path,
        file_identity=identity,
    )


def _discover_untracked_inbox_candidates(
    cfg: IntakeConfig,
    *,
    store: ProposalStore,
    dry_run: bool = False,
    include_claiming: bool = True,
    min_age_sec: float = DEFAULT_MIN_FILE_AGE_SEC,
    now_epoch: float | None = None,
) -> tuple[list[_InboxCandidate], list[dict[str, str]]]:
    candidates: list[_InboxCandidate] = []
    skipped: list[dict[str, str]] = []
    claimed_pairs: set[tuple[str, str]] = set()
    claiming_root = store.root / ".claiming"

    # 1. Discover any previously claimed submissions left over from an interrupted scan (retryable FIFO).
    if include_claiming and claiming_root.is_dir() and not claiming_root.is_symlink():
        for sdir in sorted(claiming_root.iterdir(), key=lambda p: p.name):
            if sdir.is_symlink() or not sdir.is_dir():
                continue
            for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_file():
                    continue
                if not is_valid_proposal_filename(entry.name):
                    continue
                cand = _read_candidate_path(sdir.name, entry.name, entry)
                if cand is not None:
                    candidates.append(cand)
                    claimed_pairs.add((sdir.name, entry.name))

    inbox_root = cfg.box_path / "inbox"
    if not inbox_root.is_dir() or inbox_root.is_symlink():
        return candidates, skipped

    ref_epoch = now_epoch if now_epoch is not None else time.time()
    for sdir in sorted(inbox_root.iterdir(), key=lambda p: p.name):
        if sdir.is_symlink() or not sdir.is_dir():
            continue
        for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_file():
                continue
            if not is_valid_proposal_filename(entry.name):
                continue
            if (sdir.name, entry.name) in claimed_pairs:
                # A previously claimed copy of this basename is already being retried first.
                continue
            try:
                st = entry.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                candidates.append(
                    _InboxCandidate(
                        sender_dir=sdir.name,
                        file_name=entry.name,
                        raw_bytes=None,
                        local_path=entry,
                        read_error=str(exc),
                    )
                )
                continue
            if min_age_sec > 0 and (ref_epoch - st.st_mtime) < min_age_sec:
                skipped.append(
                    {
                        "sender": sdir.name,
                        "file": entry.name,
                        "reason": "too_recent",
                    }
                )
                continue
            if dry_run:
                cand = _read_candidate_path(sdir.name, entry.name, entry)
                if cand is not None:
                    candidates.append(cand)
                continue

            # Atomically claim the untracked submission into scanner-owned `.claiming/` before reading/recording,
            # so a concurrent sender overwriting inbox/<sender>/<name>.md can never be lost on cleanup.
            try:
                claim_sender_dir = ensure_no_symlink_subpath(
                    store.root, Path(".claiming") / sdir.name
                )
                claim_sender_dir.mkdir(parents=True, exist_ok=True)
                claim_dest = ensure_no_symlink_subpath(claim_sender_dir, entry.name)
                os.replace(entry, claim_dest)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                candidates.append(
                    _InboxCandidate(
                        sender_dir=sdir.name,
                        file_name=entry.name,
                        raw_bytes=None,
                        local_path=entry,
                        read_error=str(exc),
                    )
                )
                continue
            cand = _read_candidate_path(sdir.name, entry.name, claim_dest)
            if cand is not None:
                candidates.append(cand)
    return candidates, skipped


def _discover_tracked_inbox_candidates(
    cfg: IntakeConfig,
    seen_blobs: set[tuple[str, str]],
) -> list[_InboxCandidate]:
    """Read depth-2 100644 blobs from `<approval_commit>:<box>/inbox/` using `-z` (no C-quoting, §5.3)."""
    inbox_prefix = f"{cfg.box}/inbox"
    proc = git_run(
        cfg.control_plane_root,
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        cfg.approval_commit,
        "--",
        inbox_prefix,
        text=False,
    )
    if proc.returncode != 0:
        return []
    candidates: list[_InboxCandidate] = []
    prefix_parts = PurePosixPath(inbox_prefix).parts
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry or b"\t" not in raw_entry:
            continue
        meta_bytes, rel_bytes = raw_entry.split(b"\t", 1)
        try:
            meta = meta_bytes.decode("ascii")
            rel_path = rel_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        meta_parts = meta.split()
        if len(meta_parts) != 3:
            continue
        mode, obj_type, blob_sha = meta_parts
        if mode != "100644" or obj_type != "blob":
            continue
        rel_parts = PurePosixPath(rel_path).parts
        if len(rel_parts) != len(prefix_parts) + 2:
            continue
        if rel_parts[: len(prefix_parts)] != prefix_parts:
            continue
        sender_dir = rel_parts[-2]
        file_name = rel_parts[-1]
        if not is_valid_proposal_filename(file_name):
            continue
        if (rel_path, blob_sha) in seen_blobs:
            continue
        size_proc = git_run(cfg.control_plane_root, "cat-file", "-s", blob_sha)
        if size_proc.returncode != 0:
            continue
        try:
            blob_size = int(size_proc.stdout.strip())
        except ValueError:
            continue
        if blob_size > MAX_PROPOSAL_BYTES:
            candidates.append(
                _InboxCandidate(
                    sender_dir=sender_dir,
                    file_name=file_name,
                    raw_bytes=None,
                    tracked_rel_path=rel_path,
                    tracked_blob_sha=blob_sha,
                )
            )
            continue
        blob_proc = git_run(cfg.control_plane_root, "cat-file", "blob", blob_sha, text=False)
        if blob_proc.returncode != 0:
            continue
        candidates.append(
            _InboxCandidate(
                sender_dir=sender_dir,
                file_name=file_name,
                raw_bytes=blob_proc.stdout,
                tracked_rel_path=rel_path,
                tracked_blob_sha=blob_sha,
            )
        )
    return candidates


def _status_for_receipt(store: ProposalStore, rec: ReceiptRecord) -> dict[str, Any]:
    if rec.proposal_id:
        snap = store.load_proposal(rec.proposal_id)
        if snap is not None:
            if snap.state in ("adopted", "rejected", "resolved"):
                return {
                    "proposal_id": snap.proposal_id,
                    "state": snap.state,
                    "reason": snap.reason,
                    "public_result": snap.public_result,
                    "links": snap.links,
                    "reopened_parent": None,
                }
            return {
                "proposal_id": snap.proposal_id,
                "state": rec.state if rec.state in ("merged", "digested") else snap.state,
                "reason": None,
                "public_result": None,
                "links": (),
                "reopened_parent": snap if (rec.reopen and snap.state == "reopened") else None,
            }
    return {
        "proposal_id": rec.proposal_id,
        "state": rec.state,
        "reason": rec.reason,
        "public_result": None,
        "links": (),
        "reopened_parent": None,
    }


def _existing_non_digest_ids_by_repo(
    store: ProposalStore, sender_id: str
) -> dict[str, frozenset[str]]:
    grouped: dict[str, set[str]] = {}
    for snap in store.list_proposals(sender=sender_id):
        if snap.is_digest:
            continue
        grouped.setdefault(snap.repo, set()).add(snap.proposal_id)
    return {rid: frozenset(ids) for rid, ids in grouped.items()}


@_store_synced("dry_run")
def scan_intake(
    catalog_path: Path,
    *,
    approval_branch: str = "main",
    workspace: Path | None = None,
    dry_run: bool = False,
    min_age_sec: float = DEFAULT_MIN_FILE_AGE_SEC,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute `garden proposal scan` per detailed design §5.1."""
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)

    store = ProposalStore(cfg.store_path)
    ref_now = now or datetime.now(timezone.utc)
    ts = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    ymd = ref_now.strftime("%Y%m%d")
    iso_date = ref_now.strftime("%Y-%m-%d")
    approved_specs = load_approved_specs_by_repo(cfg, workspace=workspace)

    def _run_scan_body(*, store_locked: bool = True) -> dict[str, Any]:
        pruned_count = 0
        if not dry_run:
            pruned_count = store.prune_rejected_inputs(now=ref_now)
        # Load authoritative receipt index once per scan (never persists during --dry-run!)
        if not store_locked:
            receipt_index: dict[tuple[str, str], ReceiptRecord] = {}
        else:
            receipt_index = store.load_receipts(
                authoritative=(dry_run or pruned_count > 0 or not store.receipts_path.is_file()),
                persist_on_rebuild=not dry_run,
            )
            # Ensure crash-lagged events not yet reflected in receipts.jsonl are still visible once
            if not dry_run and pruned_count == 0 and store.receipts_path.is_file():
                authoritative_index = store._rebuild_receipts_index(persist=False)
                if len(authoritative_index) != len(receipt_index) or authoritative_index != receipt_index:
                    receipt_index = store._rebuild_receipts_index(persist=True)

        seen_blobs = (store.load_tracked_blobs() if store_locked else set()) if cfg.box_tracked else set()
        if cfg.box_tracked:
            candidates = _discover_tracked_inbox_candidates(cfg, seen_blobs)
            skipped: list[dict[str, str]] = []
        else:
            candidates, skipped = _discover_untracked_inbox_candidates(
                cfg,
                store=store,
                dry_run=dry_run,
                include_claiming=store_locked,
                min_age_sec=min_age_sec,
                now_epoch=ref_now.timestamp(),
            )

        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        sim_daily_counts: dict[str, int] = {}
        sim_source_keys: dict[tuple[str, str], set[str]] = {}

        for cand in candidates:
            if cand.read_error is not None:
                errors.append(
                    {
                        "sender": cand.sender_dir,
                        "file": cand.file_name,
                        "error": cand.read_error,
                    }
                )
                continue
            raw_bytes = cand.raw_bytes
            cref = extract_client_ref_best_effort(raw_bytes) if raw_bytes is not None else None
            rkey = (
                receipt_key(cand.sender_dir, cref, kind="ref")
                if cref is not None
                else receipt_key(cand.sender_dir, cand.file_name, kind="file")
            )

            try:
                existing_receipt = receipt_index.get(rkey)
                # A rejected input never blocks a resubmission: checks are deterministic, so
                # re-checking an unchanged file yields the same rejection, and a corrected file
                # reusing the client_ref must be checked afresh rather than echo the stale reason.
                if existing_receipt is not None and existing_receipt.state == "rejected_input":
                    existing_receipt = None
                if existing_receipt is not None:
                    st_info = _status_for_receipt(store, existing_receipt)
                    if not dry_run:
                        slot_owners = store.latest_slot_owners()
                        if _slot_belongs_to_proposal(
                            slot_owners,
                            sender=cand.sender_dir,
                            file_name=cand.file_name,
                            proposal_id=st_info["proposal_id"],
                            client_ref=existing_receipt.client_ref,
                        ):
                            _write_status_file(
                                cfg,
                                sender_id=cand.sender_dir,
                                file_name=cand.file_name,
                                client_ref=existing_receipt.client_ref,
                                proposal_id=st_info["proposal_id"],
                                state=st_info["state"],
                                reason=st_info["reason"],
                                public_result=st_info["public_result"],
                                links=st_info["links"],
                                updated_at=ts,
                            )
                        reopened_parent = st_info.get("reopened_parent")
                        if reopened_parent is not None:
                            for orig_fname, orig_cref in reopened_parent.files:
                                if orig_fname != cand.file_name and _slot_belongs_to_proposal(
                                    slot_owners,
                                    sender=reopened_parent.sender,
                                    file_name=orig_fname,
                                    proposal_id=reopened_parent.proposal_id,
                                    client_ref=orig_cref,
                                ):
                                    _write_status_file(
                                        cfg,
                                        sender_id=reopened_parent.sender,
                                        file_name=orig_fname,
                                        client_ref=orig_cref,
                                        proposal_id=reopened_parent.proposal_id,
                                        state="reopened",
                                        updated_at=ts,
                                    )
                        if cand.local_path is not None:
                            cand.local_path.unlink(missing_ok=True)
                        elif cand.tracked_rel_path and cand.tracked_blob_sha:
                            store.record_tracked_blob(
                                cand.tracked_rel_path, cand.tracked_blob_sha, at=ts
                            )
                    results.append(
                        {
                            "sender": cand.sender_dir,
                            "file": cand.file_name,
                            "action": "resumed_from_receipt",
                            "state": st_info["state"],
                            "proposal_id": st_info["proposal_id"],
                            "reason": st_info["reason"],
                        }
                    )
                    continue

                sender_cfg = cfg.sender(cand.sender_dir)
                if sender_cfg is None:
                    check_res_ok = False
                    check_reason = "sender_not_allowed"
                    parsed = None
                elif raw_bytes is None:
                    check_res_ok = False
                    check_reason = "too_large"
                    parsed = None
                else:
                    sender_existing_by_repo = (
                        _existing_non_digest_ids_by_repo(store, sender_cfg.id)
                        if store_locked
                        else {}
                    )
                    check_res = check_proposal_bytes(
                        raw_bytes,
                        sender_id=sender_cfg.id,
                        file_name=cand.file_name,
                        allowed_repos=sender_cfg.repos,
                        approved_specs_by_repo=approved_specs,
                        box_tracked=cfg.box_tracked,
                        sender_public_sources_only=sender_cfg.public_sources_only,
                        existing_proposal_ids_by_repo=sender_existing_by_repo,
                    )
                    check_res_ok = check_res.ok
                    check_reason = check_res.reason
                    parsed = check_res.proposal
                    if check_res.client_ref is not None:
                        cref = check_res.client_ref

                if not check_res_ok or parsed is None or sender_cfg is None:
                    reason_code = check_reason or "invalid_frontmatter"
                    if not dry_run:
                        rej_rec = store.record_rejected_input(
                            key=rkey,
                            file_name=cand.file_name,
                            client_ref=cref,
                            reason=reason_code,
                            raw_bytes=raw_bytes or b"",
                            at=ts,
                            iso_date=iso_date,
                            placement_id=cand.placement_id,
                        )
                        receipt_index[rkey] = rej_rec
                        _write_status_file(
                            cfg,
                            sender_id=cand.sender_dir,
                            file_name=cand.file_name,
                            client_ref=cref,
                            proposal_id=None,
                            state="rejected_input",
                            reason=reason_code,
                            updated_at=ts,
                        )
                        if cand.local_path is not None:
                            cand.local_path.unlink(missing_ok=True)
                        elif cand.tracked_rel_path and cand.tracked_blob_sha:
                            store.record_tracked_blob(
                                cand.tracked_rel_path, cand.tracked_blob_sha, at=ts
                            )
                    else:
                        receipt_index[rkey] = ReceiptRecord(
                            sender=rkey[0],
                            key_id=rkey[1],
                            file_name=cand.file_name,
                            client_ref=cref,
                            proposal_id=None,
                            state="rejected_input",
                            reason=reason_code,
                            at=ts,
                        )
                    results.append(
                        {
                            "sender": cand.sender_dir,
                            "file": cand.file_name,
                            "action": "rejected_input",
                            "state": "rejected_input",
                            "proposal_id": None,
                            "reason": reason_code,
                        }
                    )
                    continue

                # Valid proposal: check Duplicate (explicit duplicate_of in same sender+repo non-digest, or source_keys)
                dup_target: ProposalSnapshot | None = None
                dry_run_sim_dup = False
                if store_locked and parsed.duplicate_of is not None:
                    dup_cand = store.load_proposal(parsed.duplicate_of)
                    if (
                        dup_cand is not None
                        and dup_cand.sender == sender_cfg.id
                        and dup_cand.repo == parsed.repo
                        and not dup_cand.is_digest
                    ):
                        dup_target = dup_cand
                if store_locked and dup_target is None:
                    dup_target = store.find_duplicate_proposal(
                        sender=sender_cfg.id,
                        repo=parsed.repo,
                        source_keys=parsed.source_keys,
                        exclude_key=rkey,
                    )
                if dry_run and dup_target is None:
                    sim_keys = sim_source_keys.get((sender_cfg.id, parsed.repo), set())
                    if sim_keys.intersection(parsed.source_keys):
                        dry_run_sim_dup = True

                if dup_target is not None or dry_run_sim_dup:
                    reopened = (
                        dup_target.state in ("rejected", "resolved")
                        if dup_target is not None
                        else False
                    )
                    if not dry_run:
                        assert dup_target is not None
                        reopened, sig_rec = store.append_signal(
                            proposal_id=dup_target.proposal_id,
                            key=rkey,
                            proposal=parsed,
                            raw_bytes=raw_bytes or b"",
                            receipt_state="merged",
                            at=ts,
                        )
                        receipt_index[rkey] = sig_rec
                        _write_status_file(
                            cfg,
                            sender_id=sender_cfg.id,
                            file_name=cand.file_name,
                            client_ref=parsed.client_ref,
                            proposal_id=dup_target.proposal_id,
                            state="merged",
                            updated_at=ts,
                        )
                        if reopened:
                            reloaded = store.load_proposal(dup_target.proposal_id)
                            if reloaded is not None:
                                owners_after = store.latest_slot_owners()
                                for orig_fname, orig_cref in reloaded.files:
                                    if orig_fname != cand.file_name and _slot_belongs_to_proposal(
                                        owners_after,
                                        sender=reloaded.sender,
                                        file_name=orig_fname,
                                        proposal_id=reloaded.proposal_id,
                                        client_ref=orig_cref,
                                    ):
                                        _write_status_file(
                                            cfg,
                                            sender_id=reloaded.sender,
                                            file_name=orig_fname,
                                            client_ref=orig_cref,
                                            proposal_id=reloaded.proposal_id,
                                            state="reopened",
                                            updated_at=ts,
                                        )
                        if cand.local_path is not None:
                            cand.local_path.unlink(missing_ok=True)
                        elif cand.tracked_rel_path and cand.tracked_blob_sha:
                            store.record_tracked_blob(
                                cand.tracked_rel_path, cand.tracked_blob_sha, at=ts
                            )
                    else:
                        sim_pid = dup_target.proposal_id if dup_target is not None else None
                        sim_source_keys.setdefault((sender_cfg.id, parsed.repo), set()).update(
                            parsed.source_keys
                        )
                        receipt_index[rkey] = ReceiptRecord(
                            sender=rkey[0],
                            key_id=rkey[1],
                            file_name=cand.file_name,
                            client_ref=parsed.client_ref,
                            proposal_id=sim_pid,
                            state="merged",
                            reason=None,
                            at=ts,
                            reopen=reopened,
                        )
                    results.append(
                        {
                            "sender": sender_cfg.id,
                            "file": cand.file_name,
                            "action": "merged",
                            "state": "merged",
                            "proposal_id": dup_target.proposal_id if dup_target is not None else None,
                            "reopened": reopened,
                            "reason": None,
                        }
                    )
                    continue

                # Check daily limit (OverLimit) using in-memory counter so --dry-run enforces quota across the batch
                if sender_cfg.id not in sim_daily_counts:
                    sim_daily_counts[sender_cfg.id] = (
                        store.count_sender_proposals_on_date(sender_cfg.id, ymd)
                        if store_locked
                        else 0
                    )
                today_count = sim_daily_counts[sender_cfg.id]
                if today_count >= sender_cfg.max_proposals_per_day:
                    digest_id: str | None = None
                    digest_reopened = False
                    if not dry_run:
                        digest_id = store.get_or_create_digest_proposal(
                            sender=sender_cfg.id, repo=parsed.repo, ymd=ymd, at=ts
                        )
                        digest_reopened, dig_rec = store.append_signal(
                            proposal_id=digest_id,
                            key=rkey,
                            proposal=parsed,
                            raw_bytes=raw_bytes or b"",
                            receipt_state="digested",
                            at=ts,
                        )
                        receipt_index[rkey] = dig_rec
                        _write_status_file(
                            cfg,
                            sender_id=sender_cfg.id,
                            file_name=cand.file_name,
                            client_ref=parsed.client_ref,
                            proposal_id=digest_id,
                            state="digested",
                            updated_at=ts,
                        )
                        if digest_reopened:
                            reloaded_dig = store.load_proposal(digest_id)
                            if reloaded_dig is not None:
                                owners_dig = store.latest_slot_owners()
                                for orig_fname, orig_cref in reloaded_dig.files:
                                    if orig_fname != cand.file_name and _slot_belongs_to_proposal(
                                        owners_dig,
                                        sender=reloaded_dig.sender,
                                        file_name=orig_fname,
                                        proposal_id=reloaded_dig.proposal_id,
                                        client_ref=orig_cref,
                                    ):
                                        _write_status_file(
                                            cfg,
                                            sender_id=reloaded_dig.sender,
                                            file_name=orig_fname,
                                            client_ref=orig_cref,
                                            proposal_id=reloaded_dig.proposal_id,
                                            state="reopened",
                                            updated_at=ts,
                                        )
                        if cand.local_path is not None:
                            cand.local_path.unlink(missing_ok=True)
                        elif cand.tracked_rel_path and cand.tracked_blob_sha:
                            store.record_tracked_blob(
                                cand.tracked_rel_path, cand.tracked_blob_sha, at=ts
                            )
                    else:
                        receipt_index[rkey] = ReceiptRecord(
                            sender=rkey[0],
                            key_id=rkey[1],
                            file_name=cand.file_name,
                            client_ref=parsed.client_ref,
                            proposal_id=digest_id,
                            state="digested",
                            reason=None,
                            at=ts,
                            reopen=digest_reopened,
                        )
                    results.append(
                        {
                            "sender": sender_cfg.id,
                            "file": cand.file_name,
                            "action": "digested",
                            "state": "digested",
                            "proposal_id": digest_id,
                            "reopened": digest_reopened,
                            "reason": None,
                        }
                    )
                    continue

                # Accept as new proposal
                pid: str | None = None
                if not dry_run:
                    pid, acc_rec = store.create_proposal(
                        key=rkey,
                        proposal=parsed,
                        raw_bytes=raw_bytes or b"",
                        at=ts,
                        ymd=ymd,
                    )
                    receipt_index[rkey] = acc_rec
                    _write_status_file(
                        cfg,
                        sender_id=sender_cfg.id,
                        file_name=cand.file_name,
                        client_ref=parsed.client_ref,
                        proposal_id=pid,
                        state="open",
                        updated_at=ts,
                    )
                    if cand.local_path is not None:
                        cand.local_path.unlink(missing_ok=True)
                    elif cand.tracked_rel_path and cand.tracked_blob_sha:
                        store.record_tracked_blob(
                            cand.tracked_rel_path, cand.tracked_blob_sha, at=ts
                        )
                else:
                    sim_source_keys.setdefault((sender_cfg.id, parsed.repo), set()).update(
                        parsed.source_keys
                    )
                    receipt_index[rkey] = ReceiptRecord(
                        sender=rkey[0],
                        key_id=rkey[1],
                        file_name=cand.file_name,
                        client_ref=parsed.client_ref,
                        proposal_id=pid,
                        state="open",
                        reason=None,
                        at=ts,
                    )
                sim_daily_counts[sender_cfg.id] = today_count + 1
                results.append(
                    {
                        "sender": sender_cfg.id,
                        "file": cand.file_name,
                        "action": "accepted",
                        "state": "open",
                        "proposal_id": pid,
                        "summary_sha": parsed.summary_sha,
                        "reason": None,
                    }
                )
            except (OSError, ValueError) as exc:
                errors.append(
                    {
                        "sender": cand.sender_dir,
                        "file": cand.file_name,
                        "error": str(exc),
                    }
                )

        context_written: list[str] = []
        if not dry_run:
            _, reconcile_errors = _reconcile_committed_statuses(cfg, store, updated_at=ts)
            errors.extend(reconcile_errors)
            context_written = _write_context_files_if_changed(
                cfg, store, approved_specs, now=ref_now
            )

        return {
            "hub_id": cfg.effective_hub_id,
            "approval_branch": cfg.approval_branch,
            "approval_commit": cfg.approval_commit,
            "box_tracked": cfg.box_tracked,
            "dry_run": dry_run,
            "processed": results,
            "skipped": skipped,
            "errors": errors,
            "context_files_written": context_written,
            "exit_code": 1 if errors else 0,
        }

    if dry_run:
        with store.lock(blocking=True, shared=True) as locked:
            return _run_scan_body(store_locked=locked)
    with store.lock(blocking=True):
        return _run_scan_body(store_locked=True)


def check_proposal_file(
    file_path: Path,
    *,
    catalog_path: Path,
    sender_id: str | None = None,
    approval_branch: str = "main",
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Validate a single proposal file against §5.2 checks 1..8 without writing anything."""
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc

    resolved_file = file_path.resolve()
    if file_path.is_symlink() or not resolved_file.is_file():
        return {
            "ok": False,
            "file": str(file_path),
            "reason": "invalid_filename",
            "exit_code": 1,
        }
    if not is_valid_proposal_filename(resolved_file.name):
        return {
            "ok": False,
            "file": str(file_path),
            "reason": "invalid_filename",
            "exit_code": 1,
        }

    eff_sender_id = sender_id
    if not eff_sender_id:
        eff_sender_id = resolved_file.parent.name
    sender_cfg = cfg.sender(eff_sender_id)
    if sender_cfg is None:
        return {
            "ok": False,
            "file": str(file_path),
            "sender": eff_sender_id,
            "reason": "sender_not_allowed",
            "exit_code": 1,
        }

    if resolved_file.stat().st_size > MAX_PROPOSAL_BYTES:
        return {
            "ok": False,
            "file": str(file_path),
            "sender": sender_cfg.id,
            "reason": "too_large",
            "exit_code": 1,
        }

    raw_bytes = resolved_file.read_bytes()
    approved_specs = load_approved_specs_by_repo(cfg, workspace=workspace)
    # With a mirrored store (MVP-11 Step 3) the sender may not read the private state
    # store, so the pre-check stays within the sender's own rights: `duplicate_of`
    # references are verified by `garden proposal scan` on the receiving side.
    defer_duplicate_check = cfg.store_backend == "state_store"
    sender_existing_by_repo: dict[str, frozenset[str]] | None = None
    if not defer_duplicate_check:
        store = ProposalStore(cfg.store_path)
        with store.lock(blocking=True, shared=True) as locked:
            sender_existing_by_repo = (
                _existing_non_digest_ids_by_repo(store, sender_cfg.id) if locked else {}
            )
    res = check_proposal_bytes(
        raw_bytes,
        sender_id=sender_cfg.id,
        file_name=resolved_file.name,
        allowed_repos=sender_cfg.repos,
        approved_specs_by_repo=approved_specs,
        box_tracked=cfg.box_tracked,
        sender_public_sources_only=sender_cfg.public_sources_only,
        existing_proposal_ids_by_repo=sender_existing_by_repo,
        skip_duplicate_reference_check=defer_duplicate_check,
    )
    if not res.ok or res.proposal is None:
        return {
            "ok": False,
            "file": str(file_path),
            "sender": sender_cfg.id,
            "reason": res.reason,
            "exit_code": 1,
        }
    return {
        "ok": True,
        "file": str(file_path),
        "sender": sender_cfg.id,
        "repo": res.proposal.repo,
        "kind": res.proposal.kind,
        "title": res.proposal.title,
        "spec": res.proposal.spec,
        "criteria": list(res.proposal.criteria),
        "summary_sha": res.proposal.summary_sha,
        "reason": None,
        "deferred_checks": ["duplicate_of"] if defer_duplicate_check else [],
        "exit_code": 0,
    }


@_store_synced(False)
def list_proposals(
    catalog_path: Path,
    *,
    approval_branch: str = "main",
    state: str | None = None,
    sender: str | None = None,
    include_rejected_inputs: bool = False,
) -> dict[str, Any]:
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    store = ProposalStore(cfg.store_path)
    with store.lock(blocking=True, shared=True) as locked:
        if locked:
            snaps = store.list_proposals(sender=sender, state=state)
            rejected_inputs = (
                store.list_rejected_inputs(sender=sender) if include_rejected_inputs else None
            )
        else:
            snaps = []
            rejected_inputs = [] if include_rejected_inputs else None
    items = [
        {
            "proposal_id": s.proposal_id,
            "sender": s.sender,
            "repo": s.repo,
            "kind": s.kind,
            "title": s.title,
            "state": s.state,
            "pending_handoff": s.pending_handoff,
            "summary_sha": s.summary_sha,
            "signal_count": s.signal_count,
            "is_digest": s.is_digest,
            "received_at": s.received_at,
            "updated_at": s.updated_at,
        }
        for s in snaps
    ]
    out: dict[str, Any] = {
        "hub_id": cfg.effective_hub_id,
        "proposals": items,
        "exit_code": 0,
    }
    if rejected_inputs is not None:
        out["rejected_inputs"] = rejected_inputs
    return out


@_store_synced(True)  # records the `previewed` event
def show_proposal(
    catalog_path: Path,
    proposal_id: str,
    *,
    approval_branch: str = "main",
    include_private: bool = False,
) -> dict[str, Any]:
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)
    store = ProposalStore(cfg.store_path)
    with store.lock(blocking=True):
        try:
            snap = store.load_proposal(proposal_id, include_private=include_private)
        except ValueError as exc:
            raise IntakeOperationError(str(exc)) from exc
        if snap is None:
            raise IntakeOperationError(f"proposal not found: {proposal_id}")
        current_sha = compute_summary_sha(snap.transcribed_body)
        store.append_event(
            proposal_id,
            {
                "at": utc_now_iso(),
                "type": "previewed",
                "summary_sha": current_sha,
            },
        )
        related = store.find_cross_sender_related(snap)

    out: dict[str, Any] = {
        "proposal_id": snap.proposal_id,
        "sender": snap.sender,
        "repo": snap.repo,
        "kind": snap.kind,
        "title": snap.title,
        "spec": snap.spec,
        "criteria": list(snap.criteria),
        "state": snap.state,
        "pending_handoff": snap.pending_handoff,
        "summary_sha": current_sha,
        "transcribed_body": snap.transcribed_body,
        "signal_count": snap.signal_count,
        "reopen_count": snap.reopen_count,
        "related_proposals": [
            {
                "proposal_id": r.proposal_id,
                "sender": r.sender,
                "repo": r.repo,
                "state": r.state,
                "title": r.title,
            }
            for r in related
        ],
        "exit_code": 0,
    }
    if include_private:
        out["private_sections"] = [
            {"heading": h, "body": b} for h, b in snap.private_sections
        ]
    return out


def _resolve_decided_by(cp_root: Path) -> str:
    try:
        os_user = getpass.getuser()
    except Exception:
        os_user = os.environ.get("USER") or "unknown"
    git_email = try_git_output(cp_root, "config", "user.email") or ""
    return f"{os_user} <{git_email}>" if git_email else os_user


def _require_observe_only_investigate_flow(
    cfg: IntakeConfig,
    repo_id: str,
    *,
    workspace: Path | None = None,
    target_root: Path | None = None,
) -> None:
    defn, _, _, _ = _load_approved_definition_for_repo(
        cfg, repo_id, workspace=workspace, target_root=target_root
    )
    if defn is None or "investigate" not in defn.flows:
        raise IntakeOperationError(
            f"repo '{repo_id}' has no 'investigate' flow on approval branch '{cfg.approval_branch}'"
        )
    inv_flow = defn.flows["investigate"]
    eff_mode = (
        inv_flow.delegation.mode
        if inv_flow.delegation is not None
        else defn.delegation.mode
    )
    if eff_mode != "observe_only":
        raise IntakeOperationError(
            f"repo '{repo_id}' investigate flow delegation mode must be 'observe_only', got '{eff_mode}'"
        )


@_store_synced(True)
def adopt_proposal(
    catalog_path: Path,
    proposal_id: str,
    verb: str,
    *,
    summary_sha: str,
    approval_branch: str = "main",
    workspace: Path | None = None,
    handoff_adapter: HandoffAdapter | None = None,
) -> dict[str, Any]:
    """Adopt a proposal interactively per §7.1 (TTY required; no non-interactive override)."""
    if not sys.stdin.isatty():
        raise IntakeOperationError(
            "garden proposal adopt requires an interactive terminal (stdin must be a TTY)"
        )
    if verb not in VALID_ADOPT_VERBS:
        raise IntakeOperationError(
            f"invalid adopt verb {verb!r}; expected one of {', '.join(VALID_ADOPT_VERBS)}"
        )

    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)
    store = ProposalStore(cfg.store_path)
    ts = utc_now_iso()

    with store.lock(blocking=True):
        try:
            snap = store.load_proposal(proposal_id)
        except ValueError as exc:
            raise IntakeOperationError(str(exc)) from exc
        if snap is None:
            raise IntakeOperationError(f"proposal not found: {proposal_id}")

        current_sha = compute_summary_sha(snap.transcribed_body)
        if current_sha != summary_sha.strip():
            raise IntakeOperationError(
                f"summary_sha mismatch: expected {current_sha}, got {summary_sha!r} "
                f"(re-run `garden proposal show {proposal_id}` to inspect the current body)"
            )

        resuming_handoff = False
        repaired_status = False
        decision_id: str
        handoff_mode: str
        work_ref: str | None = None
        slot_owners = store.latest_slot_owners()

        # Step 0a: repair missing/stale status file for an already-completed adoption without appending another event
        latest = snap.latest_adoption
        if (
            snap.state == "adopted"
            and not snap.pending_handoff
            and latest is not None
            and latest.verb == verb
            and latest.summary_sha == current_sha
            and _needs_status_repair(cfg, snap, slot_owners)
        ):
            _sync_proposal_status_files(cfg, snap, slot_owners=slot_owners, updated_at=ts)
            return {
                "proposal_id": proposal_id,
                "decision_id": latest.decision_id,
                "verb": verb,
                "summary_sha": current_sha,
                "handoff": latest.handoff,
                "work_ref": latest.work_ref,
                "resumed": True,
                "repaired_status": True,
                "state": "adopted",
                "exit_code": 0,
            }

        # Step 0b: resume pending handoff without creating a new decision
        if snap.pending_handoff:
            assert latest is not None
            if latest.verb != verb or latest.summary_sha != current_sha:
                raise IntakeOperationError(
                    f"pending handoff for {proposal_id} has verb={latest.verb!r}, "
                    f"summary_sha={latest.summary_sha!r}; arguments must match to resume"
                )
            if verb == "investigate":
                _require_observe_only_investigate_flow(cfg, snap.repo, workspace=workspace)
            resuming_handoff = True
            decision_id = latest.decision_id
            handoff_mode = "required"
        else:
            # Step 1: state must be open or reopened
            if snap.state not in ("open", "reopened"):
                raise IntakeOperationError(
                    f"proposal {proposal_id} cannot be adopted from state '{snap.state}'"
                )
            # Step 3: fix requires spec and criteria
            if verb == "fix" and (not snap.spec or not snap.criteria):
                raise IntakeOperationError(
                    f"proposal {proposal_id}: verb 'fix' requires both spec and criteria"
                )
            # Step 4: investigate requires an observe_only investigate flow on approval branch
            if verb == "investigate":
                _require_observe_only_investigate_flow(cfg, snap.repo, workspace=workspace)

            handoff_mode = (
                "none"
                if (verb == "spec" or cfg.handoff.adapter == "none")
                else "required"
            )
            decision_id = f"D-{proposal_id}-{len(snap.adoptions) + 1}"
            store.append_event(
                proposal_id,
                {
                    "at": ts,
                    "type": "adopted",
                    "decision_id": decision_id,
                    "verb": verb,
                    "summary_sha": current_sha,
                    "decided_by": _resolve_decided_by(cfg.control_plane_root),
                    "handoff": handoff_mode,
                },
            )

        if handoff_mode == "required":
            eff_adapter = (
                handoff_adapter
                if handoff_adapter is not None
                else _default_handoff_adapter(cfg)
            )
            if eff_adapter is None:
                raise IntakeHandoffError(
                    f"handoff adapter '{cfg.handoff.adapter}' is not wired in this command; "
                    f"adoption '{decision_id}' was recorded and can be resumed once handoff is enabled"
                )
            try:
                existing_ref = eff_adapter.find_work(snap.repo, decision_id)
                if existing_ref is not None:
                    work_ref = existing_ref
                else:
                    if not cfg.hub_id:
                        raise IntakeConfigError(
                            "external handoff requires an explicit [hub].id (never write local_namespace to GitHub)"
                        )
                    handoff_flow: Literal["fix", "investigate"] = (
                        "fix" if verb == "fix" else "investigate"
                    )
                    origin = Origin(
                        hub=cfg.hub_id,
                        proposal=proposal_id,
                        decision=decision_id,
                        summary_sha=current_sha,
                        flow=handoff_flow,
                    )
                    # Transcribed body excluding leading `# <title>\n\n` line (§7.2)
                    body_without_title = snap.transcribed_body.split("\n\n", 1)[1]
                    work_ref = eff_adapter.create_work(
                        snap.repo, snap.title, body_without_title, origin, handoff_flow
                    )
            except Exception as exc:
                raise IntakeHandoffError(
                    f"handoff failed for {proposal_id} ({decision_id}): {exc}"
                ) from exc
            store.append_event(
                proposal_id,
                {
                    "at": utc_now_iso(),
                    "type": "handed_off",
                    "decision_id": decision_id,
                    "adapter": cfg.handoff.adapter,
                    "work_ref": work_ref,
                },
            )

        reloaded = store.load_proposal(proposal_id)
        assert reloaded is not None
        _sync_proposal_status_files(cfg, reloaded, slot_owners=slot_owners, updated_at=ts)

    return {
        "proposal_id": proposal_id,
        "decision_id": decision_id,
        "verb": verb,
        "summary_sha": current_sha,
        "handoff": handoff_mode,
        "work_ref": work_ref,
        "resumed": resuming_handoff,
        "repaired_status": repaired_status,
        "state": "adopted",
        "exit_code": 0,
    }


@_store_synced(True)
def reject_proposal(
    catalog_path: Path,
    proposal_id: str,
    reason: str,
    *,
    approval_branch: str = "main",
) -> dict[str, Any]:
    if reason not in VALID_REJECT_REASONS:
        raise IntakeOperationError(
            f"invalid reject reason {reason!r}; expected one of {', '.join(VALID_REJECT_REASONS)}"
        )
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)
    store = ProposalStore(cfg.store_path)
    ts = utc_now_iso()

    with store.lock(blocking=True):
        try:
            snap = store.load_proposal(proposal_id)
        except ValueError as exc:
            raise IntakeOperationError(str(exc)) from exc
        if snap is None:
            raise IntakeOperationError(f"proposal not found: {proposal_id}")
        slot_owners = store.latest_slot_owners()
        if (
            snap.state == "rejected"
            and snap.reason == reason
            and _needs_status_repair(cfg, snap, slot_owners)
        ):
            _sync_proposal_status_files(cfg, snap, slot_owners=slot_owners, updated_at=ts)
            return {
                "proposal_id": proposal_id,
                "state": "rejected",
                "reason": reason,
                "repaired_status": True,
                "exit_code": 0,
            }
        if snap.state not in ("open", "reopened"):
            raise IntakeOperationError(
                f"proposal {proposal_id} cannot be rejected from state '{snap.state}'"
            )
        store.append_event(
            proposal_id,
            {
                "at": ts,
                "type": "rejected",
                "reason": reason,
                "decided_by": _resolve_decided_by(cfg.control_plane_root),
            },
        )
        reloaded = store.load_proposal(proposal_id)
        assert reloaded is not None
        _sync_proposal_status_files(cfg, reloaded, slot_owners=slot_owners, updated_at=ts)

    return {
        "proposal_id": proposal_id,
        "state": "rejected",
        "reason": reason,
        "exit_code": 0,
    }


@_store_synced(True)
def resolve_proposal(
    catalog_path: Path,
    proposal_id: str,
    *,
    dropped: bool = False,
    links: tuple[str, ...] = (),
    approval_branch: str = "main",
) -> dict[str, Any]:
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)
    store = ProposalStore(cfg.store_path)
    ts = utc_now_iso()
    outcome = "dropped" if dropped else "completed"

    with store.lock(blocking=True):
        try:
            snap = store.load_proposal(proposal_id)
        except ValueError as exc:
            raise IntakeOperationError(str(exc)) from exc
        if snap is None:
            raise IntakeOperationError(f"proposal not found: {proposal_id}")
        slot_owners = store.latest_slot_owners()
        if (
            snap.state == "resolved"
            and snap.outcome == outcome
            and _needs_status_repair(cfg, snap, slot_owners)
        ):
            _sync_proposal_status_files(cfg, snap, slot_owners=slot_owners, updated_at=ts)
            return {
                "proposal_id": proposal_id,
                "state": "resolved",
                "outcome": outcome,
                "public_result": snap.public_result,
                "links": list(snap.links),
                "repaired_status": True,
                "exit_code": 0,
            }
        if snap.state != "adopted":
            raise IntakeOperationError(
                f"proposal {proposal_id} cannot be resolved from state '{snap.state}' (must be 'adopted')"
            )
        latest = snap.latest_adoption
        if not dropped:
            if snap.pending_handoff:
                raise IntakeOperationError(
                    f"proposal {proposal_id} has a pending required handoff; "
                    "resume `garden proposal adopt` to hand it off or pass `--dropped` to cancel it"
                )
            if latest is None or latest.verb != "spec":
                raise IntakeOperationError(
                    f"manual completion via `garden proposal resolve` is restricted to verb='spec' "
                    f"(got verb={latest.verb if latest else None!r}); pass `--dropped` to cancel manually"
                )
        verb = latest.verb if latest else None
        public_result = format_public_result(
            title=snap.title,
            verb=verb,
            outcome="dropped" if dropped else "completed",
        )
        store.append_event(
            proposal_id,
            {
                "at": ts,
                "type": "resolved",
                "outcome": outcome,
                "links": list(links),
                "public_result": public_result,
                "decided_by": _resolve_decided_by(cfg.control_plane_root),
            },
        )
        reloaded = store.load_proposal(proposal_id)
        assert reloaded is not None
        _sync_proposal_status_files(cfg, reloaded, slot_owners=slot_owners, updated_at=ts)

    return {
        "proposal_id": proposal_id,
        "state": "resolved",
        "outcome": outcome,
        "public_result": public_result,
        "links": list(links),
        "exit_code": 0,
    }


@_store_synced("dry_run")
def sync_intake(
    catalog_path: Path,
    *,
    approval_branch: str = "main",
    workspace: Path | None = None,
    dry_run: bool = False,
    handoff_adapter: HandoffAdapter | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Poll handed-off external work items for completion and recover missing `handed_off` events (§7.3)."""
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)

    eff_adapter = (
        handoff_adapter if handoff_adapter is not None else _default_handoff_adapter(cfg)
    )
    store = ProposalStore(cfg.store_path)
    ref_now = now or datetime.now(timezone.utc)
    ts = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    recovered_handoffs: list[dict[str, Any]] = []
    resolved_items: list[dict[str, Any]] = []
    still_open: list[dict[str, Any]] = []
    pending_handoff: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    context_updated: list[str] = []
    status_write_failed_ids: set[str] = set()

    with store.lock(blocking=True, shared=dry_run) as locked:
        if locked:
            adopted_snaps = store.list_proposals(state="adopted")
            slot_owners = store.latest_slot_owners()
            for snap in adopted_snaps:
                latest = snap.latest_adoption
                if latest is None or latest.handoff != "required":
                    continue
                work_ref = latest.work_ref

                if work_ref is None:
                    if eff_adapter is None:
                        pending_handoff.append(
                            {
                                "proposal_id": snap.proposal_id,
                                "decision_id": latest.decision_id,
                            }
                        )
                        continue
                    try:
                        found_ref = eff_adapter.find_work(snap.repo, latest.decision_id)
                    except Exception as exc:
                        errors.append(
                            {
                                "proposal_id": snap.proposal_id,
                                "decision_id": latest.decision_id,
                                "stage": "find_work",
                                "error": str(exc),
                            }
                        )
                        continue
                    if found_ref is None:
                        pending_handoff.append(
                            {
                                "proposal_id": snap.proposal_id,
                                "decision_id": latest.decision_id,
                            }
                        )
                        continue
                    work_ref = found_ref
                    if not dry_run:
                        try:
                            store.append_event(
                                snap.proposal_id,
                                {
                                    "at": ts,
                                    "type": "handed_off",
                                    "decision_id": latest.decision_id,
                                    "adapter": cfg.handoff.adapter,
                                    "work_ref": work_ref,
                                },
                            )
                        except (OSError, ValueError) as exc:
                            # Not committed: the next sync finds the Issue again and retries this step.
                            errors.append(
                                {
                                    "proposal_id": snap.proposal_id,
                                    "decision_id": latest.decision_id,
                                    "work_ref": work_ref,
                                    "stage": "record_handed_off",
                                    "error": str(exc),
                                }
                            )
                            continue
                    recovered_handoffs.append(
                        {
                            "proposal_id": snap.proposal_id,
                            "decision_id": latest.decision_id,
                            "work_ref": work_ref,
                        }
                    )

                if eff_adapter is None:
                    continue
                try:
                    ws = eff_adapter.work_state(work_ref, repo_id=snap.repo)
                except Exception as exc:
                    errors.append(
                        {
                            "proposal_id": snap.proposal_id,
                            "work_ref": work_ref,
                            "stage": "work_state",
                            "error": str(exc),
                        }
                    )
                    continue
                if ws.status == "open":
                    still_open.append(
                        {
                            "proposal_id": snap.proposal_id,
                            "work_ref": work_ref,
                        }
                    )
                    continue
                if ws.status not in ("completed", "dropped"):
                    errors.append(
                        {
                            "proposal_id": snap.proposal_id,
                            "work_ref": work_ref,
                            "stage": "work_state",
                            "error": f"unexpected work status: {ws.status!r}",
                        }
                    )
                    continue

                public_result = format_public_result(
                    title=snap.title,
                    verb=latest.verb,
                    outcome=ws.status,
                )
                if not dry_run:
                    try:
                        store.append_event(
                            snap.proposal_id,
                            {
                                "at": ts,
                                "type": "resolved",
                                "outcome": ws.status,
                                "links": list(ws.links),
                                "public_result": public_result,
                            },
                        )
                    except (OSError, ValueError) as exc:
                        # Not committed: the proposal stays adopted and the next sync polls it again.
                        errors.append(
                            {
                                "proposal_id": snap.proposal_id,
                                "work_ref": work_ref,
                                "stage": "record_resolved",
                                "error": str(exc),
                            }
                        )
                        continue
                    reloaded = store.load_proposal(snap.proposal_id)
                    if reloaded is not None:
                        try:
                            _sync_proposal_status_files(
                                cfg, reloaded, slot_owners=slot_owners, updated_at=ts
                            )
                        except (OSError, ValueError) as exc:
                            status_write_failed_ids.add(snap.proposal_id)
                            errors.append(
                                {
                                    "proposal_id": snap.proposal_id,
                                    "work_ref": work_ref,
                                    "stage": "status_write",
                                    "error": str(exc),
                                }
                            )
                resolved_items.append(
                    {
                        "proposal_id": snap.proposal_id,
                        "work_ref": work_ref,
                        "outcome": ws.status,
                        "public_result": public_result,
                        "links": list(ws.links),
                    }
                )

            if not dry_run:
                _, reconcile_errors = _reconcile_committed_statuses(
                    cfg,
                    store,
                    updated_at=ts,
                    exclude_proposal_ids=status_write_failed_ids,
                )
                for rerr in reconcile_errors:
                    errors.append(
                        {
                            "proposal_id": rerr.get("proposal_id"),
                            "stage": "status_reconcile",
                            "error": rerr.get("error"),
                        }
                    )
                approved_specs = load_approved_specs_by_repo(cfg, workspace=workspace)
                context_updated = _write_context_files_if_changed(
                    cfg, store, approved_specs, now=ref_now
                )

    return {
        "hub_id": cfg.effective_hub_id,
        "dry_run": dry_run,
        "recovered_handoffs": recovered_handoffs,
        "resolved": resolved_items,
        "still_open": still_open,
        "pending_handoff": pending_handoff,
        "context_updated": context_updated,
        "errors": errors,
        "exit_code": 1 if errors else 0,
    }


@_store_synced(False)
def verify_adoption(
    catalog_path: Path,
    *,
    expected_hub_id: str | None,
    origin: Origin,
    issue_title: str,
    issue_body_after_marker: str,
    work_ref: str,
    expected_repo_identity: str | None = None,
    approval_branch: str = "main",
    workspace: Path | None = None,
    target_root: Path | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify a bot-labeled proposal-origin Issue against the Control Plane's Proposal Store (§8 steps 3–6).

    Raises `IntakeConfigError` / `GitError` / `OSError` when `[intake]` config or
    Git-ignore safety cannot be verified (callers must fail closed and report an error).
    Returns `(ok, reason, verified_meta)` for policy checks.
    """
    try:
        cfg = read_intake_config(catalog_path, approval_branch=approval_branch)
    except (ValueError, GitError) as exc:
        raise IntakeConfigError(str(exc)) from exc
    _validate_intake_git_safety(cfg)

    # Step 3: explicit hub_id match (never accept local_namespace)
    if (
        not expected_hub_id
        or not cfg.hub_id
        or origin.hub != expected_hub_id
        or cfg.hub_id != expected_hub_id
    ):
        return False, "proposal_origin_hub_mismatch", None

    # Step 4: Proposal Store lookup & adoption verification
    store = ProposalStore(cfg.store_path)
    with store.lock(blocking=True, shared=True) as locked:
        if not locked:
            return False, "proposal_unknown", None
        try:
            snap = store.load_proposal(origin.proposal)
        except ValueError:
            return False, "proposal_unknown", None
        if snap is None:
            return False, "proposal_unknown", None

        latest = snap.latest_adoption
        if (
            snap.state != "adopted"
            or latest is None
            or latest.decision_id != origin.decision
        ):
            return False, "adoption_unknown", None

        if origin.flow not in ("fix", "investigate") or latest.verb != origin.flow:
            return False, "adoption_verb_mismatch", None

        if latest.summary_sha != origin.summary_sha:
            return False, "adoption_sha_mismatch", None

        if (
            latest.handoff != "required"
            or not latest.work_ref
            or latest.work_ref.strip().lower() != work_ref.strip().lower()
        ):
            return False, "work_ref_mismatch", None

        if expected_repo_identity is not None:
            repo_entry = cfg.repositories.get(snap.repo)
            raw_remote = (
                str(repo_entry.get("remote") or "").strip()
                if isinstance(repo_entry, dict)
                else ""
            )
            parsed_ident = parse_repo_identity(raw_remote) if raw_remote else None
            if parsed_ident is None or parsed_ident != expected_repo_identity.strip().lower():
                return False, "work_ref_mismatch", None

    # Step 5: Issue title + body after marker must reproduce summary_sha
    reconstructed = f"# {issue_title}\n\n{issue_body_after_marker}"
    if compute_summary_sha(reconstructed) != origin.summary_sha:
        return False, "work_body_changed", None

    # Step 6: investigate flow must be observe_only on the approval branch
    if origin.flow == "investigate":
        try:
            _require_observe_only_investigate_flow(
                cfg, snap.repo, workspace=workspace, target_root=target_root
            )
        except IntakeOperationError:
            return False, "investigate_flow_not_observe_only", None

    return (
        True,
        f"authorized:proposal({latest.decided_by})",
        {
            "proposal_id": snap.proposal_id,
            "decision_id": latest.decision_id,
            "repo": snap.repo,
            "flow": origin.flow,
            "decided_by": latest.decided_by,
            "summary_sha": origin.summary_sha,
        },
    )
