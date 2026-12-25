"""Mirror the Proposal Store into the private worker state store (MVP-11 Step 3).

When `[intake].store_backend = "state_store"`, the Proposal Store directory is not
trusted to survive between runs (disposable cloud runners). Every intake operation
then pulls the store from the `[worker.state]` store before it runs and, for write
operations, pushes it back with the state store's compare-and-swap.

Fail-closed rules (cloud-worker design §7.3):
- If the state store cannot be read, the operation raises `ProposalStoreSyncError`;
  callers treat that as "Proposal Store unavailable" and do not start proposal-origin work.
- A push never overwrites a bundle that someone else changed after our pull.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tempfile
import time
from typing import Any, Iterator
import uuid

from garden.core.fs_utils import atomic_write_private_bytes, ensure_no_symlink_subpath, is_finite_number
from garden.control.hub import PROPOSAL_STORE_PATH_OVERRIDE, IntakeConfig
from garden.control.proposal_store import ProposalStore
from garden.control.state_store import (
    PROPOSAL_STORE_STATE_KEY,
    StateSnapshot,
    StateStoreConflictError,
    StateStoreError,
    ensure_state_store_private,
    open_state_store,
)

BUNDLE_SCHEMA_VERSION = 1
# The local lock file is process coordination only; it is never mirrored.
_LOCAL_ONLY_NAMES = frozenset({"state.lock"})
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
_PUSH_ATTEMPTS = 3
# A write operation (scan, adopt with hand-off, ...) must finish within this time.
LEASE_TTL_SEC = 900


class ProposalStoreSyncError(RuntimeError):
    """The mirrored Proposal Store could not be read or saved."""


def empty_bundle() -> dict[str, Any]:
    return {"schema_version": BUNDLE_SCHEMA_VERSION, "files": {}}


def _validate_rel(rel: str) -> str:
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
        raise ProposalStoreSyncError(f"invalid Proposal Store bundle path: {rel!r}")
    pure = PurePosixPath(rel)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise ProposalStoreSyncError(f"invalid Proposal Store bundle path: {rel!r}")
    if pure.parts[0] in _LOCAL_ONLY_NAMES:
        raise ProposalStoreSyncError(f"reserved Proposal Store bundle path: {rel!r}")
    return pure.as_posix()


def parse_bundle(raw: Any) -> dict[str, bytes]:
    """Validate a bundle from the state store and return `{relative_path: bytes}`."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or raw.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise ProposalStoreSyncError("unsupported Proposal Store bundle in state store")
    files = raw.get("files")
    if not isinstance(files, dict):
        raise ProposalStoreSyncError("Proposal Store bundle 'files' must be an object")
    out: dict[str, bytes] = {}
    total = 0
    for rel, encoded in files.items():
        clean = _validate_rel(rel)
        if not isinstance(encoded, str):
            raise ProposalStoreSyncError(f"Proposal Store bundle entry {rel!r} must be base64 text")
        try:
            data = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError) as exc:
            raise ProposalStoreSyncError(f"Proposal Store bundle entry {rel!r} is not base64") from exc
        total += len(data)
        if total > MAX_BUNDLE_BYTES:
            raise ProposalStoreSyncError("Proposal Store bundle exceeds the size limit")
        out[clean] = data
    return out


def pack_store_dir(root: Path) -> dict[str, bytes]:
    """Read every regular file under `root` (except local-only files). Symlinks are refused."""
    out: dict[str, bytes] = {}
    if root.is_symlink():
        raise ProposalStoreSyncError(f"refusing symlink Proposal Store root: {root}")
    if not root.is_dir():
        return out
    total = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ProposalStoreSyncError(f"refusing symlink inside Proposal Store: {rel}")
        if path.is_dir():
            continue
        if PurePosixPath(rel).parts[0] in _LOCAL_ONLY_NAMES:
            continue
        if not path.is_file():
            raise ProposalStoreSyncError(f"non-regular file inside Proposal Store: {rel}")
        data = path.read_bytes()
        total += len(data)
        if total > MAX_BUNDLE_BYTES:
            raise ProposalStoreSyncError("Proposal Store exceeds the size limit for the state store")
        out[rel] = data
    return out


def encode_bundle(files: dict[str, bytes]) -> dict[str, Any]:
    return {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "files": {
            rel: base64.b64encode(files[rel]).decode("ascii") for rel in sorted(files)
        },
    }


def files_digest(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(json.dumps(rel).encode("utf-8"))
        h.update(hashlib.sha256(files[rel]).digest())
    return h.hexdigest()


def materialize(root: Path, files: dict[str, bytes]) -> None:
    """Make `root` hold exactly `files` (local-only files such as the lock are kept)."""
    if root.is_symlink():
        raise ProposalStoreSyncError(f"refusing symlink Proposal Store root: {root}")
    root.mkdir(parents=True, exist_ok=True)
    # Hold the store's own writer lock (this also creates `state.lock`, which readers
    # need before they treat the store as present).
    with ProposalStore(root).lock(blocking=True):
        _replace_contents(root, files)


def _replace_contents(root: Path, files: dict[str, bytes]) -> None:
    for child in list(root.iterdir()):
        if child.name in _LOCAL_ONLY_NAMES:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for rel, data in files.items():
        try:
            target = ensure_no_symlink_subpath(root, rel)
        except ValueError as exc:
            raise ProposalStoreSyncError(str(exc)) from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private_bytes(target, data)


def _open_store(cfg: IntakeConfig):
    if cfg.store_state is None:
        raise ProposalStoreSyncError(
            "[intake].store_backend='state_store' requires [worker.state]"
        )
    return open_state_store(
        cfg.store_state,
        hub_id=cfg.hub_id,
        base_dir=cfg.control_plane_root,
    )


def _read(store: Any) -> StateSnapshot:
    try:
        return store.read()
    except StateStoreError as exc:
        raise ProposalStoreSyncError(f"state store unreadable: {exc}") from exc


def _section(snapshot: StateSnapshot) -> dict[str, Any]:
    raw = snapshot.data.get(PROPOSAL_STORE_STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _lease_of(section: dict[str, Any]) -> dict[str, Any] | None:
    lease = section.get("lease")
    return lease if isinstance(lease, dict) else None


def _write_section(store: Any, snapshot: StateSnapshot, section: dict[str, Any]) -> StateSnapshot:
    data = dict(snapshot.data)
    data[PROPOSAL_STORE_STATE_KEY] = section
    try:
        version = store.write(data, expected_version=snapshot.version)
    except StateStoreConflictError:
        raise
    except StateStoreError as exc:
        raise ProposalStoreSyncError(f"state store write failed: {exc}") from exc
    return StateSnapshot(data=data, version=version)


def _ensure_private(cfg: IntakeConfig) -> None:
    assert cfg.store_state is not None
    try:
        ensure_state_store_private(cfg.store_state, base_dir=cfg.control_plane_root)
    except StateStoreError as exc:
        raise ProposalStoreSyncError(str(exc)) from exc


def _acquire_lease(store: Any, *, now: float) -> tuple[StateSnapshot, str]:
    """Take the Proposal Store write lease with a compare-and-swap write.

    Only one write operation may hold the lease, so a second writer fails before it
    changes anything (inbox files, status files, Issues). An expired lease (crashed
    holder) can be taken over.
    """
    lease_id = uuid.uuid4().hex
    for _ in range(_PUSH_ATTEMPTS):
        snapshot = _read(store)
        section = _section(snapshot)
        lease = _lease_of(section)
        if lease is not None and is_finite_number(lease.get("expires_at")) and float(lease["expires_at"]) > now:
            raise ProposalStoreSyncError(
                "another Proposal Store write operation is in progress "
                f"(lease held until {datetime.fromtimestamp(float(lease['expires_at']), timezone.utc).isoformat()}); run it again later"
            )
        if "schema_version" not in section:
            section.update(encode_bundle(parse_bundle(None)))
        section["lease"] = {"id": lease_id, "expires_at": now + LEASE_TTL_SEC}
        try:
            return _write_section(store, snapshot, section), lease_id
        except StateStoreConflictError:
            continue
    raise ProposalStoreSyncError("state store kept changing; could not take the Proposal Store lease")


def _commit_and_release(
    store: Any, snapshot: StateSnapshot, lease_id: str, files: dict[str, bytes] | None
) -> None:
    current = snapshot
    for _ in range(_PUSH_ATTEMPTS):
        section = _section(current)
        lease = _lease_of(section)
        if lease is None or lease.get("id") != lease_id:
            raise ProposalStoreSyncError(
                "the Proposal Store lease expired and was taken by another operation; "
                "this operation's changes were not saved"
            )
        if files is None:
            new_section = {k: v for k, v in section.items() if k != "lease"}
        else:
            new_section = encode_bundle(files)
        try:
            _write_section(store, current, new_section)
            return
        except StateStoreConflictError:
            # Other worker state (ledger etc.) moved; the lease check above protects the bundle.
            current = _read(store)
    raise ProposalStoreSyncError("state store kept changing; Proposal Store was not saved")


@contextmanager
def synced_proposal_store(cfg: IntakeConfig, *, write: bool, now: float | None = None) -> Iterator[None]:
    """Run an intake operation on a scratch copy of the mirrored Proposal Store.

    No-op for `store_backend = "local"`. For `state_store`, the operation sees the
    bundle in a fresh private directory (never the configured local store, which stays
    untouched as e.g. a migration source). Writes first take the store's lease, so they
    are serialized, and commit the bundle back when the operation ends. If the commit
    fails, the scratch copy is kept and its path is reported for recovery.
    """
    if cfg.store_backend != "state_store":
        yield
        return
    store = _open_store(cfg)
    lease_id: str | None = None
    if write:
        _ensure_private(cfg)
        snapshot, lease_id = _acquire_lease(store, now=time.time() if now is None else now)
    else:
        snapshot = _read(store)
    scratch: Path | None = None
    token = None
    materialized = False
    try:
        files = parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY))
        scratch = Path(tempfile.mkdtemp(prefix="garden-proposals-"))
        token = PROPOSAL_STORE_PATH_OVERRIDE.set(scratch)
        materialize(scratch, files)
        materialized = True
        yield
    finally:
        if token is not None:
            PROPOSAL_STORE_PATH_OVERRIDE.reset(token)
        try:
            if lease_id is not None:
                # Never overwrite the remote bundle with a partially materialized scratch dir
                # if parse_bundle/materialize aborted before yielding (H8): pass None to release
                # only the lease while preserving the existing remote bundle verbatim.
                payload = (
                    pack_store_dir(scratch)
                    if materialized and scratch is not None
                    else None
                )
                _commit_and_release(store, snapshot, lease_id, payload)
        except ProposalStoreSyncError as exc:
            kept = f"; the unsaved Proposal Store is kept at {scratch}" if scratch is not None else ""
            raise ProposalStoreSyncError(f"{exc}{kept}") from exc
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def migrate_local_store(cfg: IntakeConfig, *, dry_run: bool = False, now: float | None = None) -> dict[str, Any]:
    """Upload the local Proposal Store (`[intake].store`) into an empty state store bundle once."""
    if cfg.store_backend != "state_store":
        raise ProposalStoreSyncError("[intake].store_backend is not 'state_store'")
    store = _open_store(cfg)
    snapshot = _read(store)
    remote_files = parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY))
    local_files = pack_store_dir(cfg.control_plane_root / cfg.store)
    result = {
        "local_files": len(local_files),
        "remote_files": len(remote_files),
        "pushed": False,
        "dry_run": dry_run,
    }
    if remote_files and files_digest(remote_files) != files_digest(local_files):
        raise ProposalStoreSyncError(
            "the state store already holds a different Proposal Store; refusing to overwrite it"
        )
    if dry_run or not local_files or files_digest(remote_files) == files_digest(local_files):
        return result
    _ensure_private(cfg)
    snapshot, lease_id = _acquire_lease(store, now=time.time() if now is None else now)
    if parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY)) != remote_files:
        _commit_and_release(store, snapshot, lease_id, parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY)))
        raise ProposalStoreSyncError("the Proposal Store changed during migration; run it again")
    _commit_and_release(store, snapshot, lease_id, local_files)
    result["pushed"] = True
    return result
