"""Pure repository-identity URL normalization helper (Foundation layer)."""

from __future__ import annotations

import re
from urllib import parse as urllib_parse


_SCP_REMOTE_RE = re.compile(
    r"^(?:[^@\s/]+@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>[^/\s].*)$"
)


def parse_repo_identity(url_or_slug: str | None) -> str | None:
    """Normalize a GitHub/GHE remote or Issue/PR URL into lowercase 'host/owner/repo'.

    Returns None for local filesystem paths, empty strings, or unparseable URLs.
    """
    raw = str(url_or_slug or "").strip()
    if not raw:
        return None

    host = ""
    path_str = ""
    if "://" in raw:
        parsed = urllib_parse.urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https", "ssh", "git"):
            return None
        host = (parsed.hostname or "").lower()
        path_str = parsed.path or ""
    else:
        scp = _SCP_REMOTE_RE.match(raw)
        if not scp:
            return None
        host = scp.group("host").lower()
        path_str = scp.group("path")

    if not host or "." not in host:
        return None
    segments = [seg for seg in path_str.strip("/").split("/") if seg]
    if len(segments) < 2:
        return None
    owner = segments[0].lower()
    repo = segments[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    repo = repo.lower()
    if not owner or not repo:
        return None
    return f"{host}/{owner}/{repo}"
