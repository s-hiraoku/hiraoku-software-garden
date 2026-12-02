"""Run Artifacts writer and structured summary renderer (.garden/runs/<run-id>/)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any
from urllib import parse as urllib_parse


PR_TRIGGER_EVENTS: frozenset[str] = frozenset(
    {"pull_request", "pull_request_target", "issue_comment"}
)
_SCP_REMOTE_RE = re.compile(
    r"^(?:[^@\s/]+@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>[^/\s].*)$"
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _remote_web_base_url(remote: str | None) -> str | None:
    """Convert a GitHub/GHE Git remote URL to a clean web base URL (never leaking credentials)."""
    raw = str(remote or "").strip()
    if not raw:
        return None

    scheme = "https"
    host = ""
    port: int | None = None
    path_str = ""
    if "://" in raw:
        parsed = urllib_parse.urlparse(raw)
        raw_scheme = parsed.scheme.lower()
        if raw_scheme not in ("http", "https", "ssh", "git"):
            return None
        scheme = "http" if raw_scheme == "http" else "https"
        host = (parsed.hostname or "").strip().lower()
        try:
            port = parsed.port
        except ValueError:
            return None
        path_str = parsed.path or ""
    else:
        scp = _SCP_REMOTE_RE.match(raw)
        if not scp:
            return None
        host = scp.group("host").strip().lower()
        path_str = scp.group("path")

    if not host or "." not in host or any(ch.isspace() for ch in host):
        return None
    segments = [seg for seg in path_str.strip("/").split("/") if seg]
    if len(segments) < 2:
        return None
    owner = segments[0]
    repo = segments[1][:-4] if segments[1].endswith(".git") else segments[1]
    if not owner or not repo:
        return None

    host_part = f"{host}:{port}" if port is not None and port not in (80, 443) else host
    owner_q = urllib_parse.quote(owner, safe="")
    repo_q = urllib_parse.quote(repo, safe="")
    return f"{scheme}://{host_part}/{owner_q}/{repo_q}"


def _spec_blob_url(
    web_base: str | None, spec: dict[str, Any], *, line: int | None = None
) -> str | None:
    """Build a GitHub/GHE blob URL pinned to the spec's approval_commit and optional line."""
    if not web_base or not isinstance(spec, dict):
        return None
    commit = str(spec.get("approval_commit") or "").strip()
    rel_path = str(spec.get("path") or "").strip().replace("\\", "/")
    while rel_path.startswith("./"):
        rel_path = rel_path[2:]
    rel_path = rel_path.lstrip("/")
    if not _COMMIT_SHA_RE.match(commit) or not rel_path or ".." in rel_path.split("/"):
        return None
    encoded_path = urllib_parse.quote(rel_path, safe="/")
    url = f"{web_base}/blob/{commit}/{encoded_path}"
    if isinstance(line, int) and not isinstance(line, bool) and line > 0:
        url = f"{url}#L{line}"
    return url


def detect_workflow_run_url() -> str | None:
    """Build the GitHub Actions workflow run URL when executing inside GitHub Actions."""
    server = os.environ.get("GITHUB_SERVER_URL", "").strip().rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def resolve_report_kind(run_data: dict[str, Any], requested_kind: str = "auto") -> str:
    if requested_kind != "auto":
        return requested_kind
    verdict = run_data.get("verdict")
    escalation = run_data.get("escalation") or {}
    if verdict == "SATISFIED":
        flow_scope = run_data.get("flow_scope")
        target = run_data.get("target") or {}
        eval_changed = bool(target.get("evaluation_criteria_changed"))
        trigger_event = str((run_data.get("trigger") or {}).get("event") or "").strip().lower()
        target_commit = str(target.get("commit") or "").strip()
        verified_commit = str(run_data.get("verified_commit") or "").strip()
        has_unmerged_candidate = bool(verified_commit and verified_commit != target_commit)
        if (
            flow_scope == "all_specs"
            and not eval_changed
            and trigger_event not in PR_TRIGGER_EVENTS
            and not has_unmerged_candidate
        ):
            return "harvest"
        return "verified"
    if escalation.get("kind") == "spec_question":
        return "spec_question"
    return "escalation"


def render_summary_markdown(
    run_data: dict[str, Any], *, requested_kind: str = "auto"
) -> str:
    kind = resolve_report_kind(run_data, requested_kind)
    run_id = run_data["run_id"]
    idem = run_data["idempotency_key"]
    verdict = run_data["verdict"]
    target = run_data.get("target") or {}
    commit_short = str(target.get("commit") or "")[:7]
    flow = run_data.get("flow") or ""
    duration_sec = run_data.get("duration_sec", 0.0)
    retries_used = run_data.get("retries_used", 0)
    usage = run_data.get("usage") or {}
    cost_unknown = bool(usage.get("cost_unknown")) or (
        "cost_usd" in usage and usage.get("cost_usd") is None
    )
    cost_display = (
        "不明" if cost_unknown else f"${float(usage.get('cost_usd') or 0.0):.2f}"
    )

    marker = (
        f"<!-- garden:v1 kind={kind} run_id={run_id} "
        f"idempotency_key={idem} verdict={verdict} commit={commit_short} -->"
    )

    headings = {
        "harvest": f"### [Garden] 結実しました — 収穫の準備ができました（`{flow}`）",
        "verified": f"### [Garden] 検証が完了しました（`{flow}`）",
        "spec_question": f"### [Garden] 仕様の判断が必要です（`{flow}`）",
        "escalation": f"### [Garden] 人の確認が必要です（`{flow}` / `{verdict}`）",
    }
    heading = headings.get(kind, headings["escalation"])

    web_base = _remote_web_base_url(target.get("remote"))
    specs = (run_data.get("versions") or {}).get("specs") or []
    criterion_urls: dict[str, str] = {}
    spec_parts: list[str] = []
    for s in specs:
        if not isinstance(s, dict):
            continue
        spec_url = _spec_blob_url(web_base, s)
        spec_label = f"[`{s['spec_id']}`]({spec_url})" if spec_url else f"`{s['spec_id']}`"
        spec_parts.append(
            f"{spec_label} v{s['version']} (`{str(s.get('blob_sha', ''))[:7]}`)"
        )
        raw_lines = s.get("criteria_lines")
        if isinstance(raw_lines, dict):
            for cid, line_no in raw_lines.items():
                if isinstance(cid, str) and cid not in criterion_urls:
                    c_url = _spec_blob_url(web_base, s, line=line_no)
                    if c_url:
                        criterion_urls[cid] = c_url
    spec_desc = ", ".join(spec_parts) or "なし"

    lines = [
        marker,
        heading,
        "",
        f"- **対象版**: `{commit_short}` / **承認済み仕様**: {spec_desc}",
        f"- **判定**: `{verdict}`（所要 {duration_sec:.1f}s / 再試行 {retries_used}回 / 費用 {cost_display}）",
    ]

    if target.get("evaluation_criteria_changed"):
        reasons = ", ".join(target.get("evaluation_change_reasons") or [])
        lines.append(
            f"- **評価条件の変更**: あり（`auto_merge` 禁止 / 理由: {reasons or 'definition_or_spec_changed'}）"
        )

    criteria = run_data.get("criteria_results") or {}
    if criteria:
        lines.extend(
            [
                "",
                "| 条件 ID | 判定 | 根拠チェック | 備考 / 未確認の点 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for cid, info in criteria.items():
            c_verdict = info.get("verdict", "inconclusive")
            checks = ", ".join(f"`{c}`" for c in (info.get("checks") or [])) or "なし"
            note = info.get("note") or "なし"
            cid_url = criterion_urls.get(cid)
            cid_cell = f"[`{cid}`]({cid_url})" if cid_url else f"`{cid}`"
            lines.append(f"| {cid_cell} | `{c_verdict}` | {checks} | {note} |")

    escalation = run_data.get("escalation")
    if isinstance(escalation, dict):
        lines.extend(["", "#### 人に求める判断 / 詳細"])
        if escalation.get("reason"):
            lines.append(f"- **理由**: `{escalation['reason']}`")
        if escalation.get("detail"):
            lines.append(f"- **詳細**: {escalation['detail']}")
        question = escalation.get("question")
        if isinstance(question, dict):
            if question.get("prompt"):
                lines.append(f"- **決めてほしい問い**: {question['prompt']}")
            if question.get("options"):
                opts = " / ".join(str(o) for o in question["options"])
                lines.append(f"- **選択肢**: {opts}")
            if question.get("impact"):
                lines.append(f"- **影響**: {question['impact']}")
            if question.get("blocked_work"):
                lines.append(f"- **保留している仕事**: {question['blocked_work']}")

    artifacts_url = run_data.get("artifacts_url")
    if isinstance(artifacts_url, str) and artifacts_url.strip():
        lines.extend(["", f"- **証拠 Artifacts**: {artifacts_url.strip()}"])

    if kind == "harvest":
        lines.extend(
            ["", "- **次の判断**: 成果物と証拠を確認し、完成・出荷（収穫）を判断してください。"]
        )
    elif kind == "verified":
        lines.extend(
            ["", "- **次の判断**: 変更差分と検証結果を確認し、承認ブランチへの取り込みを判断してください。"]
        )

    return "\n".join(lines) + "\n"


def write_step_json(step_dir: Path, step_data: dict[str, Any]) -> Path:
    step_dir.mkdir(parents=True, exist_ok=True)
    path = step_dir / "step.json"
    path.write_text(
        json.dumps(step_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def write_run_artifacts(
    run_dir: Path,
    run_data: dict[str, Any],
    *,
    requested_report_kind: str = "auto",
) -> tuple[Path, Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    run_json_path = run_dir / "run.json"
    run_json_path.write_text(
        json.dumps(run_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary_md = render_summary_markdown(run_data, requested_kind=requested_report_kind)
    summary_path = run_dir / "summary.md"
    summary_path.write_text(summary_md, encoding="utf-8")
    return run_json_path, summary_path
