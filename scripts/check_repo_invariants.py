#!/usr/bin/env python3
"""Static repo-wide invariant checks preventing repeated agent mistakes (/correct).

Run locally and in CI (`python3 scripts/check_repo_invariants.py`).
Every error message names the exact canonical helper, type, or fix to use.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path
import re
import sys
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "garden"


def _iter_source_files(src_root: Path = SRC_ROOT) -> list[Path]:
    return sorted(p for p in src_root.rglob("*.py") if "__pycache__" not in p.parts)


def _has_bool_guard(enclosing: ast.AST, target_src: str) -> bool:
    for node in ast.walk(enclosing):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
            and len(node.args) == 2
            and ast.unparse(node.args[0]) == target_src
            and ast.unparse(node.args[1]) == "bool"
        ):
            return True
    return False


def check_numeric_bool_guards(src_root: Path = SRC_ROOT) -> list[str]:
    """Fail if any `isinstance(x, int)` or `isinstance(x, (int, float))` omits a `bool` guard.

    In Python `isinstance(True, int)` is True; untrusted JSON/TOML numeric checks must
    use `garden.fs_utils.is_strict_int` / `is_finite_number` or exclude `bool` explicitly.
    """
    errors: list[str] = []
    for path in _iter_source_files(src_root):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "isinstance"
                and len(node.args) == 2
            ):
                continue
            type_src = ast.unparse(node.args[1])
            if type_src not in ("int", "(int, float)", "(float, int)"):
                continue
            target_src = ast.unparse(node.args[0])
            cur: ast.AST = node
            while cur in parents and not isinstance(
                parents[cur],
                (ast.If, ast.IfExp, ast.Return, ast.Assign, ast.FunctionDef, ast.Module),
            ):
                cur = parents[cur]
            enclosing = parents.get(cur, cur)
            if not _has_bool_guard(enclosing, target_src):
                rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
                helper = (
                    "garden.fs_utils.is_strict_int"
                    if type_src == "int"
                    else "garden.fs_utils.is_finite_number"
                )
                errors.append(
                    f"{rel}:{node.lineno}: unguarded isinstance({target_src}, {type_src}) accepts bool; "
                    f"use {helper}({target_src}) or add `not isinstance({target_src}, bool)`"
                )
    return errors


def run_all_checks(repo_root: Path = REPO_ROOT) -> list[str]:
    src_root = repo_root / "src" / "garden"
    return [*check_numeric_bool_guards(src_root)]


def main() -> int:
    errors = run_all_checks(REPO_ROOT)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"check_repo_invariants: {len(errors)} violation(s) found.", file=sys.stderr)
        return 1
    print("check_repo_invariants: OK (0 violations)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
