"""Retrospective past-case replay verification gate (`garden replay`, Core layer)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any

from garden.core.env_sanitize import build_allowed_env
from garden.core.fs_utils import (
    atomic_write_private_bytes,
    ensure_no_symlink_subpath,
    is_strict_int,
)
from garden.core.git_utils import GitError


REPLAY_SCHEMA = "garden-replay/1"
VALID_CASE_KINDS = ("git_ref", "directory")
DEFAULT_INCONCLUSIVE_EXIT_CODES: tuple[int, ...] = (75,)
DEFAULT_TIMEOUT_SEC = 120
MAX_STDERR_EXCERPT_CHARS = 800

_GIT_REPO_OVERRIDE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
    }
)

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


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_REPO_OVERRIDE_ENV_KEYS}


def _git_run_clean(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def _discover_git_root(path: Path) -> Path | None:
    proc = _git_run_clean(path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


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
    if not check_command or not str(check_command[0]):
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


def _copy_regular_file_replacing_dest(src_file: Path, dst_root: Path, dst_rel: str) -> None:
    dst = ensure_no_symlink_subpath(dst_root, dst_rel)
    if dst.is_symlink():
        raise ValueError(f"refusing to overwrite symlink in replay worktree: {dst_rel}")
    if dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_file, dst)


def _copy_tree_no_symlinks(src_dir: Path, dst_root: Path, dst_rel_prefix: str = "") -> None:
    """Copy a directory tree strictly rejecting symlinks in both source and destination."""
    if dst_rel_prefix:
        root_dst = ensure_no_symlink_subpath(dst_root, dst_rel_prefix)
        if root_dst.is_symlink():
            raise ValueError(f"refusing to overlay onto symlink: {dst_rel_prefix}")
        if root_dst.exists() and not root_dst.is_dir():
            root_dst.unlink()
        root_dst.mkdir(parents=True, exist_ok=True)
    else:
        dst_root.mkdir(parents=True, exist_ok=True)

    for current, dirnames, filenames in os.walk(src_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        cur_path = Path(current)
        for dname in dirnames:
            item = cur_path / dname
            rel_under_src = item.relative_to(src_dir).as_posix()
            if item.is_symlink():
                raise ValueError(f"unsupported symlink in replay source: {rel_under_src}")
            dst_rel = f"{dst_rel_prefix}/{rel_under_src}" if dst_rel_prefix else rel_under_src
            dst_item = ensure_no_symlink_subpath(dst_root, dst_rel)
            if dst_item.is_symlink():
                raise ValueError(f"refusing to traverse symlink in replay worktree: {dst_rel}")
            if dst_item.exists() and not dst_item.is_dir():
                dst_item.unlink()
            dst_item.mkdir(parents=True, exist_ok=True)
        for fname in sorted(filenames):
            item = cur_path / fname
            rel_under_src = item.relative_to(src_dir).as_posix()
            if item.is_symlink():
                raise ValueError(f"unsupported symlink in replay source: {rel_under_src}")
            if not item.is_file():
                continue
            dst_rel = f"{dst_rel_prefix}/{rel_under_src}" if dst_rel_prefix else rel_under_src
            _copy_regular_file_replacing_dest(item, dst_root, dst_rel)


def _copy_overlay_entry(src_root: Path, dst_root: Path, rel_path: str) -> None:
    src = ensure_no_symlink_subpath(src_root, rel_path)
    norm_rel = src.relative_to(src_root.resolve()).as_posix()
    if not src.exists():
        raise FileNotFoundError(f"overlay path does not exist: {rel_path}")
    if src.is_dir():
        _copy_tree_no_symlinks(src, dst_root, norm_rel)
    elif src.is_file():
        _copy_regular_file_replacing_dest(src, dst_root, norm_rel)
    else:
        raise ValueError(f"overlay path must be a regular file or directory: {rel_path}")


def _run_subprocess_with_group_kill(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
) -> tuple[int, str, str]:
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    use_new_session = os.name == "posix"
    if use_new_session:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        if use_new_session:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.communicate()
        raise


def _run_single_case(
    *,
    case: ReplayCase,
    expected: str,  # "fail" | "pass"
    target_root: Path,
    overlay_snapshot_root: Path | None,
    git_root: Path | None,
    check_command: list[str],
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
                rev = _git_run_clean(git_root, "rev-parse", "--verify", f"{case.ref}^{{commit}}")
                if rev.returncode != 0:
                    base_result["stderr_excerpt"] = (
                        (rev.stderr or rev.stdout or f"unknown git ref: {case.ref}")
                        .strip()[:MAX_STDERR_EXCERPT_CHARS]
                    )
                    return base_result
                sha = rev.stdout.strip()
                base_result["resolved_commit"] = sha
                wt = _git_run_clean(git_root, "worktree", "add", "--detach", str(case_dir), sha)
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
                _copy_tree_no_symlinks(src_dir, case_dir)

            if overlay_paths and overlay_snapshot_root is not None:
                for rel in overlay_paths:
                    _copy_overlay_entry(overlay_snapshot_root, case_dir, rel)

            try:
                rc, stdout, stderr = _run_subprocess_with_group_kill(
                    check_command,
                    cwd=case_dir,
                    env=env,
                    timeout_sec=timeout_sec,
                )
            except (FileNotFoundError, PermissionError, OSError) as error:
                base_result["stderr_excerpt"] = str(error)[:MAX_STDERR_EXCERPT_CHARS]
                return base_result
            except subprocess.TimeoutExpired as error:
                base_result["stderr_excerpt"] = (
                    f"command timed out after {timeout_sec}s: {error}"
                )[:MAX_STDERR_EXCERPT_CHARS]
                return base_result

            base_result["exit_code"] = rc
            excerpt = (stderr or stdout or "").strip()
            base_result["stderr_excerpt"] = excerpt[:MAX_STDERR_EXCERPT_CHARS]

            # Treat explicit inconclusive codes, signal terminations (<0), and shell
            # non-executable/not-found/signal crash codes (>=126) as inconclusive.
            if rc in inconclusive_exit_codes or rc < 0 or rc >= 126:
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
                _git_run_clean(git_root, "worktree", "remove", "--force", str(case_dir))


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
    # Preserve intentional empty-string arguments; only reject empty executable in the gate.
    cmd = [str(tok) for tok in check_command]
    overlays = [str(p).strip() for p in overlay_paths if str(p).strip()]

    git_root: Path | None = None
    if any(c.kind == "git_ref" for c in (*fail_cases, *pass_cases)):
        git_root = _discover_git_root(resolved_target)

    env = build_allowed_env(kind="check", env_allow=env_allow)

    fail_results: list[dict[str, Any]] = []
    pass_results: list[dict[str, Any]] = []
    if cmd and cmd[0] and fail_cases and pass_cases:
        with tempfile.TemporaryDirectory(prefix="garden-replay-overlay-") as ov_tmp:
            overlay_snapshot = Path(ov_tmp)
            snapshot_error: str | None = None
            for rel in overlays:
                try:
                    _copy_overlay_entry(resolved_target, overlay_snapshot, rel)
                except (OSError, ValueError) as error:
                    snapshot_error = str(error)[:MAX_STDERR_EXCERPT_CHARS]
                    break

            for case in fail_cases:
                if snapshot_error is not None:
                    fail_results.append(
                        {
                            "label": case.display_label(),
                            "kind": case.kind,
                            "ref": case.ref,
                            "expected": "fail",
                            "resolved_commit": None,
                            "exit_code": None,
                            "outcome": "inconclusive",
                            "duration_sec": 0.0,
                            "stderr_excerpt": snapshot_error,
                        }
                    )
                    continue
                fail_results.append(
                    _run_single_case(
                        case=case,
                        expected="fail",
                        target_root=resolved_target,
                        overlay_snapshot_root=overlay_snapshot if overlays else None,
                        git_root=git_root,
                        check_command=cmd,
                        overlay_paths=overlays,
                        inconclusive_exit_codes=inc_codes,
                        timeout_sec=timeout_sec,
                        env=env,
                    )
                )
            for case in pass_cases:
                if snapshot_error is not None:
                    pass_results.append(
                        {
                            "label": case.display_label(),
                            "kind": case.kind,
                            "ref": case.ref,
                            "expected": "pass",
                            "resolved_commit": None,
                            "exit_code": None,
                            "outcome": "inconclusive",
                            "duration_sec": 0.0,
                            "stderr_excerpt": snapshot_error,
                        }
                    )
                    continue
                pass_results.append(
                    _run_single_case(
                        case=case,
                        expected="pass",
                        target_root=resolved_target,
                        overlay_snapshot_root=overlay_snapshot if overlays else None,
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
        # Resolve only the parent directory so a final-component symlink is rejected by atomic_write_private_bytes.
        out_path = evidence_out.parent.resolve() / evidence_out.name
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
                raw_kind = entry.get("kind")
                kind = "git_ref" if raw_kind is None else str(raw_kind)
                if kind not in VALID_CASE_KINDS:
                    raise ValueError(
                        f"replay spec '{field}' has unsupported kind {kind!r}; "
                        f"expected one of {', '.join(VALID_CASE_KINDS)}"
                    )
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
