"""Keep unfinished Issue work (`garden.core.partial_work`) in the private state repository.

Each Issue has its own branch, so saving one never conflicts with `state.json` or another lane.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
import tempfile

from garden.control.state_store import GitBranchStateStore, StateStoreError, _git_state_env
from garden.core.fs_utils import atomic_write_private_bytes


_PATCH_FILENAME = "work.patch"


class GitPartialWorkStore(GitBranchStateStore):
    """One branch holding a single commit. The Issue claim already keeps other writers away."""

    def __init__(self, repository: str, branch: str, *, ensure_private: Callable[[], None]) -> None:
        super().__init__(repository, branch)
        self._ref = f"refs/heads/{branch}"
        self._ensure_private = ensure_private

    @contextmanager
    def _scratch_repo(self) -> Iterator[tuple[Path, Callable[..., None], bool]]:
        """Yield the patch path in an empty repository, its git runner, and if the branch exists."""
        env, askpass_path = _git_state_env()
        try:
            with tempfile.TemporaryDirectory(prefix="garden-partial-work-") as tmp:
                path = Path(tmp)

                def git(*args: str) -> None:
                    proc = self._run_git(list(args), cwd=path, env=env, timeout=60)
                    if proc.returncode != 0:
                        raise StateStoreError(f"partial work: git failed: {proc.stderr.strip()}")

                git("init", "-q")
                git("config", "core.symlinks", "false")
                git("config", "core.autocrlf", "false")
                exists = self._remote_branch_sha(cwd=path, env=env) is not None
                yield path / _PATCH_FILENAME, git, exists
        finally:
            if askpass_path is not None:
                askpass_path.unlink(missing_ok=True)

    def load(self) -> bytes | None:
        with self._scratch_repo() as (patch_path, git, exists):
            if not exists:
                return None
            git("fetch", "-q", "--depth", "1", "--", self.remote_url, self._ref)
            git("checkout", "-q", "--detach", "FETCH_HEAD")
            return patch_path.read_bytes()

    def save(self, patch: bytes) -> None:
        self._ensure_private()
        with self._scratch_repo() as (patch_path, git, _):
            atomic_write_private_bytes(patch_path, patch)
            git("add", "--", _PATCH_FILENAME)
            git(
                "-c", "commit.gpgsign=false", "-c", "user.name=Software Garden",
                "-c", "user.email=garden@local.invalid",
                "commit", "-q", "-m", "chore(garden-state): keep unfinished work",
            )
            # Only the latest changes matter, so the branch never grows a history.
            git("push", "-q", "--force", "--", self.remote_url, f"HEAD:{self._ref}")

    def clear(self) -> None:
        with self._scratch_repo() as (_, git, exists):
            if exists:
                git("push", "-q", "--", self.remote_url, f":{self._ref}")
