"""Retrospective past-case replay verification gate (`garden replay`, Core layer)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

from garden.env_sanitize import build_allowed_env
from garden.fs_utils import (
    atomic_write_private_bytes,
    ensure_no_symlink_subpath,
    is_strict_int,
)
from garden.git_utils import GitError, git_run, repo_root


REPLAY_SCHEMA = "garden-replay/1"
VALID_CASE_KINDS = ("git_ref", "directory")
DEFAULT_INCONCLUSIVE_EXIT_CODES: tuple[int, ...] = (75,)
DEFAULT_TIMEOUT_SEC = 120
MAX_STDERR_EXCERPT_CHARS = 800

REPLAY_EXIT_CODES: dict[str, int] = {
    "passed": 0,
    "failed": 1,
    "inconclusive": 3,
}


@dataclass(frozen=True)
class ReplayCase:
    kind: str  # "git_ref" | "directory"
    ref: str
    label: str = ""

    def display_label(self) -> str:
        return self.label.strip() or self.ref


def evaluate_replay_gate(
    fail_results: Sequence[dict[str, Any]],
    pass_results: Sequence[dict[str, Any]],
    *,
    check_command: Sequence[str],
) -> tuple[str, str]:
    """Pure decision gate enforcing `INV-REPLAY-GATE-SOUNDNESS`.

    Returns `(verdict, reason)` where verdict is one of:
    - `"passed"`: non-empty fail_cases & pass_cases, all fail_cases detected, all pass_cases passed.
    - `"failed"`: at least one missed failure or false positive (and no inconclusive case).
    - `"inconclusive"`: empty command/cases, or any environment/setup/timeout/inconclusive error.
    """
    if not check_command:
        return "inconclusive", "empty_check_command"
    if not fail_results:
        return "inconclusive", "empty_fail_cases"
    if not pass_results:
        return "inconclusive", "empty_pass_cases"
    if any(r.get("outcome") == "inconclusive" for r in fail_results) or any(
        r.get("outcome") == "inconclusive" for r in pass_results
    ):
        return "inconclusive", "case_inconclusive"
    missed = sum(1 for r in fail_results if r.get("outcome") != "detected")
    false_pos = sum(1 for r in pass_results if r.get("outcome") != "passed")
    if missed > 0 or false_pos > 0:
        parts: list[str] = []
        if missed > 0:
            parts.append(f"missed={missed}")
        if false_pos > 0:
            parts.append(f"false_positive={false_pos}")
        return "failed", ",".join(parts)
    return "passed", "all_cases_verified"


def _copy_overlay_entry(src_root: Path, dst_root: Path, rel_path: str) -> None:
    src = ensure_no_symlink_subpath(src_root, rel_path)
    dst = ensure_no_symlink_subpath(dst_root, rel_path)
    if not src.exists():
        raise FileNotFoundError(f"overlay path does not exist: {rel_path}")
    if src.is_dir():
        if dst.exists() and not dst.is_dir():
            dst.unlink()
        dst.mkdir(parents=True, exist_ok=True)
        for item in sorted(src.rglob("*")):
            if "__pycache__" in item.parts or item.is_symlink():
                continue
            sub_rel = item.relative_to(src)
            target_item = dst / sub_rel
            if item.is_dir():
                target_item.mkdir(parents=True, exist_ok=True)
            elif item.is_file():
                target_item.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target_item)
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        raise ValueError(f"overlay path must be a regular file or directory: {rel_path}")


def _copy_fixture_dir(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        if "__pycache__" in item.parts or item.is_symlink():
            continue
        sub_rel = item.relative_to(src)
        target_item = dst / sub_rel
        if item.is_dir():
            target_item.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target_item.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target_item)


def _run_single_case(
    *,
    case: ReplayCase,
    expected: str,  # "fail" | "pass"
    target_root: Path,
    git_root: Path | None,
    check_command: Sequence[str],
    overlay_paths: Sequence[str],
    inconclusive_exit_codes: set[int],
    timeout_sec: int,
    env: dict[str, str],
) -> dict[str, Any]:
    started = time.monotonic()
    label = case.display_label()
    base_result: dict[str, Any] = {
        "label": label,
        "kind": case.kind,
        "ref": case.ref,
        "expected": expected,
        "resolved_commit": None,
        "exit_code": None,
        "outcome": "inconclusive",
        "duration_sec": 0.0,
        "stderr_excerpt": "",
    }
    if case.kind not in VALID_CASE_KINDS:
        base_result["stderr_excerpt"] = f"invalid case kind: {case.kind!r}"
        return base_result

    with tempfile.TemporaryDirectory(prefix="garden-replay-") as tmp_str:
        tmp_dir = Path(tmp_str)
        case_dir = tmp_dir / "work"
        worktree_added = False
        try:
            if case.kind == "git_ref":
                if git_root is None:
                    base_result["stderr_excerpt"] = (
                        f"target_root is not a git repository: {target_root}"
                    )
                    return base_result
                rev = git_run(git_root, "rev-parse", "--verify", f"{case.ref}^{{commit}}")
                if rev.returncode != 0:
                    base_result["stderr_excerpt"] = (
                        (rev.stderr or rev.stdout or f"unknown git ref: {case.ref}")
                        .strip()[:MAX_STDERR_EXCERPT_CHARS]
                    )
                    return base_result
                sha = rev.stdout.strip()
                base_result["resolved_commit"] = sha
                wt = git_run(git_root, "worktree", "add", "--detach", str(case_dir), sha)
                if wt.returncode != 0:
                    base_result["stderr_excerpt"] = (
                        (wt.stderr or wt.stdout or "git worktree add failed")
                        .strip()[:MAX_STDERR_EXCERPT_CHARS]
                    )
                    return base_result
                worktree_added = True
            else:
                src_dir = Path(case.ref)
                if not src_dir.is_absolute():
                    src_dir = (target_root / src_dir).resolve()
                if not src_dir.is_dir():
                    base_result["stderr_excerpt"] = f"fixture directory not found: {src_dir}"
                    return base_result
                _copy_fixture_dir(src_dir, case_dir)

            for rel in overlay_paths:
                _copy_overlay_entry(target_root, case_dir, rel)

            try:
                proc = subprocess.run(
                    list(check_command),
                    cwd=case_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except (FileNotFoundError, PermissionError, OSError) as error:
                base_result["stderr_excerpt"] = str(error)[:MAX_STDERR_EXCERPT_CHARS]
                return base_result
            except subprocess.TimeoutExpired as error:
                base_result["stderr_excerpt"] = (
                    f"command timed out after {timeout_sec}s: {error}"
                )[:MAX_STDERR_EXCERPT_CHARS]
                return base_result

            rc = proc.returncode
            base_result["exit_code"] = rc
            excerpt = (proc.stderr or proc.stdout or "").strip()
            base_result["stderr_excerpt"] = excerpt[:MAX_STDERR_EXCERPT_CHARS]

            if rc in inconclusive_exit_codes:
                base_result["outcome"] = "inconclusive"
            elif expected == "fail":
                base_result["outcome"] = "detected" if rc != 0 else "missed"
            else:
                base_result["outcome"] = "passed" if rc == 0 else "false_positive"
            return base_result
        except (OSError, ValueError, GitError) as error:
            base_result["stderr_excerpt"] = str(error)[:MAX_STDERR_EXCERPT_CHARS]
            return base_result
        finally:
            base_result["duration_sec"] = round(time.monotonic() - started, 3)
            if worktree_added and git_root is not None:
                git_run(git_root, "worktree", "remove", "--force", str(case_dir))


def run_replay(
    target_root: Path,
    *,
    check_command: Sequence[str],
    fail_cases: Sequence[ReplayCase],
    pass_cases: Sequence[ReplayCase],
    overlay_paths: Sequence[str] = (),
    inconclusive_exit_codes: Collection[int] = DEFAULT_INCONCLUSIVE_EXIT_CODES,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    env_allow: Collection[str] = (),
    evidence_out: Path | None = None,
) -> dict[str, Any]:
    """Execute retrospective replay verification across fail_cases and pass_cases."""
    if not is_strict_int(timeout_sec) or timeout_sec <= 0:
        raise ValueError("timeout_sec must be a positive integer")
    inc_codes: set[int] = set()
    for code in inconclusive_exit_codes:
        if not is_strict_int(code):
            raise ValueError(f"inconclusive_exit_codes must contain integers, got {code!r}")
        inc_codes.add(code)

    resolved_target = target_root.resolve()
    cmd = [str(tok) for tok in check_command if str(tok)]
    overlays = [str(p).strip() for p in overlay_paths if str(p).strip()]

    git_root: Path | None = None
    if any(c.kind == "git_ref" for c in (*fail_cases, *pass_cases)):
        try:
            git_root = repo_root(resolved_target).resolve()
        except GitError:
            git_root = None

    env = build_allowed_env(kind="check", env_allow=env_allow)

    fail_results: list[dict[str, Any]] = []
    pass_results: list[dict[str, Any]] = []
    if cmd and fail_cases and pass_cases:
        for case in fail_cases:
            fail_results.append(
                _run_single_case(
                    case=case,
                    expected="fail",
                    target_root=resolved_target,
                    git_root=git_root,
                    check_command=cmd,
                    overlay_paths=overlays,
                    inconclusive_exit_codes=inc_codes,
                    timeout_sec=timeout_sec,
                    env=env,
                )
            )
        for case in pass_cases:
            pass_results.append(
                _run_single_case(
                    case=case,
                    expected="pass",
                    target_root=resolved_target,
                    git_root=git_root,
                    check_command=cmd,
                    overlay_paths=overlays,
                    inconclusive_exit_codes=inc_codes,
                    timeout_sec=timeout_sec,
                    env=env,
                )
            )

    verdict, reason = evaluate_replay_gate(fail_results, pass_results, check_command=cmd)
    exit_code = REPLAY_EXIT_CODES[verdict]

    result: dict[str, Any] = {
        "schema": REPLAY_SCHEMA,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target_root": str(resolved_target),
        "verdict": verdict,
        "exit_code": exit_code,
        "reason": reason,
        "check_command": cmd,
        "overlay_paths": overlays,
        "inconclusive_exit_codes": sorted(inc_codes),
        "fail_cases": fail_results,
        "pass_cases": pass_results,
        "summary": {
            "fail_total": len(fail_results),
            "fail_detected": sum(1 for r in fail_results if r["outcome"] == "detected"),
            "fail_missed": sum(1 for r in fail_results if r["outcome"] == "missed"),
            "pass_total": len(pass_results),
            "pass_passed": sum(1 for r in pass_results if r["outcome"] == "passed"),
            "pass_false_positive": sum(1 for r in pass_results if r["outcome"] == "false_positive"),
            "inconclusive_total": sum(
                1 for r in (*fail_results, *pass_results) if r["outcome"] == "inconclusive"
            ),
        },
    }

    if evidence_out is not None:
        out_path = evidence_out.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        atomic_write_private_bytes(out_path, payload)
        result["evidence_path"] = str(out_path)

    return result


def load_replay_spec(spec_path: Path) -> dict[str, Any]:
    """Load a replay specification JSON file."""
    raw = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("replay spec must be a JSON object")

    def _parse_cases(items: Any, field: str) -> list[ReplayCase]:
        if items is None:
            return []
        if not isinstance(items, list):
            raise ValueError(f"replay spec '{field}' must be a list")
        cases: list[ReplayCase] = []
        for entry in items:
            if isinstance(entry, str):
                cases.append(ReplayCase(kind="git_ref", ref=entry))
            elif isinstance(entry, dict):
                kind = str(entry.get("kind") or "git_ref")
                ref = str(entry.get("ref") or "").strip()
                label = str(entry.get("label") or "")
                if not ref:
                    raise ValueError(f"replay spec '{field}' entry missing non-empty 'ref'")
                cases.append(ReplayCase(kind=kind, ref=ref, label=label))
            else:
                raise ValueError(f"invalid entry in replay spec '{field}'")
        return cases

    raw_cmd = raw.get("check_command")
    if not isinstance(raw_cmd, list) or not all(isinstance(c, str) for c in raw_cmd):
        raise ValueError("replay spec 'check_command' must be a list of strings")

    raw_overlays = raw.get("overlay_paths") or []
    if not isinstance(raw_overlays, list) or not all(isinstance(p, str) for p in raw_overlays):
        raise ValueError("replay spec 'overlay_paths' must be a list of strings")

    raw_inc = raw.get("inconclusive_exit_codes", list(DEFAULT_INCONCLUSIVE_EXIT_CODES))
    if not isinstance(raw_inc, list) or not all(is_strict_int(c) for c in raw_inc):
        raise ValueError("replay spec 'inconclusive_exit_codes' must be a list of integers")

    timeout = raw.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
    if not is_strict_int(timeout) or timeout <= 0:
        raise ValueError("replay spec 'timeout_sec' must be a positive integer")

    raw_env_allow = raw.get("env_allow") or []
    if not isinstance(raw_env_allow, list) or not all(isinstance(k, str) for k in raw_env_allow):
        raise ValueError("replay spec 'env_allow' must be a list of strings")

    return {
        "check_command": list(raw_cmd),
        "fail_cases": _parse_cases(raw.get("fail_cases"), "fail_cases"),
        "pass_cases": _parse_cases(raw.get("pass_cases"), "pass_cases"),
        "overlay_paths": list(raw_overlays),
        "inconclusive_exit_codes": list(raw_inc),
        "timeout_sec": timeout,
        "env_allow": list(raw_env_allow),
    }
