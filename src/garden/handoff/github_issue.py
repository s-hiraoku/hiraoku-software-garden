"""GitHub Issue handoff adapter (`gh` CLI wrapper, MVP-10 Step 2 §7.2)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Literal
from urllib.parse import quote

from garden.handoff import (
    Origin,
    WorkState,
    format_proposal_origin_marker,
    parse_proposal_origin_marker,
)
from garden.hub import IntakeConfig
from garden.issues import parse_repo_identity


WORK_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9]\d*)\Z")
DEFAULT_READY_LABEL = "garden:ready"


def _default_gh_runner(
    args: list[str], *, cwd: Path, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    gh_path = shutil.which("gh")
    if not gh_path:
        raise RuntimeError("gh CLI not found in PATH")
    return subprocess.run(
        [gh_path, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def parse_work_ref(work_ref: str) -> tuple[str, str, int] | None:
    m = WORK_REF_RE.match(work_ref.strip())
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


class GitHubIssueHandoffAdapter:
    """Create, find, and inspect GitHub Issues for adopted external-agent proposals."""

    def __init__(
        self,
        cfg: IntakeConfig,
        *,
        ready_label: str = DEFAULT_READY_LABEL,
        gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.ready_label = ready_label
        self._gh = gh_runner or _default_gh_runner

    def _resolve_repo_host_owner_repo(self, repo_id: str) -> tuple[str, str, str]:
        entry = self.cfg.repositories.get(repo_id)
        if not isinstance(entry, dict):
            raise ValueError(f"repository '{repo_id}' not found in catalog")
        remote = str(entry.get("remote") or "").strip()
        ident = parse_repo_identity(remote) if remote else None
        if ident is None:
            raise ValueError(
                f"repository '{repo_id}' has unparseable GitHub remote: {remote!r}"
            )
        host, owner, repo = ident.split("/", 2)
        return host, owner, repo

    def _host_args(self, host: str) -> list[str]:
        # Always name the host, including github.com, so an inherited GH_HOST never redirects the request.
        return ["--hostname", host]

    def _host_for_work_ref(self, owner: str, repo: str, repo_id: str | None) -> str:
        target = f"{owner.lower()}/{repo.lower()}"
        if repo_id is not None:
            host, r_owner, r_repo = self._resolve_repo_host_owner_repo(repo_id)
            if f"{r_owner.lower()}/{r_repo.lower()}" != target:
                raise ValueError(
                    f"work_ref {owner}/{repo} does not belong to repository '{repo_id}'"
                )
            return host
        hosts: set[str] = set()
        for entry in self.cfg.repositories.values():
            if not isinstance(entry, dict):
                continue
            remote = str(entry.get("remote") or "").strip()
            ident = parse_repo_identity(remote) if remote else None
            if ident is not None:
                h, o, r = ident.split("/", 2)
                if f"{o}/{r}" == target:
                    hosts.add(h)
        if len(hosts) != 1:
            raise ValueError(
                f"cannot resolve a unique host for {owner}/{repo} "
                f"({'ambiguous' if hosts else 'not in catalog'}); pass the proposal's repository"
            )
        return hosts.pop()

    def _ensure_ready_label(
        self, host: str, owner: str, repo: str, number: int, payload: dict[str, Any]
    ) -> None:
        if self._has_ready_label(payload.get("labels")):
            return
        ref = f"{owner}/{repo}#{number}"
        proc = self._gh(
            [
                "api",
                "--method",
                "POST",
                *self._host_args(host),
                f"repos/{owner}/{repo}/issues/{number}/labels",
                "-f",
                f"labels[]={self.ready_label}",
            ],
            cwd=self.cfg.control_plane_root,
            timeout=30,
        )
        labels: Any = None
        if proc.returncode == 0:
            try:
                labels = json.loads(proc.stdout)
            except json.JSONDecodeError:
                labels = None
        if not self._has_ready_label(labels):
            raise RuntimeError(
                f"issue {ref} was created without the '{self.ready_label}' label "
                "(the handoff credentials may lack triage access); add the label to "
                f"{ref} and re-run adopt, which reuses that Issue"
            )

    def _has_ready_label(self, labels: Any) -> bool:
        if not isinstance(labels, list):
            return False
        for lab in labels:
            name = lab.get("name") if isinstance(lab, dict) else lab
            if isinstance(name, str) and name == self.ready_label:
                return True
        return False

    def create_work(
        self,
        repo_id: str,
        title: str,
        body: str,
        origin: Origin,
        flow: Literal["fix", "investigate"],
    ) -> str:
        if flow not in ("fix", "investigate") or origin.flow != flow:
            raise ValueError(
                f"origin.flow ({origin.flow!r}) must match flow ({flow!r})"
            )
        if not self.cfg.hub_id:
            raise ValueError(
                "github_issue handoff requires an explicit [hub].id (never write local_namespace to GitHub)"
            )
        if origin.hub != self.cfg.hub_id:
            raise ValueError(
                f"origin.hub ({origin.hub!r}) must match explicit [hub].id ({self.cfg.hub_id!r})"
            )
        host, owner, repo = self._resolve_repo_host_owner_repo(repo_id)
        marker = format_proposal_origin_marker(origin)
        full_body = f"{marker}\n{body}"
        args = [
            "api",
            "--method",
            "POST",
            *self._host_args(host),
            f"repos/{owner}/{repo}/issues",
            "-f",
            f"title={title}",
            "-f",
            f"body={full_body}",
            "-f",
            f"labels[]={self.ready_label}",
        ]
        proc = self._gh(args, cwd=self.cfg.control_plane_root, timeout=30)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"gh issue create failed ({proc.returncode}): {detail}")
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from gh issue create: {exc}") from exc
        num = payload.get("number") if isinstance(payload, dict) else None
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            raise RuntimeError(f"unexpected issue number in response: {payload!r}")
        self._ensure_ready_label(host, owner, repo, num, payload)
        return f"{owner}/{repo}#{num}"

    def find_work(self, repo_id: str, decision_id: str) -> str | None:
        """Scan paginated repo issues by each configured `bot_logins` creator (never search API, §7.2)."""
        if not self.cfg.hub_id:
            raise ValueError(
                "github_issue handoff requires an explicit [hub].id"
            )
        host, owner, repo = self._resolve_repo_host_owner_repo(repo_id)
        creators = self.cfg.handoff.bot_logins
        if not creators:
            return None

        lower_creators = {c.strip().lower() for c in creators if c.strip()}
        for creator in creators:
            encoded_creator = quote(creator, safe="")
            page = 1
            while True:
                if page > 100:
                    raise RuntimeError(
                        f"gh list issues pagination exceeded 100 pages for creator={creator!r} on {owner}/{repo}"
                    )
                args = [
                    "api",
                    "--method",
                    "GET",
                    *self._host_args(host),
                    f"repos/{owner}/{repo}/issues?state=all&creator={encoded_creator}&per_page=100&page={page}",
                ]
                proc = self._gh(args, cwd=self.cfg.control_plane_root, timeout=30)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    raise RuntimeError(
                        f"gh list issues failed for creator={creator!r} ({proc.returncode}): {detail}"
                    )
                try:
                    items = json.loads(proc.stdout)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(f"invalid JSON from gh list issues: {exc}") from exc
                if not isinstance(items, list) or not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if "pull_request" in item:
                        continue
                    user = item.get("user")
                    author_login = (
                        str(user.get("login") or "").strip().lower()
                        if isinstance(user, dict)
                        else ""
                    )
                    if author_login not in lower_creators:
                        continue
                    num = item.get("number")
                    if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
                        continue
                    body = str(item.get("body") or "")
                    origin, _ = parse_proposal_origin_marker(body)
                    if (
                        origin is not None
                        and origin.hub == self.cfg.hub_id
                        and origin.decision == decision_id
                    ):
                        return f"{owner}/{repo}#{num}"
                if len(items) < 100:
                    break
                page += 1
        return None

    def work_state(self, work_ref: str, repo_id: str | None = None) -> WorkState:
        """Inspect GitHub Issue state, state_reason, and closing PR links (§7.2).

        Pass the proposal's `repo_id` so the host comes from that catalog entry; without it the
        host must be unique among catalog entries with the same `owner/repo`.
        """
        parsed = parse_work_ref(work_ref)
        if parsed is None:
            raise ValueError(f"invalid GitHub work_ref: {work_ref!r}")
        owner, repo, number = parsed
        host = self._host_for_work_ref(owner, repo, repo_id)
        proc = self._gh(
            [
                "api",
                "--method",
                "GET",
                *self._host_args(host),
                f"repos/{owner}/{repo}/issues/{number}",
            ],
            cwd=self.cfg.control_plane_root,
            timeout=30,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"gh issue get failed for {work_ref} ({proc.returncode}): {detail}"
            )
        try:
            issue = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from gh issue get: {exc}") from exc
        if not isinstance(issue, dict):
            raise RuntimeError(f"unexpected issue payload for {work_ref}")

        state = str(issue.get("state") or "").strip().lower()
        if state != "closed":
            return WorkState(status="open")

        state_reason = str(issue.get("state_reason") or "").strip().lower()
        status: Literal["completed", "dropped"] = (
            "dropped" if state_reason in ("not_planned", "duplicate") else "completed"
        )
        fallback_url = str(issue.get("html_url") or "").strip()
        if status == "dropped":
            links = (fallback_url,) if fallback_url else ()
            return WorkState(status=status, links=links)
        links = self._collect_closing_pr_links(
            owner, repo, number, host=host, fallback_url=fallback_url
        )
        return WorkState(status=status, links=links)

    def _collect_closing_pr_links(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        host: str,
        fallback_url: str,
    ) -> tuple[str, ...]:
        """Find merged same-repository PRs that closed the Issue.

        Only closing relationships count: `connected` (linked as closing) and the commit on the
        `closed` event. A plain `cross-referenced` mention is not closing evidence. A failed lookup
        raises so `sync` leaves the proposal open for retry; the Issue URL is used only after
        every lookup succeeded and found no qualifying PR.
        """
        expected_ident = f"{host.lower()}/{owner.lower()}/{repo.lower()}"
        links: list[str] = []
        closing_commits: list[str] = []
        page = 1
        while page <= 100:
            proc = self._gh(
                [
                    "api",
                    "--method",
                    "GET",
                    *self._host_args(host),
                    f"repos/{owner}/{repo}/issues/{number}/timeline?per_page=100&page={page}",
                ],
                cwd=self.cfg.control_plane_root,
                timeout=30,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(
                    f"gh issue timeline failed for {owner}/{repo}#{number} ({proc.returncode}): {detail}"
                )
            try:
                events = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"invalid JSON from gh issue timeline: {exc}") from exc
            if not isinstance(events, list):
                raise RuntimeError(f"unexpected timeline payload for {owner}/{repo}#{number}")
            if not events:
                break
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_type = str(ev.get("event") or "").lower()
                if ev_type == "connected":
                    src = ev.get("source")
                    if not isinstance(src, dict):
                        continue
                    src_issue = src.get("issue")
                    if not isinstance(src_issue, dict):
                        continue
                    pr_meta = src_issue.get("pull_request")
                    if not isinstance(pr_meta, dict) or not pr_meta.get("merged_at"):
                        continue
                    pr_url = str(src_issue.get("html_url") or "").strip()
                    if (
                        pr_url
                        and parse_repo_identity(pr_url) == expected_ident
                        and pr_url not in links
                    ):
                        links.append(pr_url)
                elif ev_type == "closed":
                    commit_id = str(ev.get("commit_id") or "").strip()
                    if commit_id and commit_id not in closing_commits:
                        closing_commits.append(commit_id)
            if len(events) < 100:
                break
            page += 1
        else:
            raise RuntimeError(
                f"gh issue timeline pagination exceeded 100 pages for {owner}/{repo}#{number}"
            )

        if not links and closing_commits:
            for sha in closing_commits:
                cproc = self._gh(
                    [
                        "api",
                        "--method",
                        "GET",
                        *self._host_args(host),
                        f"repos/{owner}/{repo}/commits/{quote(sha, safe='')}/pulls",
                    ],
                    cwd=self.cfg.control_plane_root,
                    timeout=30,
                )
                if cproc.returncode != 0:
                    detail = (cproc.stderr or cproc.stdout or "").strip()
                    raise RuntimeError(
                        f"gh commit pulls lookup failed for {sha} ({cproc.returncode}): {detail}"
                    )
                try:
                    pulls = json.loads(cproc.stdout)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(f"invalid JSON from gh commit pulls: {exc}") from exc
                if not isinstance(pulls, list):
                    raise RuntimeError(f"unexpected commit pulls payload for {sha}")
                for pr in pulls:
                    if not isinstance(pr, dict) or not pr.get("merged_at"):
                        continue
                    pr_url = str(pr.get("html_url") or "").strip()
                    if (
                        pr_url
                        and parse_repo_identity(pr_url) == expected_ident
                        and pr_url not in links
                    ):
                        links.append(pr_url)

        if not links and fallback_url:
            links.append(fallback_url)
        return tuple(links)
