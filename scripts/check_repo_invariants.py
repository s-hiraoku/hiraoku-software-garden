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
from urllib.parse import unquote, urlsplit


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "garden"


def _iter_source_files(src_root: Path = SRC_ROOT) -> list[Path]:
    return sorted(p for p in src_root.rglob("*.py") if "__pycache__" not in p.parts)


def _is_bool_isinstance(expr: ast.AST, target_src: str) -> bool:
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "isinstance"
        and len(expr.args) == 2
        and ast.unparse(expr.args[0]) == target_src
        and ast.unparse(expr.args[1]) == "bool"
    )


def _is_negated_bool_isinstance(expr: ast.AST, target_src: str) -> bool:
    return (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, ast.Not)
        and _is_bool_isinstance(expr.operand, target_src)
    )


def _is_falsy_rejection_return(value: ast.AST | None) -> bool:
    if value is None:
        return True
    if isinstance(value, ast.Constant) and value.value in (None, False):
        return True
    if (
        isinstance(value, ast.Tuple)
        and value.elts
        and isinstance(value.elts[0], ast.Constant)
        and value.elts[0].value in (None, False)
    ):
        return True
    return False


def _is_explicit_rejection_body(body: list[ast.stmt]) -> bool:
    """Allow `isinstance(x, bool) or not isinstance(x, int)` only on explicit early-rejection branches."""
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, (ast.Raise, ast.Continue, ast.Break)):
        return True
    if isinstance(stmt, ast.Return):
        return _is_falsy_rejection_return(stmt.value)
    return False


def _is_not_none_guard(expr: ast.AST, target_src: str) -> bool:
    return (
        isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and isinstance(expr.ops[0], ast.IsNot)
        and len(expr.comparators) == 1
        and isinstance(expr.comparators[0], ast.Constant)
        and expr.comparators[0].value is None
        and ast.unparse(expr.left) == target_src
    )


def _is_rejection_if_context(
    or_node: ast.AST, parents: dict[ast.AST, ast.AST], target_src: str
) -> bool:
    """Return True only when an `isinstance(x, bool) or not isinstance(x, int)` test guards an explicit rejection `if`."""
    cur = or_node
    while True:
        anc = parents.get(cur)
        if anc is None:
            return False
        if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.Or):
            cur = anc
            continue
        if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.And):
            # Only allow optional-field `x is not None and (isinstance(x, bool) or not isinstance(x, int))`.
            if all(v is cur or _is_not_none_guard(v, target_src) for v in anc.values):
                cur = anc
                continue
            return False
        if isinstance(anc, ast.If) and anc.test is cur:
            return _is_explicit_rejection_body(anc.body)
        return False


def _has_bool_guard(
    node: ast.Call, parents: dict[ast.AST, ast.AST], target_src: str
) -> bool:
    """Return True only when a bool check actually excludes bool from numeric acceptance."""
    parent = parents.get(node)
    if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
        # Pattern: `if isinstance(x, bool) or not isinstance(x, int): <reject>`
        cur: ast.AST = parent
        while True:
            anc = parents.get(cur)
            if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.Or):
                if any(
                    v is not cur and _is_bool_isinstance(v, target_src)
                    for v in anc.values
                ):
                    return _is_rejection_if_context(anc, parents, target_src)
                cur = anc
                continue
            return False

    # Pattern: `not isinstance(x, bool) and isinstance(x, int)`
    cur = node
    while True:
        anc = parents.get(cur)
        if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.And):
            if any(
                v is not cur and _is_negated_bool_isinstance(v, target_src)
                for v in anc.values
            ):
                return True
            cur = anc
            continue
        return False


def check_numeric_bool_guards(src_root: Path = SRC_ROOT) -> list[str]:
    """Fail if any `isinstance(x, int)` or `isinstance(x, (int, float))` omits a `bool` guard.

    In Python `isinstance(True, int)` is True; untrusted JSON/TOML numeric checks must
    use `garden.core.fs_utils.is_strict_int` / `is_finite_number` or exclude `bool` explicitly.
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
            if not _has_bool_guard(node, parents, target_src):
                rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
                helper = (
                    "garden.core.fs_utils.is_strict_int"
                    if type_src == "int"
                    else "garden.core.fs_utils.is_finite_number"
                )
                errors.append(
                    f"{rel}:{node.lineno}: unguarded isinstance({target_src}, {type_src}) accepts bool; "
                    f"use {helper}({target_src}) or add `not isinstance({target_src}, bool)`"
                )
    return errors


_ImportedBinding = tuple[str, str, inspect.Signature] | None


def _resolve_garden_import_bindings(
    node: ast.ImportFrom,
) -> dict[str, _ImportedBinding]:
    bindings: dict[str, _ImportedBinding] = {}
    if not node.module or node.level != 0 or not (
        node.module == "garden" or node.module.startswith("garden.")
    ):
        for alias in node.names:
            if alias.name != "*":
                bindings[alias.asname or alias.name] = None
        return bindings
    try:
        mod = importlib.import_module(node.module)
    except Exception:
        for alias in node.names:
            if alias.name != "*":
                bindings[alias.asname or alias.name] = None
        return bindings
    for alias in node.names:
        if alias.name == "*":
            continue
        local_name = alias.asname or alias.name
        obj = getattr(mod, alias.name, None)
        if not callable(obj) or (isinstance(obj, type) and issubclass(obj, BaseException)):
            bindings[local_name] = None
            continue
        try:
            sig = inspect.signature(obj)
        except (TypeError, ValueError):
            bindings[local_name] = None
            continue
        bindings[local_name] = (node.module, alias.name, sig)
    return bindings


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)


def _collect_scope_bindings(
    stmts: list[ast.stmt], *, initial: dict[str, _ImportedBinding] | None = None
) -> dict[str, _ImportedBinding]:
    """Collect lexical bindings declared directly in a scope (without descending into nested scopes)."""
    bindings: dict[str, _ImportedBinding] = dict(initial or {})
    globals_declared: set[str] = set()
    assigned_non_imports: set[str] = set()

    def _walk_block(nodes: Iterable[ast.AST]) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                assigned_non_imports.add(node.name)
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Global):
                globals_declared.update(node.names)
                continue
            if isinstance(node, ast.Nonlocal):
                globals_declared.update(node.names)
                continue
            if isinstance(node, ast.ImportFrom):
                for name, val in _resolve_garden_import_bindings(node).items():
                    if name not in assigned_non_imports:
                        bindings[name] = val
                continue
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.asname or alias.name.split(".", 1)[0]
                    assigned_non_imports.add(top)
                continue
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    _collect_target_names(t, assigned_non_imports)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                _collect_target_names(node.target, assigned_non_imports)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                _collect_target_names(node.target, assigned_non_imports)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        _collect_target_names(item.optional_vars, assigned_non_imports)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                assigned_non_imports.add(node.name)
            elif isinstance(node, ast.NamedExpr):
                _collect_target_names(node.target, assigned_non_imports)
            _walk_block(ast.iter_child_nodes(node))

    _walk_block(stmts)
    for name in assigned_non_imports:
        if name not in globals_declared:
            bindings[name] = None
    for name in globals_declared:
        bindings.pop(name, None)
    return bindings


def _arg_names(args: ast.arguments) -> dict[str, _ImportedBinding]:
    names: dict[str, _ImportedBinding] = {}
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        names[arg.arg] = None
    if args.vararg is not None:
        names[args.vararg.arg] = None
    if args.kwarg is not None:
        names[args.kwarg.arg] = None
    return names


class _ScopedCallChecker(ast.NodeVisitor):
    def __init__(self, rel_path: Path | str) -> None:
        self.rel_path = rel_path
        # Each entry is (is_class_scope, bindings). Per Python LEGB rules, class scopes
        # are visible inside the class body itself but NOT to nested functions/methods.
        self.scopes: list[tuple[bool, dict[str, _ImportedBinding]]] = []
        self.errors: list[str] = []
        self._sentinel = object()

    def _lookup(self, name: str) -> _ImportedBinding:
        last_idx = len(self.scopes) - 1
        for idx in range(last_idx, -1, -1):
            is_class, scope = self.scopes[idx]
            if is_class and idx < last_idx:
                continue
            if name in scope:
                return scope[name]
        return None

    def visit_Module(self, node: ast.Module) -> None:
        self.scopes.append((False, _collect_scope_bindings(node.body)))
        try:
            self.generic_visit(node)
        finally:
            self.scopes.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
        if node.args.vararg and node.args.vararg.annotation:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg and node.args.kwarg.annotation:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        scope = _collect_scope_bindings(node.body, initial=_arg_names(node.args))
        self.scopes.append((False, scope))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        self.scopes.append((False, _arg_names(node.args)))
        try:
            self.visit(node.body)
        finally:
            self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw)
        # Class body statements execute sequentially: bindings take effect only after
        # the statement that defines them, and are never inherited by nested methods.
        class_scope: dict[str, _ImportedBinding] = {}
        self.scopes.append((True, class_scope))
        try:
            for stmt in node.body:
                self.visit(stmt)
                class_scope.update(_collect_scope_bindings([stmt]))
        finally:
            self.scopes.pop()

    def _visit_comprehension(
        self, generators: list[ast.comprehension], exprs: list[ast.AST]
    ) -> None:
        bound: set[str] = set()
        for idx, gen in enumerate(generators):
            if idx == 0:
                self.visit(gen.iter)
            else:
                self.scopes.append((False, {n: None for n in bound}))
                try:
                    self.visit(gen.iter)
                finally:
                    self.scopes.pop()
            _collect_target_names(gen.target, bound)
            self.scopes.append((False, {n: None for n in bound}))
            try:
                for cond in gen.ifs:
                    self.visit(cond)
            finally:
                self.scopes.pop()
        self.scopes.append((False, {n: None for n in bound}))
        try:
            for expr in exprs:
                self.visit(expr)
        finally:
            self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            binding = self._lookup(node.func.id)
            if binding is not None:
                has_star_args = any(isinstance(a, ast.Starred) for a in node.args)
                has_double_star = any(kw.arg is None for kw in node.keywords)
                if not has_star_args and not has_double_star:
                    mod_name, orig_name, sig = binding
                    dummy_args = [self._sentinel] * len(node.args)
                    dummy_kwargs = {
                        kw.arg: self._sentinel for kw in node.keywords if kw.arg is not None
                    }
                    try:
                        sig.bind(*dummy_args, **dummy_kwargs)
                    except TypeError as exc:
                        self.errors.append(
                            f"{self.rel_path}:{node.lineno}: call to {mod_name}.{orig_name}{sig} "
                            f"failed signature check: {exc}"
                        )
        self.generic_visit(node)


def check_cross_module_call_signatures(src_root: Path = SRC_ROOT) -> list[str]:
    """Statically verify every `from garden.* import fn` call site against `inspect.signature(fn)`.

    Walks ALL branches (including OS-gated `sys.platform.startswith("linux")` branches that
    do not execute on macOS) with lexical scope resolution so shadowed parameters/locals are
    not mischecked while unshadowed cross-module signature mismatches fail before push.
    """
    src_parent = str(src_root.parent)
    if src_parent not in sys.path:
        sys.path.insert(0, src_parent)

    errors: list[str] = []
    for path in _iter_source_files(src_root):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        checker = _ScopedCallChecker(rel)
        checker.visit(tree)
        errors.extend(checker.errors)
    return errors


_VIEWER_LOGIN_RE = re.compile(r"viewer\s*\{\s*login\s*\}")
_GITHUB_URL_REGEX_RE = re.compile(r"github\\\.com")


_REF_NAME_RE = re.compile(r"(?:^|_)(?:branch|ref)(?:_name)?$")
_REF_RULE_TOKENS = ("..", "@{", "//", "~", "^", ":")


def _direct_strings(node: ast.List | ast.Tuple | ast.Call) -> set[str]:
    items = node.args if isinstance(node, ast.Call) else node.elts
    return {i.value for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str)}


def _own_atomic_writes(tree: ast.Module) -> list[tuple[int, str]]:
    """Find PID-named temp files, and functions that write a temp file and rename it into place."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.JoinedStr, ast.BinOp)) or (
            isinstance(node, ast.Call) and _call_attr(node) == "format"
        ):
            parts = list(ast.walk(node))
            if any(isinstance(p, ast.Call) and _call_attr(p) == "getpid" for p in parts) and any(
                isinstance(p, ast.Constant) and isinstance(p.value, str) and p.value.endswith(".tmp")
                for p in parts
            ):
                hit = (node.lineno, "predictable PID temp file write")
                if hit not in found:  # a + b + c is two nested expressions
                    found.append(hit)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls = [c for c in ast.walk(node) if isinstance(c, ast.Call)]
            renames = [c for c in calls if ast.unparse(c.func) in ("os.replace", "os.rename")]
            writes = {"mkstemp", "NamedTemporaryFile", "write_text", "write_bytes"}
            if renames and any(_call_attr(c) in writes for c in calls):
                found.append((renames[0].lineno, "hand-rolled temp file and rename"))
    return found


def _own_ref_checks(tree: ast.Module) -> list[tuple[int, str]]:
    """Find `".." in branch` and `ref.startswith("-")` outside `is_valid_git_ref_name`."""

    def ref_name(expr: ast.AST) -> str | None:
        while isinstance(expr, ast.Call) and _call_attr(expr) == "strip":
            expr = expr.func.value  # type: ignore[union-attr]
        name = expr.id if isinstance(expr, ast.Name) else getattr(expr, "attr", "")
        return name if _REF_NAME_RE.search(name) else None

    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        target: str | None = None
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and isinstance(node.left, ast.Constant)
            and node.left.value in _REF_RULE_TOKENS
        ):
            target = ref_name(node.comparators[0])
        elif (
            isinstance(node, ast.Call)
            and _call_attr(node) == "startswith"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "-"
        ):
            target = ref_name(node.func.value)  # type: ignore[union-attr]
        if target is not None:
            found.append((node.lineno, target))
    return found


def check_single_source_helpers(src_root: Path = SRC_ROOT) -> list[str]:
    """Fail if duplicated low-level security/I/O helpers reappear outside their single owner."""
    errors: list[str] = []
    for path in _iter_source_files(src_root):
        rel_to_src = path.relative_to(src_root).as_posix()
        rel_disp = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if rel_to_src != "control/issues.py" and _VIEWER_LOGIN_RE.search(line):
                errors.append(
                    f"{rel_disp}:{lineno}: duplicate gh viewer login query; "
                    "use garden.control.issues.fetch_authenticated_gh_login instead"
                )
            if rel_to_src not in ("control/issues.py", "core/repo_identity.py") and _GITHUB_URL_REGEX_RE.search(line):
                errors.append(
                    f"{rel_disp}:{lineno}: hand-rolled github.com remote regex; "
                    "use garden.core.repo_identity.parse_repo_identity or garden.control.issues.parse_github_owner_repo instead"
                )
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if rel_to_src != "core/fs_utils.py":
            errors.extend(
                f"{rel_disp}:{lineno}: {kind}; "
                "use garden.core.fs_utils.atomic_write_private_bytes instead"
                for lineno, kind in _own_atomic_writes(tree)
            )
        if rel_to_src != "control/issues.py":
            errors.extend(
                f"{rel_disp}:{node.lineno}: duplicate `gh api user` login query; "
                "use garden.control.issues.fetch_authenticated_gh_login instead"
                for node in ast.walk(tree)
                if isinstance(node, (ast.List, ast.Tuple, ast.Call))
                and {"api", "user"} <= _direct_strings(node)
            )
        errors.extend(
            f"{rel_disp}:{lineno}: hand-rolled Git ref check on `{target}`; "
            "use garden.core.git_utils.is_valid_git_ref_name instead "
            "(a parameter that accepts revisions such as HEAD~1 is a `revision`, not a ref)"
            for lineno, target in _own_ref_checks(tree)
        )
    return errors


_YAML_USES_CHECKOUT_RE = re.compile(r"^(?:-\s+)?uses\s*:\s*actions/checkout@")
_YAML_WITH_KEY_RE = re.compile(r"^with\s*:$")
_YAML_PERSIST_CREDS_FALSE_RE = re.compile(r"^persist-credentials\s*:\s*(?:false|False|FALSE)$")
_YAML_BLOCK_SCALAR_HEADER_RE = re.compile(r":\s*[|>][+-]?\d*$")


def _scan_yaml_quoted_scalar(text: str, quote_char: str, start_idx: int) -> tuple[int, str | None]:
    """Scan a YAML single/double-quoted scalar starting at `start_idx` (after opening quote)."""
    idx = start_idx
    length = len(text)
    while idx < length:
        ch = text[idx]
        if quote_char == "'":
            if ch == "'":
                if idx + 1 < length and text[idx + 1] == "'":
                    idx += 2
                    continue
                return idx + 1, None
        else:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == '"':
                return idx + 1, None
        idx += 1
    return length, quote_char


def _strip_yaml_comment_and_quote_state(
    line: str, quote_state: str | None
) -> tuple[str, str | None]:
    """Strip unquoted YAML `#` comments while tracking multiline quoted values only (ignoring apostrophes in plain scalars)."""
    if quote_state is not None:
        end_idx, new_state = _scan_yaml_quoted_scalar(line, quote_state, 0)
        if new_state is not None:
            return line, new_state
        rest = line[end_idx:]
        comment_idx = rest.find("#")
        if comment_idx != -1 and (comment_idx == 0 or rest[comment_idx - 1].isspace()):
            return line[: end_idx + comment_idx], None
        return line, None

    # Outside a multiline quote: find an unquoted YAML value after `:` if present.
    colon_idx = line.find(":")
    if colon_idx != -1 and (
        colon_idx + 1 == len(line) or line[colon_idx + 1].isspace()
    ):
        val_start = colon_idx + 1
        while val_start < len(line) and line[val_start].isspace():
            val_start += 1
        if val_start < len(line) and line[val_start] in ("'", '"'):
            q = line[val_start]
            end_idx, new_state = _scan_yaml_quoted_scalar(line, q, val_start + 1)
            if new_state is not None:
                return line, new_state
            rest = line[end_idx:]
            comment_idx = rest.find("#")
            if comment_idx != -1 and (comment_idx == 0 or rest[comment_idx - 1].isspace()):
                return line[: end_idx + comment_idx], None
            return line, None

    # Plain scalar or mapping key: `#` preceded by whitespace (or at column 0) starts a comment.
    for idx, ch in enumerate(line):
        if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx], None
    return line, None


def _strip_yaml_comment(line: str) -> str:
    active, _ = _strip_yaml_comment_and_quote_state(line, None)
    return active


def check_control_plane_workflow_checkout_credentials(
    workflows: dict[str, str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Verify generated Control Plane workflows never persist checkout tokens into .git/config."""
    if workflows is None:
        src_parent = str(SRC_ROOT.parent)
        if src_parent not in sys.path:
            sys.path.insert(0, src_parent)
        from garden.control.hub import _render_hub_watch_workflow, _render_hub_worker_workflow

        workflows = {
            "hub-watch.yml": _render_hub_watch_workflow("v0.0.0"),
            "worker.yml": _render_hub_worker_workflow(hub_id="check-hub", nursery_ref="v0.0.0"),
        }
        for rel in (
            ".github/workflows/garden-reusable.yml",
            ".github/workflows/garden-feedback-reusable.yml",
            ".github/workflows/garden-dogfood.yml",
        ):
            wf_path = repo_root / rel
            if wf_path.is_file():
                workflows[rel] = wf_path.read_text(encoding="utf-8")

    errors: list[str] = []
    for name, text in sorted(workflows.items()):
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            active = _strip_yaml_comment(line)
            stripped = active.strip()
            if not stripped:
                continue
            if _YAML_USES_CHECKOUT_RE.match(stripped):
                key_indent = active.index("uses:")
                in_with = False
                with_indent = -1
                with_child_indent: int | None = None
                block_scalar_key_indent: int | None = None
                quote_state: str | None = None
                has_persist_false = False
                for next_line in lines[idx + 1 :]:
                    if block_scalar_key_indent is not None:
                        if not next_line.strip():
                            continue
                        raw_indent = len(next_line) - len(next_line.lstrip(" "))
                        if raw_indent > block_scalar_key_indent:
                            continue
                        block_scalar_key_indent = None
                    was_quoted = quote_state is not None
                    next_active, quote_state = _strip_yaml_comment_and_quote_state(
                        next_line, quote_state
                    )
                    if was_quoted:
                        continue
                    next_stripped = next_active.strip()
                    if not next_stripped:
                        continue
                    cur_indent = len(next_active) - len(next_active.lstrip(" "))
                    if cur_indent < key_indent or (
                        cur_indent == key_indent and next_stripped.startswith("- ")
                    ):
                        break
                    if in_with and cur_indent <= with_indent:
                        in_with = False
                        with_child_indent = None
                    if cur_indent == key_indent and _YAML_WITH_KEY_RE.match(next_stripped):
                        in_with = True
                        with_indent = cur_indent
                        with_child_indent = None
                        continue
                    if in_with and cur_indent > with_indent:
                        if with_child_indent is None:
                            with_child_indent = cur_indent
                        if cur_indent == with_child_indent:
                            if _YAML_BLOCK_SCALAR_HEADER_RE.search(next_stripped):
                                block_scalar_key_indent = cur_indent
                                continue
                            if quote_state is None and _YAML_PERSIST_CREDS_FALSE_RE.match(
                                next_stripped
                            ):
                                has_persist_false = True
                                break
                if not has_persist_false:
                    errors.append(
                        f"{name}:{idx + 1}: actions/checkout step must set `with.persist-credentials: false` "
                        "so untrusted checks/agents cannot read github.token from .git/config"
                    )
            if "GARDEN_STATE_TOKEN" in active and "github.token" in active:
                errors.append(
                    f"{name}:{idx + 1}: GARDEN_STATE_TOKEN must not fall back to read-only github.token; "
                    "require secrets.GARDEN_STATE_TOKEN explicitly"
                )
    return errors


_CATALOG_HUB_OPTIONS = frozenset({"--catalog", "--hub"})
_RESOLVER_NAME = "_resolve_hub_target"


def _call_attr(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _call_receiver(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.value.id
    return None


def _const_strings(node: ast.Call) -> list[str]:
    return [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]


def _kw_str(node: ast.Call, name: str) -> str | None:
    for kw in node.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    return None


def _is_path_cwd(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "cwd"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Path"
    )


def _option_names(node: ast.Call) -> set[str]:
    return _CATALOG_HUB_OPTIONS.intersection(_const_strings(node))


def _eq_constraints(test: ast.AST) -> list[tuple[str, str]]:
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        return []
    left = test.left
    right = test.comparators[0]
    if not (
        isinstance(left, ast.Attribute)
        and isinstance(left.value, ast.Name)
        and left.value.id == "args"
        and isinstance(right, ast.Constant)
        and isinstance(right.value, str)
    ):
        return []
    return [(left.attr, right.value)]


def _stack_covers(call_stack: list[tuple[str, str]], command_path: list[tuple[str, str]]) -> bool:
    if not call_stack or not command_path:
        return False
    limit = min(len(call_stack), len(command_path))
    return call_stack[:limit] == command_path[:limit]


def _in_option_command(
    stack: list[tuple[str, str]], paths: list[list[tuple[str, str]]]
) -> bool:
    return any(_stack_covers(stack, path) or _stack_covers(path, stack) for path in paths)


class _CatalogResolutionVisitor(ast.NodeVisitor):
    def __init__(self, paths: list[list[tuple[str, str]]]) -> None:
        self.paths = paths
        self.stack: list[tuple[str, str]] = []
        self.calls: list[tuple[ast.Call, list[tuple[str, str]]]] = []
        self.own_resolution: list[tuple[int, str]] = []

    def visit_If(self, node: ast.If) -> None:
        extra = _eq_constraints(node.test)
        self.stack.extend(extra)
        for stmt in node.body:
            self.visit(stmt)
        if extra:
            del self.stack[-len(extra) :]
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == _RESOLVER_NAME:
            self.calls.append((node, list(self.stack)))
        if _is_path_cwd(node) and _in_option_command(self.stack, self.paths):
            self.own_resolution.append((node.lineno, "Path.cwd()"))
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if (
            isinstance(node.op, ast.Div)
            and _in_option_command(self.stack, self.paths)
            and (
                (isinstance(node.right, ast.Constant) and node.right.value == "garden.toml")
                or (isinstance(node.left, ast.Constant) and node.left.value == "garden.toml")
            )
        ):
            self.own_resolution.append((node.lineno, "'garden.toml' path join"))
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        if _in_option_command(self.stack, self.paths) and any(
            isinstance(item, ast.Constant) and item.value == "garden.toml" for item in node.comparators
        ):
            left = node.left
            if isinstance(left, ast.Attribute) and left.attr == "name":
                self.own_resolution.append((node.lineno, "catalog filename check"))
        self.generic_visit(node)


def _is_raw_option_value(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Call):  # getattr(args, "option", None)
        return isinstance(expr.func, ast.Name) and expr.func.id == "getattr"
    return isinstance(expr, (ast.Name, ast.Attribute)) or (
        isinstance(expr, ast.Constant) and expr.value is None
    )


def check_catalog_hub_resolution_source(
    source: str,
    filename: str = "src/garden/cli.py",
    *,
    parser_source: str | None = None,
    parser_filename: str | None = None,
) -> list[str]:
    """Fail when a --catalog/--hub subcommand resolves those options itself or callers diverge.

    Every such subcommand must call `_resolve_hub_target` with the raw option values only.
    The policy (catalog filename, conflicting paths, cwd fallback) stays inside that function.
    """
    tree = ast.parse(source, filename=filename)
    parser_file = parser_filename or filename
    parser_tree = (
        ast.parse(parser_source, filename=parser_file) if parser_source is not None else tree
    )
    errors: list[str] = []

    parser_cmd: dict[str, str] = {}
    parser_subparsers: dict[str, str] = {}
    sub_dest: dict[str, str] = {}
    sub_owner: dict[str, str] = {}
    option_line: dict[str, int] = {}
    helpers: dict[str, str] = {}

    for node in ast.walk(parser_tree):
        if isinstance(node, ast.FunctionDef):
            params = {arg.arg for arg in node.args.args}
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call) or _call_attr(inner) != "add_argument":
                    continue
                recv = _call_receiver(inner)
                if recv in params and _option_names(inner):
                    helpers[node.name] = recv
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        attr = _call_attr(call)
        recv = _call_receiver(call)
        if attr == "add_subparsers" and recv is not None:
            dest = _kw_str(call, "dest")
            if dest is not None:
                sub_dest[target.id] = dest
                sub_owner[target.id] = recv
        elif attr == "add_parser" and recv is not None:
            names = _const_strings(call)
            if names:
                parser_cmd[target.id] = names[0]
                parser_subparsers[target.id] = recv

    for node in ast.walk(parser_tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_attr(node) == "add_argument":
            recv = _call_receiver(node)
            opts = _option_names(node)
            if recv in parser_cmd and opts:
                option_line.setdefault(recv, node.lineno)
                for kw in node.keywords:
                    if kw.arg == "default" and _is_path_cwd(kw.value):
                        errors.append(
                            f"{parser_file}:{node.lineno}: subcommand {parser_cmd[recv]} "
                            f"defaults {'/'.join(sorted(opts))} to Path.cwd(); "
                            f"resolve --catalog/--hub only in {_RESOLVER_NAME}"
                        )
        elif isinstance(node.func, ast.Name) and node.func.id in helpers and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, ast.Name) and arg0.id in parser_cmd:
                option_line.setdefault(arg0.id, node.lineno)

    def command_path(parser_name: str) -> list[tuple[str, str]]:
        path: list[tuple[str, str]] = []
        current: str | None = parser_name
        seen: set[str] = set()
        while current is not None and current not in seen and current in parser_subparsers:
            seen.add(current)
            path.append((sub_dest.get(parser_subparsers[current], ""), parser_cmd[current]))
            current = sub_owner.get(parser_subparsers[current])
        path.reverse()
        return [(dest, cmd) for dest, cmd in path if dest]

    paths = [command_path(name) for name in sorted(option_line)]
    labeled = list(zip(sorted(option_line), paths))

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != _RESOLVER_NAME:
            continue
        for arg in node.args.kwonlyargs:
            errors.append(
                f"{filename}:{arg.lineno}: {_RESOLVER_NAME} accepts per-command policy "
                f"parameter {arg.arg}; move that policy inside {_RESOLVER_NAME} so callers cannot diverge"
            )

    main_fn = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"),
        None,
    )
    visitor = _CatalogResolutionVisitor([path for _, path in labeled])
    if main_fn is not None:
        for stmt in main_fn.body:
            visitor.visit(stmt)

    for parser_name, path in labeled:
        label = " ".join(cmd for _, cmd in path) or parser_cmd.get(parser_name, parser_name)
        if not any(_stack_covers(stack, path) for _, stack in visitor.calls):
            errors.append(
                f"{parser_file}:{option_line[parser_name]}: subcommand {label} declares "
                f"--catalog/--hub but does not call {_RESOLVER_NAME}; "
                f"resolve --catalog/--hub only in {_RESOLVER_NAME}"
            )

    shapes: list[tuple[int, tuple[tuple[str | None, str], ...]]] = []
    for call, _stack in visitor.calls:
        shape = (
            len(call.args),
            tuple((kw.arg, ast.unparse(kw.value)) for kw in call.keywords),
        )
        shapes.append(shape)
        if call.keywords:
            rendered = ", ".join(f"{name}={value}" for name, value in shape[1])
            errors.append(
                f"{filename}:{call.lineno}: call to {_RESOLVER_NAME} passes per-command flags "
                f"({rendered}); call {_RESOLVER_NAME} with the raw option values only"
            )
        for arg in call.args:
            if not _is_raw_option_value(arg):
                errors.append(
                    f"{filename}:{call.lineno}: call to {_RESOLVER_NAME} passes the computed value "
                    f"`{ast.unparse(arg)}`; pass the raw option value and keep the policy "
                    f"inside {_RESOLVER_NAME}"
                )
    if len(set(shapes)) > 1:
        rendered = " vs ".join(
            f"{count} args [{', '.join(f'{name}={value}' for name, value in kws)}]"
            for count, kws in sorted(set(shapes))
        )
        first = visitor.calls[0][0].lineno
        errors.append(
            f"{filename}:{first}: callers of {_RESOLVER_NAME} disagree ({rendered}); "
            f"keep fallback_to_cwd and require_garden_toml_name inside {_RESOLVER_NAME}"
        )

    for lineno, kind in visitor.own_resolution:
        errors.append(
            f"{filename}:{lineno}: subcommand resolves --catalog/--hub on its own ({kind}); "
            f"call {_RESOLVER_NAME}"
        )
    return errors


def check_catalog_hub_resolution(repo_root: Path = REPO_ROOT) -> list[str]:
    path = repo_root / "src" / "garden" / "cli.py"
    parser_path = repo_root / "src" / "garden" / "cli_parser.py"
    parser_source = parser_path.read_text(encoding="utf-8") if parser_path.is_file() else None
    return check_catalog_hub_resolution_source(
        path.read_text(encoding="utf-8"),
        filename="src/garden/cli.py",
        parser_source=parser_source,
        parser_filename="src/garden/cli_parser.py" if parser_source is not None else None,
    )


_SEMVER_LITERAL_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_GUIDE_PIN_SPECS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r'(?m)^nursery_ref = "(v\d+\.\d+\.\d+)"'),
        'nursery_ref = "{tag}"',
        "[hub].nursery_ref example",
    ),
    (
        re.compile(r"--nursery-ref (v\d+\.\d+\.\d+)"),
        "--nursery-ref {tag}",
        "worker-workflow example",
    ),
    (
        re.compile(r"`(v\d+\.\d+\.\d+)` より古い"),
        "`{tag}` より古い",
        "worker.yml floor sentence",
    ),
    (
        re.compile(r"`(v\d+\.\d+\.\d+)` 以降"),
        "`{tag}` 以降",
        "checklist",
    ),
)
_OLDER_THAN_RE = re.compile(r"older than (v\d+\.\d+\.\d+)")
_WITH_WORKER_TRUE_RE = re.compile(r"with_worker_workflow\s*=\s*True")
_NURSERY_REF_LITERAL_RE = re.compile(
    r'nursery_ref\s*=\s*["\']v(\d+)\.(\d+)\.(\d+)["\']'
)
_MIN_WORKER_NAME = "MIN_WORKER_WORKFLOW_VERSION"


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _semver_tuple(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER_LITERAL_RE.fullmatch(version)
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return (major, minor, patch)


def _is_int_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int


def _baked_version_literals(value: ast.AST) -> list[str]:
    baked: list[str] = []
    for node in ast.walk(value):
        if (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 3
            and all(_is_int_constant(elt) for elt in node.elts)
        ):
            parts = tuple(elt.value for elt in node.elts if isinstance(elt, ast.Constant))
            baked.append(f"hand-written tuple {parts}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            raw = node.value[1:] if node.value.startswith("v") else node.value
            if _semver_tuple(raw) is not None:
                baked.append(f"hand-written version {node.value!r}")
    return baked


def _read_canonical_version(text: str, filename: str) -> tuple[str | None, list[str]]:
    """Return garden.__version__ from its canonical assignment, or errors."""
    try:
        tree = ast.parse(text, filename=filename)
    except SyntaxError as exc:
        return None, [
            f"{filename}:{exc.lineno}: cannot parse garden.__version__; "
            "keep __version__ = \"MAJOR.MINOR.PATCH\" in src/garden/__init__.py"
        ]
    found: list[tuple[int, str]] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "__version__":
                if (
                    isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and node.value.value
                ):
                    found.append((node.lineno, node.value.value))
                else:
                    return None, [
                        f"{filename}:{node.lineno}: __version__ must be a non-empty string literal "
                        "in src/garden/__init__.py"
                    ]
    if not found:
        return None, [
            f"{filename}: __version__ assignment not found; "
            "the only version literal is src/garden/__init__.py"
        ]
    version = found[-1][1]
    if _semver_tuple(version) is None:
        return None, [
            f"{filename}: garden.__version__ {version!r} must be MAJOR.MINOR.PATCH "
            f"so worker.yml pins can match v{version}"
        ]
    return version, []


def _check_min_worker_assignment(hub_text: str, filename: str, version: str) -> list[str]:
    try:
        tree = ast.parse(hub_text, filename=filename)
    except SyntaxError as exc:
        return [
            f"{filename}:{exc.lineno}: cannot parse {_MIN_WORKER_NAME}; "
            f"derive it from garden.__version__ ({version})"
        ]
    assigns: list[ast.Assign | ast.AnnAssign] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == _MIN_WORKER_NAME for target in targets):
            assigns.append(node)
            if value is None:
                return [
                    f"{filename}:{node.lineno}: {_MIN_WORKER_NAME} has no value; "
                    f"derive it from garden.__version__ ({version})"
                ]
    if len(assigns) != 1:
        return [
            f"{filename}: assign {_MIN_WORKER_NAME} exactly once from garden.__version__ "
            f"({version}); found {len(assigns)} assignments. "
            "Do not keep a second version literal for the worker.yml floor"
        ]
    node = assigns[0]
    value = node.value
    assert value is not None
    problems: list[str] = []
    if not any(isinstance(child, ast.Name) and child.id == "__version__" for child in ast.walk(value)):
        problems.append("does not reference garden.__version__")
    problems.extend(_baked_version_literals(value))
    if not problems:
        return []
    return [
        f"{filename}:{node.lineno}: {_MIN_WORKER_NAME} ({'; '.join(problems)}) "
        f"must be derived from garden.__version__ {version} "
        f"(MIN_WORKER_WORKFLOW_VERSION = _version_tuple(__version__)). "
        "Do not keep a hand-written tuple; PR #89 shipped 0.6.1 while the floor stayed (0, 6, 0)"
    ]


def _check_worker_guide_pins(guide_text: str, filename: str, version: str) -> list[str]:
    tag = f"v{version}"
    errors: list[str] = []
    for pattern, template, label in _GUIDE_PIN_SPECS:
        expected = template.format(tag=tag)
        matches = list(pattern.finditer(guide_text))
        if not matches:
            errors.append(
                f"{filename}: missing {label}; add {expected} so the cloud worker guide "
                f"matches garden.__version__ {version}"
            )
            continue
        for match in matches:
            found = match.group(1)
            if found == tag:
                continue
            errors.append(
                f"{filename}:{_line_of(guide_text, match.start())}: {label} pins {found} "
                f"but garden.__version__ is {version}; replace it with {expected}"
            )
    return errors


def _check_worker_test_pins(test_text: str, filename: str, version: str) -> list[str]:
    tag = f"v{version}"
    floor = _semver_tuple(version)
    assert floor is not None
    errors: list[str] = []
    for match in _OLDER_THAN_RE.finditer(test_text):
        found = match.group(1)
        if found == tag:
            continue
        errors.append(
            f"{filename}:{_line_of(test_text, match.start())}: expected worker floor text is "
            f"{found!r} but garden.__version__ is {version}; "
            f'write f"older than v{{__version__}}" (from garden import __version__) '
            "instead of a second version literal"
        )
    for match in _WITH_WORKER_TRUE_RE.finditer(test_text):
        span_start = max(0, match.start() - 250)
        span_end = min(len(test_text), match.end() + 80)
        window = test_text[span_start:span_end]
        refs = list(_NURSERY_REF_LITERAL_RE.finditer(window))
        if not refs:
            continue
        ref = refs[-1]
        got = tuple(int(part) for part in ref.groups())
        if got >= floor:
            continue
        found = f"v{got[0]}.{got[1]}.{got[2]}"
        errors.append(
            f"{filename}:{_line_of(test_text, span_start + ref.start())}: "
            f'nursery_ref="{found}" with with_worker_workflow=True is older than '
            f"garden.__version__ {version}; pass f\"v{{__version__}}\" "
            "(from garden import __version__)"
        )
    return errors


def check_worker_version_alignment(repo_root: Path = REPO_ROOT) -> list[str]:
    """Fail when the worker.yml floor or its operative pins lag garden.__version__.

    The floor in src/garden/control/hub.py must be derived from __version__. Operative pins in
    docs/guides/worker-cloud.md, ``older than vX.Y.Z`` assertions, and literal
    nursery_ref values passed with with_worker_workflow=True must match that version.
    """
    version_path = repo_root / "src" / "garden" / "__init__.py"
    hub_path = repo_root / "src" / "garden" / "control" / "hub.py"
    hub_rel = "src/garden/control/hub.py"
    if not hub_path.is_file():
        legacy_hub_path = repo_root / "src" / "garden" / "hub.py"
        if legacy_hub_path.is_file():
            hub_path = legacy_hub_path
            hub_rel = "src/garden/hub.py"
    guide_path = repo_root / "docs" / "guides" / "worker-cloud.md"
    missing = [path for path in (version_path, hub_path, guide_path) if not path.is_file()]
    if missing:
        return [
            f"{path}: required for the worker.yml version floor check but not found"
            for path in missing
        ]
    version, errors = _read_canonical_version(
        version_path.read_text(encoding="utf-8"),
        "src/garden/__init__.py",
    )
    if version is None:
        return errors
    errors.extend(
        _check_min_worker_assignment(
            hub_path.read_text(encoding="utf-8"),
            hub_rel,
            version,
        )
    )
    errors.extend(
        _check_worker_guide_pins(
            guide_path.read_text(encoding="utf-8"),
            "docs/guides/worker-cloud.md",
            version,
        )
    )
    # Only the suites that pin the worker.yml floor. Scanning every test would
    # flag fixtures inside this check's own regression test.
    for rel in (
        "tests/test_cloud_worker_step2.py",
        "tests/test_cloud_worker_step3_4.py",
    ):
        path = repo_root / rel
        if path.is_file():
            errors.extend(
                _check_worker_test_pins(path.read_text(encoding="utf-8"), rel, version)
            )
    return errors


# Current-version pins outside worker-cloud.md. Historical mentions such as
# "v0.6.0 で実装済み" stay untouched; only phrases that claim the live version
# must match garden.__version__. PR #141 bumped to 0.9.2 and left these stale.
_CURRENT_DOC_PIN_SPECS: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "docs/guides/usage.md",
        re.compile(
            r"garden hub init --target \. --hub-id personal-hub --nursery-ref (\S+)"
        ),
        "--nursery-ref {tag}",
        "usage hub init example",
    ),
    (
        "docs/guides/usage.md",
        re.compile(r"いまの `__version__` は `(\d+\.\d+\.\d+)`"),
        "いまの `__version__` は `{version}`",
        "usage current __version__ sentence",
    ),
    (
        "docs/design/external-control-plane.md",
        re.compile(r"garden hub init --target \. --nursery-ref (\S+)"),
        "--nursery-ref {tag}",
        "external control plane hub init example",
    ),
    (
        "docs/evolution/current-mvp.md",
        re.compile(r"最新版は `(v\d+\.\d+\.\d+)`"),
        "最新版は `{tag}`",
        "current MVP latest version",
    ),
    (
        "docs/evolution/current-mvp.md",
        re.compile(r"最新リリースは `(v\d+\.\d+\.\d+)`"),
        "最新リリースは `{tag}`",
        "current MVP latest release",
    ),
)


def _check_current_doc_pins(repo_root: Path, version: str) -> list[str]:
    tag = f"v{version}"
    errors: list[str] = []
    texts: dict[str, str | None] = {}
    for rel, pattern, template, label in _CURRENT_DOC_PIN_SPECS:
        if rel not in texts:
            path = repo_root / rel
            if not path.is_file():
                errors.append(
                    f"{rel}: required for the current-version doc pin check but not found"
                )
                texts[rel] = None
            else:
                texts[rel] = path.read_text(encoding="utf-8")
        text = texts[rel]
        if text is None:
            continue
        expected = template.format(tag=tag, version=version)
        matches = list(pattern.finditer(text))
        if not matches:
            errors.append(
                f"{rel}: missing {label}; add {expected} so the current-version pin "
                f"matches garden.__version__ {version}"
            )
            continue
        want = version if "{version}" in template else tag
        for match in matches:
            found = match.group(1)
            if found == want:
                continue
            errors.append(
                f"{rel}:{_line_of(text, match.start())}: {label} pins {found} "
                f"but garden.__version__ is {version}; replace it with {expected}"
            )
    return errors


def check_current_doc_version_pins(repo_root: Path = REPO_ROOT) -> list[str]:
    """Fail when docs that name the live nursery version lag garden.__version__.

    Operative pins in usage.md, external-control-plane.md, and current-mvp.md
    must match the canonical version. Historical release notes are not scanned.
    """
    version_path = repo_root / "src" / "garden" / "__init__.py"
    if not version_path.is_file():
        return [
            "src/garden/__init__.py: required for the current-version doc pin check "
            "but not found"
        ]
    version, errors = _read_canonical_version(
        version_path.read_text(encoding="utf-8"),
        "src/garden/__init__.py",
    )
    if version is None:
        return errors
    errors.extend(_check_current_doc_pins(repo_root, version))
    return errors


def check_pyproject_packages(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify every Python package under src/garden/ is listed in pyproject.toml packages."""
    pyproject_path = repo_root / "pyproject.toml"
    src_garden = repo_root / "src" / "garden"
    if not pyproject_path.is_file() or not src_garden.is_dir():
        return []
    import tomllib

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"pyproject.toml: failed to parse TOML: {exc}"]
    raw_pkgs = (data.get("tool") or {}).get("setuptools", {}).get("packages")
    if not isinstance(raw_pkgs, list) or not all(isinstance(p, str) for p in raw_pkgs):
        return ["pyproject.toml: [tool.setuptools].packages must be a list of strings"]
    declared = set(raw_pkgs)
    discovered: set[str] = set()
    for init_py in sorted(src_garden.rglob("__init__.py")):
        rel_parts = init_py.parent.relative_to(repo_root / "src").parts
        discovered.add(".".join(rel_parts))
    missing = sorted(discovered - declared)
    return [
        f"pyproject.toml: package '{pkg}' exists under src/ but is missing from [tool.setuptools].packages"
        for pkg in missing
    ]


_LAYER_NAMES: dict[int, str] = {
    0: "foundation",
    1: "core",
    2: "adapter",
    3: "entrypoint",
}

MODULE_LAYERS: dict[str, int] = {
    # 0. Foundation: pure utilities with no execution-platform dependency.
    "garden": 0,
    "garden.core": 0,
    "garden.core.fs_utils": 0,
    "garden.core.git_utils": 0,
    "garden.core.repo_identity": 0,
    "garden.core.process_utils": 0,
    "garden.core.env_sanitize": 0,
    "garden.core.resources": 0,
    "garden.core.proposal": 0,
    "garden.core.feedback": 0,
    # 1. Core Asset: specs, Trust Anchor, guard, checks, engine, templates, self-improvement core.
    "garden.core.definition": 1,
    "garden.core.layout": 1,
    "garden.core.spec": 1,
    "garden.core.spec_diff": 1,
    "garden.core.guard": 1,
    "garden.core.checks": 1,
    "garden.core.harness": 1,
    "garden.core.issue_criteria": 1,
    "garden.core.artifacts": 1,
    "garden.core.templates": 1,
    "garden.core.adapters": 1,
    "garden.core.adapters.base": 1,
    "garden.core.adapters.command": 1,
    "garden.core.adapters.fallback": 1,
    "garden.core.adapters.mock": 1,
    "garden.core.adapters.providers": 1,
    "garden.core.adapters.skill_usage": 1,
    "garden.core.plan_core": 1,
    "garden.core.partial_work": 1,
    "garden.core.engine": 1,
    "garden.core.publish": 1,
    "garden.core.lessons": 1,
    "garden.core.replay": 1,
    "garden.core.harness_setup": 1,
    # 2. Execution Adapters / Control Plane: GitHub API, control plane, workers, PR watch, loops, scheduling, intake.
    "garden.control": 2,
    "garden.control.catalog": 2,
    "garden.control.issues": 2,
    "garden.control.report": 2,
    "garden.control.planner": 2,
    "garden.control.release_gate": 2,
    "garden.control.hub": 2,
    "garden.control.hub_watch": 2,
    "garden.control.wake": 2,
    "garden.control.hooks": 2,
    "garden.control.state_store": 2,
    "garden.control.partial_work_store": 2,
    "garden.control.work": 2,
    "garden.control.pr_watch": 2,
    "garden.control.worker": 2,
    "garden.control.worker_state": 2,
    "garden.control.launch_pool": 2,
    "garden.control.loops": 2,
    "garden.control.loop_schedulers": 2,
    "garden.control.change_regions": 2,
    "garden.control.schedule": 2,
    "garden.control.schedule_analysis": 2,
    "garden.control.schedule_estimates": 2,
    "garden.control.schedule_inputs": 2,
    "garden.control.schedule_lanes": 2,
    "garden.control.intake": 2,
    "garden.control.handoff": 2,
    "garden.control.handoff.github_issue": 2,
    "garden.control.proposal_store": 2,
    "garden.control.proposal_store_sync": 2,
    "garden.control.doctor": 2,
    "garden.control.health": 2,
    "garden.control.fleet": 2,
    "garden.control.metrics": 2,
    "garden.control.work_metrics": 2,
    # 3. Entrypoint: CLI wiring.
    "garden.cli": 3,
    "garden.cli_parser": 3,
    "garden.__main__": 3,
}

# Zero core -> adapter legacy edges remain (ADR-0001).
ALLOWED_LEGACY_CORE_EDGES: dict[tuple[str, str], str] = {}


def _module_name_for_path(path: Path, src_root: Path) -> str:
    rel = path.relative_to(src_root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["garden", *parts])


def _resolve_relative_import(current_mod: str, is_package: bool, level: int, module: str | None) -> str | None:
    pkg_parts = current_mod.split(".") if is_package else current_mod.split(".")[:-1]
    ascend = level - 1
    if ascend > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - ascend] if ascend else pkg_parts
    if module:
        return ".".join([*base_parts, *module.split(".")])
    return ".".join(base_parts) if base_parts else None


def _iter_garden_imports(tree: ast.AST, current_mod: str, is_package: bool) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "garden" or alias.name.startswith("garden."):
                    found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_import(current_mod, is_package, node.level, node.module)
            else:
                base = node.module
            if not base or not (base == "garden" or base.startswith("garden.")):
                continue
            found.append((node.lineno, base))
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base}.{alias.name}"
                if candidate in MODULE_LAYERS:
                    found.append((node.lineno, candidate))
    return found


def check_module_direction(src_root: Path = SRC_ROOT) -> list[str]:
    """Enforce one-way module dependency direction across src/garden/ (ADR-0001).

    Allowed direction: entrypoint (3) -> adapter (2) -> core (1) -> foundation (0).
    Every module under src/garden/ must be classified in MODULE_LAYERS.
    """
    errors: list[str] = []
    for path in _iter_source_files(src_root):
        mod = _module_name_for_path(path, src_root)
        rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        if mod not in MODULE_LAYERS:
            errors.append(
                f"{rel}: unclassified module '{mod}'; register it in "
                "scripts/check_repo_invariants.py MODULE_LAYERS (ADR-0001)"
            )
            continue
        src_layer = MODULE_LAYERS[mod]
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        is_pkg = path.name == "__init__.py"
        for lineno, target in _iter_garden_imports(tree, mod, is_pkg):
            if target == mod or target not in MODULE_LAYERS:
                continue
            dst_layer = MODULE_LAYERS[target]
            if dst_layer > src_layer:
                if (mod, target) in ALLOWED_LEGACY_CORE_EDGES:
                    continue
                errors.append(
                    f"{rel}:{lineno}: forbidden upward import '{mod}' ({_LAYER_NAMES[src_layer]}) "
                    f"-> '{target}' ({_LAYER_NAMES[dst_layer]}); keep dependencies flowing "
                    "entrypoint -> adapter -> core -> foundation (ADR-0001)"
                )
    return errors


_MD_REF_DEF_RE = re.compile(r"(?m)^[ ]{0,3}\[[^\]]+\]:\s*(<[^>\n]+>|\S+)")
_MD_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_MD_FENCE_CLOSE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})[ \t]*$")
_ADR_REF_RE = re.compile(r"\bADR-(\d{4})\b")
_ADR_FILE_RE = re.compile(r"^(\d{4})-.+\.md$")
_SKIP_DIR_NAMES = {".git", "__pycache__", ".venv", "node_modules"}


def _iter_markdown_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in repo_root.rglob("*.md"):
        if any(part in _SKIP_DIR_NAMES for part in path.parts):
            continue
        files.append(path)
    return sorted(files)


def _backtick_run(text: str, start: int) -> int:
    run = 0
    n = len(text)
    while start + run < n and text[start + run] == "`":
        run += 1
    return run


def _blank_non_newlines(chars: list[str], start: int, stop: int) -> None:
    for j in range(start, stop):
        if chars[j] != "\n":
            chars[j] = " "


def _line_body(line: str) -> str:
    if line.endswith("\n"):
        line = line[:-1]
    if line.endswith("\r"):
        line = line[:-1]
    return line


def _fence_line_indexes(text: str) -> set[int]:
    lines = text.splitlines(keepends=True)
    fenced: set[int] = set()
    opener: tuple[str, int] | None = None
    for idx, line in enumerate(lines):
        body = _line_body(line)
        if opener is None:
            match = _MD_FENCE_OPEN_RE.match(body)
            if match is None:
                continue
            marker = match.group(2)
            info = match.group(3)
            if marker[0] == "`" and "`" in info:
                continue
            opener = (marker[0], len(marker))
            fenced.add(idx)
            continue
        fenced.add(idx)
        match = _MD_FENCE_CLOSE_RE.match(body)
        if (
            match is not None
            and match.group(2)[0] == opener[0]
            and len(match.group(2)) >= opener[1]
        ):
            opener = None
    return fenced


def _find_inline_closer(text: str, start: int, fence: int) -> int:
    """Return the closer index, or -1 if the opener is unmatched in this paragraph."""
    i = start
    n = len(text)
    while i < n:
        if text[i] == "\n":
            j = i + 1
            while j < n and text[j] in " \t":
                j += 1
            if j < n and text[j] == "\n":
                return -1
            i += 1
            continue
        if text[i] != "`":
            i += 1
            continue
        run = _backtick_run(text, i)
        if run == fence:
            return i
        i += run
    return -1


def _markdown_without_code(text: str) -> str:
    """Replace fenced and inline code with spaces so line numbers stay aligned."""
    chars = list(text)
    lines = text.splitlines(keepends=True)
    offset = 0
    fenced = _fence_line_indexes(text)
    for idx, line in enumerate(lines):
        if idx in fenced:
            _blank_non_newlines(chars, offset, offset + len(line))
        offset += len(line)

    scanned = "".join(chars)
    i = 0
    n = len(scanned)
    while i < n:
        if scanned[i] != "`":
            i += 1
            continue
        fence = _backtick_run(scanned, i)
        end = _find_inline_closer(scanned, i + fence, fence)
        if end < 0:
            i += fence
            continue
        stop = end + fence
        _blank_non_newlines(chars, i, stop)
        scanned = "".join(chars)
        i = stop
    return "".join(chars)


def _iter_inline_destinations(text: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    i = 0
    n = len(text)
    while i < n:
        marker = text.find("](", i)
        if marker < 0:
            break
        dest_start = marker + 2
        if dest_start >= n:
            break
        if text[dest_start] == "<":
            end = text.find(">", dest_start + 1)
            if end < 0:
                i = dest_start
                continue
            found.append((marker, text[dest_start : end + 1]))
            i = end + 1
            continue
        depth = 0
        j = dest_start
        while j < n:
            ch = text[j]
            if ch in " \t\n":
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            j += 1
        found.append((marker, text[dest_start:j]))
        i = j + 1 if j < n else n
    return found


def _iter_markdown_destinations(text: str) -> list[tuple[int, str]]:
    found = _iter_inline_destinations(text)
    for match in _MD_REF_DEF_RE.finditer(text):
        found.append((match.start(), match.group(1)))
    return found


def _link_target_path(href: str) -> str | None:
    raw = href.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    if not raw or raw.startswith("#") or raw.startswith("//"):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return None
    path_part = unquote(parts.path)
    return path_part or None


def check_doc_references(repo_root: Path = REPO_ROOT) -> list[str]:
    """Fail when Markdown links or ADR-NNNN mentions point at missing files.

    Relative links must resolve inside the repository. Every ADR-NNNN mention
    in Markdown must match docs/adr/NNNN-*.md, and every such ADR file must be
    linked from docs/adr/README.md.
    """
    errors: list[str] = []
    adr_dir = repo_root / "docs" / "adr"
    adr_files: dict[str, Path] = {}
    adr_paths: list[Path] = []
    if adr_dir.is_dir():
        for path in sorted(adr_dir.glob("*.md")):
            match = _ADR_FILE_RE.match(path.name)
            if not match:
                continue
            number = match.group(1)
            adr_paths.append(path)
            previous = adr_files.get(number)
            if previous is not None:
                errors.append(
                    f"docs/adr/{path.name}: ADR-{number} is already used by "
                    f"{previous.name}; keep one file per ADR number"
                )
                continue
            adr_files[number] = path

    readme = adr_dir / "README.md"
    readme_text = readme.read_text(encoding="utf-8") if readme.is_file() else ""
    indexed: set[Path] = set()
    if readme.is_file():
        readme_scanned = _markdown_without_code(readme_text)
        for _start, href in _iter_markdown_destinations(readme_scanned):
            target_rel = _link_target_path(href)
            if target_rel is None:
                continue
            indexed.add((readme.parent / target_rel).resolve())
    for path in adr_paths:
        rel = path.relative_to(repo_root).as_posix()
        number = path.name[:4]
        if path.resolve() not in indexed:
            errors.append(
                f"docs/adr/README.md: ADR-{number} file {rel} is not listed; "
                f"add a link to {path.name} in the ADR index"
            )

    repo_root_resolved = repo_root.resolve()
    for path in _iter_markdown_files(repo_root):
        rel = path.relative_to(repo_root).as_posix()
        original = path.read_text(encoding="utf-8")
        scanned = _markdown_without_code(original)
        for start, href in _iter_markdown_destinations(scanned):
            target_rel = _link_target_path(href)
            if target_rel is None:
                continue
            resolved = (path.parent / target_rel).resolve()
            lineno = _line_of(original, start)
            try:
                resolved.relative_to(repo_root_resolved)
            except ValueError:
                errors.append(
                    f"{rel}:{lineno}: relative link {href!r} escapes the repository; "
                    "point it at a path inside the tree"
                )
                continue
            if not resolved.exists():
                errors.append(
                    f"{rel}:{lineno}: relative link {href!r} does not exist; "
                    "fix the path or add the missing file"
                )
        for match in _ADR_REF_RE.finditer(scanned):
            number = match.group(1)
            if number in adr_files:
                continue
            lineno = _line_of(original, match.start())
            errors.append(
                f"{rel}:{lineno}: ADR-{number} is referenced but "
                f"docs/adr/{number}-*.md is missing; add the ADR file or "
                "point at an existing decision"
            )
    return errors


def run_all_checks(repo_root: Path = REPO_ROOT) -> list[str]:
    src_root = repo_root / "src" / "garden"
    return [
        *check_numeric_bool_guards(src_root),
        *check_cross_module_call_signatures(src_root),
        *check_single_source_helpers(src_root),
        *check_control_plane_workflow_checkout_credentials(repo_root=repo_root),
        *check_catalog_hub_resolution(repo_root),
        *check_worker_version_alignment(repo_root),
        *check_current_doc_version_pins(repo_root),
        *check_doc_references(repo_root),
        *check_pyproject_packages(repo_root),
        *check_module_direction(src_root),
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
