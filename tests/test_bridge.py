import base64
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, time as dt_time, timedelta, timezone
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hub.app import create_app
from hub.people import Actor
from hub.tools import caller
from tests.support import temporary_database


def load_bridge():
    path = Path(__file__).resolve().parents[1] / "client" / "aipm.py"
    spec = importlib.util.spec_from_file_location("aipm", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    def __init__(self, body: dict | None, *, status: int = 200, headers: dict[str, str] | None = None):
        self.status = status
        self._raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class StubOpener:
    def __init__(self):
        self.recorded: list[dict[str, str]] = []

    def open(self, request, timeout=None):
        self.recorded.append({key.lower(): value for key, value in request.header_items()})
        message = json.loads(request.data)
        if "id" not in message:
            return FakeResponse(None, status=202)
        if message.get("method") == "initialize":
            result = {"protocolVersion": "2025-11-25"}
        else:
            result = {"ok": True}
        return FakeResponse({"jsonrpc": "2.0", "id": message["id"], "result": result})


ORIGIN = "http://127.0.0.1:18765"
CLIENT = Path(__file__).resolve().parents[1] / "client"


def iso(seconds):
    """A time the way the platform writes it."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def call(identifier, tool, **arguments):
    return {"jsonrpc": "2.0", "id": identifier, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


class Platform:
    """A fake platform behind the bridge's opener: answers /mcp, shows one item's history, keeps the reports."""

    def __init__(self, events=(), answer=None, on_history=None):
        self.events = list(events)
        self.answer = answer or (lambda message: {"jsonrpc": "2.0", "id": message["id"], "result": {"content": []}})
        self.on_history = on_history
        self.requests = []
        self.reports = []

    def open(self, request, timeout=None):
        headers = {key.lower(): value for key, value in request.header_items()}
        self.requests.append((request.get_method(), request.full_url, headers, timeout))
        if request.full_url.endswith("/mcp"):
            return FakeResponse(self.answer(json.loads(request.data)))
        if request.get_method() == "GET":
            if self.on_history:
                self.on_history()
            return FakeResponse({"id": "TASK-1", "events": self.events})
        self.reports.append((request.full_url, json.loads(request.data)))
        return FakeResponse({"ok": True})

    def after_mcp(self):
        return [(method, url) for method, url, _, _ in self.requests if not url.endswith("/mcp")]


class ProcessReportTests(unittest.TestCase):
    """What the bridge sends after a delivery: the hook's counts for the claim window and this folder."""

    def setUp(self):
        self.aipm = load_bridge()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home, self.work, self.other = root / "home", root / "work", root / "other"
        for folder in (self.work / "sub", self.other):
            folder.mkdir(parents=True)
        self.now = time.time()
        for patcher in (
            patch.dict(os.environ, {"AIPM_HOME": str(self.home), "AIPM_URL": ORIGIN, "AIPM_TOKEN": "test-token"}),
            patch.object(os, "getcwd", return_value=str(self.work)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def history(self, claimed=-300):
        """Newest first, as the platform lists it: claimed long ago, let go, claimed again `claimed` seconds from now."""
        return [
            {"kind": "submitted", "at": iso(self.now)},
            {"kind": "progress", "at": iso(self.now - 100)},
            {"kind": "claimed", "at": iso(self.now + claimed)},
            {"kind": "unclaimed", "at": iso(self.now - 700)},
            {"kind": "claimed", "at": iso(self.now - 900)},
        ]

    def activity(self, *records, raw=()):
        """Write hook lines; a record is (seconds from now, host, session, folder, tool, failed[, path])."""
        days = {}
        for ago, host, session, folder, tool, failed, *path in records:
            record = {"t": round(self.now + ago, 3), "h": host, "s": session, "d": str(folder), "n": tool, "e": failed}
            if path:
                record["f"] = path[0]
            day = datetime.fromtimestamp(record["t"]).strftime("%Y%m%d")
            days.setdefault(day, []).append(json.dumps(record, ensure_ascii=False))
        today = datetime.fromtimestamp(self.now).strftime("%Y%m%d")
        days.setdefault(today, []).extend(raw)
        (self.home / "activity").mkdir(parents=True, exist_ok=True)
        for day, lines in days.items():
            with open(self.home / "activity" / f"{day}.jsonl", "a", encoding="utf-8", newline="\n") as stream:
                stream.write("".join(line + "\n" for line in lines))

    def bridge(self, platform):
        bridge = self.aipm.Bridge(ORIGIN, "test-token")
        bridge.opener = platform
        return bridge

    def run_main(self, platform, *messages):
        """Run the bridge's stdio loop over `messages`; returns (replies, stderr lines)."""
        stdin = SimpleNamespace(buffer=io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in messages)))
        self.stdout = SimpleNamespace(buffer=io.BytesIO())
        errors = io.StringIO()
        with patch.object(self.aipm, "build_opener", lambda *handlers: platform), \
                patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", self.stdout), \
                contextlib.redirect_stderr(errors):
            self.aipm.main()
        replies = [json.loads(line) for line in self.stdout.buffer.getvalue().splitlines()]
        return replies, errors.getvalue().splitlines()

    def test_window_covers_every_session_of_this_round(self):
        start = self.aipm.window_start
        at = lambda ago: iso(self.now + ago)
        # A second session picked the same claim up: the round still began at the first claim.
        self.assertAlmostEqual(start([
            {"kind": "skill.proposed", "at": at(0)}, {"kind": "submitted", "at": at(0)},
            {"kind": "resumed", "at": at(-300)}, {"kind": "progress", "at": at(-500)},
            {"kind": "claimed", "at": at(-900)}, {"kind": "confirmed", "at": at(-2000)},
        ]), self.now - 900, places=3)
        # Sent back after an earlier delivery: only the work since it was claimed again.
        self.assertAlmostEqual(start([
            {"kind": "submitted", "at": at(0)}, {"kind": "resumed", "at": at(-100)},
            {"kind": "claimed", "at": at(-300)}, {"kind": "rejected", "at": at(-600)},
            {"kind": "submitted", "at": at(-700)}, {"kind": "claimed", "at": at(-900)},
        ]), self.now - 300, places=3)
        for nothing in ([], None, [{"kind": "submitted", "at": at(0)}], ["x", {"kind": "claimed"}],
                        [{"kind": "submitted", "at": at(0)}, {"kind": "unclaimed", "at": at(-1)},
                         {"kind": "claimed", "at": at(-9)}]):
            self.assertIsNone(start(nothing))

    def test_counts_for_the_claim_window_and_this_folder(self):
        work, sub = self.work, self.work / "sub"
        self.activity(
            (-400, "claude-code", "a", work, "Bash", 0),              # before the task was picked up again
            (-250, "claude-code", "a", work, "Read", 0),
            (-240, "claude-code", "a", work, "Edit", 1),
            (-230, "claude-code", "a", work, "Edit", 0, "src/a.py"),  # a retry
            (-220, "claude-code", "a", work, "Bash", 1),
            (-210, "claude-code", "a", work, "Read", 0),
            (-200, "claude-code", "a", work, "Bash", 1),              # a retry that failed again
            (-190, "claude-code", "a", work, "Bash", 0),              # and one more
            (-180, "claude-code", "a", work, "Write", 0, "src/b.py"),
            (-170, "claude-code", "a", work, "Edit", 0, "src/a.py"),
            (-150, "claude-code", "c", self.other, "Bash", 1),        # another folder: not this work
            (-100, "codex", "b", sub, "apply_patch", 0, "sub/c.py"),  # a folder inside this one
            (3600, "claude-code", "a", work, "Bash", 0),              # a clock that ran ahead
            raw=["not json", '{"t": "soon"}', "[1, 2]", '{"t": 1, "h": "codex"}'],
        )
        platform = Platform(self.history())
        sent = self.bridge(platform).report_process("TASK-1")

        ((url, report),) = platform.reports
        self.assertEqual(url, f"{ORIGIN}/api/v1/items/TASK-1/process")
        self.assertEqual(report, sent)
        self.assertEqual(report, {
            "hosts": ["claude-code", "codex"],
            "sessions": 2,
            "tool_calls": 10,
            "errors": 3,
            "retries": 3,
            "tools": [
                {"name": "Bash", "calls": 3, "errors": 2},
                {"name": "Edit", "calls": 3, "errors": 1},
                {"name": "Read", "calls": 2, "errors": 0},
                {"name": "Write", "calls": 1, "errors": 0},
                {"name": "apply_patch", "calls": 1, "errors": 0},
            ],
            "files": ["src/a.py", "src/b.py", "sub/c.py"],
            "first_at": self.aipm.stamp(self.now - 250),
            "last_at": self.aipm.stamp(self.now - 100),
        })
        self.assertRegex(report["first_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(
            [(method, url) for method, url, _, _ in platform.requests],
            [("GET", f"{ORIGIN}/api/v1/items/TASK-1"), ("POST", f"{ORIGIN}/api/v1/items/TASK-1/process")],
        )
        for _, _, headers, timeout in platform.requests:
            self.assertEqual(headers["authorization"], "Bearer test-token")
            self.assertEqual(timeout, 5)

    def test_this_folder_may_also_be_inside_the_session_folder(self):
        self.activity((-50, "antigravity", "v", self.work.parent, "run_command", 0),
                      (-40, "codex", "elsewhere", self.other, "Bash", 0))
        platform = Platform(self.history())
        self.bridge(platform).report_process("TASK-1")
        self.assertEqual(platform.reports[0][1]["hosts"], ["antigravity"])
        self.assertEqual(platform.reports[0][1]["tool_calls"], 1)

    @unittest.skipUnless(os.name == "nt", "folder names only ignore case on Windows")
    def test_folders_match_whatever_their_case_and_separators(self):
        self.activity((-50, "claude-code", "a", str(self.work).upper().replace("\\", "/") + "/", "Bash", 0),
                      (-40, "codex", "elsewhere", self.other, "Bash", 0))
        platform = Platform(self.history())
        self.bridge(platform).report_process("TASK-1")
        self.assertEqual(platform.reports[0][1]["hosts"], ["claude-code"])

    def test_a_single_session_elsewhere_is_taken_as_this_work(self):
        self.activity((-60, "codex", "only", self.other, "Bash", 1), (-50, "codex", "only", self.other, "Bash", 0),
                      (-500, "claude-code", "earlier", self.other, "Read", 0))
        platform = Platform(self.history())
        self.bridge(platform).report_process("TASK-1")
        ((_, report),) = platform.reports
        self.assertEqual(
            (report["hosts"], report["sessions"], report["tool_calls"], report["errors"], report["retries"]),
            (["codex"], 1, 2, 1, 1),
        )
        self.assertEqual(report["files"], [])

    def test_two_sessions_elsewhere_send_nothing(self):
        self.activity((-60, "codex", "one", self.other, "Bash", 0), (-50, "claude-code", "two", self.other, "Bash", 0))
        platform = Platform(self.history())
        self.assertIsNone(self.bridge(platform).report_process("TASK-1"))
        self.assertEqual(platform.reports, [])

    def test_no_activity_sends_nothing(self):
        platform = Platform(self.history())
        self.assertIsNone(self.bridge(platform).report_process("TASK-1"))  # the hook was never installed
        self.activity((-400, "claude-code", "a", self.work, "Bash", 0), (60, "claude-code", "a", self.work, "Bash", 0))
        self.assertIsNone(self.bridge(platform).report_process("TASK-1"))  # nothing inside the window
        self.assertEqual(platform.reports, [])

    def test_a_task_that_was_never_claimed_sends_nothing(self):
        self.activity((-50, "claude-code", "a", self.work, "Bash", 0))
        platform = Platform([{"kind": "submitted", "at": iso(self.now)}, {"kind": "created", "at": iso(self.now - 900)}])
        self.assertIsNone(self.bridge(platform).report_process("TASK-1"))
        self.assertEqual(platform.reports, [])

    def test_the_window_spans_midnight_and_reads_at_most_eight_day_files(self):
        day = 86400
        today = datetime.fromtimestamp(self.now).date()
        noon = lambda days: datetime.combine(today - timedelta(days=days), dt_time(12)).timestamp() - self.now  # noqa: E731
        self.activity(
            (0, "codex", "long", self.work, "tool0", 0),
            *((noon(days), "codex", "long", self.work, f"tool{days}", 0) for days in range(1, 10)),
        )
        platform = Platform([{"kind": "claimed", "at": iso(self.now - 20 * day)}])
        self.bridge(platform).report_process("TASK-1")
        ((_, report),) = platform.reports
        self.assertEqual(sorted(tool["name"] for tool in report["tools"]), [f"tool{n}" for n in range(8)])

    def test_the_report_stays_inside_what_the_platform_accepts(self):
        self.activity(*(
            (-200 + n, f"host{n % 6}", f"s{n % 6}", self.work, f"tool{n % 14}" + "x" * 100, 0, f"{n:03d}/" + "p" * 300)
            for n in range(60)
        ))
        platform = Platform(self.history())
        self.bridge(platform).report_process("TASK-1")
        ((_, report),) = platform.reports
        self.assertEqual((len(report["hosts"]), report["sessions"], report["tool_calls"]), (4, 6, 60))
        self.assertEqual(len(report["tools"]), 10)
        self.assertEqual(len(report["files"]), 30)
        self.assertTrue(all(len(tool["name"]) <= 80 for tool in report["tools"]))
        self.assertTrue(all(len(path) <= 200 for path in report["files"]))
        self.assertEqual(report["files"][0][:4], "000/")

    def test_a_delivery_is_answered_first_and_then_reported(self):
        self.activity((-50, "claude-code", "a", self.work, "Edit", 0, "a.py"))
        seen = []
        platform = Platform(self.history(), on_history=lambda: seen.append(self.stdout.buffer.getvalue()))
        replies, errors = self.run_main(platform, call(1, "claim_task", task="TASK-1"), call(2, "submit_task", task="TASK-1"),
                                        call(3, "find_tasks"))
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
        self.assertEqual(errors, [])
        # When the report began, the host already had the delivery's reply, whole.
        (written,) = seen
        self.assertEqual([json.loads(line)["id"] for line in written.splitlines()], [1, 2])
        self.assertTrue(written.endswith(b"\n"))
        self.assertEqual(platform.after_mcp(), [
            ("GET", f"{ORIGIN}/api/v1/items/TASK-1"), ("POST", f"{ORIGIN}/api/v1/items/TASK-1/process"),
        ])
        self.assertEqual(platform.reports[0][1]["tool_calls"], 1)

    def test_a_failing_or_slow_report_leaves_the_replies_alone(self):
        self.activity((-50, "claude-code", "a", self.work, "Edit", 0, "a.py"))
        quiet = Platform(self.history())
        expected, _ = self.run_main(quiet, call(1, "submit_task", task="TASK-1"), call(2, "find_tasks"))

        def refuse():
            raise HTTPError(f"{ORIGIN}/api/v1/items/TASK-1", 500, "down", Message(), None)

        def crash():
            raise RuntimeError("anything at all")

        written_at = []
        for name, trouble in (("refused", refuse), ("crashed", crash), ("slow", lambda: time.sleep(0.4))):
            with self.subTest(name):
                platform = Platform(self.history(), on_history=lambda: (written_at.append(
                    (self.stdout.buffer.getvalue(), time.monotonic())), trouble()))
                started = time.monotonic()
                replies, errors = self.run_main(platform, call(1, "submit_task", task="TASK-1"), call(2, "find_tasks"))
                self.assertEqual(replies, expected)
                written, moment = written_at.pop()
                self.assertEqual(json.loads(written)["id"], 1)
                self.assertLess(moment - started, 0.3)
                if name == "slow":
                    self.assertEqual((errors, len(platform.reports)), ([], 1))
                else:
                    self.assertEqual(len(errors), 1)
                    self.assertTrue(errors[0].startswith("aipm: process report not sent"))
                    self.assertEqual(platform.reports, [])

    def test_a_delivery_the_platform_refused_is_not_reported(self):
        self.activity((-50, "claude-code", "a", self.work, "Edit", 0, "a.py"))
        refusals = {
            "a protocol error": lambda m: {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32602, "message": "no"}},
            "a tool error": lambda m: {"jsonrpc": "2.0", "id": m["id"], "result": {"content": [], "isError": True}},
        }
        for name, answer in refusals.items():
            with self.subTest(name):
                platform = Platform(self.history(), answer=answer)
                replies, errors = self.run_main(platform, call(1, "submit_task", task="TASK-1"))
                self.assertEqual((len(replies), errors, platform.after_mcp()), (1, [], []))
        platform = Platform(self.history())
        self.run_main(
            platform, call(1, "claim_task", task="TASK-1"), call(2, "report_progress", task="TASK-1"),
            call(3, "submit_task"), call(4, "submit_task", task=7), call(5, "submit_task", task="  "),
            {"jsonrpc": "2.0", "id": 6, "method": "prompts/get", "params": {"name": "submit_task", "arguments": {"task": "TASK-1"}}},
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "submit_task", "arguments": {"task": "TASK-1"}}},
        )
        self.assertEqual(platform.after_mcp(), [])

    def test_a_transport_failure_on_the_delivery_is_not_reported(self):
        def unreachable(message):
            raise OSError("connection refused")

        platform = Platform(self.history(), answer=unreachable)
        replies, _ = self.run_main(platform, call(1, "submit_task", task="TASK-1"))
        self.assertIn("error", replies[0])
        self.assertEqual(platform.after_mcp(), [])

    def test_the_task_name_cannot_leave_the_item_path(self):
        self.activity((-50, "claude-code", "a", self.work, "Edit", 0))
        platform = Platform(self.history())
        self.bridge(platform).report_process("../members?x=1#y")
        self.assertEqual([url for _, url, _, _ in platform.requests], [
            f"{ORIGIN}/api/v1/items/..%2Fmembers%3Fx%3D1%23y", f"{ORIGIN}/api/v1/items/..%2Fmembers%3Fx%3D1%23y/process",
        ])


class Recorder(BaseHTTPRequestHandler):
    """A local server that writes down every request and answers as its `routes` say."""

    def log_message(self, *args):
        pass

    def handle_any(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        status, headers, payload = self.server.route(self.command, self.path, body)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = handle_any


class RealWireTests(unittest.TestCase):
    """The bridge as a host runs it: a real process, real pipes, real HTTP to a local server."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home, self.work = root / "home", root / "work"
        self.work.mkdir()
        self.claimed = time.time() - 60

    def serve(self, route):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        server.seen, server.route = [], route
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def close():
            server.shutdown()
            thread.join(3)
            server.server_close()

        self.addCleanup(close)
        server.origin = f"http://127.0.0.1:{server.server_port}"
        return server

    def platform_route(self, history_answer=None):
        def route(method, path, body):
            if path == "/mcp":
                message = json.loads(body)
                return 200, {}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"content": []}}).encode()
            if method == "GET" and path == "/api/v1/items/TASK-1":
                if history_answer:
                    return history_answer
                return 200, {}, json.dumps({"events": [{"kind": "claimed", "at": iso(self.claimed)}]}).encode()
            if method == "POST" and path == "/api/v1/items/TASK-1/process":
                return 200, {}, b'{"ok": true}'
            return 404, {}, b"{}"
        return route

    def environment(self, origin):
        kept = {key: value for key, value in os.environ.items() if not key.startswith("AIPM_")}
        return {**kept, "AIPM_URL": origin, "AIPM_TOKEN": "wire-token", "AIPM_HOME": str(self.home)}

    def use_tool(self, origin, payload, *arguments):
        done = subprocess.run(
            [sys.executable, str(CLIENT / "hook.py"), *arguments], input=json.dumps(payload).encode("utf-8"),
            env=self.environment(origin), capture_output=True, timeout=20,
        )
        self.assertEqual((done.returncode, done.stderr), (0, b""))

    def deliver(self, origin):
        """Send one delivery through a real bridge process; returns (reply, stderr)."""
        done = subprocess.run(
            [sys.executable, str(CLIENT / "aipm.py")], input=json.dumps(call(1, "submit_task", task="TASK-1")).encode() + b"\n",
            env=self.environment(origin), cwd=self.work, capture_output=True, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout), done.stderr.decode("utf-8", "replace")

    def test_what_the_hook_counted_reaches_the_platform_with_the_delivery(self):
        platform = self.serve(self.platform_route())
        self.use_tool(platform.origin, {
            "session_id": "s1", "cwd": str(self.work), "tool_name": "Write",
            "tool_input": {"file_path": str(self.work / "表" / "掉落.csv"), "content": "secret body"},
        }, "--host", "claude-code", "--event", "PostToolUse")
        self.use_tool(platform.origin, {
            "session_id": "s1", "cwd": str(self.work), "tool_name": "Bash", "tool_input": {"command": "check.cmd"},
            "error": "exit 1",
        }, "--host", "claude-code", "--event", "PostToolUseFailure")
        self.use_tool(platform.origin, {
            "conversationId": "c1", "cwd": str(self.work), "hookEventName": "PostToolUse",
            "toolCall": {"name": "edit_file", "args": {"Path": str(self.work / "a.lua"), "Replacement": "secret body"}},
        }, "--host", "antigravity")

        reply, errors = self.deliver(platform.origin)

        self.assertEqual((reply["id"], errors), (1, ""))
        self.assertEqual([(method, path) for method, path, _, _ in platform.seen], [
            ("POST", "/mcp"), ("GET", "/api/v1/items/TASK-1"), ("POST", "/api/v1/items/TASK-1/process"),
        ])
        self.assertEqual({token for _, _, token, _ in platform.seen}, {"Bearer wire-token"})
        report = json.loads(platform.seen[-1][3])
        self.assertEqual(
            {key: report[key] for key in ("hosts", "sessions", "tool_calls", "errors", "retries", "files")},
            {"hosts": ["claude-code", "antigravity"], "sessions": 2, "tool_calls": 3, "errors": 1, "retries": 0,
             "files": ["表/掉落.csv", "a.lua"]},
        )
        self.assertNotIn(b"secret body", platform.seen[-1][3])
        self.assertNotIn(b"check.cmd", platform.seen[-1][3])

    def test_the_token_is_not_carried_to_another_address(self):
        elsewhere = self.serve(lambda method, path, body: (200, {}, b'{"events": []}'))
        redirects = {
            "the history": (302, {"Location": elsewhere.origin + "/api/v1/items/TASK-1"}, b"{}"),
            "the history, keeping the method": (307, {"Location": elsewhere.origin + "/api/v1/items/TASK-1"}, b"{}"),
        }
        for name, answer in redirects.items():
            with self.subTest(name):
                platform = self.serve(self.platform_route(answer))
                self.use_tool(platform.origin, {"session_id": "s1", "cwd": str(self.work), "tool_name": "Bash"},
                              "--host", "codex")
                reply, errors = self.deliver(platform.origin)
                self.assertEqual(reply["id"], 1)
                self.assertEqual(len(errors.splitlines()), 1)
                self.assertIn("process report not sent", errors)
                self.assertEqual([path for _, path, _, _ in platform.seen], ["/mcp", "/api/v1/items/TASK-1"])
        self.assertEqual(elsewhere.seen, [])

    def test_a_redirected_report_is_not_followed(self):
        elsewhere = self.serve(lambda method, path, body: (200, {}, b"{}"))

        def route(method, path, body):
            if path.endswith("/process"):
                return 307, {"Location": elsewhere.origin + path}, b"{}"
            return self.platform_route()(method, path, body)

        platform = self.serve(route)
        self.use_tool(platform.origin, {"session_id": "s1", "cwd": str(self.work), "tool_name": "Bash"}, "--host", "codex")
        reply, errors = self.deliver(platform.origin)
        self.assertEqual(reply["id"], 1)
        self.assertIn("process report not sent", errors)
        self.assertEqual(elsewhere.seen, [])


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.aipm = load_bridge()

    def test_initialize_and_tool_call_send_agent_and_machine_headers(self):
        opener = StubOpener()
        bridge = self.aipm.Bridge("http://127.0.0.1:18765", "test-token")
        bridge.opener = opener

        with patch.object(self.aipm.socket, "gethostname", return_value="dev-box-01"):
            bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "Claude Code", "version": "1.2.3"},
                },
            })
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "claim_task", "arguments": {"task": "TASK-1"}},
            })
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "Codex"},
                },
            })

        self.assertNotIn("aipm-agent", opener.recorded[0])
        self.assertEqual(opener.recorded[0]["aipm-machine"], "dev-box-01")
        self.assertEqual(opener.recorded[1]["aipm-agent"], "Claude Code/1.2.3")
        self.assertEqual(opener.recorded[1]["aipm-machine"], "dev-box-01")
        self.assertEqual(opener.recorded[2]["aipm-agent"], "Claude Code/1.2.3")
        self.assertEqual(opener.recorded[2]["aipm-machine"], "dev-box-01")
        self.assertEqual(opener.recorded[3]["aipm-agent"], "Codex")

    def uploading(self, folder, **environment):
        """A bridge whose platform is a stub, with its own files under `folder`/home."""
        home = Path(folder) / "home"
        home.mkdir()
        (home / "token").write_text("secret-token", encoding="utf-8")
        env = {"AIPM_HOME": str(home), "AIPM_TOKEN_FILE": str(home / "token"), **environment}
        self.enterContext(patch.dict(os.environ, env))
        opener = StubOpener()
        bridge = self.aipm.Bridge(ORIGIN, "test-token")
        bridge.opener = opener
        return bridge, opener, home

    def refusal(self, bridge, **arguments):
        answer = bridge.forward(call(7, "upload_attachment", **arguments))
        self.assertEqual((answer["id"], answer["result"]["isError"]), (7, True), answer)
        return answer["result"]["content"][0]["text"]

    def test_only_a_call_that_names_a_file_is_kept_from_the_platform(self):
        with TemporaryDirectory() as folder:
            bridge, opener, _ = self.uploading(folder)
            # 现写的文本、别的工具、没有编号的通知：照旧转给平台。
            bridge.forward(call(1, "upload_attachment", task="TASK-1", filename="a.md", content="# 现写的"))
            bridge.forward(call(2, "upload_attachment", task="TASK-1", path="/x/a.png", filename="a.md", content="两个都填"))
            bridge.forward(call(3, "read_attachment", attachment_id=1, path="/x/a.png"))
            bridge.forward({"jsonrpc": "2.0", "method": "tools/call", "params": {
                "name": "upload_attachment", "arguments": {"task": "TASK-1", "path": "/x/a.png"},
            }})
            self.assertEqual(len(opener.recorded), 4)
            # 指了本机文件的，哪怕读不到，也不会把路径转给平台。
            self.assertIn("读不到本机文件", self.refusal(bridge, task="TASK-1", path=str(Path(folder) / "没有这个.png")))
            self.assertEqual(len(opener.recorded), 4)

    def test_what_cannot_be_read_or_sent_is_refused_with_a_reason(self):
        with TemporaryDirectory() as folder:
            bridge, opener, home = self.uploading(folder)
            work = Path(folder) / "work"
            work.mkdir()
            (work / "empty.png").write_bytes(b"")
            (work / "shot.png").write_bytes(b"png")
            with open(work / "huge.mp4", "wb") as stream:
                stream.truncate(self.aipm.MAX_UPLOAD + 1)  # 稀疏文件，不真占这么多盘

            self.assertIn("绝对路径", self.refusal(bridge, task="TASK-1", path="shots/a.png"))
            self.assertIn("是文件夹", self.refusal(bridge, task="TASK-1", path=str(work)))
            self.assertIn("是空文件", self.refusal(bridge, task="TASK-1", path=str(work / "empty.png")))
            too_big = self.refusal(bridge, task="TASK-1", path=str(work / "huge.mp4"))
            self.assertIn("20.0 MB", too_big)
            self.assertIn("最大 20 MB", too_big)
            self.assertIn("task", self.refusal(bridge, path=str(work / "shot.png")))
            self.assertEqual(opener.recorded, [])

    def test_the_bridge_never_uploads_its_own_token(self):
        with TemporaryDirectory() as folder:
            elsewhere = Path(folder) / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / "member.token").write_text("another-secret", encoding="utf-8")
            bridge, opener, home = self.uploading(folder, AIPM_TOKEN_FILE=str(elsewhere / "member.token"))
            (home / "activity").mkdir()
            (home / "activity" / "20261211.jsonl").write_text("{}", encoding="utf-8")
            link = Path(folder) / "innocent.txt"
            targets = [home / "token", home / "activity" / "20261211.jsonl", elsewhere / "member.token"]
            try:
                link.symlink_to(home / "token")
                targets.append(link)
            except OSError:
                pass  # 没有建链接权限的 Windows
            # 这个连接的文件放在别处时，惯常位置 ~/.aipm-hub 里可能还有另一个连接的令牌。
            usual = Path(folder) / "user" / ".aipm-hub"
            usual.mkdir(parents=True)
            (usual / "token").write_text("the-other-secret", encoding="utf-8")
            targets.append(usual / "token")
            with patch.object(self.aipm.Path, "home", return_value=Path(folder) / "user"):
                for target in targets:
                    self.assertIn("个人令牌", self.refusal(bridge, task="TASK-1", path=str(target)), target)
            self.assertEqual(opener.recorded, [])

    def test_the_file_goes_out_as_one_form_to_the_item_and_nowhere_else(self):
        with TemporaryDirectory() as folder:
            bridge, _, _ = self.uploading(folder)
            shot = Path(folder) / "结算 界面.png"
            payload = bytes(range(256)) * 64 + b"\r\n--aipm-not-a-boundary--\r\n"
            shot.write_bytes(payload)
            sent = []

            class Taking:
                def open(self, request, timeout=None):
                    sent.append((request, timeout))
                    return FakeResponse({"id": 31, "filename": "结算 界面.png", "retention_days": 7}, status=201)

            bridge.opener = Taking()
            bridge.agent = "Codex/1.0"
            answer = bridge.forward(call("a-1", "upload_attachment", task=" task-12 ", path=str(shot), note="打完第 3 关", kind="image"))

            self.assertEqual(answer["id"], "a-1")
            self.assertEqual(answer["result"]["structuredContent"]["attachment"]["id"], 31)
            self.assertIn("#31", answer["result"]["structuredContent"]["next"])
            self.assertEqual(json.loads(answer["result"]["content"][0]["text"]), answer["result"]["structuredContent"])
            (request, timeout), = sent
            self.assertEqual((request.get_method(), request.full_url), ("POST", ORIGIN + "/api/v1/items/task-12/attachments"))
            self.assertEqual(timeout, self.aipm.TOOL_TIMEOUT)
            headers = {key.lower(): value for key, value in request.header_items()}
            self.assertEqual(headers["authorization"], "Bearer test-token")
            self.assertEqual(headers["aipm-agent"], "Codex/1.0")
            self.assertTrue(headers["user-agent"].startswith("aipm/"))
            boundary = headers["content-type"].removeprefix("multipart/form-data; boundary=")
            parts = request.data.split(f"--{boundary}".encode())
            self.assertEqual((parts[0], parts[-1]), (b"", b"--\r\n"))
            fields = dict(part.removeprefix(b"\r\n").removesuffix(b"\r\n").split(b"\r\n\r\n", 1) for part in parts[1:-1])
            self.assertEqual(fields[b'Content-Disposition: form-data; name="filename"'], "结算 界面.png".encode())
            self.assertEqual(fields[b'Content-Disposition: form-data; name="note"'], "打完第 3 关".encode())
            self.assertEqual(fields[b'Content-Disposition: form-data; name="kind"'], b"image")
            file_head = 'Content-Disposition: form-data; name="file"; filename="结算 界面.png"\r\nContent-Type: image/png'
            self.assertEqual(fields[file_head.encode()], payload)

    def test_a_platform_refusal_is_the_tools_failure_and_a_dead_line_is_a_transport_error(self):
        with TemporaryDirectory() as folder:
            bridge, _, _ = self.uploading(folder)
            shot = Path(folder) / "a.png"
            shot.write_bytes(b"png")

            class Refusing:
                def __init__(self, status, body):
                    self.status, self.body = status, body

                def open(self, request, timeout=None):
                    headers = Message()
                    headers["Content-Type"] = "application/json"
                    raise HTTPError(request.full_url, self.status, "", headers, io.BytesIO(self.body))

            bridge.opener = Refusing(413, json.dumps({"detail": "单个附件不能超过 20.0 MB"}).encode())
            self.assertIn("单个附件不能超过 20.0 MB", self.refusal(bridge, task="TASK-1", path=str(shot)))
            bridge.opener = Refusing(502, b"<html>bad gateway</html>")
            self.assertIn("HTTP 502", self.refusal(bridge, task="TASK-1", path=str(shot)))

            class Dead:
                def open(self, request, timeout=None):
                    raise OSError("connection refused")

            bridge.opener = Dead()
            with self.assertRaises(OSError):
                bridge.forward(call(9, "upload_attachment", task="TASK-1", path=str(shot)))

    def test_non_ascii_host_and_machine_are_encoded(self):
        opener = StubOpener()
        bridge = self.aipm.Bridge("http://127.0.0.1:18765", "test-token")
        bridge.opener = opener

        with patch.object(self.aipm.socket, "gethostname", return_value="研发机-01"):
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "灵码助手", "version": "2.0"},
                },
            })
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "claim_task", "arguments": {"task": "TASK-1"}},
            })

        expected_agent = self.aipm.header_name("灵码助手/2.0")
        expected_machine = self.aipm.header_name("研发机-01")
        self.assertTrue(expected_agent.startswith("=?base64?"))
        self.assertTrue(expected_machine.startswith("=?base64?"))
        self.assertEqual(opener.recorded[0]["aipm-agent"], expected_agent)
        self.assertEqual(opener.recorded[0]["aipm-machine"], expected_machine)
        self.assertEqual(opener.recorded[1]["aipm-agent"], expected_agent)
        self.assertEqual(opener.recorded[1]["aipm-machine"], expected_machine)

    def test_modern_envelope_client_info_and_length_cap(self):
        opener = StubOpener()
        bridge = self.aipm.Bridge("http://127.0.0.1:18765", "test-token")
        bridge.opener = opener

        with patch.object(self.aipm.socket, "gethostname", return_value="m" * 260):
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "find_tasks",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                        "io.modelcontextprotocol/clientInfo": {"name": "ModernHost", "version": "3.0"},
                    },
                },
            })
            bridge.forward({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "find_tasks",
                    "arguments": {},
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                        "io.modelcontextprotocol/clientInfo": {"name": "a" * 260, "version": "1.0"},
                    },
                },
            })

        self.assertEqual(opener.recorded[0]["aipm-agent"], "ModernHost/3.0")
        self.assertEqual(opener.recorded[0]["aipm-machine"], "m" * 200)
        self.assertEqual(opener.recorded[1]["aipm-agent"], "a" * 200)


    def patching(self, folder):
        """A bridge that keeps what it sends to /mcp, and a folder for patch files."""
        bridge, _, home = self.uploading(folder)
        sent = []

        class Keeping:
            def open(self, request, timeout=None):
                message = json.loads(request.data)
                sent.append(message)
                return FakeResponse({"jsonrpc": "2.0", "id": message["id"], "result": {"content": []}})

        bridge.opener = Keeping()
        work = Path(folder) / "work"
        work.mkdir()
        return bridge, sent, work, home

    def patch_refusal(self, bridge, **arguments):
        answer = bridge.forward(call(7, "submit_task", task="TASK-1", summary="好了", **arguments))
        self.assertEqual((answer["id"], answer["result"]["isError"]), (7, True), answer)
        return answer["result"]["content"][0]["text"]

    def test_a_patch_named_by_path_goes_out_as_its_text(self):
        with TemporaryDirectory() as folder:
            bridge, sent, work, _ = self.patching(folder)
            text = "diff --git a/表/掉落.csv b/表/掉落.csv\n--- a/表/掉落.csv\n+++ b/表/掉落.csv\n@@ -1 +1 @@\n-旧 值\n+新\t值\n"
            (work / "task-12.diff").write_bytes(text.encode("utf-8"))
            tools = {
                "submit_task": {"summary": "改好了"}, "update_task": {"note": "一半"},
                "hand_over_task": {"to": "alice", "note": "接着做"},
            }
            self.assertEqual(set(tools), set(self.aipm.DIFF_TOOLS))
            for number, (tool, more) in enumerate(tools.items()):
                answer = bridge.forward(call(number, tool, task="TASK-12", diff_path=f"  {work / 'task-12.diff'} ", **more))
                self.assertEqual(answer["result"], {"content": []})
                self.assertEqual(sent[-1]["params"], {"name": tool, "arguments": {"task": "TASK-12", "diff": text, **more}})
            # 别的工具、空着的 diff_path：照旧原样转给平台。
            bridge.forward(call(8, "get_task", task="TASK-12", diff_path="/x/a.diff"))
            self.assertEqual(sent[-1]["params"]["arguments"], {"task": "TASK-12", "diff_path": "/x/a.diff"})
            bridge.forward(call(9, "submit_task", task="TASK-12", summary="好了", diff="--- a\n+++ b\n", diff_path=" "))
            self.assertEqual(sent[-1]["params"]["arguments"]["diff_path"], " ")
            self.assertEqual(len(sent), 5)

    def test_a_patch_is_read_whatever_wrote_it(self):
        with TemporaryDirectory() as folder:
            bridge, sent, work, _ = self.patching(folder)
            text = "--- a/说明.md\n+++ b/说明.md\n@@ -1 +1 @@\n-旧\n+新\n"

            def read(name, data):
                (work / name).write_bytes(data)
                bridge.forward(call(1, "submit_task", task="TASK-1", summary="好了", diff_path=str(work / name)))
                return sent[-1]["params"]["arguments"]["diff"]

            # PowerShell 5 的重定向：UTF-16、带 BOM。记事本另存的 UTF-8 也带 BOM。
            self.assertEqual(read("ps.diff", text.encode("utf-16")), text)
            self.assertEqual(read("big-endian.diff", b"\xfe\xff" + text.encode("utf-16-be")), text)
            self.assertEqual(read("bom.diff", b"\xef\xbb\xbf" + text.encode("utf-8")), text)
            # 一份补丁里既有 UTF-8 的文件也有 GBK 的文件：逐行认，谁也不变成乱码。
            mixed = "+++ b/新表.csv\n".encode("utf-8") + "+旧工程里的中文注释\n".encode("gbk") + "+结束\n".encode("utf-8")
            self.assertEqual(read("mixed.diff", mixed), "+++ b/新表.csv\n+旧工程里的中文注释\n+结束\n")
            # 行尾原样留给平台去统一。
            self.assertEqual(read("crlf.diff", text.replace("\n", "\r\n").encode("utf-8")), text.replace("\n", "\r\n"))

    def test_a_patch_that_cannot_be_sent_is_refused_with_a_reason(self):
        with TemporaryDirectory() as folder:
            bridge, sent, work, home = self.patching(folder)
            (work / "empty.diff").write_bytes(b"")
            (work / "blank.diff").write_bytes(b" \r\n\r\n")
            (work / "ok.diff").write_bytes(b"--- a\n+++ b\n")
            (work / "long.diff").write_bytes(b"+" * (self.aipm.MAX_DIFF + 1))
            (work / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            (work / "broken.diff").write_bytes(b"\xff\xfe\x00")
            with open(work / "huge.diff", "wb") as stream:
                stream.truncate(self.aipm.MAX_DIFF_FILE + 1)

            # 会话里仍然只收绝对路径，并且说的是 diff_path 这个参数。
            self.assertIn("diff_path 要填绝对路径", self.patch_refusal(bridge, diff_path="work/ok.diff"))
            self.assertIn("是文件夹", self.patch_refusal(bridge, diff_path=str(work)))
            self.assertIn("读不到本机文件", self.patch_refusal(bridge, diff_path=str(work / "没有.diff")))
            self.assertIn("是空文件", self.patch_refusal(bridge, diff_path=str(work / "empty.diff")))
            self.assertIn("里没有内容", self.patch_refusal(bridge, diff_path=str(work / "blank.diff")))
            self.assertIn("只填一个", self.patch_refusal(bridge, diff="--- a\n+++ b\n", diff_path=str(work / "ok.diff")))
            too_long = self.patch_refusal(bridge, diff_path=str(work / "long.diff"))
            self.assertIn(f"{self.aipm.MAX_DIFF + 1} 个字符", too_long)
            self.assertIn("upload_attachment", too_long)
            self.assertIn("1.0 MB", self.patch_refusal(bridge, diff_path=str(work / "huge.diff")))
            self.assertIn("不是文本补丁", self.patch_refusal(bridge, diff_path=str(work / "shot.png")))
            self.assertIn("不是文本补丁", self.patch_refusal(bridge, diff_path=str(work / "broken.diff")))
            self.assertIn("个人令牌", self.patch_refusal(bridge, diff_path=str(home / "token")))
            self.assertEqual(sent, [])

            # 长度按平台的算法数：平台先把行尾统一成 LF 再数，Windows 上接近上限的补丁不能在这里被误拒。
            line = "+" + "x" * 98
            (work / "crlf-fits.diff").write_bytes(((line + "\r\n") * 1990).encode("utf-8"))  # LF 算 199,000，带 CR 是 200,990
            bridge.forward(call(8, "submit_task", task="TASK-1", summary="好了", diff_path=str(work / "crlf-fits.diff")))
            self.assertEqual(len(sent[-1]["params"]["arguments"]["diff"]), 200_990)
            (work / "crlf-over.diff").write_bytes(((line + "\r\n") * 2001).encode("utf-8"))
            self.assertIn("200100 个字符", self.patch_refusal(bridge, diff_path=str(work / "crlf-over.diff")))
            self.assertEqual(len(sent), 1)


class Tools:
    """A fake platform for the command line: it lists a few tools and answers every call the same way."""

    LISTED = [
        {"name": "get_task", "description": "读一个工作项的全部内容。有上级时带着上级的目标。", "annotations": {"readOnlyHint": True},
         "inputSchema": {"type": "object", "required": ["task"], "properties": {
             "task": {"type": "string", "description": "工作项编号，\n如 TASK-12"}}}},
        {"name": "find_tasks", "description": "列出工作项", "annotations": {"readOnlyHint": True},
         "inputSchema": {"type": "object", "properties": {
             "query": {"anyOf": [{"type": "string"}, {"type": "null"}]}, "limit": {"type": "integer"},
             "mine": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
             "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]}}}},
        {"name": "upload_attachment", "description": "传附件", "annotations": {"readOnlyHint": False},
         "inputSchema": {"type": "object", "properties": {"task": {"type": "string"}, "path": {"type": "string"}}}},
        {"name": "submit_task", "description": "交付", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "update_task", "description": "上报", "inputSchema": {"type": "object", "properties": {
            "task": {"type": "string"},
            "revisions": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
            "starts_on": {"anyOf": [{"type": "string", "format": "date"}, {"const": "-", "type": "string"}, {"type": "null"}]}}}},
    ]
    ANSWER = {"task": {"id": "TASK-12", "status": "doing", "events": [{"kind": "claimed"}, {"kind": "created"}]}, "next": "接着做"}

    def __init__(self, result=None, error=None):
        self.result, self.error = result, error
        self.calls, self.headers, self.elsewhere = [], [], []

    def open(self, request, timeout=None):
        self.headers.append({key.lower(): value for key, value in request.header_items()})
        if not request.full_url.endswith("/mcp"):
            self.elsewhere.append((request.get_method(), request.full_url))
            return FakeResponse({"id": 31, "filename": "a.png", "retention_days": 7}, status=201)
        message = json.loads(request.data)
        if self.error:
            return FakeResponse({"jsonrpc": "2.0", "id": message["id"], "error": self.error})
        if message["method"] == "tools/list":
            return FakeResponse({"jsonrpc": "2.0", "id": message["id"], "result": {"tools": self.LISTED}})
        self.calls.append(message["params"])
        result = self.result or {
            "content": [{"type": "text", "text": json.dumps(self.ANSWER, ensure_ascii=False)}],
            "structuredContent": self.ANSWER, "isError": False,
        }
        return FakeResponse({"jsonrpc": "2.0", "id": message["id"], "result": result})


class CommandLineTests(unittest.TestCase):
    """`tools` and `call`: one tool call from a terminal or a script, over the same bridge as a session."""

    def setUp(self):
        self.aipm = load_bridge()

    def run_cli(self, *words, platform=None, stdin=b""):
        platform = platform or Tools()
        bridge = self.aipm.Bridge(ORIGIN, "test-token")
        bridge.opener = platform
        out, err = io.BytesIO(), io.BytesIO()
        code = self.aipm.cli(list(words), bridge, out, err, io.BytesIO(stdin))
        return code, out.getvalue().decode("utf-8"), err.getvalue().decode("utf-8"), platform

    def test_tools_lists_what_can_be_called_and_explains_one(self):
        code, out, err, platform = self.run_cli("tools")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), [
            "find_tasks         只读  列出工作项",
            "get_task           只读  读一个工作项的全部内容",
            "submit_task        写入  交付",
            "update_task        写入  上报",
            "upload_attachment  写入  传附件",
        ])
        # 平台上记成命令行，不冒充哪个 Agent。
        self.assertEqual({headers["aipm-agent"] for headers in platform.headers}, {"cli"})
        self.assertTrue(all(headers["user-agent"].startswith("aipm/") for headers in platform.headers))

        code, out, _, _ = self.run_cli("tools", "get_task")
        self.assertEqual(code, 0)
        self.assertIn("get_task（只读）", out)
        self.assertIn("有上级时带着上级的目标。", out)
        self.assertIn("  task  string  必填  工作项编号， 如 TASK-12", out)
        self.assertEqual(json.loads(self.run_cli("tools", "get_task", "--raw")[1]), Tools.LISTED[0])
        self.assertEqual(len(json.loads(self.run_cli("tools", "--raw")[1])), 5)
        # 同一种类型在定义里出现两次（日期或 "-"）只写一次。
        self.assertIn("  starts_on  string  可选", self.run_cli("tools", "update_task")[1])

        code, out, err, _ = self.run_cli("tools", "task")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("没有叫 task 的工具。相近的有：get_task、find_tasks、submit_task、update_task", err)
        self.assertIn("用法：", err)

    def test_call_takes_its_arguments_typed_from_a_file_or_from_the_pipe(self):
        code, out, err, platform = self.run_cli(
            "call", "find_tasks", "query=123", "limit=5", "mine=true", "tags=缺陷/BUG, 客户端",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), Tools.ANSWER)
        # 文本参数原样是文本，数字、布尔、列表按工具的定义转。
        self.assertEqual(platform.calls, [{"name": "find_tasks", "arguments": {
            "query": "123", "limit": 5, "mine": True, "tags": ["缺陷/BUG", "客户端"],
        }}])

        _, _, _, platform = self.run_cli("call", "get_task", "--json", '{"task": "TASK-1", "x": [1]}', "task=TASK-12")
        self.assertEqual(platform.calls[0]["arguments"], {"task": "TASK-12", "x": [1]})
        _, _, _, platform = self.run_cli("call", "get_task", "--file", "-", stdin='﻿{"task": "TASK-饭"}'.encode("utf-8"))
        self.assertEqual(platform.calls[0]["arguments"], {"task": "TASK-饭"})
        with TemporaryDirectory() as folder:
            (Path(folder) / "args.json").write_text('{"task": "TASK-3"}', encoding="utf-8")
            _, _, _, platform = self.run_cli("call", "get_task", "--file", str(Path(folder) / "args.json"))
            self.assertEqual(platform.calls[0]["arguments"], {"task": "TASK-3"})
        # 只用 --json 时不必先问平台有哪些参数。
        _, _, _, platform = self.run_cli("call", "get_task", "--json", "{}")
        self.assertEqual(len(platform.headers), 1)

    def test_what_was_mistyped_is_explained_and_nothing_is_called(self):
        for words, said in (
            (("call",), "call 后面先写工具名"),
            (("call", "task=TASK-1"), "call 后面先写工具名"),
            (("call", "get_task", "TASK-1"), "看不懂 TASK-1"),
            (("call", "get_task", "--json"), "--json 后面要跟一个值"),
            (("call", "get_task", "--json", "[1]"), "要是一个 JSON 对象"),
            (("call", "get_task", "--json", "{task:1}"), "不是合法的 JSON"),
            # Windows PowerShell 5.1 把 '{"task": "TASK-12"}' 交过来时已经没有双引号了：说出原因和改法。
            (("call", "get_task", "--json", "{task: TASK-12}"), "里面一个双引号都没有：Windows PowerShell 5.1 会把它们去掉，在那里改用 --file"),
            (("call", "get_task", "--file", "/没有/这个.json"), "读不了 /没有/这个.json"),
            (("call", "get_task", "id=TASK-1"), "get_task 没有参数 id。它的参数有：task"),
            (("call", "nope", "a=1"), "没有叫 nope 的工具。用 tools 看有哪些"),
            (("call", "submit_task", "--json", '{"task": "TASK-1"}', "--pick", " , "), "--pick 后面写字段名"),
            (("call", "submit_task", "--json", '{"task": "TASK-1"}', "--as", " "), "--as 后面写一个名字"),
            (("call", "get_task", "task=TASK-1", "--as", "--pick", "status"), "--as 后面要跟一个值"),
            (("call", "get_task", "task=TASK-1", "--pick"), "--pick 后面要跟一个值"),
            (("tools", "a", "b"), "tools 后面最多跟一个工具名"),
        ):
            code, out, err, platform = self.run_cli(*words)
            self.assertEqual((code, out), (2, ""), words)
            self.assertIn(said, err, words)
            self.assertIn("用法：", err)
            # 退出码 2 就是平台什么都没做：写错的地方都在调用之前查出来，重跑不会写两遍。
            self.assertEqual(platform.calls, [], words)
        # PowerShell 把没加引号的 status,title 拆成两个词：报错里说怎么写。
        code, _, err, platform = self.run_cli("call", "get_task", "task=TASK-1", "--pick", "status", "title")
        self.assertEqual((code, platform.calls), (2, []))
        self.assertIn('看不懂 title。参数写成 键=值，或者用 --json、--file。PowerShell 里带逗号的值要加引号，如 --pick "status,title"', err)
        with TemporaryDirectory() as folder:
            (Path(folder) / "shots").write_bytes(b"a file, not a folder")
            code, out, err, platform = self.run_cli(
                "call", "submit_task", "--json", '{"task": "TASK-1"}', "--save-images", str(Path(folder) / "shots"))
            self.assertEqual((code, out, platform.calls), (2, "", []))
            self.assertIn("--save-images 要填目录", err)

    def test_pick_keeps_only_what_was_asked_for(self):
        self.assertEqual(self.run_cli("call", "get_task", "task=TASK-12", "--pick", "task.status")[1], "doing\n")
        self.assertEqual(json.loads(self.run_cli("call", "get_task", "task=TASK-12", "--pick", "task.events.kind")[1]), ["claimed", "created"])
        both = json.loads(self.run_cli("call", "get_task", "task=TASK-12", "--pick", "task.id, next,task.nope.deeper")[1])
        self.assertEqual(both, {"task.id": "TASK-12", "next": "接着做", "task.nope.deeper": None})
        # 字段名写错了不会悄悄给一堆空值：说出最外层有什么。
        code, out, err, _ = self.run_cli("call", "get_task", "task=TASK-12", "--pick", "status,title")
        self.assertEqual((code, json.loads(out)), (0, {"status": None, "title": None}))
        self.assertEqual(err, "这些字段都没有取到。结果最外层有：task、next\n")
        # 没有结构化结果时，文本是 JSON 就照样能挑。
        text_only = Tools(result={"content": [{"type": "text", "text": '{"a": {"b": 2}}'}]})
        self.assertEqual(self.run_cli("call", "get_task", "--json", "{}", "--pick", "a.b", platform=text_only)[1], "2\n")
        plain = Tools(result={"content": [{"type": "text", "text": "第一行"}, {"type": "text", "text": "第二行"}]})
        self.assertEqual(self.run_cli("call", "get_task", "--json", "{}", platform=plain)[1], "第一行\n第二行\n")
        # 调用已经做完了：返回的不是 JSON 时照原样输出并说一声，不当成写错（那样脚本会重跑）。
        code, out, err, _ = self.run_cli("call", "get_task", "--json", "{}", "--pick", "a", platform=plain)
        self.assertEqual((code, out, err), (0, "第一行\n第二行\n", "这个工具返回的不是 JSON，--pick 没有生效\n"))
        # 字段在、值是空的（没指派的工作项），或者它的上一级是空的：不算没取到。
        empty = Tools(result={"content": [], "structuredContent": {"assignee": None, "status": "todo"}})
        for path in ("assignee", "assignee.name", "assignee.name,nope"):
            code, out, err, _ = self.run_cli("call", "get_task", "--json", "{}", "--pick", path, platform=empty)
            self.assertEqual((code, err), (0, ""), path)
        self.assertIn("结果最外层有：assignee、status", self.run_cli("call", "get_task", "--json", "{}", "--pick", "nope", platform=empty)[2])
        # 一条都没查到时列表是空的：照常输出 []，不说字段写错了。
        none = Tools(result={"content": [], "structuredContent": {"tasks": [], "count": 0, "deep": {"files": []}}})
        for path, shown in (("tasks.id", []), ("deep.files.name", []), ("tasks.id,count", {"tasks.id": [], "count": 0})):
            code, out, err, _ = self.run_cli("call", "find_tasks", "--json", "{}", "--pick", path, platform=none)
            self.assertEqual((code, json.loads(out), err), (0, shown, ""), path)
        self.assertIn("结果最外层有：tasks、count、deep", self.run_cli("call", "find_tasks", "--json", "{}", "--pick", "items.id", platform=none)[2])
        # 选项也可以写成 --选项=值。
        self.assertEqual(self.run_cli("call", "get_task", "task=TASK-12", "--pick=task.status")[1], "doing\n")
        _, _, _, platform = self.run_cli("call", "get_task", "--file=-", "--as=bot", stdin=b'{"task": "TASK-7"}')
        self.assertEqual((platform.calls[0]["arguments"], platform.headers[-1]["aipm-agent"]), ({"task": "TASK-7"}, "cli/bot"))

    def test_a_refusal_or_a_dead_line_ends_with_a_reason_and_a_code(self):
        refused = Tools(result={"content": [{"type": "text", "text": "Error executing tool get_task: 找不到工作项 TASK-9"}], "isError": True})
        code, out, err, _ = self.run_cli("call", "get_task", "task=TASK-9", platform=refused)
        self.assertEqual((code, out, err), (1, "", "Error executing tool get_task: 找不到工作项 TASK-9\n"))
        code, _, err, _ = self.run_cli("tools", platform=Tools(error={"code": -32000, "message": "需要有效的个人令牌"}))
        self.assertEqual((code, err), (1, "需要有效的个人令牌\n"))

        class Dead:
            def open(self, request, timeout=None):
                raise OSError("connection refused")

        code, out, err, _ = self.run_cli("call", "get_task", "--json", "{}", platform=Dead())
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"调用没有成功（{ORIGIN}）：connection refused\n")

    def test_the_name_given_with_as_is_what_the_platform_records(self):
        _, _, _, platform = self.run_cli("call", "get_task", "--json", "{}", "--as", " 夜间巡检 ")
        self.assertEqual(platform.headers[-1]["aipm-agent"], self.aipm.header_name("cli/夜间巡检"))
        self.assertEqual(self.aipm.header_name("cli/nightly"), "cli/nightly")
        # 查参数的那次请求也用这个名字：前后两个名字会让平台把同一个连接来回改写。
        _, _, _, platform = self.run_cli("call", "get_task", "task=TASK-12", "--as", "nightly")
        self.assertEqual([headers["aipm-agent"] for headers in platform.headers], ["cli/nightly", "cli/nightly"])

    def test_a_value_typed_for_a_list_stays_text(self):
        for words, sent in (
            (("update_task", "task=TASK-1", "revisions=48213"), {"task": "TASK-1", "revisions": ["48213"]}),
            (("update_task", "task=TASK-1", "revisions=r1, r2"), {"task": "TASK-1", "revisions": ["r1", "r2"]}),
            (("update_task", "task=TASK-1", 'revisions=["r1"]'), {"task": "TASK-1", "revisions": ["r1"]}),
            (("update_task", "task=TASK-1", "revisions=null"), {"task": "TASK-1", "revisions": None}),
            (("find_tasks", "tags=123"), {"tags": ["123"]}),
            (("find_tasks", "tags=true"), {"tags": ["true"]}),
            (("find_tasks", "limit=5", "mine=false", "query=true"), {"limit": 5, "mine": False, "query": "true"}),
            (("find_tasks", "limit=many"), {"limit": "many"}),  # 平台会说它要数字
        ):
            _, _, _, platform = self.run_cli("call", *words)
            self.assertEqual(platform.calls[0]["arguments"], sent, words)

    def test_help_is_given_without_calling_anything(self):
        for words in (("tools", "--help"), ("tools", "-h"), ("call", "--help"), ("call", "-h")):
            code, out, err, platform = self.run_cli(*words)
            self.assertEqual((code, err, platform.headers), (0, "", []), words)
            self.assertTrue(out.startswith("用法："), words)
        for words in (("call", "get_task", "--help"), ("call", "get_task", "--pick", "status", "-h"), ("tools", "--raw", "get_task", "--help")):
            code, out, _, platform = self.run_cli(*words)
            self.assertEqual((code, platform.calls), (0, []), words)
            self.assertIn("get_task", out, words)
        # call 后面第一个词才是工具名：写在前面的选项，它的值不是工具。
        for words in (("call", "--pick", "status", "--help"), ("call", "--file", "a.json", "-h"), ("call", "--as", "bot", "--help")):
            code, out, err, platform = self.run_cli(*words)
            self.assertEqual((code, err, platform.headers), (0, "", []), words)
            self.assertTrue(out.startswith("用法："), words)

    def test_paths_typed_in_a_terminal_are_relative_to_it(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"AIPM_HOME": str(Path(folder) / "home")}):
            work = Path(folder).resolve() / "work"
            work.mkdir()
            (work / "fix.diff").write_text("--- a\n+++ b\n", encoding="utf-8", newline="\n")
            (work / "shot.png").write_bytes(b"png")
            before = os.getcwd()
            os.chdir(work)
            try:
                arguments = json.dumps({"task": "TASK-1", "summary": "好了", "diff_path": "fix.diff"}, ensure_ascii=False)
                code, _, err, platform = self.run_cli("call", "submit_task", "--json", arguments)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(platform.calls[0]["arguments"]["diff"], "--- a\n+++ b\n")
                code, out, err, platform = self.run_cli("call", "upload_attachment", "task=TASK-1", "path=./shot.png")
                self.assertEqual((code, err, json.loads(out)["attachment"]["id"]), (0, "", 31))
                # 别的工具的 path 不是本机文件（远端相对路径），原样送出。
                _, _, _, platform = self.run_cli("call", "other_tool", "--json", '{"target": "client", "path": "Assets/a.cs"}')
                self.assertEqual(platform.calls[0]["arguments"], {"target": "client", "path": "Assets/a.cs"})
                made = self.aipm.from_here(call(1, "propose_skill", changes=[{"skill": "a", "path": "SKILL.md"}, {"skill": "b", "content": "x"}]))
                self.assertEqual(made["params"]["arguments"]["changes"], [{"skill": "a", "path": str(work / "SKILL.md")}, {"skill": "b", "content": "x"}])
            finally:
                os.chdir(before)

    def test_a_delivery_from_the_command_line_reports_the_count_like_a_session(self):
        code, _, err, platform = self.run_cli("call", "submit_task", "--json", '{"task": "TASK-1", "summary": "好了"}')
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(platform.elsewhere, [("GET", ORIGIN + "/api/v1/items/TASK-1")])
        self.assertEqual(self.run_cli("call", "update_task", "--json", '{"task": "TASK-1"}')[3].elsewhere, [])

        class NoCount(Tools):
            def open(self, request, timeout=None):
                if "/api/v1/items/" in request.full_url:
                    raise OSError("gone")
                return super().open(request, timeout)

        # 交付已经成了：计数报不上去只说一声，不改退出码。
        code, out, err, platform = self.run_cli("call", "submit_task", "--json", '{"task": "TASK-1", "summary": "好了"}', platform=NoCount())
        self.assertEqual((code, json.loads(out), len(platform.calls)), (0, Tools.ANSWER, 1))
        self.assertIn("过程计数没有发出", err)

    def test_local_files_named_in_a_call_are_read_here_as_in_a_session(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"AIPM_HOME": str(Path(folder) / "home")}):
            shot = Path(folder) / "结算.png"
            shot.write_bytes(b"png")
            code, out, err, platform = self.run_cli("call", "upload_attachment", "task=TASK-1", f"path={shot}")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["attachment"]["id"], 31)
            self.assertEqual(platform.elsewhere, [("POST", ORIGIN + "/api/v1/items/TASK-1/attachments")])
            self.assertEqual(platform.calls, [])

            saved = Path(folder) / "dg.diff"
            saved.write_text("--- a\n+++ b\n", encoding="utf-8", newline="\n")
            arguments = json.dumps({"task": "TASK-1", "summary": "好了", "diff_path": str(saved)}, ensure_ascii=False)
            _, _, _, platform = self.run_cli("call", "submit_task", "--json", arguments)
            self.assertEqual(platform.calls[0]["arguments"], {"task": "TASK-1", "summary": "好了", "diff": "--- a\n+++ b\n"})

            missing = self.run_cli("call", "upload_attachment", "task=TASK-1", f"path={Path(folder) / '没有.png'}")
            self.assertEqual(missing[0], 1)
            self.assertIn("读不到本机文件", missing[2])

    def test_pictures_in_an_answer_are_saved_only_when_asked(self):
        picture = bytes(range(256))
        answer = Tools(result={"content": [
            {"type": "text", "text": "正文"}, {"type": "image", "data": base64.b64encode(picture).decode("ascii"), "mimeType": "image/png"},
            {"type": "image", "data": base64.b64encode(b"gif").decode("ascii"), "mimeType": "image/x-unknown"},
        ]})
        code, out, err, _ = self.run_cli("call", "get_task", "--json", "{}", platform=answer)
        self.assertEqual((code, out), (0, "正文\n"))
        self.assertIn("返回里有 2 张图片", err)
        with TemporaryDirectory() as folder:
            target = Path(folder) / "图" / "参考"
            code, out, err, _ = self.run_cli("call", "get_task", "--json", "{}", "--save-images", str(target), platform=answer)
            self.assertEqual((code, out), (0, "正文\n"))
            self.assertEqual((target / "get_task-1.png").read_bytes(), picture)
            self.assertEqual((target / "get_task-2.bin").read_bytes(), b"gif")
            self.assertIn(str(target / "get_task-1.png"), err)
            # 调用成功以后才发现存不了（目录建不出来）：结果照常输出，退出码仍是 0，并说明不要重跑写入。
            (Path(folder) / "taken").write_bytes(b"a file")
            code, out, err, _ = self.run_cli(
                "call", "get_task", "--json", "{}", "--save-images", str(Path(folder) / "taken" / "inside"), platform=answer)
            self.assertEqual((code, out), (0, "正文\n"))
            self.assertIn("调用已经成功，但图片没有存下来", err)

    def test_run_without_an_address_it_says_so(self):
        with TemporaryDirectory() as folder:
            environment = {key: value for key, value in os.environ.items() if not key.startswith("AIPM_")}
            environment.update({"AIPM_TOKEN": "test-token", "AIPM_HOME": folder, "HOME": folder, "USERPROFILE": folder})
            done = subprocess.run(
                [sys.executable, str(CLIENT / "aipm.py"), "tools"], env=environment, capture_output=True, timeout=20)
        self.assertEqual((done.returncode, done.stdout), (1, b""))
        self.assertEqual(done.stderr.decode("utf-8").strip(), "aipm: Set AIPM_URL to the platform's address")

    def test_the_usage_needs_neither_a_token_nor_the_platform(self):
        with TemporaryDirectory() as folder:
            environment = {key: value for key, value in os.environ.items() if not key.startswith("AIPM_")}
            environment.update({"AIPM_HOME": folder, "HOME": folder, "USERPROFILE": folder})
            for words in (("tools", "--help"), ("call", "-h"), ("call", "--pick", "status", "--help")):
                done = subprocess.run(
                    [sys.executable, str(CLIENT / "aipm.py"), *words], env=environment, capture_output=True, timeout=20)
                self.assertEqual((done.returncode, done.stderr), (0, b""), words)
                self.assertTrue(done.stdout.decode("utf-8").startswith("用法："), words)
            # 问某个工具的参数要问平台，没有令牌就照实说。
            done = subprocess.run(
                [sys.executable, str(CLIENT / "aipm.py"), "call", "get_task", "--help"], env=environment, capture_output=True, timeout=20)
            self.assertEqual(done.returncode, 1)
            self.assertIn("token", done.stderr.decode("utf-8"))

    def test_text_goes_to_a_terminal_as_text_and_to_a_pipe_as_utf8(self):
        text, raw = io.StringIO(), io.BytesIO()
        self.aipm.emit(text, {"名": "值"})
        self.aipm.emit(raw, "一行\n\n")
        self.assertEqual(text.getvalue(), '{\n  "名": "值"\n}\n')
        self.assertEqual(raw.getvalue(), "一行\n".encode("utf-8"))


class ToolsHeaderTests(unittest.TestCase):
    def setUp(self):
        self.aipm = load_bridge()

    def test_caller_reads_header_when_client_params_absent_and_prefers_session_info(self):
        identify = lambda auth: Actor("alice", "爱丽丝", "member") if auth == "Bearer ok" else None  # noqa: E731

        legacy_ctx = SimpleNamespace(
            headers={"authorization": "Bearer ok", "aipm-agent": self.aipm.header_name("灵码助手/2.0")},
            session=SimpleNamespace(client_params=None),
        )
        self.assertEqual(caller(identify, legacy_ctx).agent, "灵码助手/2.0")

        malformed_ctx = SimpleNamespace(
            headers={"authorization": "Bearer ok", "aipm-agent": "=?base64?not-valid!!?="},
            session=SimpleNamespace(client_params=None),
        )
        self.assertEqual(caller(identify, malformed_ctx).agent, "")

        long_ctx = SimpleNamespace(
            headers={"authorization": "Bearer ok", "aipm-agent": self.aipm.header_name("客" * 250)},
            session=SimpleNamespace(client_params=None),
        )
        self.assertEqual(caller(identify, long_ctx).agent, "客" * 200)

        modern_ctx = SimpleNamespace(
            headers={"authorization": "Bearer ok", "aipm-agent": "HeaderAgent/1.0"},
            session=SimpleNamespace(
                client_params=SimpleNamespace(client_info=SimpleNamespace(name="SessionAgent", version="3.1")),
            ),
        )
        self.assertEqual(caller(identify, modern_ctx).agent, "SessionAgent/3.1")


class PlatformBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_claim_task_records_agent_and_machine_from_headers(self):
        dg = load_bridge()
        expected_agent = "灵码助手/2.0"
        expected_machine = "研发机-01"

        with temporary_database():
            env = {"AIPM_TOKEN": "bridge-admin-token", "AIPM_ACTOR": "bridge-admin"}
            with patch.dict(os.environ, env):
                app = create_app()
            admin = {"Authorization": "Bearer bridge-admin-token"}

            async with app.router.lifespan_context(app), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://127.0.0.1:18765",
            ) as http:
                member_resp = await http.post(
                    "/api/v1/members", headers=admin,
                    json={"id": "alice", "name": "爱丽丝", "role": "member"},
                )
                self.assertEqual(member_resp.status_code, 201)

                token_resp = await http.post(
                    "/api/v1/members/alice/tokens", headers=admin,
                    json={"label": "workstation"},
                )
                self.assertEqual(token_resp.status_code, 201)
                member_token = token_resp.json()["token"]

                version_resp = await http.post(
                    "/api/v1/versions", headers=admin,
                    json={"label": "0.2.0", "kind": "release"},
                )
                self.assertEqual(version_resp.status_code, 201)
                version_id = version_resp.json()["version"]["id"]

                item_resp = await http.post(
                    "/api/v1/items", headers=admin,
                    json={"title": "记录客户端来源", "version_id": version_id, "assignee": "alice"},
                )
                self.assertEqual(item_resp.status_code, 201)
                item_id = item_resp.json()["id"]

                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://127.0.0.1:18765",
                    headers={
                        "Authorization": f"Bearer {member_token}",
                        "AIPM-Agent": dg.header_name(expected_agent),
                        "AIPM-Machine": dg.header_name(expected_machine),
                    },
                ) as agent_http:
                    transport = streamable_http_client("http://127.0.0.1:18765/mcp", http_client=agent_http)
                    async with Client(transport, mode="legacy") as session:
                        result = await session.call_tool("claim_task", {"task": item_id})

                self.assertFalse(result.is_error)
                task = result.structured_content["task"]
                self.assertEqual(task["claim"]["member"]["id"], "alice")
                self.assertEqual(task["claim"]["agent"], expected_agent)
                self.assertEqual(task["claim"]["machine"], expected_machine)

                claimed = next(event for event in task["events"] if event["kind"] == "claimed")
                self.assertEqual(claimed["actor"]["id"], "alice")
                self.assertEqual(claimed["via"], "mcp")
                self.assertEqual(claimed["agent"], expected_agent)
                self.assertEqual(claimed["data"]["agent"], expected_agent)
                self.assertEqual(claimed["data"]["machine"], expected_machine)

                stored = (await http.get(f"/api/v1/items/{item_id}", headers=admin)).json()
                self.assertEqual(stored["claim"]["agent"], expected_agent)
                self.assertEqual(stored["claim"]["machine"], expected_machine)
                stored_claimed = next(event for event in stored["events"] if event["kind"] == "claimed")
                self.assertEqual(stored_claimed["agent"], expected_agent)
                self.assertEqual(stored_claimed["data"]["machine"], expected_machine)

                # The bridge's process report against the real platform: it reads the claim time from the
                # item's history, and the platform accepts the report it builds and keeps it with the delivery.
                member = {"Authorization": f"Bearer {member_token}"}
                claimed_at = dg.moment(stored_claimed["at"])
                self.assertLess(abs(time.time() - claimed_at), 300)
                delivered = await http.post(f"/api/v1/items/{item_id}/submit", headers=member, json={"summary": "改好了"})
                self.assertEqual(delivered.status_code, 200, delivered.text)
                history = (await http.get(f"/api/v1/items/{item_id}", headers=member)).json()["events"]
                self.assertEqual([event["kind"] for event in history][:2], ["submitted", "claimed"])
                records = [
                    {"t": claimed_at + 1, "h": "claude-code", "s": "s1", "d": "C:/w", "n": "Edit", "e": 1},
                    {"t": claimed_at + 2, "h": "claude-code", "s": "s1", "d": "C:/w", "n": "Edit", "e": 0, "f": "表/掉落.csv"},
                    {"t": claimed_at + 3, "h": "codex", "s": "s2", "d": "C:/w", "n": "apply_patch", "e": 0, "f": "a.lua"},
                ]
                report = dg.summarize(records, {("claude-code", "s1"), ("codex", "s2")})
                accepted = await http.post(f"/api/v1/items/{item_id}/process", headers=member, json=report)
                self.assertEqual(accepted.status_code, 200, accepted.text)
                kept = (await http.get(f"/api/v1/items/{item_id}", headers=admin)).json()["delivery"]["process"]
                for key in ("hosts", "sessions", "tool_calls", "errors", "retries", "tools", "files"):
                    self.assertEqual(kept[key], report[key])
                self.assertEqual((kept["tool_calls"], kept["errors"], kept["retries"]), (3, 1, 1))
