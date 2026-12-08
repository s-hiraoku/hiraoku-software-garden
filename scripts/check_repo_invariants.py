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


def check_cross_module_call_signatures(src_root: Path = SRC_ROOT) -> list[str]:
    """Statically verify every `from garden.* import fn` call site against `inspect.signature(fn)`.

    Walks ALL branches (including OS-gated `sys.platform.startswith("linux")` branches that
    do not execute on macOS) so missing keyword-only arguments like `_bwrap_usable()` fail
    immediately before push.
    """
    src_parent = str(src_root.parent)
    if src_parent not in sys.path:
        sys.path.insert(0, src_parent)

    errors: list[str] = []
    sentinel = object()
    for path in _iter_source_files(src_root):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))

        imported_callables: dict[str, tuple[str, str, inspect.Signature]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if node.level != 0 or not (
                node.module == "garden" or node.module.startswith("garden.")
            ):
                continue
            try:
                mod = importlib.import_module(node.module)
            except Exception:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                obj = getattr(mod, alias.name, None)
                if not callable(obj):
                    continue
                if isinstance(obj, type) and issubclass(obj, BaseException):
                    continue
                try:
                    sig = inspect.signature(obj)
                except (TypeError, ValueError):
                    continue
                local_name = alias.asname or alias.name
                imported_callables[local_name] = (node.module, alias.name, sig)

        if not imported_callables:
            continue

        # Exclude local function/method definitions that shadow an imported name.
        defined_locally = {
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            fn_name = node.func.id
            if fn_name not in imported_callables or fn_name in defined_locally:
                continue
            has_star_args = any(isinstance(a, ast.Starred) for a in node.args)
            has_double_star = any(kw.arg is None for kw in node.keywords)
            if has_star_args or has_double_star:
                continue
            mod_name, orig_name, sig = imported_callables[fn_name]
            dummy_args = [sentinel] * len(node.args)
            dummy_kwargs = {kw.arg: sentinel for kw in node.keywords if kw.arg is not None}
            try:
                sig.bind(*dummy_args, **dummy_kwargs)
            except TypeError as exc:
                rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
                errors.append(
                    f"{rel}:{node.lineno}: call to {mod_name}.{orig_name}{sig} failed signature check: {exc}"
                )
    return errors


_VIEWER_LOGIN_RE = re.compile(r"viewer\s*\{\s*login\s*\}")
_PID_TMP_RE = re.compile(r"os\.getpid\(\)\}\.tmp")
_GITHUB_URL_REGEX_RE = re.compile(r"github\\\.com")


def check_single_source_helpers(src_root: Path = SRC_ROOT) -> list[str]:
    """Fail if duplicated low-level security/I/O helpers reappear outside their single owner."""
    errors: list[str] = []
    for path in _iter_source_files(src_root):
        rel_to_src = path.relative_to(src_root).as_posix()
        rel_disp = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if rel_to_src != "issues.py" and _VIEWER_LOGIN_RE.search(line):
                errors.append(
                    f"{rel_disp}:{lineno}: duplicate gh viewer login query; "
                    "use garden.issues.fetch_authenticated_gh_login instead"
                )
            if _PID_TMP_RE.search(line):
                errors.append(
                    f"{rel_disp}:{lineno}: predictable PID temp file write; "
                    "use garden.fs_utils.atomic_write_private_bytes instead"
                )
            if rel_to_src != "issues.py" and _GITHUB_URL_REGEX_RE.search(line):
                errors.append(
                    f"{rel_disp}:{lineno}: hand-rolled github.com remote regex; "
                    "use garden.issues.parse_repo_identity or parse_github_owner_repo instead"
                )
    return errors


def check_control_plane_workflow_checkout_credentials(
    workflows: dict[str, str] | None = None,
) -> list[str]:
    """Verify generated Control Plane workflows never persist checkout tokens into .git/config."""
    if workflows is None:
        src_parent = str(SRC_ROOT.parent)
        if src_parent not in sys.path:
            sys.path.insert(0, src_parent)
        from garden.hub import _render_hub_watch_workflow, _render_hub_worker_workflow

        workflows = {
            "hub-watch.yml": _render_hub_watch_workflow("v0.0.0"),
            "worker.yml": _render_hub_worker_workflow(hub_id="check-hub", nursery_ref="v0.0.0"),
        }

    errors: list[str] = []
    for name, text in sorted(workflows.items()):
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if "actions/checkout@" in line:
                step_indent = len(line) - len(line.lstrip(" "))
                window: list[str] = []
                for next_line in lines[idx + 1 :]:
                    if not next_line.strip():
                        break
                    cur_indent = len(next_line) - len(next_line.lstrip(" "))
                    if cur_indent <= step_indent and next_line.lstrip(" ").startswith("- "):
                        break
                    window.append(next_line)
                if not any("persist-credentials: false" in w for w in window):
                    errors.append(
                        f"{name}:{idx + 1}: actions/checkout step must set `persist-credentials: false` "
                        "so untrusted checks/agents cannot read github.token from .git/config"
                    )
            if "GARDEN_STATE_TOKEN" in line and "github.token" in line:
                errors.append(
                    f"{name}:{idx + 1}: GARDEN_STATE_TOKEN must not fall back to read-only github.token; "
                    "require secrets.GARDEN_STATE_TOKEN explicitly"
                )
    return errors


def run_all_checks(repo_root: Path = REPO_ROOT) -> list[str]:
    src_root = repo_root / "src" / "garden"
    return [
        *check_numeric_bool_guards(src_root),
        *check_cross_module_call_signatures(src_root),
        *check_single_source_helpers(src_root),
        *check_control_plane_workflow_checkout_credentials(),
    ]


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
