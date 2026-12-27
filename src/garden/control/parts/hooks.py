"""Outbound hooks: tell personal agents what happened in a garden (`[hooks.<name>]`, agent-hooks design).

A hook only informs. Whether it arrives, and what the receiver answers, never changes what the
worker does. The message holds a few fixed fields and no text written by others: the receiver
reads the PR or Issue itself, with its own permissions.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import time
import tomllib
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import uuid

from garden.control.catalog import read_catalog
from garden.core.env_sanitize import HOOK_ENV_PREFIX
from garden.core.fs_utils import is_strict_int
from garden.control.hub import _require_string_list, read_hub_config
from garden.control.issues import parse_repo_identity
from garden.control.parts import FinishedRun
from garden.control.state_store import StateStoreError, update_loop_record
from garden.control.wake import resolve_wake_repository

HOOK_SCHEMA = "garden-hook/1"
EVENT_PR_READY = "pr_ready"
EVENT_NEEDS_HUMAN = "needs_human"
EVENT_LOOP_STALE = "loop_stale"
EVENT_PING = "ping"  # only `garden hook test` sends it
HOOK_EVENTS = (EVENT_PR_READY, EVENT_NEEDS_HUMAN, EVENT_LOOP_STALE)
_LABEL_EVENTS = {
    "garden:pr-ready": EVENT_PR_READY,
    "garden:needs-human": EVENT_NEEDS_HUMAN,
}
VIA_WEBHOOK = "webhook"
VIA_MAIL = "mail"
HOOK_AUTHS = ("bearer", "hmac", "none")
SEND_TIMEOUT_SEC = 10
SEND_ATTEMPTS = 2

HOOK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")
_ENV_NAME_RE = re.compile(rf"^{HOOK_ENV_PREFIX}[A-Z0-9_]+\Z")
_MAIL_ADDRESS_RE = re.compile(r"^[^\s@<>,;:\"]+@[^\s@<>,;:\"]+\Z")
_COMMON_KEYS = frozenset({"events", "via", "repos"})
_WEBHOOK_KEYS = frozenset({"url_env", "auth", "secret_env"})
_MAIL_KEYS = frozenset({"to_env", "from_env", "smtp_env"})


@dataclass(frozen=True)
class HookConfig:
    name: str
    events: tuple[str, ...]
    via: str
    env: Mapping[str, str]  # setting (`url_env`, `smtp_env`, ...) -> environment variable
    auth: str = "none"
    repos: tuple[str, ...] | None = None  # None: every registered garden

    def wants(self, event: HookEvent) -> bool:
        return event.name in self.events and (
            event.repo_id is None or self.repos is None or event.repo_id in self.repos
        )


@dataclass(frozen=True)
class HookEvent:
    name: str
    body: Mapping[str, Any]
    subject: str
    repo_id: str | None = None
    loop: str | None = None


class HookSendError(RuntimeError):
    """The message was not accepted. The text never holds a URL, a key or the answer."""

    def __init__(self, detail: str, *, retry: bool = False) -> None:
        super().__init__(detail)
        self.retry = retry


# --- Settings ---


def _parse_hook(name: str, raw: Any, *, gardens: Collection[str], source: Path) -> HookConfig:
    where = f"[hooks.{name}]"
    if not HOOK_NAME_RE.match(name):
        raise ValueError(f"{source}: hook name {name!r} must match {HOOK_NAME_RE.pattern}")
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: {where} must be a table")
    via = raw.get("via", VIA_WEBHOOK)
    if via not in (VIA_WEBHOOK, VIA_MAIL):
        raise ValueError(f"{source}: {where}.via must be webhook or mail, got {via!r}")
    unknown = sorted(set(raw) - _COMMON_KEYS - (_WEBHOOK_KEYS if via == VIA_WEBHOOK else _MAIL_KEYS))
    if unknown:
        raise ValueError(f"{source}: {where} with via = \"{via}\" does not take: {', '.join(unknown)}")
    events = _require_string_list(raw.get("events"), field=f"{where}.events", source=source)
    wrong = sorted(set(events) - set(HOOK_EVENTS))
    if wrong or not events:
        raise ValueError(
            f"{source}: {where}.events must name at least one of {', '.join(HOOK_EVENTS)}"
            + (f", got {', '.join(wrong)}" if wrong else "")
        )
    auth = "none"
    required = sorted(_MAIL_KEYS)
    if via == VIA_WEBHOOK:
        auth = raw.get("auth")
        if auth not in HOOK_AUTHS:
            raise ValueError(
                f"{source}: {where}.auth must be one of {', '.join(HOOK_AUTHS)}, got {auth!r}"
            )
        if auth == "none" and "secret_env" in raw:
            raise ValueError(f"{source}: {where}.secret_env is not used with auth = \"none\"")
        required = ["url_env"] if auth == "none" else ["url_env", "secret_env"]
    env: dict[str, str] = {}
    for key in required:
        value = raw.get(key)
        if not isinstance(value, str) or not _ENV_NAME_RE.match(value):
            # The value is left out: someone may have pasted the secret itself.
            raise ValueError(
                f"{source}: {where}.{key} must name an environment variable "
                f"that starts with {HOOK_ENV_PREFIX} (not the value itself)"
            )
        env[key] = value
    repos: tuple[str, ...] | None = None
    if raw.get("repos") is not None:
        repos = _require_string_list(raw["repos"], field=f"{where}.repos", source=source)
        missing = sorted(set(repos) - set(gardens))
        if missing or not repos:
            raise ValueError(
                f"{source}: {where}.repos must name registered gardens"
                + (f"; unknown: {', '.join(missing)}" if missing else "")
            )
    return HookConfig(name, events, via, env, auth, repos)


def read_hooks(catalog_path: Path) -> dict[str, HookConfig]:
    """Read and check `[hooks]`; an empty dict means that nothing is sent."""
    source = catalog_path.resolve()
    if not source.is_file():
        return {}
    with source.open("rb") as fh:
        raw = tomllib.load(fh).get("hooks")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: [hooks] must hold [hooks.<name>] tables")
    gardens = set(read_catalog(source))
    return {
        name: _parse_hook(name, table, gardens=gardens, source=source)
        for name, table in raw.items()
    }


def hook_env_names(hooks: Mapping[str, HookConfig]) -> list[str]:
    return sorted({name for hook in hooks.values() for name in hook.env.values()})


# --- Events ---


def _event_id(*parts: Any) -> str:
    return hashlib.sha256("\0".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def label_events(
    result: Mapping[str, Any], *, repositories: Mapping[str, Any], hub_id: str | None, run_key: str
) -> list[HookEvent]:
    """The labels that one worker result put on PRs and Issues, as events.

    The result can come from a job that ran an agent. Only the garden, the number and the label
    are taken from it, and each is checked; the rest comes from the catalog.
    """
    found: dict[str, HookEvent] = {}
    care = result.get("pr_care") or {}
    for entry in [*(result.get("processed") or []), *(care.get("processed") or [])]:
        repo_id = entry.get("repo")
        if not isinstance(repo_id, str) or repo_id not in repositories:
            continue
        identity = parse_repo_identity(repositories[repo_id].get("remote"))
        if identity is None:
            continue
        host, _, slug = identity.partition("/")
        for label, number, kind in (
            (entry.get("pr_label"), entry.get("pr_number"), "pull"),
            (entry.get("issue_label"), entry.get("issue_number"), "issues"),
        ):
            name = _LABEL_EVENTS.get(label) if isinstance(label, str) else None
            if name is None or not is_strict_int(number) or number < 1:
                continue
            event_id = _event_id(hub_id, run_key, name, identity, number)
            found[event_id] = HookEvent(
                name,
                {
                    "schema": HOOK_SCHEMA,
                    "id": event_id,
                    "event": name,
                    "hub": hub_id,
                    "repo": slug,
                    "number": number,
                    "url": f"https://{host}/{slug}/{kind}/{number}",
                    "at": _now(),
                },
                f"[garden] {name} {repo_id}#{number}",
                repo_id=repo_id,
            )
    return list(found.values())


def _control_plane_runs_url(hub_root: Path) -> str | None:
    try:
        owner, repo = resolve_wake_repository(hub_root, None)
    except ValueError:
        return None
    return f"https://github.com/{owner}/{repo}/actions/workflows/worker.yml"


def loop_stale_event(loop: str, started_ts: float, *, hub_id: str | None, hub_root: Path) -> HookEvent:
    """One stop is one event: the ID follows from the loop's last start."""
    return HookEvent(
        EVENT_LOOP_STALE,
        {
            "schema": HOOK_SCHEMA,
            "id": _event_id(hub_id, EVENT_LOOP_STALE, loop, started_ts),
            "event": EVENT_LOOP_STALE,
            "hub": hub_id,
            "loop": loop,
            "url": _control_plane_runs_url(hub_root),
            "at": _now(),
        },
        f"[garden] {EVENT_LOOP_STALE} {loop}",
        loop=loop,
    )


def ping_event(*, hub_id: str | None, hub_root: Path) -> HookEvent:
    return HookEvent(
        EVENT_PING,
        {
            "schema": HOOK_SCHEMA,
            "id": uuid.uuid4().hex[:16],
            "event": EVENT_PING,
            "hub": hub_id,
            "url": _control_plane_runs_url(hub_root),
            "at": _now(),
        },
        f"[garden] {EVENT_PING}",
    )


# --- Sending ---


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None  # a redirect would carry the key to another address


def _settings(hook: HookConfig, environ: Mapping[str, str]) -> dict[str, str]:
    values = {key: environ.get(name, "").strip() for key, name in hook.env.items()}
    missing = sorted(hook.env[key] for key, value in values.items() if not value)
    if missing:
        raise HookSendError(f"{', '.join(missing)} is not set")
    return values


def _post_webhook(hook: HookConfig, event: HookEvent, values: Mapping[str, str]) -> str:
    try:
        parsed = urllib_parse.urlsplit(values["url_env"])
        usable = parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        usable = False
    if not usable or not re.fullmatch(r"[!-~]+", values["url_env"]):
        raise HookSendError(f"{hook.env['url_env']} must be an https URL")
    body = json.dumps(event.body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "garden-hook/1",
        "X-Request-ID": str(event.body["id"]),
    }
    if hook.auth == "bearer":
        if not re.fullmatch(r"[!-~]+", values["secret_env"]):
            raise HookSendError(f"{hook.env['secret_env']} holds characters a header cannot carry")
        headers["Authorization"] = f"Bearer {values['secret_env']}"
    elif hook.auth == "hmac":
        timestamp = str(int(time.time()))
        headers["X-Webhook-Timestamp"] = timestamp
        headers["X-Webhook-Signature-V2"] = hmac.new(
            values["secret_env"].encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256
        ).hexdigest()
    request = urllib_request.Request(values["url_env"], data=body, headers=headers, method="POST")
    try:
        with urllib_request.build_opener(_NoRedirect).open(
            request, timeout=SEND_TIMEOUT_SEC
        ) as response:
            return f"HTTP {response.status}"
    except urllib_error.HTTPError as error:
        error.close()
        raise HookSendError(
            f"HTTP {error.code}", retry=error.code == 429 or error.code >= 500
        ) from None
    except (OSError, http.client.HTTPException) as error:
        # The reason of a URLError is another error; only its type is safe to show.
        cause = getattr(error, "reason", None)
        kind = type(cause if isinstance(cause, BaseException) else error).__name__
        raise HookSendError(f"no answer ({kind})", retry=True) from None


def _send_mail(hook: HookConfig, event: HookEvent, values: Mapping[str, str]) -> str:
    for key in ("to_env", "from_env"):
        if not _MAIL_ADDRESS_RE.match(values[key]):
            raise HookSendError(f"{hook.env[key]} must be one mail address")
    try:
        server = urllib_parse.urlsplit(values["smtp_env"])
        host, port = server.hostname, server.port or smtplib.SMTP_SSL_PORT
    except ValueError:
        host, port = None, 0
    if not host or server.scheme != "smtps" or not server.username or not server.password:
        raise HookSendError(
            f"{hook.env['smtp_env']} must look like smtps://<user>:<password>@<host>:465, "
            "with special characters percent-encoded"
        )
    message = EmailMessage()
    message["Subject"] = event.subject
    message["From"] = values["from_env"]
    message["To"] = values["to_env"]
    message["Date"] = datetime.now(timezone.utc)
    message["Message-ID"] = f"<{event.body['id']}.{hook.name}@{values['from_env'].rpartition('@')[2]}>"
    message.set_content(json.dumps(event.body, ensure_ascii=False, indent=2) + "\n")
    try:
        with smtplib.SMTP_SSL(
            host, port, timeout=SEND_TIMEOUT_SEC, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(
                urllib_parse.unquote(server.username), urllib_parse.unquote(server.password)
            )
            smtp.send_message(message)
    except smtplib.SMTPResponseException as error:
        # 4xx asks to try again later.
        raise HookSendError(
            f"SMTP {error.smtp_code}", retry=400 <= error.smtp_code < 500
        ) from None
    except smtplib.SMTPRecipientsRefused as error:
        codes = sorted({code for code, _ in error.recipients.values()})
        raise HookSendError(
            f"SMTP {', '.join(map(str, codes))} (recipient refused)",
            retry=all(400 <= code < 500 for code in codes),
        ) from None
    except (OSError, ValueError) as error:  # SMTPException is an OSError
        raise HookSendError(
            f"no answer ({type(error).__name__})", retry=isinstance(error, OSError)
        ) from None
    return "SMTP 250"


def send_hook(
    hook: HookConfig, event: HookEvent, *, environ: Mapping[str, str] | None = None
) -> str:
    """Send one event, once more after a passing failure. Returns the accepted status."""
    values = _settings(hook, os.environ if environ is None else environ)
    send = _post_webhook if hook.via == VIA_WEBHOOK else _send_mail
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            return send(hook, event, values)
        except HookSendError as error:
            if not error.retry or attempt == SEND_ATTEMPTS:
                raise
        except Exception as error:
            # A setting that passed the checks can still break a library. Its text may hold the
            # setting, so only the type is shown.
            raise HookSendError(f"could not be sent ({type(error).__name__})") from None
    raise AssertionError("unreachable")


def after_run(
    run: FinishedRun, *, send: Callable[[HookConfig, HookEvent], str] = send_hook
) -> list[dict[str, Any]]:
    """Tell every hook what this result changed. Failures are reported and never raised."""
    try:
        hooks = read_hooks(run.catalog_path)
        if not hooks:
            return []
        events = label_events(
            run.result,
            repositories=read_catalog(run.catalog_path),
            hub_id=run.hub_id,
            run_key=run.run_key,
        )
    except (OSError, ValueError) as error:
        return [{"hook": None, "sent": False, "detail": str(error)}]
    records = run.loop_records or {}
    hub_root = run.catalog_path.resolve().parent
    for loop in run.result.get("stale_loops") or []:
        # A loop that never started has not stopped; `garden loop check` reports it.
        started = (records.get(loop) or {}).get("started_ts")
        if started is not None:
            events.append(loop_stale_event(loop, started, hub_id=run.hub_id, hub_root=hub_root))

    reports: list[dict[str, Any]] = []
    for hook in hooks.values():
        failed = False
        for event in events:
            if not hook.wants(event):
                continue
            if event.loop is not None:
                told = (records.get(event.loop) or {}).get("stale_told") or {}
                if told.get(hook.name) == event.body["id"]:
                    continue
            report = {"hook": hook.name, "event": event.name, "id": event.body["id"]}
            reports.append(report)
            if failed:
                report |= {"sent": False, "detail": "skipped after the failure above"}
                continue
            try:
                report |= {"sent": True, "detail": send(hook, event)}
            except HookSendError as error:
                failed = True
                report |= {"sent": False, "detail": str(error)}
                continue
            if event.loop is not None and run.store is not None:
                try:
                    update_loop_record(
                        run.store,
                        event.loop,
                        lambda record, name=hook.name, event_id=event.body["id"]: record.setdefault(
                            "stale_told", {}
                        ).update({name: event_id}),
                    )
                except (StateStoreError, OSError) as error:
                    report["not_recorded"] = str(error)  # so it may be sent again
    return reports


def warnings(reports: Collection[Mapping[str, Any]]) -> list[str]:
    lines = []
    for report in reports:
        if not report["sent"]:
            lines.append(
                f"hook {report['hook'] or '*'} {report.get('event') or ''} "
                f"not sent: {report['detail']}"
            )
        elif "not_recorded" in report:
            lines.append(
                f"hook {report['hook']} {report['event']} sent but not recorded, "
                f"so it may be sent again: {report['not_recorded']}"
            )
    return lines


def render_markdown(reports: Collection[Mapping[str, Any]]) -> str:
    """The hooks that need attention, for the CI run page."""
    lines = []
    for report in reports:
        if not report.get("hook"):
            text = f"Hook の設定を読めないため、何も送っていません: {report['detail']}"
        elif not report.get("sent"):
            text = f"Hook `{report['hook']}` に `{report['event']}` を送れませんでした: {report['detail']}"
        elif "not_recorded" in report:
            text = (
                f"Hook `{report['hook']}` に `{report['event']}` を送りましたが、記録できませんでした。"
                f"もう一度送ることがあります: {report['not_recorded']}"
            )
        else:
            continue
        lines.append(f"> **注意**: {text}")
    return "\n>\n".join(lines) + "\n\n" if lines else ""


# --- `garden hook test` ---


def run_command(args: argparse.Namespace, *, hub_root: Path, catalog_path: Path) -> int:
    """Send a ping to one hook; 1 when it was not accepted, 2 when the settings are wrong."""
    try:
        hooks = read_hooks(catalog_path)
        if args.name not in hooks:
            raise ValueError(
                f"no such hook: {args.name} (in {catalog_path}: {', '.join(hooks) or 'none'})"
            )
        ping = ping_event(hub_id=read_hub_config(catalog_path).hub_id, hub_root=hub_root)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    res = {"hook": args.name, "event": ping.name, "id": ping.body["id"]}
    try:
        res |= {"sent": True, "detail": send_hook(hooks[args.name], ping)}
    except HookSendError as error:
        res |= {"sent": False, "detail": str(error)}
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"{res['hook']}: {'accepted' if res['sent'] else 'not sent'} ({res['detail']})")
    return 0 if res["sent"] else 1


# --- worker.yml ---

_WORKFLOW_INPUT = """\
      hook_test:
        description: 'Only send a ping to this hook (a name under [hooks]); the worker does not run'
        required: false
        default: ''
"""
_WORKFLOW_PLAN_IF = """\
    if: ${{ !inputs.hook_test }}
"""
_WORKFLOW_JOB = """\

  hook_test:
    if: ${{ inputs.hook_test }}
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
@CHECKOUT@
      - name: Send a ping
        env:
          HOOK_NAME: ${{ inputs.hook_test }}
@SECRETS@
        run: |
          python3 .garden/nursery-cli/garden.py --catalog garden.toml hook test "$HOOK_NAME"
"""


def workflow_blocks(catalog_path: Path) -> dict[str, str]:
    """The job for `garden hook test`, and the hooks' secrets for the jobs that send."""
    names = hook_env_names(read_hooks(catalog_path))
    if not names:
        return {}
    secrets = "".join(f"          {name}: ${{{{ secrets.{name} }}}}\n" for name in names)
    return {
        "PART_INPUTS": _WORKFLOW_INPUT,
        "PLAN_IF": _WORKFLOW_PLAN_IF,
        "FINISH_ENV": secrets,
        "PART_JOBS": _WORKFLOW_JOB.replace("@SECRETS@\n", secrets),
    }
