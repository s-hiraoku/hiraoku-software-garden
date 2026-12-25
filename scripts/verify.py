#!/usr/bin/env python3
"""Single-command repository verification runner (`python3 scripts/verify.py`).

Runs the exact same 4 verification steps executed by Nursery CI:
  1. Static repository invariant checks (`scripts/check_repo_invariants.py`)
  2. Catalog compatibility tests (`python3 -m unittest test_garden.py -v`)
  3. Full unit and integration test suite (`python3 -m unittest discover -s tests -v`)
  4. Bounded exhaustive formal invariant verifier (`verify_invariants.py`)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]

STEPS: tuple[tuple[str, list[str]], ...] = (
    ("static repo invariants", [sys.executable, "scripts/check_repo_invariants.py"]),
    ("catalog compatibility tests", [sys.executable, "-m", "unittest", "test_garden.py", "-v"]),
    (
        "full unit and integration test suite",
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
    ),
    (
        "bounded exhaustive formal verifier",
        [
            sys.executable,
            ".agents/skills/formal-verify-garden-engine/scripts/verify_invariants.py",
        ],
    ),
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all Nursery CI verification checks.")
    parser.add_argument(
        "--keep-home",
        action="store_true",
        help="keep the caller's HOME instead of isolating with an empty temporary HOME",
    )
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="garden-verify-home-") as tmp_home:
        env = dict(os.environ)
        if not args.keep_home:
            env["HOME"] = tmp_home
            env["GIT_CONFIG_NOSYSTEM"] = "1"
        for label, cmd in STEPS:
            print(f"==> {label}: {' '.join(cmd)}", flush=True)
            proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False)
            if proc.returncode != 0:
                print(
                    f"FAIL: {label} exited with code {proc.returncode}",
                    file=sys.stderr,
                    flush=True,
                )
                return proc.returncode
    print("verify: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
