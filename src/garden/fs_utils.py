"""Shared atomic private file I/O and strict numeric type guards."""

from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
from typing import Any


def is_strict_int(value: Any) -> bool:
    """Return True only for an actual integer (never bool)."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_finite_number(value: Any) -> bool:
    """Return True only for a finite int/float (never bool, NaN, or ±inf)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def ensure_no_symlink_subpath(root: Path, rel_path: str | Path) -> Path:
    """Resolve `root / rel_path` while refusing symlinks at every path component under `root`.

    Prevents parent-directory symlink escapes when writing private state or inbox outputs.
    """
    resolved_root = root.resolve()
    rel = Path(rel_path)
    if rel.is_absolute():
        raise ValueError(f"path must be relative to {resolved_root}: {rel_path}")
    cur = resolved_root
    for part in rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"path escapes root {resolved_root}: {rel_path}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing to traverse symlink path component: {cur}")
    resolved_target = cur.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(f"path escapes root {resolved_root}: {resolved_target}")
    return cur


def atomic_write_private_bytes(path: Path, payload: bytes) -> None:
    """Atomically write `payload` to `path` with mode 0600, fsync, and symlink refusal.

    Single source of truth for persisting local worker/state files safely.
    """
    if path.is_symlink():
        raise ValueError(f"refusing to write symlink file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(tmp_fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(tmp_fd, view[written:])
            if n <= 0:
                raise OSError(f"short write to temporary file: {tmp_path}")
            written += n
        os.fsync(tmp_fd)
    except Exception:
        try:
            os.close(tmp_fd)
        except OSError:
            pass
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(tmp_fd)
    os.replace(tmp_path, path)
