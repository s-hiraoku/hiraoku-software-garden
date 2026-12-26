"""Whether two changes to the same files are independent (worker-schedule design §5.6).

A file is split into units: the top-level definitions and imported names of a Python file, or
the sections of a Markdown file. Whatever cannot be decided is a reason to wait, so an empty
list of reasons is the only proof of independence.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Mapping
from dataclasses import dataclass
import re

SPLITTABLE = (".py", ".md")
# What belongs to no named unit: other statements, the text before the first heading.
_REST = "<rest>"
_SECTION_SEP = " > "
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t#]*$")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class _Unit:
    text: str
    names: frozenset[str] = frozenset()  # identifiers it refers to
    kind: str = ""  # "import", or "state" for a module variable that code could change
    binds: frozenset[str] = frozenset()  # variables set by module code that is not split


def _names(node: ast.AST) -> frozenset[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            found.add(child.id)
        elif isinstance(child, ast.Attribute):
            found.add(child.attr)
        elif isinstance(child, ast.alias):
            found.add(child.name.rpartition(".")[2])
    return frozenset(found)


def _is_constant(node: ast.expr | None) -> bool:
    if isinstance(node, ast.Tuple):
        return all(_is_constant(item) for item in node.elts)
    return isinstance(node, ast.Constant)


def _python_units(text: str) -> dict[str, _Unit]:
    tree = ast.parse(text)
    lines = text.split("\n")
    rebound = {name for n in ast.walk(tree) if isinstance(n, ast.Global) for name in n.names}
    units: dict[str, _Unit] = {}
    rest = _Unit("")

    def _add(name: str, unit: _Unit) -> None:
        if name in units or name == "*":
            raise ValueError(f"{name} has no single definition")
        units[name] = unit

    for node in tree.body:
        decorators = getattr(node, "decorator_list", [])
        start = min([node.lineno, *(d.lineno for d in decorators)])
        source = "\n".join(lines[start - 1 : node.end_lineno])
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _add(node.name, _Unit(source, _names(node)))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module = "." * getattr(node, "level", 0) + (getattr(node, "module", None) or "")
            for alias in node.names:
                _add(
                    alias.asname or alias.name.partition(".")[0],
                    _Unit(f"{module}:{alias.name}", _names(alias), "import"),
                )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and all(
            isinstance(target, ast.Name) for target in targets
        ):
            for name in (target.id for target in targets if isinstance(target, ast.Name)):
                fixed = _is_constant(node.value) and name not in rebound
                _add(name, _Unit(source, _names(node), "" if fixed else "state"))
        else:
            binds = {
                child.id
                for child in ast.walk(node)
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
            }
            rest = _Unit(
                f"{rest.text}\n{source}", rest.names | _names(node), binds=rest.binds | binds
            )
    return {**units, _REST: rest}


def _markdown_units(text: str) -> dict[str, _Unit]:
    bodies: dict[str, list[str]] = {_REST: []}
    path: list[tuple[int, str]] = []
    current = _REST
    fence = ""
    for line in text.split("\n"):
        mark = _FENCE_RE.match(line)
        heading = None if fence else _HEADING_RE.match(line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and not mark[2].strip():
            fence = ""
        elif heading:
            level = len(heading[1])
            path = [entry for entry in path if entry[0] < level] + [(level, heading[2])]
            current = _SECTION_SEP.join(title for _, title in path)
            if current in bodies:
                raise ValueError(f"two sections named {current}")
            bodies[current] = []
        bodies[current].append(line)
    return {key: _Unit("\n".join(body).rstrip()) for key, body in bodies.items()}


def _state(units: Mapping[str, _Unit]) -> set[str]:
    """Module variables that code could change."""
    rest = units[_REST].binds if _REST in units else frozenset()
    return {key for key, unit in units.items() if unit.kind == "state"} | rest


def _references(units: Mapping[str, _Unit], keys: Collection[str]) -> set[str]:
    """What the units `keys` refer to, with the original name of an import used by its alias."""
    found = {name for key in keys if key in units for name in units[key].names}
    return found | _original_names(units, found)


def _original_names(units: Mapping[str, _Unit], used: Collection[str]) -> set[str]:
    return {
        name
        for key in used
        if key in units and units[key].kind == "import"
        for name in units[key].names
    }


def _section_reasons(path: str, wanted: str, units: Collection[str], changed: set[str]) -> set[str]:
    title = wanted.lstrip("#").strip()
    found = [key for key in units if f"{_SECTION_SEP}{key}".endswith(_SECTION_SEP + title)]
    if len(found) != 1:
        return {f"unit_not_found:{path}::{wanted}"}
    own = found[0] + _SECTION_SEP
    # A section and the sections under it are one place.
    if any((k + _SECTION_SEP).startswith(own) or own.startswith(k + _SECTION_SEP) for k in changed):
        return {f"same_unit:{path}::{found[0]}"}
    return set()


def independence_reasons(
    *,
    planned: Mapping[str, tuple[str | None, Collection[str]]],
    uses: Collection[str],
    changes: Mapping[str, tuple[str | None, str | None]],
) -> list[str]:
    """Why a planned change must wait for a pull request; empty when they are independent.

    `planned` maps each file to its present text and the units to be edited or added, `changes`
    each file of the pull request to its text before and after. A text is None when the file does
    not exist. Python names are compared across all the files, shared or not.
    """
    reasons: set[str] = set()

    def _split(path: str, text: str | None) -> dict[str, _Unit]:
        try:
            return (_python_units if path.endswith(".py") else _markdown_units)(text or "")
        except (SyntaxError, ValueError):
            reasons.add(f"unparsable:{path}")
            return {}

    changed: dict[str, set[str]] = {}
    imported: dict[str, set[str]] = {}  # added imports, which matter only inside their own file
    pr_names: set[str] = set()  # Python names the pull request adds, removes or changes
    pr_uses: set[str] = set()  # what those definitions refer to
    names: set[str] = set()  # the same two for the planned change
    refers = set(uses)
    state: set[str] = set()
    for path, (base, head) in changes.items():
        before, after = _split(path, base), _split(path, head)
        changed[path] = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        if path.endswith(".py"):
            imported[path] = {
                key
                for key in changed[path]
                if key not in before and after[key].kind == "import"
                and not path.endswith("__init__.py")  # its imports are the package's interface
            }
            pr_names |= changed[path] - imported[path] - {_REST}
            pr_uses |= _references(before, changed[path]) | _references(after, changed[path])
            state |= _state(before) | _state(after)
            if base is not None and _REST in changed[path]:
                # It may define names that other files use, and which ones is unknown.
                reasons.add(f"module_level_changed:{path}")

    for path, (text, wanted) in planned.items():
        units = _split(path, text)
        if path in changes:
            if None in (text, *changes[path]):
                reasons.add(f"new_or_removed_file:{path}")
            if _REST in changed[path]:
                reasons.add(f"module_level_changed:{path}")
        if path.endswith(".py"):
            own = {name.partition(".")[0] for name in wanted}
            names |= own
            needed = _references(units, own) | _original_names(units, uses)
            reasons |= {
                f"uses_changed:{path}::{name}"
                for name in (needed | set(uses)) & imported.get(path, set())
            }
            refers |= needed
            state |= _state(units)
        else:
            for section in wanted:
                reasons |= _section_reasons(path, section, units, changed.get(path, set()) - {_REST})

    for reason, found in (
        ("same_unit", names & pr_names),
        ("used_by_pr", names & pr_uses),
        ("uses_changed", refers & pr_names),
        ("shared_state", refers & pr_uses & state),
    ):
        reasons |= {f"{reason}:{name}" for name in found}
    return sorted(reasons)
