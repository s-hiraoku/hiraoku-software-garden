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
