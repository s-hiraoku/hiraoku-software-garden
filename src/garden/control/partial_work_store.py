"""Keep unfinished Issue work next to the worker state store (`garden.core.partial_work`).

Each Issue has its own branch of the private `git_branch` state repository, so saving one
never conflicts with `state.json` or with another lane. Other backends turn the feature off.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile

from garden.control.hub import WorkerStateConfig
from garden.control.state_store import (
    GitBranchStateStore,
    StateStoreError,
    _git_state_env,
    ensure_state_store_private,
    open_state_store,
)
from garden.core.fs_utils import atomic_write_private_bytes, is_strict_int
from garden.core.partial_work import PartialWork, PartialWorkStore


PATCH_FILENAME = "work.patch"
META_FILENAME = "work.json"
_COMMIT_CONFIG = (
    "-c", "commit.gpgsign=false",
    "-c", "user.name=Software Garden",
    "-c", "user.email=garden@local.invalid",
)


class GitPartialWorkStore(GitBranchStateStore):
    """One branch holding a single commit. The Issue claim already keeps other writers away."""

    def __init__(self, repository: str, branch: str, *, ensure_private: Callable[[], None]) -> None:
        super().__init__(repository, branch)
        self._ref = f"refs/heads/{branch}"
        self._ensure_private = ensure_private

    @contextmanager
    def _scratch_repo(self) -> Iterator[tuple[Path, Callable[..., None], bool]]:
        """Yield an empty repository, a git runner for it, and whether the branch exists."""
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
                yield path, git, self._remote_branch_sha(cwd=path, env=env) is not None
        finally:
            if askpass_path is not None:
                askpass_path.unlink(missing_ok=True)

    def load(self) -> PartialWork | None:
        with self._scratch_repo() as (path, git, exists):
            if not exists:
                return None
            git("fetch", "-q", "--depth", "1", "--", self.remote_url, self._ref)
            git("checkout", "-q", "--detach", "FETCH_HEAD")
            try:
                meta = json.loads((path / META_FILENAME).read_bytes())
                reason, failures = meta["stop_reason"], meta["resumed_failures"]
                if not isinstance(reason, str) or not is_strict_int(failures):
                    raise ValueError("unexpected metadata")
                return PartialWork((path / PATCH_FILENAME).read_bytes(), reason, failures)
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise StateStoreError(f"unreadable partial work: {error}") from error

    def save(self, work: PartialWork) -> None:
        self._ensure_private()
        meta = {"stop_reason": work.stop_reason, "resumed_failures": work.resumed_failures}
        with self._scratch_repo() as (path, git, _):
            atomic_write_private_bytes(path / PATCH_FILENAME, work.patch)
            atomic_write_private_bytes(path / META_FILENAME, (json.dumps(meta) + "\n").encode("utf-8"))
            git("add", "--", PATCH_FILENAME, META_FILENAME)
            git(*_COMMIT_CONFIG, "commit", "-q", "-m", "chore(garden-state): keep unfinished work")
            # Only the latest changes matter, so the branch never grows a history.
            git("push", "-q", "--force", "--", self.remote_url, f"HEAD:{self._ref}")

    def clear(self) -> None:
        with self._scratch_repo() as (_, git, exists):
            if exists:
                git("push", "-q", "--", self.remote_url, f":{self._ref}")


def partial_work_opener(
    state_cfg: WorkerStateConfig, *, hub_id: str, base_dir: Path | None = None
) -> Callable[[str, int], PartialWorkStore] | None:
    """Return `open(repo_id, issue_number)`, or None when the backend cannot hold patches."""
    store = open_state_store(state_cfg, hub_id=hub_id, base_dir=base_dir)
    if not isinstance(store, GitBranchStateStore):
        return None
    return lambda repo_id, issue_number: GitPartialWorkStore(
        store.repository,
        f"partial-work/{hub_id}/{repo_id}/issue-{issue_number}",
        ensure_private=lambda: ensure_state_store_private(state_cfg, base_dir=base_dir),
    )
