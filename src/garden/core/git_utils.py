"""Subprocess helpers for querying Git repositories deterministically."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import subprocess


class GitError(RuntimeError):
    """Raised when a Git command fails."""


def is_valid_git_ref_name(name: str) -> bool:
    """Validate a Git branch/tag/ref name against `git check-ref-format` rules without spawning git."""
    if not isinstance(name, str) or not name:
        return False
    if name.startswith("-") or name.startswith("/") or name.endswith("/"):
        return False
    if name in ("@", ".") or name.endswith(".") or name.endswith(".lock"):
        return False
    if ".." in name or "@{" in name or "//" in name:
        return False
    forbidden_chars = set(" ~^:?*[]\\")
    if any(ch in forbidden_chars or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    for component in name.split("/"):
        if not component or component.startswith(".") or component.endswith(".lock"):
            return False
    return True


def git_run(
    path: Path, *args: str, text: bool = True, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=text,
        check=False,
        env=env,
    )


def git_output(path: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    result = git_run(path, *args, text=True, env=env)
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def git_bytes(path: Path, *args: str) -> bytes:
    result = git_run(path, *args, text=False)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(stderr or f"git {' '.join(args)} failed")
    return result.stdout


def try_git_output(path: Path, *args: str) -> str | None:
    result = git_run(path, *args, text=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def repo_root(path: Path) -> Path:
    return Path(git_output(path, "rev-parse", "--show-toplevel")).resolve()


def head_commit(path: Path) -> str:
    return git_output(path, "rev-parse", "HEAD")


def is_dirty(path: Path) -> bool:
    return bool(git_output(path, "status", "--porcelain", "--untracked-files=normal"))


def list_remotes(path: Path) -> dict[str, str]:
    names = git_output(path, "remote").splitlines()
    remotes: dict[str, str] = {}
    for name in names:
        if not name:
            continue
        url = try_git_output(path, "remote", "get-url", "--", name)
        if url is not None:
            remotes[name] = url
    return remotes


def resolve_branch_commit(
    path: Path, branch: str, *, prefer_remote: bool = False
) -> tuple[str, str]:
    """Resolve an approval branch name strictly to refs/heads/<branch> or refs/remotes/origin/<branch>.

    When `prefer_remote=True`, resolves strictly to `refs/remotes/origin/<branch>`
    so a stale local branch cannot override a freshly fetched remote approval branch.
    """
    if (
        not branch
        or branch == "HEAD"
        or branch.startswith("refs/")
        or ".." in branch
        or any(ch.isspace() for ch in branch)
    ):
        raise GitError(f"invalid approval branch name '{branch}'")
    candidates = (
        [f"refs/remotes/origin/{branch}"]
        if prefer_remote
        else [
            f"refs/heads/{branch}",
            f"refs/remotes/origin/{branch}",
        ]
    )
    for candidate in candidates:
        sha = try_git_output(path, "rev-parse", "--verify", f"{candidate}^{{commit}}")
        if sha:
            return candidate, sha
    raise GitError(f"approval branch '{branch}' could not be resolved")


def blob_sha_at(path: Path, rev: str, rel_path: str) -> str | None:
    return try_git_output(path, "rev-parse", "--verify", f"{rev}:{rel_path}")


def read_file_at(path: Path, rev: str, rel_path: str) -> bytes | None:
    result = git_run(path, "show", f"{rev}:{rel_path}", text=False)
    if result.returncode != 0:
        return None
    return result.stdout
