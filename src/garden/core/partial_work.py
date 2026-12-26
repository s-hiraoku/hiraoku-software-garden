"""Carry the unfinished changes of a stopped run over to the next run of the same Issue.

A run that does not end in SATISFIED loses its worktree, so its changes are taken as a
patch just before that. The next run applies the patch to a fresh worktree of the current
target commit, where the guard and every required check see it as part of the agent's own
changes. Where patches are kept is up to the `PartialWorkStore` the caller supplies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
import tempfile
from typing import Protocol

from garden.core.definition import DelegationConfig
from garden.core.fs_utils import atomic_write_private_bytes
from garden.core.git_utils import GitError, git_bytes, git_output, git_run
from garden.core.guard import verify_post_agent_guard


MAX_PARTIAL_PATCH_BYTES = 5 * 1024 * 1024
# After this many resumed runs in a row that did not finish, the next one starts over.
MAX_RESUMED_FAILURES = 2

_MIN_SECRET_VALUE_CHARS = 8
_SECRET_ENV_NAME_RE = re.compile(r"TOKEN|SECRET|PASSWORD|API_?KEY|PRIVATE_KEY|^GARDEN_HOOK_", re.I)
_SECRET_CONTENT_RE = re.compile(
    rb"\bgh[pousr]_[A-Za-z0-9]{36}"
    rb"|\bgithub_pat_[A-Za-z0-9_]{50}"
    rb"|\bsk-ant-[A-Za-z0-9_-]{24}"
    rb"|\bAKIA[0-9A-Z]{16}\b"
    rb"|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
)


@dataclass(frozen=True)
class PartialWork:
    patch: bytes
    stop_reason: str
    resumed_failures: int = 0


class PartialWorkStore(Protocol):
    """Holds at most one `PartialWork` for one Issue. Failures raise `RuntimeError` or `OSError`."""

    def load(self) -> PartialWork | None: ...

    def save(self, work: PartialWork) -> None: ...

    def clear(self) -> None: ...


class PartialWorkRefused(Exception):
    """The changes must not be kept; the message is a short reason code."""


def _patch_blobs(
    worktree: Path, target_commit: str, tree: str, allowed_paths: tuple[str, ...]
) -> set[str]:
    """Identify the preimage and postimage blobs of the exact tree diff being saved."""
    entries = git_bytes(
        worktree, "diff-tree", "-r", "--raw", "--no-commit-id", "-z", "--no-abbrev",
        "--no-renames", "--ignore-submodules=none", target_commit, tree,
    ).split(b"\0")[:-1]
    allowed = {os.fsencode(path) for path in allowed_paths}
    blobs: set[str] = set()
    for header, path in zip(entries[::2], entries[1::2], strict=True):
        if path not in allowed:
            raise PartialWorkRefused("outside_delegation")
        old_mode, new_mode, old_oid, new_oid, _status = header[1:].split()
        for mode, oid in ((old_mode, old_oid), (new_mode, new_oid)):
            # Absent entries and submodule commits have no blob in this repository.
            if mode not in (b"000000", b"160000"):
                blobs.add(oid.decode("ascii"))
    return blobs


def _reject_secrets(
    worktree: Path, patch: bytes, blobs: set[str], environ: Mapping[str, str]
) -> None:
    values = [
        value.strip().encode("utf-8", errors="surrogateescape")
        for name, value in environ.items()
        if _SECRET_ENV_NAME_RE.search(name) and len(value.strip()) >= _MIN_SECRET_VALUE_CHARS
    ]

    def contains_secret(content: bytes) -> bool:
        return bool(_SECRET_CONTENT_RE.search(content)) or any(value in content for value in values)

    # Binary patches encode the content. Scan both Git blobs, as well as the patch headers.
    if contains_secret(patch) or any(
        contains_secret(git_bytes(worktree, "cat-file", "blob", oid)) for oid in sorted(blobs)
    ):
        raise PartialWorkRefused("contains_secret")


def capture_partial_patch(
    worktree: Path,
    target_commit: str,
    delegation: DelegationConfig,
    *,
    environ: Mapping[str, str] | None = None,
) -> bytes | None:
    """Return the worktree's changes since `target_commit` as a patch, or None without any.

    Raises `PartialWorkRefused` when they leave the delegated paths, hold a secret, or are too large.
    """
    guard = verify_post_agent_guard(worktree, target_commit, delegation)
    if not guard.ok:
        raise PartialWorkRefused("outside_delegation")
    if not guard.changed_files:
        return None
    # Capture the final files without inheriting stale entries or altering the real index.
    with tempfile.TemporaryDirectory(prefix="garden-partial-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        git_output(worktree, "read-tree", target_commit, env=env)
        git_output(worktree, "add", "-A", "--", ".", env=env)
        tree = git_output(worktree, "write-tree", env=env)
    # The saved patch and its checks use the same immutable Git tree.
    blobs = _patch_blobs(worktree, target_commit, tree, guard.changed_files)
    patch = git_bytes(
        worktree,
        "diff",
        "--binary",
        "--full-index",
        "--no-renames",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        target_commit,
        tree,
    )
    if len(patch) > MAX_PARTIAL_PATCH_BYTES:
        raise PartialWorkRefused("too_large")
    _reject_secrets(worktree, patch, blobs, os.environ if environ is None else environ)
    return patch or None


def apply_partial_patch(
    worktree: Path,
    target_commit: str,
    delegation: DelegationConfig,
    patch: bytes,
    *,
    patch_file: Path,
) -> tuple[str, ...]:
    """Apply `patch` to a fresh worktree and return the changed paths.

    Returns () and leaves the worktree clean when the patch conflicts with the current
    target commit or no longer fits the delegated paths.
    """
    atomic_write_private_bytes(patch_file, patch)
    try:
        applied = git_run(
            worktree, "apply", "--3way", "--whitespace=nowarn", str(patch_file.resolve())
        )
    finally:
        patch_file.unlink()
    if applied.returncode == 0:
        # Keep the index populated so even additions now ignored by Git are
        # visible to the guard and removed by a hard reset if rejected.
        guard = verify_post_agent_guard(worktree, target_commit, delegation)
        if guard.ok:
            return guard.changed_files
    git_output(worktree, "reset", "-q", "--hard", target_commit)
    git_output(worktree, "clean", "-fdq")
    if git_output(worktree, "status", "--porcelain"):
        raise GitError("failed to clean the worktree after a saved patch did not apply")
    return ()
