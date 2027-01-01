"""Criterion-level specification diff and check/flow impact analysis (Design §2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from garden.core.definition import GARDEN_DEF_REL_PATH, load_definition, load_definition_bytes
from garden.core.git_utils import (
    GitError,
    git_run,
    read_file_at,
    repo_root,
    resolve_branch_commit,
)
from garden.core.layout import resolve_garden_layout, resolve_spec_rel_path
from garden.core.spec import SpecDocument, parse_spec_markdown


def _resolve_commit_ref(root: Path, revision: str) -> str:
    """Resolve a branch name or explicit Git commit/ref to a full commit SHA."""
    if not revision or revision.startswith("-"):
        raise GitError(f"invalid git ref: {revision!r}")
    try:
        _, branch_sha = resolve_branch_commit(root, revision)
        return branch_sha
    except GitError:
        pass
    proc = git_run(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    raise GitError(f"unable to resolve git ref '{revision}'")


def _criteria_map(doc: SpecDocument | None) -> dict[str, str]:
    if doc is None:
        return {}
    return dict(doc.acceptance_criteria) | dict(doc.invariants)


def analyze_spec_diff(
    target: Path,
    *,
    base_ref: str = "main",
    head_ref: str | None = None,
    garden_dir: Path | None = None,
) -> dict[str, Any]:
    """Compare approved base spec(s) against head/working-tree spec(s) and map impacted checks/flows."""
    if garden_dir is not None:
        layout = resolve_garden_layout(target, garden_dir=garden_dir)
        root = layout.config_repo_root
        def_rel_path = layout.definition_rel_path
        spec_base_rel_dir = layout.spec_base_rel_dir
    else:
        layout = None
        root = repo_root(target)
        def_rel_path = GARDEN_DEF_REL_PATH
        spec_base_rel_dir = ""

    base_commit = _resolve_commit_ref(root, base_ref)
    head_commit_sha = _resolve_commit_ref(root, head_ref) if head_ref else None

    if head_commit_sha is not None:
        def_bytes = read_file_at(root, head_commit_sha, def_rel_path)
        if def_bytes is None:
            raise ValueError(f"{def_rel_path} not found at {head_ref}")
        definition = load_definition_bytes(def_bytes, source=f"{head_ref}:{def_rel_path}")
    else:
        definition = load_definition(root / def_rel_path)

    base_def_bytes = read_file_at(root, base_commit, def_rel_path)
    base_spec_paths: tuple[str, ...] = ()
    if base_def_bytes is not None:
        base_definition = load_definition_bytes(
            base_def_bytes, source=f"{base_ref}:{def_rel_path}"
        )
        base_spec_paths = base_definition.spec.paths

    head_spec_path_set = set(definition.spec.paths)
    ordered_spec_paths = list(dict.fromkeys((*definition.spec.paths, *base_spec_paths)))

    spec_diffs: list[dict[str, Any]] = []
    all_added: set[str] = set()
    all_removed: set[str] = set()
    all_modified: set[str] = set()
    all_unchanged: set[str] = set()
    all_head_ids: set[str] = set()
    any_change = False

    for spath in ordered_spec_paths:
        repo_spec_path = (
            resolve_spec_rel_path(spec_base_rel_dir, spath)
            if spec_base_rel_dir
            else spath
        )
        base_bytes = read_file_at(root, base_commit, repo_spec_path)
        base_doc = (
            parse_spec_markdown(base_bytes.decode("utf-8"), f"{base_ref}:{repo_spec_path}")
            if base_bytes is not None
            else None
        )

        is_removed_spec = spath not in head_spec_path_set
        if is_removed_spec:
            if base_doc is None:
                continue
            head_doc: SpecDocument | None = None
        elif head_commit_sha is not None:
            head_bytes = read_file_at(root, head_commit_sha, repo_spec_path)
            if head_bytes is None:
                raise ValueError(f"spec '{repo_spec_path}' not found at {head_ref}")
            head_doc = parse_spec_markdown(
                head_bytes.decode("utf-8"), f"{head_ref}:{repo_spec_path}"
            )
        else:
            full_path = root / repo_spec_path
            if not full_path.is_file():
                raise ValueError(f"spec '{repo_spec_path}' not found in working tree")
            head_doc = parse_spec_markdown(full_path.read_text(encoding="utf-8"), repo_spec_path)

        base_map = _criteria_map(base_doc)
        head_map = _criteria_map(head_doc)

        added = [
            {"id": cid, "text": head_map[cid]}
            for cid in sorted(head_map.keys() - base_map.keys())
        ]
        removed = [
            {"id": cid, "text": base_map[cid]}
            for cid in sorted(base_map.keys() - head_map.keys())
        ]
        modified = [
            {"id": cid, "before": base_map[cid], "after": head_map[cid]}
            for cid in sorted(base_map.keys() & head_map.keys())
            if base_map[cid] != head_map[cid]
        ]
        unchanged = sorted(
            cid
            for cid in (base_map.keys() & head_map.keys())
            if base_map[cid] == head_map[cid]
        )

        all_added.update(item["id"] for item in added)
        all_removed.update(item["id"] for item in removed)
        all_modified.update(item["id"] for item in modified)
        all_unchanged.update(unchanged)
        all_head_ids.update(head_map.keys())

        head_version = head_doc.version if head_doc else None
        head_status = head_doc.status if head_doc else None
        version_changed = (base_doc.version if base_doc else None) != head_version
        status_changed = (base_doc.status if base_doc else None) != head_status
        spec_changed = bool(
            base_doc is None
            or is_removed_spec
            or added
            or removed
            or modified
            or version_changed
            or status_changed
        )
        if spec_changed:
            any_change = True

        spec_id = head_doc.spec_id if head_doc is not None else (base_doc.spec_id if base_doc else spath)
        spec_diffs.append(
            {
                "path": spath,
                "spec_id": spec_id,
                "is_new_spec": base_doc is None,
                "is_removed_spec": is_removed_spec,
                "base_version": base_doc.version if base_doc else None,
                "head_version": head_version,
                "base_status": base_doc.status if base_doc else None,
                "head_status": head_status,
                "changed": spec_changed,
                "added": added,
                "removed": removed,
                "modified": modified,
                "unchanged": unchanged,
            }
        )

    # An ID deleted from one spec is truly removed (orphaning covers) only if
    # no other spec in head still defines that ID.
    truly_removed = all_removed - all_head_ids

    active_covered: set[str] = set()
    impacted_checks: list[dict[str, Any]] = []
    orphaned_checks: list[dict[str, Any]] = []
    impacted_check_names: set[str] = set()

    for cname, chk in sorted(definition.checks.items()):
        covers = set(chk.covers)
        if chk.status == "active":
            active_covered.update(covers)
        mod_hit = sorted(covers & all_modified)
        rem_hit = sorted(covers & truly_removed)
        add_hit = sorted(covers & all_added)
        if rem_hit:
            orphaned_checks.append(
                {
                    "check": cname,
                    "status": chk.status,
                    "removed_criteria": rem_hit,
                }
            )
        if mod_hit or rem_hit or add_hit:
            impacted_check_names.add(cname)
            impacted_checks.append(
                {
                    "check": cname,
                    "status": chk.status,
                    "modified_criteria": mod_hit,
                    "removed_criteria": rem_hit,
                    "added_criteria": add_hit,
                }
            )

    uncovered_added_criteria = sorted(all_added - active_covered)

    impacted_flows: list[dict[str, Any]] = []
    for fname, flow in sorted(definition.flows.items()):
        flow_checks: set[str] = set(flow.delegation.require_checks)
        for step in flow.steps:
            if step.check:
                flow_checks.add(step.check)
            flow_checks.update(step.require_checks)
        direct_hits = sorted(flow_checks & impacted_check_names)
        scope_hit = flow.scope == "all_specs" and bool(all_added or all_removed or all_modified)
        if direct_hits or scope_hit:
            reasons: list[str] = []
            if direct_hits:
                reasons.append("references_impacted_checks")
            if scope_hit:
                reasons.append("all_specs_scope")
            impacted_flows.append(
                {
                    "flow": fname,
                    "scope": flow.scope,
                    "impacted_checks": direct_hits,
                    "reasons": reasons,
                }
            )

    report: dict[str, Any] = {
        "schema_version": 1,
        "target": str(root),
        "base_ref": base_ref,
        "base_commit": base_commit,
        "head_ref": head_ref or "working-tree",
        "head_commit": head_commit_sha,
        "has_spec_changes": any_change,
        "summary": {
            "added_count": len(all_added),
            "removed_count": len(all_removed),
            "modified_count": len(all_modified),
            "unchanged_count": len(all_unchanged),
        },
        "specs": spec_diffs,
        "impact": {
            "uncovered_added_criteria": uncovered_added_criteria,
            "orphaned_checks": orphaned_checks,
            "impacted_checks": impacted_checks,
            "impacted_flows": impacted_flows,
            "requires_garden_update": bool(uncovered_added_criteria or orphaned_checks),
        },
    }
    if layout is not None:
        report["garden_dir"] = str(layout.garden_dir)
    return report


def sanitize_markdown_inline(value: Any) -> str:
    """Neutralize backticks, angle brackets, and line breaks in untrusted Markdown inline text."""
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    text = text.replace("`", "'").replace("<", "").replace(">", "")
    return " ".join(text.split())


def _md_code(value: Any) -> str:
    return f"`{sanitize_markdown_inline(value)}`"


def render_spec_diff_markdown(diff_data: dict[str, Any]) -> str:
    """Render a concise human-readable Markdown impact summary for a spec revision."""
    summary = diff_data.get("summary") or {}
    impact = diff_data.get("impact") or {}
    specs = diff_data.get("specs") or []

    lines = [
        "#### 仕様改定の影響解析（spec-diff）",
        (
            f"- **条件差分**: 追加 {int(summary.get('added_count', 0))} / "
            f"変更 {int(summary.get('modified_count', 0))} / "
            f"削除 {int(summary.get('removed_count', 0))} / "
            f"変更なし {int(summary.get('unchanged_count', 0))}"
        ),
    ]

    for sp in specs:
        if not isinstance(sp, dict) or not sp.get("changed"):
            continue
        sid = sanitize_markdown_inline(sp.get("spec_id") or sp.get("path") or "unknown")
        parts: list[str] = []
        if sp.get("is_new_spec"):
            parts.append("新規仕様")
        elif sp.get("is_removed_spec"):
            parts.append("仕様削除")
        elif sp.get("base_version") != sp.get("head_version"):
            bver = sanitize_markdown_inline(sp.get("base_version"))
            hver = sanitize_markdown_inline(sp.get("head_version"))
            parts.append(f"v{bver} -> v{hver}")
        if not sp.get("is_removed_spec") and sp.get("base_status") != sp.get("head_status"):
            bst = sanitize_markdown_inline(sp.get("base_status"))
            hst = sanitize_markdown_inline(sp.get("head_status"))
            parts.append(f"status: {bst} -> {hst}")
        added_ids = [a["id"] for a in (sp.get("added") or []) if isinstance(a, dict) and a.get("id")]
        mod_ids = [m["id"] for m in (sp.get("modified") or []) if isinstance(m, dict) and m.get("id")]
        rem_ids = [r["id"] for r in (sp.get("removed") or []) if isinstance(r, dict) and r.get("id")]
        if added_ids:
            parts.append("追加: " + ", ".join(_md_code(cid) for cid in added_ids))
        if mod_ids:
            parts.append("変更: " + ", ".join(_md_code(cid) for cid in mod_ids))
        if rem_ids:
            parts.append("削除: " + ", ".join(_md_code(cid) for cid in rem_ids))
        lines.append(f"- **仕様 `{sid}`**: {' / '.join(parts) or 'メタデータ変更'}")

    imp_checks = [
        _md_code(c["check"])
        for c in (impact.get("impacted_checks") or [])
        if isinstance(c, dict) and c.get("check")
    ]
    imp_flows = [
        _md_code(f["flow"])
        for f in (impact.get("impacted_flows") or [])
        if isinstance(f, dict) and f.get("flow")
    ]
    lines.append(f"- **影響チェック**: {', '.join(imp_checks) if imp_checks else 'なし'}")
    lines.append(f"- **影響フロー**: {', '.join(imp_flows) if imp_flows else 'なし'}")

    uncovered = [str(cid) for cid in (impact.get("uncovered_added_criteria") or [])]
    orphaned = [
        f"{_md_code(o['check'])} ({', '.join(_md_code(c) for c in (o.get('removed_criteria') or []))})"
        for o in (impact.get("orphaned_checks") or [])
        if isinstance(o, dict) and o.get("check")
    ]
    if impact.get("requires_garden_update"):
        reasons: list[str] = []
        if uncovered:
            reasons.append("未カバーの追加条件: " + ", ".join(_md_code(cid) for cid in uncovered))
        if orphaned:
            reasons.append("削除条件を参照するチェック: " + ", ".join(orphaned))
        lines.append(
            f"- **ガーデン定義の更新が必要**: {'; '.join(reasons)}"
        )

    return "\n".join(lines)
