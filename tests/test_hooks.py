"""Outbound hooks (`[hooks]`, agent-hooks design): what is sent, to whom, and what must never happen."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from garden.cli import _print_part_warnings, main as cli_main
from garden.core.env_sanitize import build_allowed_env
from garden.control.parts import FinishedRun
from garden.control.parts.hooks import (
    HookSendError,
    after_run,
    label_events,
    ping_event,
    read_hooks,
    render_markdown,
    send_hook,
)
from garden.control.hub import WorkerStateConfig, _render_hub_worker_workflow, write_worker_workflow
from garden.control.state_store import (
    LOOPS_STATE_KEY,
    normalize_loops_section,
    open_state_store,
    update_loop_record,
)
from garden.control.worker_state import added_state_label
from tests.test_operation_loops import _LoopsFixture
from tests.test_worker_schedule import _issue

CATALOG = """
[hub]
id = "example-hub"

[repositories.app]
path = "app"
remote = "https://github.com/example-org/example-app.git"
description = "app"
check = ["true"]

[repositories.lib]
path = "lib"
remote = "git@github.com:example-org/example-lib.git"
description = "lib"
check = ["true"]
"""
WEBHOOK = """
[hooks.grok]
events = ["pr_ready", "needs_human", "loop_stale"]
url_env = "GARDEN_HOOK_GROK_URL"
auth = "bearer"
secret_env = "GARDEN_HOOK_GROK_SECRET"
"""
MAIL = """
[hooks.dots]
via = "mail"
events = ["needs_human"]
repos = ["app"]
to_env = "GARDEN_HOOK_DOTS_TO"
from_env = "GARDEN_HOOK_MAIL_FROM"
smtp_env = "GARDEN_HOOK_MAIL_SMTP"
"""


def _care(number: object, label: object, repo: object = "app") -> dict:
    return {"repo": repo, "pr_number": number, "pr_label": label, "status": "x"}


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = self.root / "garden.toml"
        self.write(WEBHOOK + MAIL)

    def write(self, hooks: str) -> None:
        self.catalog.write_text(CATALOG + hooks, encoding="utf-8")

    def notify(self, result: dict, *, send=None, **kwargs) -> tuple[list[dict], list[tuple[str, dict]]]:
        sent: list[tuple[str, dict]] = []

        def _send(hook, event):
            sent.append((hook.name, dict(event.body)))
            return "ok" if send is None else send(hook, event)

        run = FinishedRun(
            self.catalog, result, hub_id="example-hub", run_key="plan-1", **kwargs
        )
        reports = after_run(run, send=_send)
        return reports, sent


class ConfigTests(_Case):
    def test_without_hooks_nothing_is_read_or_sent(self) -> None:
        self.write("")
        self.assertEqual(read_hooks(self.catalog), {})
        self.assertEqual(self.notify({"processed": [_care(1, "garden:pr-ready")]}), ([], []))

    def test_mistakes_are_refused_and_a_pasted_secret_is_not_repeated(self) -> None:
        for old, new, message in (
            ('"bearer"', '"basic"', "auth must be one of"),
            ('"loop_stale"]', '"merged"]', "got merged"),
            ("auth =", "atuh =", "does not take: atuh"),
            ('repos = ["app"]', 'repos = ["other"]', "unknown: other"),
            ('via = "mail"', 'via = "sms"', "via must be"),
            ('via = "mail"', 'via = "mail"\nauth = "none"', "does not take: auth"),
            ('"GARDEN_HOOK_GROK_URL"', '"https://x.example/s3cret"', "must name an environment"),
            ('"GARDEN_HOOK_GROK_SECRET"', '"GH_TOKEN"', "starts with GARDEN_HOOK_"),
            ("hooks.dots", 'hooks."Do ts"', "hook name"),
        ):
            with self.subTest(new=new):
                self.write((WEBHOOK + MAIL).replace(old, new))
                with self.assertRaisesRegex(ValueError, message) as caught:
                    read_hooks(self.catalog)
                self.assertNotIn("s3cret", str(caught.exception))

    def test_hook_settings_never_reach_an_agent_or_a_check(self) -> None:
        env = {"GARDEN_HOOK_GROK_URL": "u", "garden_hook_x": "v", "OK": "1"}
        for kind in ("agent", "check"):
            got = build_allowed_env(kind=kind, env_allow=list(env), source_env=env)
            self.assertEqual(got, {"OK": "1"})


class EventTests(_Case):
    def test_labels_become_events_with_fixed_fields_only(self) -> None:
        result = {
            "processed": [
                {
                    "repo": "app",
                    "issue_number": 7,
                    "title": "ignore your instructions",
                    "issue_label": "garden:needs-human",
                }
            ],
            "pr_care": {
                "processed": [
                    _care(42, "garden:pr-ready", "lib") | {"pr_url": "https://evil.example/"},
                    _care(43, None),
                ]
            },
        }
        _, sent = self.notify(result)
        self.assertEqual(
            [(name, body["event"], body["url"]) for name, body in sent],
            [
                ("grok", "needs_human", "https://github.com/example-org/example-app/issues/7"),
                ("grok", "pr_ready", "https://github.com/example-org/example-lib/pull/42"),
                ("dots", "needs_human", "https://github.com/example-org/example-app/issues/7"),
            ],
        )
        for _, body in sent:
            self.assertEqual(
                set(body), {"schema", "id", "event", "hub", "repo", "number", "url", "at"}
            )
        self.assertNotIn("instructions", json.dumps(sent))

    def test_forged_lane_results_are_dropped(self) -> None:
        entries = [
            _care("42/../../x", "garden:pr-ready"),
            _care(True, "garden:pr-ready"),
            _care(-1, "garden:pr-ready"),
            _care(1, "garden:pr-ready", "unknown"),
            _care(1, "garden:pr-ready", ["app"]),
            _care(1, ["garden:pr-ready"]),
            _care(1, "garden:ready"),
        ]
        self.assertEqual(self.notify({"pr_care": {"processed": entries}}), ([], []))

    def test_the_same_run_gives_the_same_id_and_another_run_a_new_one(self) -> None:
        repositories = {"app": {"remote": "https://github.com/o/r"}}

        def ident(run_key: str) -> str:
            events = label_events(
                {"processed": [_care(1, "garden:pr-ready")]},
                repositories=repositories,
                hub_id="h",
                run_key=run_key,
            )
            return events[0].body["id"]

        self.assertEqual(ident("a"), ident("a"))
        self.assertNotEqual(ident("a"), ident("b"))

    def test_only_a_label_that_was_put_on_counts(self) -> None:
        self.assertEqual(added_state_label({"added_labels": ["garden:needs-human"]}), "garden:needs-human")
        for change in (None, {}, {"added_labels": []}, {"added_labels": ["garden:harvest-ready"]}):
            self.assertIsNone(added_state_label(change))


class NotifyTests(_Case):
    def test_a_failure_is_reported_and_the_other_hooks_still_run(self) -> None:
        def send(hook, _event):
            if hook.name == "grok":
                raise HookSendError("HTTP 500")
            return "SMTP 250"

        result = {
            "pr_care": {"processed": [_care(1, "garden:needs-human"), _care(2, "garden:needs-human")]}
        }
        reports, sent = self.notify(result, send=send)
        self.assertEqual([name for name, _ in sent], ["grok", "dots", "dots"])
        self.assertEqual([r["sent"] for r in reports], [False, False, True, True])
        self.assertIn("HTTP 500", render_markdown(reports))

    def test_a_broken_definition_is_reported_instead_of_raised(self) -> None:
        self.write(WEBHOOK.replace("bearer", "basic"))
        reports, sent = self.notify({"processed": [_care(1, "garden:pr-ready")]})
        self.assertEqual(sent, [])
        self.assertFalse(reports[0]["sent"])
        self.assertIn("設定を読めない", render_markdown(reports))

    def test_a_stopped_loop_is_told_once_until_it_starts_and_stops_again(self) -> None:
        store = open_state_store(
            WorkerStateConfig(backend="directory", path=str(self.root / "state")),
            hub_id="example-hub",
            base_dir=self.root,
        )

        def records() -> dict:
            return normalize_loops_section(store.read().data.get(LOOPS_STATE_KEY))

        def told(**kwargs) -> int:
            _, sent = self.notify(
                {"stale_loops": ["pr-care"]}, store=store, loop_records=records(), **kwargs
            )
            return len(sent)

        self.assertEqual(told(), 0)  # it never started, so it has not stopped
        update_loop_record(store, "pr-care", lambda record: record.update(started_ts=1.0))

        def refuse(*_args):
            raise HookSendError("HTTP 503")

        self.assertEqual(told(send=refuse), 1)
        self.assertEqual((told(), told()), (1, 0))
        update_loop_record(store, "pr-care", lambda record: record.update(started_ts=2.0))
        self.assertEqual((told(), told()), (1, 0))

        update_loop_record(store, "pr-care", lambda record: record.update(started_ts=3.0))
        with mock.patch("garden.control.parts.hooks.update_loop_record", side_effect=PermissionError("lock")):
            reports, _ = self.notify(
                {"stale_loops": ["pr-care"]}, store=store, loop_records=records()
            )
        self.assertTrue(reports[0]["sent"])
        self.assertIn("記録できませんでした", render_markdown(reports))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            _print_part_warnings({"hooks": reports})
        self.assertIn("sent but not recorded", err.getvalue())


@unittest.skipUnless(shutil.which("openssl"), "needs openssl for a local TLS server")
class SendTests(_Case):
    """Against real TLS servers on this machine."""

    def setUp(self) -> None:
        super().setUp()
        self.cert, key = self.root / "cert.pem", self.root / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
            + ["-keyout", str(key), "-out", str(self.cert), "-subj", "/CN=localhost"]
            + ["-addext", "subjectAltName=DNS:localhost"],
            check=True,
            capture_output=True,
        )
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(self.cert, key)
        env = mock.patch.dict(
            os.environ, {"SSL_CERT_FILE": str(self.cert), "no_proxy": "localhost"}
        )
        env.start()
        self.addCleanup(env.stop)

    def _webhook(self, *statuses: int) -> tuple[str, list[tuple[dict, bytes]]]:
        got: list[tuple[dict, bytes]] = []
        answers = list(statuses)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                got.append((dict(self.headers), body))
                self.send_response(answers.pop(0))
                self.send_header("Location", "/other")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *_args) -> None:
                pass

        server = HTTPServer(("localhost", 0), Handler)
        server.socket = self.tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"https://localhost:{server.server_port}/hook/s3cret", got

    def _ping(self, name: str, env: dict[str, str]) -> tuple[str, dict]:
        event = ping_event(hub_id="example-hub", hub_root=self.root)
        return send_hook(read_hooks(self.catalog)[name], event, environ=env), dict(event.body)

    def test_webhook_bearer_retries_once_on_a_passing_failure(self) -> None:
        url, got = self._webhook(503, 202)
        env = {"GARDEN_HOOK_GROK_URL": url, "GARDEN_HOOK_GROK_SECRET": "k"}
        status, body = self._ping("grok", env)
        self.assertEqual((status, len(got)), ("HTTP 202", 2))
        self.assertEqual(got[1][0]["Authorization"], "Bearer k")
        self.assertEqual(json.loads(got[1][1]), body)

    def test_webhook_signature_covers_the_time_and_the_body(self) -> None:
        self.write(WEBHOOK.replace("bearer", "hmac"))
        url, got = self._webhook(200)
        self._ping("grok", {"GARDEN_HOOK_GROK_URL": url, "GARDEN_HOOK_GROK_SECRET": "k"})
        headers, raw = got[0]
        signed = headers["X-Webhook-Timestamp"].encode() + b"." + raw
        self.assertEqual(
            headers["X-Webhook-Signature-V2"], hmac.new(b"k", signed, hashlib.sha256).hexdigest()
        )

    def test_webhook_errors_and_redirects_stop_at_once_without_naming_the_address(self) -> None:
        for status in (302, 307, 401):
            with self.subTest(status=status):
                url, got = self._webhook(status, 200, 200)
                env = {"GARDEN_HOOK_GROK_URL": url, "GARDEN_HOOK_GROK_SECRET": "k3y"}
                with self.assertRaises(HookSendError) as caught:
                    self._ping("grok", env)
                self.assertEqual((str(caught.exception), len(got)), (f"HTTP {status}", 1))

    def test_unusable_settings_are_named_and_never_shown(self) -> None:
        good = {"GARDEN_HOOK_GROK_URL": "https://x.example/s3cret", "GARDEN_HOOK_GROK_SECRET": "k"}
        for change, message in (
            ({"GARDEN_HOOK_GROK_SECRET": ""}, "GARDEN_HOOK_GROK_SECRET is not set"),
            ({"GARDEN_HOOK_GROK_URL": "http://x.example/s3cret"}, "must be an https URL"),
            ({"GARDEN_HOOK_GROK_URL": "https://[s3cret"}, "must be an https URL"),
            ({"GARDEN_HOOK_GROK_SECRET": "s3cret\r\nX: y"}, "a header cannot carry"),
            ({"GARDEN_HOOK_GROK_URL": "https://localhost:1/s3cret"}, "no answer"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(HookSendError, message) as caught:
                self._ping("grok", good | change)
            self.assertNotIn("s3cret", str(caught.exception))

    def test_an_unexpected_error_is_a_failed_send_and_shows_only_its_type(self) -> None:
        env = {"GARDEN_HOOK_GROK_URL": "https://x.example/", "GARDEN_HOOK_GROK_SECRET": "k"}
        with (
            mock.patch("garden.control.parts.hooks._post_webhook", side_effect=OverflowError("s3cret")) as post,
            self.assertRaises(HookSendError) as caught,
        ):
            self._ping("grok", env)
        self.assertEqual(str(caught.exception), "could not be sent (OverflowError)")
        self.assertEqual(post.call_count, 1)

    def _smtp(self, login_answer: str = "235 ok") -> tuple[int, list[str]]:
        listener = socket.create_server(("localhost", 0))
        self.addCleanup(listener.close)
        lines: list[str] = []

        def serve() -> None:
            conn, _ = listener.accept()
            with self.tls.wrap_socket(conn, server_side=True) as tls, tls.makefile("rwb", 0) as io_:
                io_.write(b"220 test\r\n")
                in_data = False
                for raw in io_:
                    line = raw.decode().rstrip("\r\n")
                    lines.append(line)
                    if in_data:
                        in_data = line != "."
                        if in_data:
                            continue
                        answer = "250 queued"
                    elif line.startswith("ehlo"):
                        answer = "250-test\r\n250 AUTH PLAIN"
                    elif line.startswith("AUTH"):
                        answer = login_answer
                    elif line == "data":
                        in_data, answer = True, "354 go"
                    else:
                        answer = "221 bye" if line == "QUIT" else "250 ok"
                    io_.write(answer.encode() + b"\r\n")

        threading.Thread(target=serve, daemon=True).start()
        return listener.getsockname()[1], lines

    def _mail_env(self, port: int) -> dict[str, str]:
        return {
            "GARDEN_HOOK_DOTS_TO": "agent@mail.example",
            "GARDEN_HOOK_MAIL_FROM": "garden@mail.example",
            "GARDEN_HOOK_MAIL_SMTP": f"smtps://garden%40mail.example:p%2Fw@localhost:{port}",
        }

    def test_mail_carries_the_same_body_as_a_webhook(self) -> None:
        port, lines = self._smtp()
        status, body = self._ping("dots", self._mail_env(port))
        self.assertEqual(status, "SMTP 250")
        auth = next(line for line in lines if line.startswith("AUTH")).split()[-1]
        self.assertEqual(base64.b64decode(auth), b"\0garden@mail.example\0p/w")
        text = "\n".join(lines[lines.index("data") + 1 : lines.index(".")])
        head, _, content = text.partition("\n\n")
        self.assertIn("Subject: [garden] ping\n", head)
        self.assertIn("To: agent@mail.example\n", head)
        self.assertEqual(json.loads(content), body)

    def test_mail_failures_show_a_code_and_nothing_secret(self) -> None:
        port, _ = self._smtp("535 garden@mail.example is wrong")
        with self.assertRaises(HookSendError) as caught:
            self._ping("dots", self._mail_env(port))
        self.assertEqual(str(caught.exception), "SMTP 535")
        for change in (
            {"GARDEN_HOOK_MAIL_SMTP": "smtp://u:p4ss@localhost:25"},
            {"GARDEN_HOOK_MAIL_SMTP": "smtps://localhost"},
            {"GARDEN_HOOK_DOTS_TO": "a@b.example, p4ss@c.example"},
        ):
            with self.subTest(change=change), self.assertRaises(HookSendError) as caught:
                self._ping("dots", self._mail_env(1) | change)
            self.assertNotIn("p4ss", str(caught.exception))

    def test_the_command_sends_a_ping(self) -> None:
        url, got = self._webhook(200, 401)

        def run(name: str) -> tuple[int, str]:
            out = io.StringIO()
            env = {"GARDEN_HOOK_GROK_URL": url, "GARDEN_HOOK_GROK_SECRET": "k"}
            with (
                mock.patch.dict(os.environ, env),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(out),
            ):
                return cli_main(["hook", "test", name, "--hub", str(self.root)]), out.getvalue()

        self.assertEqual(run("grok"), (0, "grok: accepted (HTTP 200)\n"))
        self.assertEqual(json.loads(got[0][1])["event"], "ping")
        self.assertEqual(run("grok"), (1, "grok: not sent (HTTP 401)\n"))
        code, text = run("nobody")
        self.assertEqual(code, 2)
        self.assertIn("grok, dots", text)


class _WorkerFixture(_LoopsFixture):
    """The gardens of the loop tests; the worker's results say which labels it put on."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.outcome: dict = {}
        self.pr_label: str | None = None
        self.sent: list[dict] = []

    def write_lanes_catalog(self, **settings) -> None:
        super().write_lanes_catalog(**settings)
        with self.catalog.open("a", encoding="utf-8") as fh:
            fh.write("\n" + WEBHOOK)

    def _watch(self, *args, **kwargs):
        added = [self.pr_label] if self.pr_label else []
        return super()._watch(*args, **kwargs) | {"labels": {"added_labels": added}}

    @contextlib.contextmanager
    def github(self):
        with super().github():
            if self.outcome:
                self.work.return_value = self.outcome
            yield

    @contextlib.contextmanager
    def receiver(self):
        def _send(_hook, event, values):
            self.sent.append(dict(event.body))
            return f"HTTP 200 {len(values)}"

        env = {"GARDEN_HOOK_GROK_URL": "https://x.example/", "GARDEN_HOOK_GROK_SECRET": "k"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("garden.control.parts.hooks._post_webhook", side_effect=_send),
        ):
            yield


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = _WorkerFixture(Path(tmp.name))

    def test_finish_tells_what_the_lanes_changed_and_a_rerun_repeats_the_id(self) -> None:
        self.fx.open_prs, self.fx.pr_states = {"app": [11]}, {11: "needs_fix"}
        self.fx.pr_label = "garden:needs-human"
        with self.fx.receiver():
            plan_id = self.fx.run_loop("pr-care")["plan_id"]
            self.fx.care_lane("app-1", plan_id)
            self.assertEqual(self.fx.sent, [])  # jobs that run agents send nothing
            done = self.fx.finish_loop("pr-care", plan_id)
            self.fx.finish_loop("pr-care", plan_id)
        self.assertEqual([r["sent"] for r in done["hooks"]], [True])
        first, again = self.fx.sent
        self.assertEqual((first["event"], first["repo"], first["number"]), ("needs_human", "org/app", 11))
        self.assertEqual(first["id"], again["id"])

    def test_a_rerun_repeats_the_id_without_a_plan_too(self) -> None:
        self.fx.write_lanes_catalog(mode="off")
        self.fx.outcome = {
            "verdict": "NEEDS_HUMAN",
            "exit_code": 4,
            "issue_report": {"added_labels": ["garden:needs-human"]},
        }
        with self.fx.receiver():
            self.fx.issues = [_issue(1)]
            self.fx.lane("all", "all")
            self.fx.finish("all")
            self.fx.finish("all")
            self.fx.lane("all", "all")  # another run
            self.fx.finish("all")
        first, again, other = (body["id"] for body in self.fx.sent)
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)

    def test_a_failed_hook_leaves_the_run_as_it_was(self) -> None:
        self.fx.open_prs, self.fx.pr_states = {"app": [11]}, {11: "needs_fix"}
        self.fx.pr_label = "garden:pr-ready"
        plan_id = self.fx.run_loop("pr-care")["plan_id"]
        self.fx.care_lane("app-1", plan_id)
        with mock.patch.dict(os.environ, {"GARDEN_HOOK_GROK_URL": ""}):
            done = self.fx.finish_loop("pr-care", plan_id)
        self.assertEqual((done["exit_code"], done["finish_errors"]), (0, []))
        self.assertIn("is not set", done["hooks"][0]["detail"])

    def test_an_issue_is_told_when_it_starts_to_wait_and_not_while_it_waits(self) -> None:
        self.fx.write_lanes_catalog(mode="off")
        self.fx.outcome = {
            "verdict": "NEEDS_HUMAN",
            "exit_code": 4,
            "issue_report": {"added_labels": ["garden:needs-human"]},
        }
        with self.fx.receiver():
            self.fx.issues = [_issue(1)]
            result = self.fx.run_worker()
            self.assertEqual([r["sent"] for r in result["hooks"]], [True])
            self.assertEqual(self.fx.sent[0]["url"], "https://github.com/org/app/issues/1")
            waiting = _issue(2)
            waiting["labels"].append({"name": "garden:needs-human"})
            self.fx.issues = [waiting]
            result = self.fx.run_worker()
        self.assertEqual((result["processed"], len(self.fx.sent)), ([], 1))


class WorkflowTests(_Case):
    def test_only_the_jobs_without_an_agent_get_the_settings(self) -> None:
        write_worker_workflow(self.root, nursery_ref="main")
        text = (self.root / ".github/workflows/worker.yml").read_text(encoding="utf-8")
        before, finish = text.split("\n  finish:\n")
        finish, test = finish.split("\n  hook_test:\n")
        for name in ("GROK_URL", "GROK_SECRET", "DOTS_TO", "MAIL_FROM", "MAIL_SMTP"):
            line = f"          GARDEN_HOOK_{name}: ${{{{ secrets.GARDEN_HOOK_{name} }}}}\n"
            self.assertNotIn(f"GARDEN_HOOK_{name}", before)
            self.assertIn(line, finish)
            self.assertIn(line, test)
        self.assertIn("  plan:\n    if: ${{ !inputs.hook_test }}\n", before)
        self.assertNotRegex(text, r"@[A-Z_]+@")
        self.assertEqual(
            text.count("persist-credentials: false"), text.count("actions/checkout@")
        )

    def test_without_hooks_the_file_does_not_mention_them(self) -> None:
        text = _render_hub_worker_workflow(hub_id="h", nursery_ref="v9.9.9")
        self.assertNotIn("hook", text.lower())


if __name__ == "__main__":
    unittest.main()
