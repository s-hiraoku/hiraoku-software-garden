#!/usr/bin/env python3
"""Fail when a v* release tag does not match garden.__version__.

The canonical version is the ``__version__`` literal in
``src/garden/__init__.py``. Tag ``vX.Y.Z`` must equal ``X.Y.Z``.

On a GitHub Actions tag push this reads the checked-out tree and
``GITHUB_REF_NAME``. To evaluate an existing tag without moving it:

    python3 scripts/check_version_tag.py --rev v0.2.0
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_RELPATH = "src/garden/__init__.py"


class VersionTagError(Exception):
    """The tag and ``__version__`` cannot be compared."""


def version_from_source(text: str, *, origin: str) -> str:
    """Return the last ``__version__`` string literal assigned in ``text``."""
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise VersionTagError(f"{origin}: cannot parse Python source ({exc})") from exc
    found: str | None = None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != "__version__":
                continue
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, SyntaxError) as exc:
                raise VersionTagError(
                    f"{origin}: __version__ must be a string literal ({exc})"
                ) from exc
            if not isinstance(value, str) or not value:
                raise VersionTagError(f"{origin}: __version__ must be a non-empty string")
            found = value
    if found is None:
        raise VersionTagError(f"{origin}: __version__ assignment not found")
    return found


def version_from_tag(tag: str) -> str:
    if not tag.startswith("v") or tag == "v":
        raise VersionTagError(
            f"release tag must be v<version> (for example v0.1.0), got {tag!r}"
        )
    return tag[1:]


def read_worktree_version() -> str:
    path = REPO_ROOT / VERSION_RELPATH
    if not path.is_file():
        raise VersionTagError(f"missing {path}")
    return version_from_source(path.read_text(encoding="utf-8"), origin=str(path))


def read_rev_version(rev: str) -> tuple[str, str]:
    """Return ``(commit, __version__)`` for ``rev`` without checking it out."""
    show = subprocess.run(
        ["git", "show", f"{rev}:{VERSION_RELPATH}"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if show.returncode != 0:
        detail = (show.stderr or show.stdout).strip()
        raise VersionTagError(f"cannot read {VERSION_RELPATH} at {rev}: {detail}")
    parsed = subprocess.run(
        ["git", "rev-parse", "--verify", f"{rev}^{{commit}}"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    commit = parsed.stdout.strip() if parsed.returncode == 0 else rev
    version = version_from_source(show.stdout, origin=f"{rev}:{VERSION_RELPATH}")
    return commit, version


def mismatch_message(tag: str, version: str) -> str | None:
    """Return an error when ``tag`` does not name ``version``, else None."""
    expected = version_from_tag(tag)
    if expected == version:
        return None
    return (
        f"tag {tag} does not match __version__ {version!r} "
        f"(tag requires {expected!r}; this tree would be tagged v{version})"
    )


def _print_result(
    tag: str, version: str, *, commit: str | None, error: str | None
) -> None:
    print("check_version_tag: OK" if error is None else "check_version_tag: FAIL")
    print(f"  tag: {tag}")
    if commit:
        print(f"  commit: {commit}")
    print(f"  __version__: {version}")
    if error:
        print(f"  {error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rev",
        help=(
            "Tag to evaluate against the tree it already points at "
            "(for example v0.2.0). Does not check out or move the tag."
        ),
    )
    parser.add_argument(
        "--tag",
        help="Compare this tag name to __version__ in the working tree.",
    )
    args = parser.parse_args(argv)
    if args.rev and args.tag:
        print("pass only one of --rev and --tag", file=sys.stderr)
        return 2
    try:
        if args.rev:
            commit, version = read_rev_version(args.rev)
            tag = args.rev
        else:
            commit = None
            if args.tag:
                tag = args.tag
            else:
                ref_type = os.environ.get("GITHUB_REF_TYPE", "")
                tag = os.environ.get("GITHUB_REF_NAME", "")
                if ref_type != "tag" or not tag:
                    print(
                        "expected a tag push (GITHUB_REF_TYPE=tag) or --rev/--tag",
                        file=sys.stderr,
                    )
                    return 2
            version = read_worktree_version()
        error = mismatch_message(tag, version)
    except VersionTagError as exc:
        print(f"check_version_tag: ERROR: {exc}", file=sys.stderr)
        return 2
    _print_result(tag, version, commit=commit, error=error)
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
