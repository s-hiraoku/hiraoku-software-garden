"""One read-only health check over a whole setup (`garden doctor --all`).

Reuses the per-garden and cloud-worker diagnostics, adds what only GitHub knows
(registered secrets and variables, worker runs, waiting Issues, releases), and
orders the findings by what to fix first. Never writes anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import tomllib
from typing import Any

from garden import __version__
from garden.core.adapters import resolve_agent_candidates
from garden.control.catalog import read_catalog
from garden.core.definition import AgentConfig, DefinitionError, load_definition
from garden.control.doctor import (
    DiagnosticItem,
    required_auth_keys,
    run_cloud_worker_doctor,
    run_doctor,
)
from garden.core.git_utils import GitError, list_remotes, repo_root
from garden.control.hub import read_hub_config, read_worker_config, resolve_garden_layout
from garden.control.issues import parse_github_owner_repo
from garden.core.spec_diff import sanitize_markdown_inline

NURSERY_REPO = "s-hiraoku/hiraoku-software-garden"
WORKER_WORKFLOW = "worker.yml"
# GitHub starts scheduled runs late, often by many hours, so a shorter limit would warn on a healthy worker.
STALE_WORKER_HOURS = 48
FAILING_RUNS = 3

_SEVERITY_RANK = {"error": 0, "warn": 1, "ok": 2}
_RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_WORKFLOW_PIN_RE = re.compile(
    r"garden-reusable\.yml@(\S+)|repository: s-hiraoku/hiraoku-software-garden\n\s+ref: (\S+)"
)

# Diagnostics about this computer. A garden run by the cloud worker does not need them here.
_LOCAL_ONLY_IDS = frozenset(
    {"check_commands", "common_harness", "required_skills", "required_mcp", "flow_skill"}
)
# Cloud diagnostics that hold wherever they are run. The others describe the runner's own login and tools.
_CLOUD_CONFIG_IDS = frozenset(
    {"worker_config", "worker_schedule", "state_store", "proposal_store", "agent_permissions"}
)

_FIXES = {
    "git_repo": "Git リポジトリのルートで実行し、`git remote add origin <URL>` で取得先を登録する",
    "garden_definition": "`garden.toml` のエラー箇所を直す。まだ導入していなければ `garden init --target .` を実行する",
    "specs_and_trust": "仕様を `status: approved` にし、仕様とガーデン定義を `main` に反映する",
    "check_commands": "チェックに使うコマンドを入れるか、`[checks.*]` の `command` を直す",
    "common_harness": "`garden harness sync --target . --adapter <エージェント> --apply` を実行する",
    "required_skills": "`garden harness sync --target . --adapter <エージェント> --apply` を実行する",
    "required_mcp": "`garden harness guide --target .` に出る MCP の設定を足す",
    "flow_skill": "`[workflow].flow_skill` の名前を直すか、そのスキルを置く",
    "garden_gitignore": "`.gitignore` に `runs/` と `worktrees/` を足す",
    "branch_protection": "GitHub の Settings で `main` を保護し、Garden のチェックを必須にする",
    "approval_branch_alignment": "`[spec].approval_branch` と `--approval-branch` をそろえる",
    "agent_permissions": "エージェントの `command` に `--permission-mode acceptEdits` と `--allowedTools` を足す",
    "verification_coverage": "足りない種類のチェックを足すか、`verifies` で宣言する",
    "worker_config": "`garden.toml` の `[worker]` を直す",
    "worker_schedule": "`[worker.schedule]` と `worker.yml` をそろえる",
    "state_store": "`[worker.state]` に、自分が読み書きできる非公開リポジトリを書く",
    "proposal_store": '`[intake].store_backend = "state_store"` を設定する',
}


@dataclass(frozen=True)
class HealthFinding:
    scope: str  # "setup" or a garden's repository ID
    id: str
    severity: str  # error | warn | ok
    detail: str
    fix: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "scope": self.scope,
            "id": self.id,
            "severity": self.severity,
            "detail": self.detail,
            "fix": self.fix,
        }


class GitHubReadError(RuntimeError):
    """GitHub could not be read. `status` is the HTTP status when GitHub answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _gh_get(path: str) -> Any:
    gh = shutil.which("gh")
    if gh is None:
        raise GitHubReadError("gh がない")
    try:
        proc = subprocess.run(
            [gh, "api", "--method", "GET", path],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitHubReadError(f"gh を実行できない: {error}") from error
    if proc.returncode != 0:
        match = re.search(r"\(HTTP (\d{3})\)", proc.stderr)
        first_line = (proc.stderr.strip().splitlines() or ["不明なエラー"])[0]
        raise GitHubReadError(first_line[:200], int(match.group(1)) if match else None)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise GitHubReadError("GitHub の応答を読めない") from error


def _unreadable(scope: str, check_id: str, what: str, error: GitHubReadError) -> HealthFinding:
    return HealthFinding(
        scope,
        check_id,
        "warn",
        f"{what}を確かめられない（{error}）",
        "`gh auth status` で、このリポジトリの管理権限があるアカウントか確かめる",
    )


def _from_items(
    scope: str, items: list[DiagnosticItem], *, runs_in_cloud: bool = False
) -> list[HealthFinding]:
    findings = []
    for item in items:
        severity, detail = item.status, item.detail
        if runs_in_cloud and item.id in _LOCAL_ONLY_IDS and severity == "error":
            severity = "warn"
            detail = f"このパソコンで動かすときだけ関係する: {detail}"
        findings.append(
            HealthFinding(
                scope, item.id, severity, detail, "" if severity == "ok" else _FIXES.get(item.id, "")
            )
        )
    return findings


def _github_slug(root: Path) -> str | None:
    remotes = list_remotes(root)
    for name in sorted(remotes, key=lambda remote: remote != "origin"):
        parsed = parse_github_owner_repo(remotes[name])
        if parsed is not None:
            return "/".join(parsed)
    return None


def _registered_names(slug: str, kind: str) -> set[str]:
    """Names of the Actions secrets or variables a workflow in `slug` can read."""
    names: set[str] = set()
    owner = _gh_get(f"repos/{slug}").get("owner") or {}
    for scope in ("", "organization-") if owner.get("type") == "Organization" else ("",):
        page = 1
        while True:
            data = _gh_get(f"repos/{slug}/actions/{scope}{kind}?per_page=100&page={page}")
            entries = data.get(kind) or []
            names.update(str(entry["name"]).upper() for entry in entries)
            if len(entries) < 100:
                break
            page += 1
    return names


def _check_secrets_and_variables(
    slug: str, workflow: str, agent_chains: dict[str, set[tuple[AgentConfig, ...]]]
) -> list[HealthFinding]:
    settings = f"https://github.com/{slug}/settings/secrets/actions"
    findings: list[HealthFinding] = []
    try:
        secrets = _registered_names(slug, "secrets")
    except GitHubReadError as error:
        findings.append(_unreadable("setup", "secrets", "秘密の登録", error))
    else:
        missing = [
            name
            for name in ("GARDEN_TARGET_TOKEN", "GARDEN_STATE_TOKEN")
            if f"secrets.{name}" in workflow and name not in secrets
        ]
        for name in missing:
            findings.append(
                HealthFinding("setup", "secrets", "error", f"秘密 `{name}` が未登録", f"{settings} で登録する")
            )
        # One usable agent is enough within a chain, but every chain needs one.
        unusable = {
            (repo_id, tuple(sorted({key for agent in chain for key in required_auth_keys(agent)})))
            for repo_id, chains in agent_chains.items()
            for chain in chains
            if all((keys := required_auth_keys(agent)) and secrets.isdisjoint(keys) for agent in chain)
        }
        for repo_id, options in sorted(unusable):
            missing.append(repo_id)
            findings.append(
                HealthFinding(
                    repo_id,
                    "secrets",
                    "error",
                    f"エージェントの認証が未登録（{'、'.join(options)} のどれか）",
                    f"{settings} で一つ登録する",
                )
            )
        if not missing:
            findings.append(
                HealthFinding("setup", "secrets", "ok", "必要な秘密は登録済み（値が正しいかは確かめていない）")
            )

    wanted_variables = [
        name
        for name in ("GARDEN_AGENT_NPM_PACKAGES", "GARDEN_PSTACK_ADAPTER")
        if agent_chains and f"vars.{name}" in workflow
    ]
    try:
        variables = _registered_names(slug, "variables")
    except GitHubReadError as error:
        findings.append(_unreadable("setup", "variables", "変数の登録", error))
    else:
        absent = [name for name in wanted_variables if name not in variables]
        findings.extend(
            HealthFinding(
                "setup",
                "variables",
                "warn",
                f"変数 `{name}` が未登録。ランナーにエージェントの道具が入らない",
                f"{settings.replace('/secrets/', '/variables/')} で登録する（worker-cloud.md §2.6）",
            )
            for name in absent
        )
        if not absent:
            findings.append(HealthFinding("setup", "variables", "ok", "必要な変数は登録済み"))
    return findings


def _hours_since(timestamp: str, now: datetime) -> float:
    return (now - datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).total_seconds() / 3600


def _check_worker_runs(slug: str, now: datetime) -> list[HealthFinding]:
    base = f"repos/{slug}/actions/workflows/{WORKER_WORKFLOW}"
    page_url = f"https://github.com/{slug}/actions/workflows/{WORKER_WORKFLOW}"
    try:
        state = _gh_get(base).get("state")
        runs = _gh_get(f"{base}/runs?status=completed&per_page=30").get("workflow_runs") or []
    except GitHubReadError as error:
        return [_unreadable("setup", "worker_runs", "ワーカーの実行", error)]
    if state != "active":
        return [
            HealthFinding(
                "setup", "worker_runs", "error", f"ワーカーが止めてある（{state}）", f"{page_url} で Enable にする"
            )
        ]
    # A wake-up replaced by a newer one ends as cancelled without running.
    finished = [run for run in runs if run.get("conclusion") not in ("cancelled", "skipped")]
    if not finished:
        return [
            HealthFinding(
                "setup", "worker_runs", "warn", "ワーカーが動いた記録がない", f"{page_url} の Run workflow で一度動かす"
            )
        ]
    failed = 0
    for run in finished:
        if run.get("conclusion") == "success":
            break
        failed += 1
    if failed:
        return [
            HealthFinding(
                "setup",
                "worker_runs",
                "error" if failed >= FAILING_RUNS else "warn",
                f"ワーカーの直近 {failed} 回が続けて失敗",
                f"最後の失敗のログを読む: {finished[0].get('html_url')}",
            )
        ]
    hours = _hours_since(finished[0]["updated_at"], now)
    if hours > STALE_WORKER_HOURS:
        return [
            HealthFinding(
                "setup",
                "worker_runs",
                "warn",
                f"ワーカーが {int(hours // 24)} 日動いていない",
                f"{page_url} の Run workflow で一度動かし、定期起動の設定を確かめる",
            )
        ]
    return [HealthFinding("setup", "worker_runs", "ok", f"最後の実行は成功（{int(hours)} 時間前）")]


def _check_waiting_for_people(scope: str, slug: str, now: datetime) -> HealthFinding:
    try:
        waiting = _gh_get(f"repos/{slug}/issues?state=open&labels=garden:needs-human&per_page=100")
    except GitHubReadError as error:
        return _unreadable(scope, "needs_human", "人を待っている Issue と PR", error)
    if not waiting:
        return HealthFinding(scope, "needs_human", "ok", "人を待っている Issue と PR はない")
    oldest_first = sorted(waiting, key=lambda issue: issue["updated_at"])
    days = [int(_hours_since(issue["updated_at"], now) // 24) for issue in oldest_first]
    shown = [
        f"{'PR' if issue.get('pull_request') else 'Issue'} #{issue['number']} "
        f"{sanitize_markdown_inline(issue.get('title'))[:80]}"
        + (f"（{idle} 日動きなし）" if idle > 0 else "")
        for issue, idle in zip(oldest_first[:5], days)
    ]
    more = f"、ほか {len(waiting) - 5} 件" if len(waiting) > 5 else ""
    return HealthFinding(
        scope,
        "needs_human",
        "warn",
        f"人を待って止まっている: {'、'.join(shown)}{more}",
        f"最後のコメントの理由を読んで答え、`garden:needs-human` を外す: "
        f"https://github.com/{slug}/issues?q=is%3Aopen+label%3Agarden%3Aneeds-human",
    )


def _version(tag: str) -> tuple[int, ...] | None:
    match = _RELEASE_TAG_RE.match(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def _workflow_pins(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    return {
        (a or b).strip("\"'") for a, b in _WORKFLOW_PIN_RE.findall(path.read_text(encoding="utf-8"))
    }


def _check_versions(pins: dict[str, set[str]]) -> list[HealthFinding]:
    """Compare the CLI and each pinned nursery version with the latest release."""
    try:
        latest_tag = str(_gh_get(f"repos/{NURSERY_REPO}/releases/latest").get("tag_name") or "")
    except GitHubReadError as error:
        return [_unreadable("setup", "versions", "最新のリリース", error)]
    latest = _version(latest_tag)
    if latest is None:
        return [HealthFinding("setup", "versions", "warn", f"最新のリリースの版を読めない（{latest_tag}）")]
    findings = []
    if (_version(f"v{__version__}") or latest) < latest:
        findings.append(
            HealthFinding(
                "setup",
                "versions",
                "warn",
                f"この CLI は v{__version__} で、最新の {latest_tag} より古い",
                "quickstart.md の手順 2 で入れ直す",
            )
        )
    for place, refs in pins.items():
        for ref in sorted(refs):
            pinned = _version(ref)
            if pinned is None and not re.fullmatch(r"[0-9a-f]{40}", ref):
                findings.append(
                    HealthFinding(
                        "setup",
                        "versions",
                        "warn",
                        f"{place} が、動く版 `{ref}` を使っている",
                        f"`{latest_tag}` に固定する",
                    )
                )
            elif pinned is not None and pinned < latest:
                findings.append(
                    HealthFinding(
                        "setup",
                        "versions",
                        "warn",
                        f"{place} は {ref} で、最新の {latest_tag} より古い",
                        f"変更点を確かめて `{latest_tag}` に上げる",
                    )
                )
    return findings or [HealthFinding("setup", "versions", "ok", f"最新の {latest_tag} を使っている")]


def _agent_chains(definition_path: Path, worker_cfg: Any) -> set[tuple[AgentConfig, ...]]:
    """Agent chains the worker may run for this garden: one per agent step, and one for PR care."""
    definition = load_definition(definition_path)
    if definition.delegation.mode == "observe_only" or not definition.agents:
        return set()
    step_agents = {
        step.agent for flow in definition.flows.values() for step in flow.steps if step.type == "agent"
    }
    chains = {
        resolve_agent_candidates(
            definition,
            step_agent=step_agent,
            worker_default_agent=worker_cfg.default_agent,
            fallback_refs=worker_cfg.fallback_agents,
        )
        for step_agent in step_agents | {None}
    }
    return {chain for chain in chains if all(agent.adapter != "mock" for agent in chain)}


def _check_hub(
    catalog: Path, workspace: Path, *, approval_branch: str, skip_network: bool, now: datetime
) -> list[HealthFinding]:
    hub_root = catalog.parent
    repositories = read_catalog(catalog)
    workflow_path = hub_root / ".github" / "workflows" / WORKER_WORKFLOW
    has_worker = workflow_path.is_file()
    findings: list[HealthFinding] = []
    if not repositories:
        findings.append(
            HealthFinding(
                "setup", "gardens", "warn", "ガーデンが一つも登録されていない", "`garden hub add <URL>` で登録する"
            )
        )

    chains: dict[str, set[tuple[AgentConfig, ...]]] = {}
    worker_cfg = None
    if has_worker:
        _, items = run_cloud_worker_doctor(
            catalog, skip_network=skip_network, workspace=workspace, approval_branch=approval_branch
        )
        findings.extend(_from_items("setup", [i for i in items if i.id in _CLOUD_CONFIG_IDS]))
        try:
            worker_cfg = read_worker_config(catalog)
        except ValueError:
            pass  # already reported as worker_config

    slugs: dict[str, str] = {}
    for repo_id, entry in repositories.items():
        external = entry.get("mode") == "external"
        checkout = (workspace / entry["path"]).resolve() if entry.get("path") else None
        garden_dir = (hub_root / entry["garden_dir"]).resolve() if external else None
        parsed = parse_github_owner_repo(entry.get("remote"))
        if parsed is not None:
            slugs[repo_id] = "/".join(parsed)
        try:
            target = checkout or resolve_garden_layout(hub_root, garden_dir=garden_dir).config_repo_root
        except DefinitionError as error:
            findings.append(
                HealthFinding(repo_id, "garden_definition", "error", str(error), _FIXES["garden_definition"])
            )
            continue
        _, items = run_doctor(
            target,
            skip_network=skip_network,
            approval_branch=approval_branch,
            garden_dir=garden_dir,
            has_target_checkout=checkout is not None,
        )
        # The permission warning comes once, from the cloud diagnostics.
        items = [i for i in items if not (has_worker and i.id == "agent_permissions")]
        findings.extend(_from_items(repo_id, items, runs_in_cloud=has_worker))
        definition_path = (garden_dir or target / ".garden") / "garden.toml"
        if worker_cfg is not None and definition_path.is_file():
            try:
                garden_chains = _agent_chains(definition_path, worker_cfg)
            except DefinitionError:
                continue  # already reported as garden_definition
            except ValueError as error:
                findings.append(
                    HealthFinding(repo_id, "agents", "error", str(error), "`[worker]` のエージェント名を直す")
                )
                continue
            if garden_chains:
                chains[repo_id] = garden_chains

    if skip_network:
        return findings

    hub_slug = _github_slug(repo_root(hub_root))
    if hub_slug is None:
        findings.append(
            HealthFinding(
                "setup", "git_repo", "warn", "コントロールプレーンの GitHub リポジトリが分からない", _FIXES["git_repo"]
            )
        )
    elif has_worker:
        workflow = workflow_path.read_text(encoding="utf-8")
        findings.extend(_check_secrets_and_variables(hub_slug, workflow, chains))
        findings.extend(_check_worker_runs(hub_slug, now))
    findings.extend(_check_waiting_for_people(repo_id, slug, now) for repo_id, slug in slugs.items())
    pins = {
        "`.github/workflows/" + path.name + "`": _workflow_pins(path)
        for path in (workflow_path, workflow_path.with_name("hub-watch.yml"))
    }
    with catalog.open("rb") as handle:
        nursery_ref = tomllib.load(handle).get("hub", {}).get("nursery_ref")
    if isinstance(nursery_ref, str):
        pins["`[hub].nursery_ref`"] = {nursery_ref}
    findings.extend(_check_versions(pins))
    return findings


def _check_garden(
    target: Path, *, approval_branch: str, skip_network: bool, now: datetime
) -> list[HealthFinding]:
    _, items = run_doctor(target, skip_network=skip_network, approval_branch=approval_branch)
    findings = _from_items("setup", items)
    if skip_network:
        return findings
    try:
        root = repo_root(target)
    except GitError:
        return findings  # already reported as git_repo
    slug = _github_slug(root)
    if slug is not None:
        findings.append(_check_waiting_for_people("setup", slug, now))
    workflow = root / ".github" / "workflows" / "garden.yml"
    findings.extend(_check_versions({"`.github/workflows/garden.yml`": _workflow_pins(workflow)}))
    return findings


def run_health_check(
    root: Path,
    catalog: Path,
    workspace: Path,
    *,
    approval_branch: str = "main",
    skip_network: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check a Control Plane with all its gardens, or a single garden when `catalog` is not a hub."""
    now = now or datetime.now(timezone.utc)
    is_hub = catalog.is_file() and bool(read_hub_config(catalog).hub_id)
    if is_hub:
        findings = _check_hub(
            catalog, workspace, approval_branch=approval_branch, skip_network=skip_network, now=now
        )
    else:
        findings = _check_garden(root, approval_branch=approval_branch, skip_network=skip_network, now=now)
    if skip_network:
        findings = [f for f in findings if f.id != "branch_protection"]  # only GitHub knows it
    findings.sort(key=lambda finding: _SEVERITY_RANK[finding.severity])
    counts = {name: sum(f.severity == name for f in findings) for name in _SEVERITY_RANK}
    return {
        "schema_version": 1,
        "kind": "control_plane" if is_hub else "garden",
        "root": str(catalog.parent if is_hub else root),
        "network_checked": not skip_network,
        "counts": counts,
        "exit_code": 1 if counts["error"] else 0,
        "findings": [finding.to_dict() for finding in findings],
    }


def render_health(result: dict[str, Any]) -> str:
    counts = result["counts"]
    lines = [f"すぐ直す {counts['error']} 件、見ておく {counts['warn']} 件、問題なし {counts['ok']} 件"]
    if not result["network_checked"]:
        lines.append("GitHub の確認（ブランチの保護、秘密、変数、ワーカーの実行、止まった Issue、版）は省いた")
    headings = {"error": "すぐ直す", "warn": "見ておく"}
    for severity, heading in headings.items():
        chosen = [f for f in result["findings"] if f["severity"] == severity]
        if not chosen:
            continue
        lines += ["", f"## {heading}"]
        for number, finding in enumerate(chosen, start=1):
            scope = "" if finding["scope"] == "setup" else f"[{finding['scope']}] "
            lines.append(f"{number}. {scope}{finding['id']}: {finding['detail']}")
            if finding["fix"]:
                lines.append(f"   直し方: {finding['fix']}")
    return "\n".join(lines)
