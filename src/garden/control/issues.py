"""GitHub Issue context loader and repository-identity helpers for Garden flows."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from urllib import parse as urllib_parse

from garden.core.lessons import (
    DEFAULT_MIN_OCCURRENCES,
    find_promotion_candidates,
    group_related_lessons,
    lesson_issue_key,
    lesson_run_ids,
    lesson_target_layer,
    parse_lesson_issue_keys,
    record_lesson_issue,
    render_lesson_issue,
    render_lesson_issue_addendum,
)
from garden.core.repo_identity import parse_repo_identity
from garden.control.report import parse_garden_markers


TRUSTED_AUTHOR_ASSOCIATIONS: frozenset[str] = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR"}
)


_GH_OWNER_REPO_SLUG_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")


def parse_github_owner_repo(url_or_slug: str | None) -> tuple[str, str] | None:
    """Extract `(owner, repo)` for a github.com URL or `owner/repo` slug.

    Single source of truth built on `parse_repo_identity`; supports `https://`,
    `ssh://git@`, `git@github.com:`, dotted repository names, and trailing `/`.
    """
    raw = str(url_or_slug or "").strip()
    if not raw:
        return None
    slug_match = _GH_OWNER_REPO_SLUG_RE.match(raw)
    if slug_match:
        return slug_match.group(1), slug_match.group(2)
    ident = parse_repo_identity(raw)
    if ident is None:
        return None
    parts = ident.split("/")
    if len(parts) == 3 and parts[0] == "github.com":
        return parts[1], parts[2]
    return None


def fetch_authenticated_gh_login(
    cwd: Path,
    *,
    hostname: str | None = None,
    gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str | None, str | None]:
    """Query the currently authenticated `gh` identity login (App or user).

    Returns `(login_lower, error_detail)`. Single source of truth used by `worker`,
    `pr_watch`, and `doctor --cloud-worker`. When `hostname` is omitted or empty,
    `--hostname` is not passed so `gh` honors `GH_HOST` / default host resolution.
    """
    last_err = "gh authentication check failed"
    gh_path = shutil.which("gh") if gh_runner is None else None
    if gh_runner is None and not gh_path:
        return None, "gh CLI not found in PATH"

    host_clean = (hostname or "").strip()
    host_args = ["--hostname", host_clean] if host_clean else []
    queries = (
        [
            "api",
            "graphql",
            *host_args,
            "-f",
            "query=query { viewer { login } }",
            "--jq",
            ".data.viewer.login",
        ],
        [
            "api",
            "user",
            *host_args,
            "--jq",
            ".login",
        ],
    )
    for api_args in queries:
        try:
            if gh_runner is not None:
                proc = gh_runner(api_args, cwd=cwd, timeout=15)
            else:
                assert gh_path is not None
                proc = subprocess.run(
                    [gh_path, *api_args],
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            last_err = str(error)
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            login = proc.stdout.strip().splitlines()[0].strip().lower()
            if login and login != "null":
                return login, None
        last_err = proc.stderr.strip() or proc.stdout.strip() or last_err
    return None, last_err


def _is_bot_author(author_raw: Any) -> bool:
    if isinstance(author_raw, dict):
        if author_raw.get("is_bot") is True:
            return True
        for key in ("type", "__typename"):
            val = author_raw.get(key)
            if isinstance(val, str) and val.strip().lower() == "bot":
                return True
        login = str(author_raw.get("login") or "").strip().lower()
        if login.endswith("[bot]"):
            return True
        return False
    if isinstance(author_raw, str):
        return author_raw.strip().lower().endswith("[bot]")
    return False


def _author_login(author_raw: Any) -> str:
    if isinstance(author_raw, dict):
        return str(author_raw.get("login") or "unknown").strip() or "unknown"
    return str(author_raw or "unknown").strip() or "unknown"


def _normalize_issue_payload(data: dict[str, Any]) -> dict[str, Any]:
    number_raw = data.get("number")
    number: int | None = None
    if number_raw is not None:
        if (
            not isinstance(number_raw, int)
            or isinstance(number_raw, bool)
            or number_raw <= 0
        ):
            raise ValueError("issue payload 'number' must be a positive integer")
        number = int(number_raw)
    title = " ".join(str(data.get("title") or "").split())
    if not title:
        raise ValueError("issue payload must include a non-empty 'title'")
    body = str(data.get("body") or "")
    url = str(data.get("url") or "").strip()
    state = str(data.get("state") or "OPEN").strip() or "OPEN"
    updated_at = str(data.get("updatedAt") or data.get("updated_at") or "").strip()

    explicit_repo = data.get("repository")
    repository = (
        parse_repo_identity(url)
        or (
            parse_repo_identity(explicit_repo)
            if isinstance(explicit_repo, str)
            else None
        )
    )
    if (
        repository is None
        and isinstance(explicit_repo, str)
        and explicit_repo.strip().count("/") == 2
        and "." in explicit_repo.strip().split("/", 1)[0]
    ):
        repository = explicit_repo.strip().lower()

    raw_labels = data.get("labels") or []
    labels: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, str) and item.strip():
                labels.append(item.strip())
            elif (
                isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and item["name"].strip()
            ):
                labels.append(item["name"].strip())

    raw_comments = data.get("comments") or []
    comments: list[dict[str, str]] = []
    if isinstance(raw_comments, list):
        for item in raw_comments:
            if not isinstance(item, dict):
                continue
            cbody = str(item.get("body") or "").strip()
            if not cbody:
                continue
            # Exclude automated Garden reports using the canonical marker parser
            if parse_garden_markers(cbody):
                continue
            author_raw = item.get("author")
            if _is_bot_author(author_raw):
                continue
            assoc_raw = item.get("authorAssociation") or item.get("author_association")
            assoc = str(assoc_raw or "").strip().upper()
            if assoc not in TRUSTED_AUTHOR_ASSOCIATIONS:
                continue
            author = _author_login(author_raw)
            created_at = str(item.get("createdAt") or item.get("created_at") or "").strip()
            comments.append(
                {
                    "author": author,
                    "author_association": assoc,
                    "body": cbody,
                    "created_at": created_at,
                }
            )

    return {
        "number": number,
        "title": title,
        "body": body,
        "url": url,
        "repository": repository,
        "state": state,
        "updated_at": updated_at,
        "labels": labels,
        "comments": comments,
    }


def load_issue_context_file(path: Path) -> dict[str, Any]:
    """Load an offline JSON Issue context file (for tests or pre-fetched workflows)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: issue file must contain a JSON object")
    return _normalize_issue_payload(raw)


def fetch_github_issue(
    issue_number: int, *, cwd: Path, gh_repo: str | None = None
) -> dict[str, Any]:
    """Fetch a GitHub Issue (title, body, labels, trusted non-bot comments) via `gh issue view`."""
    if (
        isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number <= 0
    ):
        raise ValueError(
            f"issue_number must be a positive integer, got {issue_number!r}"
        )
    if not shutil.which("gh"):
        raise RuntimeError("gh CLI is required to fetch GitHub issue context")
    cmd = ["gh", "issue", "view", str(issue_number)]
    if gh_repo:
        cmd.extend(["-R", gh_repo])
    cmd.extend(["--json", "number,title,body,labels,url,state,updatedAt,comments"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"gh issue view #{issue_number} timed out after {error.timeout}s"
        ) from error
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh issue view #{issue_number} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            f"gh issue view #{issue_number} returned invalid JSON: {error}"
        ) from error
    if not isinstance(data, dict):
        raise RuntimeError(f"gh issue view #{issue_number} returned non-object JSON")
    return _normalize_issue_payload(data)


def _run_gh(
    args: list[str],
    *,
    cwd: Path,
    gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> str:
    try:
        if gh_runner is not None:
            proc = gh_runner(args, cwd=cwd, timeout=60)
        else:
            gh_path = shutil.which("gh")
            if not gh_path:
                raise RuntimeError("gh CLI not found in PATH")
            proc = subprocess.run(
                [gh_path, *args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"gh {args[0]} failed: {error}") from error
    if proc.returncode != 0:
        raise RuntimeError(f"gh {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _list_lesson_issues(
    owner_repo: str,
    *,
    cwd: Path,
    gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
    require_identity: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return `(marker key -> url, url -> state)` over all open and closed Issues.

    Markers count only from trusted authors, so outsiders cannot suppress an Issue.
    """
    out = _run_gh(
        [
            "api",
            "--paginate",
            "--hostname",
            "github.com",
            f"repos/{owner_repo}/issues?state=all&per_page=100",
            "--jq",
            ".[] | select(.pull_request == null) | "
            "{html_url, state, body, author_association, login: .user.login}",
        ],
        cwd=cwd,
        gh_runner=gh_runner,
    )
    login, error = fetch_authenticated_gh_login(cwd, hostname="github.com", gh_runner=gh_runner)
    if require_identity and login is None:
        raise RuntimeError(f"could not identify the authenticated GitHub user or app: {error}")
    by_key: dict[str, str] = {}
    states: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"gh api returned invalid JSON: {error}") from error
        url = str(item.get("html_url") or "")
        states[url] = str(item.get("state") or "")
        trusted = str(item.get("author_association") or "").upper() in TRUSTED_AUTHOR_ASSOCIATIONS
        if not trusted and not (login and str(item.get("login") or "").lower() == login):
            continue
        for key in parse_lesson_issue_keys(str(item.get("body") or "")):
            by_key[key] = url
    return by_key, states


def _persist_lesson_issue_evidence(
    owner_repo: str,
    issue_number: str,
    record: dict[str, Any],
    *,
    cwd: Path,
    gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> None:
    endpoint = f"repos/{owner_repo}/issues/{issue_number}"
    api = ["api", "--hostname", "github.com"]
    out = _run_gh([*api, "--method", "GET", endpoint], cwd=cwd, gh_runner=gh_runner)
    try:
        data = json.loads(out)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"gh api returned invalid JSON for {endpoint}: {error}") from error
    if not isinstance(data, dict) or "pull_request" in data or "body" not in data:
        raise RuntimeError(f"gh api did not return an Issue body for {endpoint}")
    expected_url = f"https://github.com/{owner_repo}/issues/{issue_number}"
    if str(data.get("html_url") or "").casefold() != expected_url.casefold():
        raise RuntimeError(f"gh api returned an Issue outside {endpoint}")
    body = data["body"]
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise RuntimeError(f"gh api returned a non-text Issue body for {endpoint}")
    if lesson_issue_key(record) in parse_lesson_issue_keys(body):
        return
    addendum = render_lesson_issue_addendum(record)
    updated_body = f"{body}\n\n{addendum}" if body else addendum
    _run_gh(
        [*api, "--method", "PATCH", endpoint, "-f", f"body={updated_body}"],
        cwd=cwd,
        gh_runner=gh_runner,
    )


def sync_lesson_issues(
    target_root: Path,
    *,
    repo: str,
    garden_dir: Path | None = None,
    target_layer: str = "garden",
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    create: bool = False,
    gh_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Draft (or with `create=True`, open) improvement Issues for promotion candidates.

    No label is attached: a human approves work by adding `garden:ready`.
    If existing Issues cannot be listed, nothing is created.
    Concurrent runs against one repository are not locked; callers must serialize them.
    """
    parsed = parse_github_owner_repo(repo)
    if parsed is None:
        raise ValueError(f"--repo must be a github.com URL or owner/repo, got {repo!r}")
    owner_repo = f"{parsed[0]}/{parsed[1]}"
    candidates = [
        rec
        for rec in find_promotion_candidates(
            target_root, garden_dir=garden_dir, min_occurrences=min_occurrences
        )
        if lesson_target_layer(rec) == target_layer
    ]
    by_key, states = _list_lesson_issues(
        owner_repo, cwd=target_root, gh_runner=gh_runner, require_identity=create
    )

    issue_url_pattern = re.compile(
        rf"https://github\.com/{re.escape(owner_repo)}/issues/([1-9][0-9]*)", re.IGNORECASE
    )

    def recorded_url(rec: dict[str, Any]) -> str:
        promo = rec.get("promotion") if isinstance(rec.get("promotion"), dict) else {}
        urls = promo.get("issue_urls")
        scoped = urls.get(owner_repo.casefold()) if isinstance(urls, dict) else None
        for value in (scoped, promo.get("issue_url")):
            if isinstance(value, str) and issue_url_pattern.fullmatch(value):
                return value
        return ""

    def known_url(rec: dict[str, Any]) -> str:
        return by_key.get(lesson_issue_key(rec)) or recorded_url(rec)

    # A sibling signal of an already filed failure (same runs) joins that Issue.
    url_by_runs = {
        lesson_run_ids(rec): known_url(rec)
        for rec in candidates
        if lesson_run_ids(rec) and known_url(rec)
    }
    existing: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for rec in candidates:
        lesson_id = str(rec["lesson_id"])
        url = known_url(rec) or url_by_runs.get(lesson_run_ids(rec), "")
        if not url:
            pending.append(rec)
            continue
        existing.append(
            {
                "lesson_id": lesson_id,
                "url": url,
                # A closed Issue with growing occurrences means the fix may not have held.
                "state": states.get(url, "unknown"),
                "occurrences": rec.get("occurrences"),
            }
        )
        if create:
            key = lesson_issue_key(rec)
            if key not in by_key:
                match = issue_url_pattern.fullmatch(url)
                if match is None:
                    raise RuntimeError(f"invalid Issue URL for {owner_repo}: {url!r}")
                _persist_lesson_issue_evidence(
                    owner_repo, match[1], rec, cwd=target_root, gh_runner=gh_runner
                )
            if recorded_url(rec) != url:
                record_lesson_issue(
                    target_root, lesson_id, url, owner_repo=owner_repo, garden_dir=garden_dir
                )

    issues: list[dict[str, Any]] = []
    for group in group_related_lessons(pending):
        title, body = render_lesson_issue(group)
        lesson_ids = [str(r["lesson_id"]) for r in group]
        url = None
        if create:
            url = _run_gh(
                ["issue", "create", "-R", f"github.com/{owner_repo}", f"--title={title}", f"--body={body}"],
                cwd=target_root,
                gh_runner=gh_runner,
            ).strip()
            for lesson_id in lesson_ids:
                record_lesson_issue(
                    target_root, lesson_id, url, owner_repo=owner_repo, garden_dir=garden_dir
                )
        issues.append({"lesson_ids": lesson_ids, "title": title, "body": body, "url": url})

    return {"repo": owner_repo, "created": create, "issues": issues, "existing": existing}
