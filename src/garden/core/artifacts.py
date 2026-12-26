"""Run Artifacts writer and structured summary renderer (.garden/runs/<run-id>/)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any
from urllib import parse as urllib_parse

from garden.core.fs_utils import atomic_write_private_bytes, ensure_no_symlink_subpath
from garden.core.spec_diff import render_spec_diff_markdown, sanitize_markdown_inline


PR_TRIGGER_EVENTS: frozenset[str] = frozenset(
    {"pull_request", "pull_request_target", "issue_comment"}
)
_SCP_REMOTE_RE = re.compile(
    r"^(?:[^@\s/]+@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>[^/\s].*)$"
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MARKER_RE = re.compile(r"<!--\s*garden:v1\s+([^>]+?)\s*-->")
KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")


def parse_garden_markers(text: str) -> list[dict[str, str]]:
    """Extract all `<!-- garden:v1 key=value ... -->` markers from comment text."""
    markers: list[dict[str, str]] = []
    for match in MARKER_RE.finditer(text):
        pairs = dict(KV_RE.findall(match.group(1)))
        if pairs:
            markers.append(pairs)
    return markers


def find_satisfied_marker(
    comments: list[str],
    idempotency_key: str,
    *,
    hub_id: str | None = None,
) -> dict[str, str] | None:
    """Return the most recent SATISFIED marker matching idempotency_key and hub_id, if any."""
    for body in reversed(comments):
        for marker in reversed(parse_garden_markers(body)):
            if (
                marker.get("idempotency_key") == idempotency_key
                and marker.get("verdict") == "SATISFIED"
                and marker.get("hub") == hub_id
            ):
                return marker
    return None


def load_run_data(run_dir: Path) -> dict[str, Any]:
    run_json = run_dir / "run.json"
    if not run_json.is_file():
        raise ValueError(f"{run_json}: run.json not found")
    data = json.loads(run_json.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"{run_json}: invalid run.json schema")
    return data


def _extract_explicit_hub_id(run_data: dict[str, Any]) -> str | None:
    cp = run_data.get("control_plane")
    if not isinstance(cp, dict):
        return None
    raw = cp.get("hub_id")
    if isinstance(raw, str) and _HUB_ID_RE.match(raw):
        return raw
    return None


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


def _spec_web_base_url(run_data: dict[str, Any]) -> str | None:
    """Resolve the GitHub/GHE web base URL for spec blob links.

    In External mode, specs live in the Control Plane repository — never build spec links
    against `target.remote` (which would 404 on the target repository).
    """
    cp = run_data.get("control_plane")
    if isinstance(cp, dict) and cp.get("mode") == "external":
        return _remote_web_base_url(cp.get("remote"))
    target = run_data.get("target") or {}
    return _remote_web_base_url(target.get("remote"))


def is_integrated_base_run(
    run_data: dict[str, Any], *, require_approval_commit_match: bool = False
) -> bool:
    """Return True when run_data represents a trusted, clean, integrated approval-branch run."""
    flow_scope = run_data.get("flow_scope")
    target = run_data.get("target") or {}
    eval_changed = bool(target.get("evaluation_criteria_changed"))
    trigger_event = str((run_data.get("trigger") or {}).get("event") or "").strip().lower()
    target_commit = str(target.get("commit") or "").strip()
    verified_commit = str(run_data.get("verified_commit") or "").strip()
    has_unmerged_candidate = bool(verified_commit and verified_commit != target_commit)
    if (
        flow_scope != "all_specs"
        or eval_changed
        or trigger_event in PR_TRIGGER_EVENTS
        or has_unmerged_candidate
    ):
        return False

    raw_specs = (run_data.get("versions") or {}).get("specs") or []
    approval_commits = [
        str(s.get("approval_commit") or "").strip()
        for s in raw_specs
        if isinstance(s, dict)
    ]

    cp = run_data.get("control_plane")
    if isinstance(cp, dict) and cp.get("mode") == "external":
        # External mode verifies TWO separate repositories:
        # 1) Target repo: target_commit must match the target's integrated base_commit.
        # 2) Control Plane repo: every spec's approval_commit must match control_plane.approval_commit.
        target_base_commit = str(target.get("base_commit") or "").strip()
        cp_approval_commit = str(cp.get("approval_commit") or "").strip()
        if not target_commit or not target_base_commit or target_commit != target_base_commit:
            return False
        if not cp_approval_commit:
            return False
        if require_approval_commit_match and not approval_commits:
            return False
        if any(not ac or ac != cp_approval_commit for ac in approval_commits):
            return False
        return True

    if require_approval_commit_match:
        if not target_commit or not approval_commits:
            return False
        if any(not ac or ac != target_commit for ac in approval_commits):
            return False
    else:
        non_empty = [ac for ac in approval_commits if ac]
        if non_empty and target_commit and any(ac != target_commit for ac in non_empty):
            return False
    return True


def resolve_report_kind(run_data: dict[str, Any], requested_kind: str = "auto") -> str:
    if requested_kind != "auto":
        return requested_kind
    verdict = run_data.get("verdict")
    escalation = run_data.get("escalation") or {}
    if verdict == "SATISFIED":
        if is_integrated_base_run(run_data):
            return "harvest"
        return "verified"
    if escalation.get("kind") == "spec_question":
        return "spec_question"
    return "escalation"


def resolve_spec_harvest_decisions(run_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Determine per-spec harvest or withdrawal actions per Detailed Design §4.3 & §6.5.

    Invariants enforced:
      - Only an integrated approval-branch run (`target.commit == approval_commit`,
        `all_specs`, no evaluation-criteria change, non-PR trigger, no unmerged
        `verified_commit`) may ever emit `harvest` or `withdraw_or_escalate`.
      - Run-wide `NEEDS_HUMAN`, `INCONCLUSIVE`, or `ABORTED` blocks any new `harvest`
        (returning `none` for specs whose own criteria passed so they are neither
        harvested nor falsely withdrawn).
      - A spec requires `verdict == "satisfied"` and at least one criterion to harvest.
      - When `overall_verdict == "UNSATISFIED"`, an unrelated failing sibling spec does
        not block a satisfied spec from harvesting, while the failing spec itself
        receives `withdraw_or_escalate`.
    """
    raw_spec_results = run_data.get("spec_results")
    if not isinstance(raw_spec_results, dict):
        return {}

    integrated = is_integrated_base_run(run_data, require_approval_commit_match=True)
    overall_verdict = str(run_data.get("verdict") or "")
    run_allows_harvest = overall_verdict in ("SATISFIED", "UNSATISFIED")
    target_commit = str((run_data.get("target") or {}).get("commit") or "").strip()

    decisions: dict[str, dict[str, Any]] = {}
    for spec_id, info in raw_spec_results.items():
        if not isinstance(spec_id, str) or not isinstance(info, dict):
            continue
        spec_verdict = str(info.get("verdict") or "not_evaluated")
        raw_criteria = info.get("criteria")
        criteria = [str(c) for c in raw_criteria] if isinstance(raw_criteria, list) else []
        raw_tracking = info.get("tracking_issue")
        tracking_issue = (
            raw_tracking
            if isinstance(raw_tracking, int)
            and not isinstance(raw_tracking, bool)
            and raw_tracking > 0
            else None
        )
        spec_version = info.get("spec_version")
        blob_sha = str(info.get("blob_sha") or "").strip()

        if not integrated:
            action = "none"
        elif spec_verdict == "satisfied" and criteria:
            action = "harvest" if run_allows_harvest else "none"
        else:
            action = "withdraw_or_escalate"

        decisions[spec_id] = {
            "spec_id": spec_id,
            "spec_version": spec_version,
            "blob_sha": blob_sha,
            "tracking_issue": tracking_issue,
            "verdict": spec_verdict,
            "criteria": criteria,
            "commit": target_commit,
            "action": action,
        }
    return decisions


def render_spec_harvest_markdown(
    run_data: dict[str, Any], spec_id: str, *, action: str
) -> str:
    """Render a per-spec harvest or harvest-withdrawal comment for a spec's tracking_issue."""
    decisions = resolve_spec_harvest_decisions(run_data)
    if spec_id not in decisions:
        raise ValueError(f"spec_id {spec_id!r} not found in run spec_results")
    dec = decisions[spec_id]
    run_id = run_data["run_id"]
    idem = run_data["idempotency_key"]
    target = run_data.get("target") or {}
    commit_full = str(target.get("commit") or "").strip()
    commit_marker = commit_full[:12]
    commit_short = commit_full[:7]
    flow = run_data.get("flow") or ""
    spec_version = dec["spec_version"]
    blob_sha = dec["blob_sha"]
    spec_blob_marker = blob_sha[:12]
    spec_blob_short = blob_sha[:7]
    spec_verdict = dec["verdict"]

    is_harvest = action == "harvest"
    kind = "harvest" if is_harvest else "escalation"
    verdict_token = "SATISFIED" if is_harvest else str(run_data.get("verdict") or "UNSATISFIED")

    marker = (
        f"<!-- garden:v1 kind={kind} spec_id={spec_id} spec_version={spec_version} "
        f"spec_blob={spec_blob_marker} run_id={run_id} idempotency_key={idem} "
        f"verdict={verdict_token} commit={commit_marker} -->"
    )
    if is_harvest:
        heading = f"### [Garden] 結実しました — 収穫の準備ができました（`{spec_id}` v{spec_version} / `{flow}`）"
    else:
        heading = f"### [Garden] 結実を取り下げました — 人の確認が必要です（`{spec_id}` v{spec_version} / `{spec_verdict}`）"

    web_base = _spec_web_base_url(run_data)
    specs = (run_data.get("versions") or {}).get("specs") or []
    spec_meta = next(
        (s for s in specs if isinstance(s, dict) and s.get("spec_id") == spec_id),
        None,
    )
    criterion_urls: dict[str, str] = {}
    spec_label = f"`{spec_id}`"
    if isinstance(spec_meta, dict):
        spec_url = _spec_blob_url(web_base, spec_meta)
        if spec_url:
            spec_label = f"[`{spec_id}`]({spec_url})"
        raw_lines = spec_meta.get("criteria_lines")
        if isinstance(raw_lines, dict):
            for cid, line_no in raw_lines.items():
                if isinstance(cid, str):
                    c_url = _spec_blob_url(web_base, spec_meta, line=line_no)
                    if c_url:
                        criterion_urls[cid] = c_url

    lines = [
        marker,
        heading,
        "",
        f"- **統合版コミット**: `{commit_short}` / **承認済み仕様**: {spec_label} v{spec_version} (`{spec_blob_short}`)",
        f"- **仕様判定**: `{spec_verdict}`（実行全体: `{run_data.get('verdict')}` / フロー: `{flow}`）",
    ]

    criteria_map = run_data.get("criteria_results") or {}
    if dec["criteria"]:
        lines.extend(
            [
                "",
                "| 条件 ID | 判定 | 根拠チェック | 備考 / 未確認の点 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for cid in dec["criteria"]:
            info = criteria_map.get(cid) or {}
            c_verdict = info.get("verdict", "not_evaluated")
            checks = ", ".join(f"`{c}`" for c in (info.get("checks") or [])) or "なし"
            note = info.get("note") or "なし"
            cid_url = criterion_urls.get(cid)
            cid_cell = f"[`{cid}`]({cid_url})" if cid_url else f"`{cid}`"
            lines.append(f"| {cid_cell} | `{c_verdict}` | {checks} | {note} |")

    if not is_harvest:
        escalation = run_data.get("escalation")
        if isinstance(escalation, dict):
            lines.extend(["", "#### 取り下げ理由 / 詳細"])
            if escalation.get("reason"):
                lines.append(f"- **理由**: `{escalation['reason']}`")
            if escalation.get("detail"):
                lines.append(f"- **詳細**: {escalation['detail']}")

    artifacts_url = run_data.get("artifacts_url")
    if isinstance(artifacts_url, str) and artifacts_url.strip():
        lines.extend(["", f"- **証拠 Artifacts**: {artifacts_url.strip()}"])

    if is_harvest:
        lines.extend(
            ["", "- **次の判断**: 成果物と証拠を確認し、完成・出荷（収穫）を判断してください。"]
        )
    else:
        lines.extend(
            [
                "",
                "- **次の判断**: 統合版で未充足または判定不能が発生したため `garden:harvest-ready` を外しました。原因を確認してください。",
            ]
        )

    return "\n".join(lines) + "\n"


_PARTIAL_WORK_NOTES: dict[str, dict[str, str]] = {
    "resume": {
        "resumed": "前回の途中から始めました。",
        "not_applicable": "前回の途中の差分は今の版に当てられず、最初から始めました。",
        "load_failed": "前回の途中の差分を読めず、最初から始めました。",
    },
    "save": {
        "saved": "変更を保存しました。次の実行は続きから始めます。",
        "discarded": "再開しても続けて終わらなかったため、保存した差分を捨てました。次は最初から始めます。",
        "outside_delegation": "許可範囲の外の変更を含むため、今回の変更は保存していません。",
        "contains_secret": "秘密の値らしい文字列を含むため、今回の変更は保存していません。",
        "too_large": "差分が大きすぎるため、今回の変更は保存していません。",
        "save_failed": "変更を保存できませんでした。",
    },
}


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

    explicit_hub_id = _extract_explicit_hub_id(run_data)
    hub_attr = f" hub={explicit_hub_id}" if explicit_hub_id else ""
    marker = (
        f"<!-- garden:v1 kind={kind} run_id={run_id} "
        f"idempotency_key={idem} verdict={verdict} commit={commit_short}{hub_attr} -->"
    )

    headings = {
        "harvest": f"### [Garden] 結実しました — 収穫の準備ができました（`{flow}`）",
        "verified": f"### [Garden] 検証が完了しました（`{flow}`）",
        "spec_question": f"### [Garden] 仕様の判断が必要です（`{flow}`）",
        "escalation": f"### [Garden] 人の確認が必要です（`{flow}` / `{verdict}`）",
    }
    heading = headings.get(kind, headings["escalation"])

    web_base = _spec_web_base_url(run_data)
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

    spec_results = run_data.get("spec_results")
    if isinstance(spec_results, dict) and spec_results:
        per_spec_parts: list[str] = []
        for sid, sinfo in spec_results.items():
            if not isinstance(sinfo, dict):
                continue
            sv = sinfo.get("verdict", "not_evaluated")
            ti = sinfo.get("tracking_issue")
            ti_note = f" / 追跡 Issue #{ti}" if isinstance(ti, int) and not isinstance(ti, bool) else ""
            per_spec_parts.append(f"`{sid}`=`{sv}`{ti_note}")
        if per_spec_parts:
            lines.append(f"- **仕様ごとの判定**: {', '.join(per_spec_parts)}")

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

    spec_diff = run_data.get("spec_diff")
    if isinstance(spec_diff, dict) and spec_diff.get("has_spec_changes"):
        lines.extend(["", render_spec_diff_markdown(spec_diff)])
    elif run_data.get("spec_diff_error"):
        safe_err = sanitize_markdown_inline(run_data["spec_diff_error"])
        lines.extend(
            ["", f"- **仕様差分の解析エラー**: `{safe_err}`"]
        )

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

    partial = run_data.get("partial_work")
    if isinstance(partial, dict):
        notes = [
            _PARTIAL_WORK_NOTES[key][str(partial[key])]
            for key in ("resume", "save")
            if str(partial.get(key)) in _PARTIAL_WORK_NOTES[key]
        ]
        if notes:
            lines.extend(["", f"- **途中の作業**: {' '.join(notes)}"])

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
    path = ensure_no_symlink_subpath(step_dir, "step.json")
    atomic_write_private_bytes(
        path,
        (json.dumps(step_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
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
