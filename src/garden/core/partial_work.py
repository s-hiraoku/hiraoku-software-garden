"""Carry the unfinished changes of a stopped run over to the next run of the same Issue.

A run that does not end in SATISFIED loses its worktree, so its changes are kept as a patch.
The next run applies the patch to a fresh worktree of the current target commit, where the
guard and every required check see it as part of the agent's own changes.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Protocol

from garden.core.definition import DelegationConfig
from garden.core.git_utils import git_bytes, git_output
from garden.core.guard import verify_post_agent_guard


_SECRET_ENV_NAME_RE = re.compile(r"TOKEN|SECRET|PASSWORD|API_?KEY|PRIVATE_KEY|^GARDEN_HOOK_", re.I)
_SECRET_CONTENT_RE = re.compile(
    rb"\bgh[pousr]_[A-Za-z0-9]{36}|\bgithub_pat_[A-Za-z0-9_]{50}|\bsk-ant-[A-Za-z0-9_-]{24}"
    rb"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
)


class PartialWorkStore(Protocol):
    """Holds at most one patch for one Issue. Failures raise `RuntimeError` or `OSError`."""

    def load(self) -> bytes | None: ...
    def save(self, patch: bytes) -> None: ...
    def clear(self) -> None: ...


class PartialWorkRefused(Exception):
    """The changes leave the delegated paths or hold a secret, so they must not be kept."""


def _contains_secret(content: bytes) -> bool:
    return bool(_SECRET_CONTENT_RE.search(content)) or any(
        os.fsencode(value.strip()) in content
        for name, value in os.environ.items()
        if _SECRET_ENV_NAME_RE.search(name) and len(value.strip()) >= 8
    )


def capture_partial_patch(
    worktree: Path, target_commit: str, delegation: DelegationConfig
) -> bytes | None:
    """Return the worktree's changes since `target_commit` as a patch, or None without any."""
    guard = verify_post_agent_guard(worktree, target_commit, delegation)
    if not guard.ok:
        raise PartialWorkRefused("outside_delegation")
    if not guard.changed_files:
        return None
    # A fresh index holds the final files only, without what the agent staged and then reverted.
    with tempfile.TemporaryDirectory(prefix="garden-partial-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        git_output(worktree, "read-tree", target_commit, env=env)
        git_output(worktree, "add", "-A", "--", ".", env=env)
        tree = git_output(worktree, "write-tree", env=env)
    # From here on only this tree is read, so what is checked is what is saved.
    diff = ("--no-renames", "--ignore-submodules=none", target_commit, tree)
    raw = git_bytes(worktree, "diff-tree", "-r", "--raw", "-z", "--no-abbrev", *diff).split(b"\0")
    patch = git_bytes(
        worktree, "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff",
        "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", *diff,
    )
    contents = [patch]
    for header, path in zip(raw[:-1:2], raw[1::2], strict=True):
        if os.fsdecode(path) not in guard.changed_files:
            raise PartialWorkRefused("outside_delegation")
        old_mode, new_mode, old_oid, new_oid, _status = header[1:].decode("ascii").split()
        # The patch also carries removed content, and encodes binary files: search both blobs.
        for mode, oid in ((old_mode, old_oid), (new_mode, new_oid)):
            if mode not in ("000000", "160000"):  # an absent file or a submodule has no blob
                contents.append(git_bytes(worktree, "cat-file", "blob", oid))
    if any(map(_contains_secret, contents)):
        raise PartialWorkRefused("contains_secret")
    return patch or None


def resume_partial_work(
    store: PartialWorkStore, worktree: Path, target_commit: str, delegation: DelegationConfig
) -> tuple[str, ...]:
    """Apply the kept patch to a fresh worktree and return the changed paths.

    Returns () and leaves the worktree clean when there is no patch, or when it conflicts
    with the current target commit or no longer fits the delegated paths.
    """
    try:
        patch = store.load()
    except (RuntimeError, OSError):
        return ()
    if patch is None:
        return ()
    apply = ["git", "-C", str(worktree), "apply", "--3way", "--whitespace=nowarn", "-"]
    if subprocess.run(apply, input=patch, capture_output=True, check=False).returncode == 0:
        # The changes stay staged, so the guard and the reset below also see additions
        # that the target commit now ignores.
        guard = verify_post_agent_guard(worktree, target_commit, delegation)
        if guard.ok:
            return guard.changed_files
    git_output(worktree, "reset", "-q", "--hard", target_commit)
    git_output(worktree, "clean", "-fdq")
    return ()


def keep_partial_work(
    store: PartialWorkStore,
    worktree: Path,
    target_commit: str,
    delegation: DelegationConfig,
    *,
    resumed: bool,
    checks_failed: bool,
) -> str:
    """Save the worktree's changes and return the outcome; a failure never raises."""
    try:
        # Resumed work that still fails its checks is more likely broken than unfinished.
        patch = (
            None if resumed and checks_failed
            else capture_partial_patch(worktree, target_commit, delegation)
        )
        if patch is not None:
            store.save(patch)
            return "saved"
        if resumed:
            store.clear()
            return "discarded"
        return "none"
    except PartialWorkRefused:
        return "refused"  # what an earlier run saved is still sound and stays
    except (RuntimeError, OSError):
        return "failed"
