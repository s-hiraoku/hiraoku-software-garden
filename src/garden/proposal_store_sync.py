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
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
from typing import Any, Iterator

from garden.fs_utils import atomic_write_private_bytes, ensure_no_symlink_subpath
from garden.hub import IntakeConfig
from garden.proposal_store import ProposalStore
from garden.state_store import (
    PROPOSAL_STORE_STATE_KEY,
    StateSnapshot,
    StateStoreConflictError,
    StateStoreError,
    open_state_store,
)

BUNDLE_SCHEMA_VERSION = 1
# The local lock file is process coordination only; it is never mirrored.
_LOCAL_ONLY_NAMES = frozenset({"state.lock"})
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
_PUSH_ATTEMPTS = 3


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


def _push(store: Any, snapshot: StateSnapshot, pulled_digest: str, files: dict[str, bytes]) -> None:
    bundle = encode_bundle(files)
    current = snapshot
    for _ in range(_PUSH_ATTEMPTS):
        data = dict(current.data)
        data[PROPOSAL_STORE_STATE_KEY] = bundle
        try:
            store.write(data, expected_version=current.version)
            return
        except StateStoreConflictError:
            current = _read(store)
            remote_files = parse_bundle(current.data.get(PROPOSAL_STORE_STATE_KEY))
            if files_digest(remote_files) != pulled_digest:
                raise ProposalStoreSyncError(
                    "the Proposal Store in the state store changed during this operation; "
                    "this operation's changes were not saved — run it again"
                ) from None
            # Only other worker state (ledger etc.) moved: retry on the fresh version.
        except StateStoreError as exc:
            raise ProposalStoreSyncError(f"state store write failed: {exc}") from exc
    raise ProposalStoreSyncError("state store kept changing; Proposal Store was not saved — run it again")


@contextmanager
def synced_proposal_store(cfg: IntakeConfig, *, write: bool) -> Iterator[None]:
    """Pull the mirrored Proposal Store into `cfg.store_path`; push it back after writes.

    No-op for `store_backend = "local"`.
    """
    if cfg.store_backend != "state_store":
        yield
        return
    store = _open_store(cfg)
    snapshot = _read(store)
    files = parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY))
    pulled_digest = files_digest(files)
    materialize(cfg.store_path, files)
    try:
        yield
    finally:
        if write:
            local_files = pack_store_dir(cfg.store_path)
            if files_digest(local_files) != pulled_digest:
                _push(store, snapshot, pulled_digest, local_files)


def migrate_local_store(cfg: IntakeConfig, *, dry_run: bool = False) -> dict[str, Any]:
    """Upload an existing local Proposal Store into an empty state store bundle (one-time move)."""
    if cfg.store_backend != "state_store":
        raise ProposalStoreSyncError("[intake].store_backend is not 'state_store'")
    store = _open_store(cfg)
    snapshot = _read(store)
    remote_files = parse_bundle(snapshot.data.get(PROPOSAL_STORE_STATE_KEY))
    local_files = pack_store_dir(cfg.store_path)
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
    _push(store, snapshot, files_digest(remote_files), local_files)
    result["pushed"] = True
    return result
