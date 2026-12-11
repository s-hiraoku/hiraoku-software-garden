"""Pure proposal file parser, deterministic validator, and status/context renderer (MVP-10).

Zero filesystem, Git, or network I/O lives in this module. All untrusted proposal
inputs pass through `check_proposal_bytes` before anything touches the Proposal Store
or external handoff surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Literal, Mapping, Sequence


PROPOSAL_SCHEMA = "garden-proposal/1"
STATUS_SCHEMA = "garden-proposal-status/1"
CONTEXT_SCHEMA = "garden-proposal-context/1"

MAX_PROPOSAL_BYTES = 64 * 1024
MAX_TITLE_LEN = 120
MAX_PUBLIC_SUMMARY_LEN = 2000
MAX_CRITERIA_COUNT = 20
MAX_SOURCE_KEYS_COUNT = 10

PUBLIC_SUMMARY_HEADING = "公開してよい要約"

VALID_PROPOSAL_KINDS: tuple[str, ...] = ("defect", "expectation", "investigate", "ops")
VALID_CONFIDENCES: tuple[str, ...] = ("low", "medium", "high")
VALID_ADOPT_VERBS: tuple[str, ...] = ("fix", "spec", "investigate")
VALID_REJECT_REASONS: tuple[str, ...] = ("noise", "duplicate", "out_of_scope", "wont_fix")
VALID_PROPOSAL_STATES: tuple[str, ...] = (
    "rejected_input",
    "open",
    "merged",
    "digested",
    "adopted",
    "rejected",
    "resolved",
    "reopened",
)

PROPOSAL_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md\Z")
FRONTMATTER_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SPEC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\Z")
CRITERION_ID_RE = re.compile(r"^(?:AC|INV)-\d{3,}\Z")
SOURCE_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:/@+=-]{1,200}\Z")
CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}\Z")
PROPOSAL_ID_RE = re.compile(r"^P-\d{8}-\d{4,}\Z")
_SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*\Z")
_UNICODE_LINE_SEPS = ("\u0085", "\u2028", "\u2029")

ALLOWED_FRONTMATTER_KEYS = frozenset(
    {
        "schema",
        "repo",
        "kind",
        "title",
        "spec",
        "criteria",
        "source_keys",
        "client_ref",
        "confidence",
        "contains_personal_data",
        "duplicate_of",
    }
)

REQUIRED_FRONTMATTER_KEYS: tuple[str, ...] = (
    "schema",
    "repo",
    "kind",
    "title",
    "source_keys",
    "client_ref",
    "contains_personal_data",
)


@dataclass(frozen=True)
class ParsedProposal:
    schema: str
    sender: str
    file_name: str
    repo: str
    kind: str
    title: str
    spec: str | None
    criteria: tuple[str, ...]
    source_keys: tuple[str, ...]
    client_ref: str
    confidence: str
    contains_personal_data: bool
    duplicate_of: str | None
    public_summary: str
    private_sections: tuple[tuple[str, str], ...]
    transcribed_body: str
    summary_sha: str


@dataclass(frozen=True)
class ProposalCheckResult:
    ok: bool
    reason: str | None = None
    proposal: ParsedProposal | None = None
    client_ref: str | None = None


@dataclass(frozen=True)
class ApprovedSpecView:
    spec_id: str
    version: int
    title: str
    criteria: tuple[tuple[str, str], ...] = ()

    @property
    def criteria_ids(self) -> frozenset[str]:
        return frozenset(cid for cid, _ in self.criteria)


def is_valid_proposal_filename(name: str) -> bool:
    return bool(PROPOSAL_FILENAME_RE.match(name))


def _has_forbidden_title_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in _UNICODE_LINE_SEPS:
            return True
    return False


def _has_forbidden_summary_control_chars(text: str) -> bool:
    for ch in text:
        if ch in ("\n", "\t"):
            continue
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return True
    return False


def normalize_public_summary(text: str) -> str:
    """Normalize public summary text per detailed design §4.2."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for sep in _UNICODE_LINE_SEPS:
        normalized = normalized.replace(sep, "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def build_transcribed_body(
    title: str,
    public_summary: str,
    spec: str | None,
    criteria: Sequence[str] = (),
) -> str:
    """Build the exact transcribed body used for summary_sha and external handoff (§4.2)."""
    norm_summary = normalize_public_summary(public_summary)
    if spec:
        crit_part = " ".join(criteria)
        spec_line = f"- 仕様: {spec} {crit_part}" if crit_part else f"- 仕様: {spec}"
    else:
        spec_line = "- 仕様: 未特定"
    return f"# {title}\n\n{norm_summary}\n\n{spec_line}"


def compute_summary_sha(transcribed_body: str) -> str:
    """Return the first 12 lowercase hex chars of SHA-256 over UTF-8 transcribed body (§4.2)."""
    return hashlib.sha256(transcribed_body.encode("utf-8")).hexdigest()[:12]


def _unquote_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and (
        (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")
    ):
        return val[1:-1]
    return val


def _parse_frontmatter_strict(lines: list[str]) -> tuple[dict[str, str] | None, str | None]:
    """Parse `key: value` frontmatter lines, rejecting duplicate keys explicitly (§4.1)."""
    fields: dict[str, str] = {}
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in raw_line:
            return None, "invalid_frontmatter"
        key_part, val_part = raw_line.split(":", 1)
        key = key_part.strip()
        if not key or not FRONTMATTER_KEY_RE.match(key):
            return None, "invalid_frontmatter"
        if key in fields:
            return None, f"duplicate_field:{key}"
        fields[key] = _unquote_scalar(val_part)
    return fields, None


def _split_frontmatter_and_body(text: str) -> tuple[list[str] | None, str | None]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, None
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None, None
    return lines[1:end_idx], "\n".join(lines[end_idx + 1 :])


def extract_client_ref_best_effort(raw_bytes: bytes) -> str | None:
    """Best-effort extraction of a valid, non-duplicated `client_ref` for receipt keying (§5.1)."""
    if len(raw_bytes) > MAX_PROPOSAL_BYTES:
        return None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    fm_lines, _ = _split_frontmatter_and_body(text)
    if fm_lines is None:
        return None
    fm, err = _parse_frontmatter_strict(fm_lines)
    if err is not None or fm is None:
        return None
    ref = fm.get("client_ref", "").strip()
    if ref and CLIENT_REF_RE.match(ref):
        return ref
    return None


def _parse_body_sections(body: str) -> tuple[str | None, list[tuple[str, str]], bool]:
    """Split Markdown body by `## ` headings.

    Returns `(public_summary_raw, private_sections, duplicate_public_heading)`.
    Any non-empty text before the first `## ` heading is recorded as a private preamble section.
    """
    public_summary: str | None = None
    duplicate_public = False
    private_sections: list[tuple[str, str]] = []

    current_heading: str | None = None
    current_lines: list[str] = []

    def _flush() -> None:
        nonlocal public_summary, duplicate_public
        content = "\n".join(current_lines)
        if current_heading is None:
            if content.strip():
                private_sections.append(("(preamble)", content.strip()))
            return
        if current_heading == PUBLIC_SUMMARY_HEADING:
            if public_summary is not None:
                duplicate_public = True
            else:
                public_summary = content
        else:
            private_sections.append((current_heading, content))

    for line in body.split("\n"):
        match = _SECTION_HEADING_RE.match(line)
        if match:
            _flush()
            current_heading = match.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)
    _flush()
    return public_summary, private_sections, duplicate_public


def _parse_csv_list(raw: str) -> list[str] | None:
    if not raw.strip():
        return []
    parts = [part.strip() for part in raw.split(",")]
    if any(not p for p in parts):
        return None
    return parts


def check_proposal_bytes(
    raw_bytes: bytes,
    *,
    sender_id: str,
    file_name: str,
    allowed_repos: Sequence[str],
    approved_specs_by_repo: Mapping[str, Mapping[str, ApprovedSpecView]],
    box_tracked: bool = False,
    sender_public_sources_only: bool = False,
    existing_proposal_ids: frozenset[str] = frozenset(),
    existing_proposal_ids_by_repo: Mapping[str, frozenset[str]] | None = None,
    skip_duplicate_reference_check: bool = False,
) -> ProposalCheckResult:
    """Validate proposal bytes strictly in §5.2 order without any I/O."""
    # Step 1: size, UTF-8 encoding, frontmatter syntax
    if len(raw_bytes) > MAX_PROPOSAL_BYTES:
        return ProposalCheckResult(ok=False, reason="too_large")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return ProposalCheckResult(ok=False, reason="invalid_encoding")

    fm_lines, body = _split_frontmatter_and_body(text)
    if fm_lines is None or body is None:
        return ProposalCheckResult(ok=False, reason="invalid_frontmatter")

    fm, fm_err = _parse_frontmatter_strict(fm_lines)
    if fm_err is not None or fm is None:
        return ProposalCheckResult(ok=False, reason=fm_err or "invalid_frontmatter")

    raw_ref = fm.get("client_ref", "").strip()
    valid_client_ref = raw_ref if (raw_ref and CLIENT_REF_RE.match(raw_ref)) else None

    # Step 2: schema
    if "schema" not in fm or not fm["schema"].strip():
        return ProposalCheckResult(
            ok=False, reason="missing_field:schema", client_ref=valid_client_ref
        )
    if fm["schema"].strip() != PROPOSAL_SCHEMA:
        return ProposalCheckResult(
            ok=False, reason="unsupported_schema", client_ref=valid_client_ref
        )

    # Step 3: unknown keys, required keys, and value constraints
    for key in fm:
        if key not in ALLOWED_FRONTMATTER_KEYS:
            return ProposalCheckResult(
                ok=False, reason=f"unknown_field:{key}", client_ref=valid_client_ref
            )

    for key in REQUIRED_FRONTMATTER_KEYS:
        if key not in fm or not fm[key].strip():
            return ProposalCheckResult(
                ok=False, reason=f"missing_field:{key}", client_ref=valid_client_ref
            )

    repo = fm["repo"].strip()
    kind = fm["kind"].strip()
    if kind not in VALID_PROPOSAL_KINDS:
        return ProposalCheckResult(
            ok=False, reason="invalid_field:kind", client_ref=valid_client_ref
        )

    title = fm["title"].strip()
    if (
        not title
        or len(title) > MAX_TITLE_LEN
        or _has_forbidden_title_chars(title)
        or "<!--" in title
    ):
        return ProposalCheckResult(
            ok=False, reason="invalid_field:title", client_ref=valid_client_ref
        )

    raw_spec = fm.get("spec", "").strip()
    raw_criteria = fm.get("criteria", "").strip()
    if kind == "defect":
        if not raw_spec:
            return ProposalCheckResult(
                ok=False, reason="missing_field:spec", client_ref=valid_client_ref
            )
        if not raw_criteria:
            return ProposalCheckResult(
                ok=False, reason="missing_field:criteria", client_ref=valid_client_ref
            )
    elif raw_criteria and not raw_spec:
        return ProposalCheckResult(
            ok=False, reason="missing_field:spec", client_ref=valid_client_ref
        )

    spec_id: str | None = None
    if raw_spec:
        if not SPEC_ID_RE.match(raw_spec):
            return ProposalCheckResult(
                ok=False, reason="invalid_field:spec", client_ref=valid_client_ref
            )
        spec_id = raw_spec

    criteria_list: list[str] = []
    if raw_criteria:
        parsed_crit = _parse_csv_list(raw_criteria)
        if (
            parsed_crit is None
            or not (1 <= len(parsed_crit) <= MAX_CRITERIA_COUNT)
            or any(not CRITERION_ID_RE.match(c) for c in parsed_crit)
        ):
            return ProposalCheckResult(
                ok=False, reason="invalid_field:criteria", client_ref=valid_client_ref
            )
        seen_c: set[str] = set()
        for cid in parsed_crit:
            if cid not in seen_c:
                seen_c.add(cid)
                criteria_list.append(cid)

    parsed_sk = _parse_csv_list(fm["source_keys"])
    if (
        parsed_sk is None
        or not (1 <= len(parsed_sk) <= MAX_SOURCE_KEYS_COUNT)
        or any(not SOURCE_KEY_RE.match(sk) for sk in parsed_sk)
    ):
        return ProposalCheckResult(
            ok=False, reason="invalid_field:source_keys", client_ref=valid_client_ref
        )
    source_keys: list[str] = []
    seen_sk: set[str] = set()
    for sk in parsed_sk:
        if sk not in seen_sk:
            seen_sk.add(sk)
            source_keys.append(sk)

    client_ref = fm["client_ref"].strip()
    if not CLIENT_REF_RE.match(client_ref):
        return ProposalCheckResult(
            ok=False, reason="invalid_field:client_ref", client_ref=None
        )

    confidence = fm.get("confidence", "medium").strip() or "medium"
    if confidence not in VALID_CONFIDENCES:
        return ProposalCheckResult(
            ok=False, reason="invalid_field:confidence", client_ref=client_ref
        )

    raw_pii = fm["contains_personal_data"].strip()
    if raw_pii == "true":
        contains_personal_data = True
    elif raw_pii == "false":
        contains_personal_data = False
    else:
        return ProposalCheckResult(
            ok=False,
            reason="invalid_field:contains_personal_data",
            client_ref=client_ref,
        )

    raw_dup = fm.get("duplicate_of", "").strip()
    duplicate_of: str | None = None
    if raw_dup:
        if not PROPOSAL_ID_RE.match(raw_dup):
            return ProposalCheckResult(
                ok=False, reason="invalid_field:duplicate_of", client_ref=client_ref
            )
        duplicate_of = raw_dup

    # Step 4: public summary section
    public_raw, private_sections, duplicate_public = _parse_body_sections(body)
    if public_raw is None:
        return ProposalCheckResult(
            ok=False, reason="missing_public_summary", client_ref=client_ref
        )
    if duplicate_public:
        return ProposalCheckResult(
            ok=False, reason="invalid_public_summary", client_ref=client_ref
        )
    public_summary = normalize_public_summary(public_raw)
    if (
        not public_summary
        or len(public_summary) > MAX_PUBLIC_SUMMARY_LEN
        or _has_forbidden_summary_control_chars(public_summary)
        or "<!--" in public_summary
    ):
        return ProposalCheckResult(
            ok=False, reason="invalid_public_summary", client_ref=client_ref
        )

    # Step 5: repo allowed for sender
    if repo not in allowed_repos:
        return ProposalCheckResult(
            ok=False, reason="repo_not_allowed", client_ref=client_ref
        )

    # Step 6: spec / criteria exist in approved branch specs (checked even for non-defect)
    if spec_id is not None:
        repo_specs = approved_specs_by_repo.get(repo, {})
        spec_view = repo_specs.get(spec_id)
        if spec_view is None:
            return ProposalCheckResult(
                ok=False, reason="unknown_spec", client_ref=client_ref
            )
        if any(cid not in spec_view.criteria_ids for cid in criteria_list):
            return ProposalCheckResult(
                ok=False, reason="unknown_criteria", client_ref=client_ref
            )

    # Step 7: tracked box rules
    if box_tracked:
        if not sender_public_sources_only:
            return ProposalCheckResult(
                ok=False, reason="tracked_box_not_allowed", client_ref=client_ref
            )
        if contains_personal_data or bool(private_sections):
            return ProposalCheckResult(
                ok=False,
                reason="private_content_in_tracked_box",
                client_ref=client_ref,
            )

    # Step 8: duplicate_of refers to an existing non-digest proposal in the same sender + same repo
    if duplicate_of is not None and not skip_duplicate_reference_check:
        valid_dup_ids = (
            existing_proposal_ids_by_repo.get(repo, frozenset())
            if existing_proposal_ids_by_repo is not None
            else existing_proposal_ids
        )
        if duplicate_of not in valid_dup_ids:
            return ProposalCheckResult(
                ok=False, reason="unknown_duplicate_of", client_ref=client_ref
            )

    transcribed_body = build_transcribed_body(
        title=title,
        public_summary=public_summary,
        spec=spec_id,
        criteria=criteria_list,
    )
    summary_sha = compute_summary_sha(transcribed_body)

    parsed = ParsedProposal(
        schema=PROPOSAL_SCHEMA,
        sender=sender_id,
        file_name=file_name,
        repo=repo,
        kind=kind,
        title=title,
        spec=spec_id,
        criteria=tuple(criteria_list),
        source_keys=tuple(source_keys),
        client_ref=client_ref,
        confidence=confidence,
        contains_personal_data=contains_personal_data,
        duplicate_of=duplicate_of,
        public_summary=public_summary,
        private_sections=tuple(private_sections),
        transcribed_body=transcribed_body,
        summary_sha=summary_sha,
    )
    return ProposalCheckResult(ok=True, proposal=parsed, client_ref=client_ref)


def format_public_result(
    *,
    title: str,
    verb: str | None,
    outcome: Literal["completed", "dropped"],
) -> str:
    """Render standardized public_result text without LLM generation (§7.3)."""
    if outcome == "dropped":
        return f"「{title}」は対応を見送りました。"
    if verb == "fix":
        return f"「{title}」を修正しました。"
    if verb == "investigate":
        return f"「{title}」の調査を終えました。"
    if verb == "spec":
        return f"「{title}」を仕様に反映しました。"
    return f"「{title}」の対応を完了しました。"


def build_status_payload(
    *,
    file_name: str,
    client_ref: str | None,
    proposal_id: str | None,
    state: str,
    reason: str | None,
    public_result: str | None,
    links: Sequence[str],
    updated_at: str,
) -> dict[str, Any]:
    """Build status/<sender>/<name>.json payload (§4.3)."""
    return {
        "schema": STATUS_SCHEMA,
        "file": file_name,
        "client_ref": client_ref,
        "proposal_id": proposal_id,
        "state": state,
        "reason": reason,
        "public_result": public_result,
        "links": list(links),
        "updated_at": updated_at,
    }


def build_context_payload(
    *,
    hub_id: str,
    generated_at: str,
    approval_commit: str,
    allowed_repos: Sequence[str],
    approved_specs_by_repo: Mapping[str, Mapping[str, ApprovedSpecView]],
    sender_proposals: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build context/<sender>.json payload (§4.4). Never leaks private sections or other senders."""
    repos_list: list[dict[str, Any]] = []
    for repo_id in allowed_repos:
        spec_map = approved_specs_by_repo.get(repo_id, {})
        specs_out: list[dict[str, Any]] = []
        for spec_id in sorted(spec_map.keys()):
            sv = spec_map[spec_id]
            specs_out.append(
                {
                    "spec": sv.spec_id,
                    "version": sv.version,
                    "title": sv.title,
                    "criteria": [
                        {"id": cid, "text": ctext} for cid, ctext in sv.criteria
                    ],
                }
            )
        repos_list.append({"repo": repo_id, "specs": specs_out})

    proposals_out = [
        {
            "proposal_id": str(p["proposal_id"]),
            "repo": str(p["repo"]),
            "kind": str(p["kind"]),
            "state": str(p["state"]),
            "source_keys": list(p.get("source_keys") or ()),
        }
        for p in sender_proposals
    ]
    return {
        "schema": CONTEXT_SCHEMA,
        "hub_id": hub_id,
        "generated_at": generated_at,
        "approval_commit": approval_commit,
        "repos": repos_list,
        "proposals": proposals_out,
    }
