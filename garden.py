"""Backwards-compatible entry point delegating to src/garden/cli.py.

When invoked via `python3 garden.py` or imported from repository root (e.g.
`python3 -m unittest`), repository root sits ahead of `src/` on `sys.path`.
Setting `__path__` exposes `src/garden/` as a package seamlessly so both
`python3 garden.py ...` and `from garden.<module> import ...` work reliably.
"""

from __future__ import annotations

import ast
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = (_REPO_ROOT / "src").resolve()
_PKG_DIR = (_SRC_DIR / "garden").resolve()

__path__ = [str(_PKG_DIR)]


def _read_canonical_version() -> str:
    """Read ``__version__`` from ``src/garden/__init__.py``.

    The repository root sits ahead of ``src/`` on ``sys.path``, so this module
    is what ``import garden`` loads. It must not keep a second version literal.
    """
    init_py = _PKG_DIR / "__init__.py"
    origin = str(init_py)
    try:
        tree = ast.parse(init_py.read_text(encoding="utf-8"), filename=origin)
    except OSError as exc:
        raise RuntimeError(f"{origin}: cannot read canonical __version__") from exc
    except SyntaxError as exc:
        raise RuntimeError(f"{origin}: cannot parse canonical __version__") from exc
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
                raise RuntimeError(
                    f"{origin}: __version__ must be a string literal"
                ) from exc
            if not isinstance(value, str) or not value:
                raise RuntimeError(f"{origin}: __version__ must be a non-empty string")
            found = value
    if found is None:
        raise RuntimeError(f"{origin}: __version__ assignment not found")
    return found


__version__ = _read_canonical_version()


def _ensure_src_on_path() -> None:
    src_str = str(_SRC_DIR)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)


def main() -> int:
    _ensure_src_on_path()
    from garden.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
