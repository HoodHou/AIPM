"""A throwaway PostgreSQL database and a scripted, read-only SVN for backend tests."""

import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree as ET

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from hub import db, svn
from hub.local import LOCAL, ROOT, database_url


def _server() -> str | None:
    """Any database on the server where test databases may be created."""
    for name in ("AIPM_TEST_DATABASE_URL", "AIPM_DATABASE_URL"):
        if os.environ.get(name):
            return os.environ[name]
    secret = LOCAL / "pg-password"  # This checkout's Compose PostgreSQL, once it has been started.
    return database_url(secret.read_text(encoding="ascii").strip()) if secret.exists() else None


@contextmanager
def temporary_database(revision: str = "head"):
    """Create a database migrated to `revision`, point the service at it, and drop it afterwards."""
    server = _server()
    if server is None:
        raise unittest.SkipTest("requires PostgreSQL: start the platform once or set AIPM_TEST_DATABASE_URL")
    name = f"aipm_test_{uuid4().hex[:12]}"
    admin = create_engine(
        make_url(server).set(database="postgres"), isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 3},
    )
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as error:
        admin.dispose()
        raise unittest.SkipTest("PostgreSQL is not reachable") from error
    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    try:
        with patch.dict(os.environ, {"AIPM_DATABASE_URL": url}):
            command.upgrade(Config(str(ROOT / "alembic.ini")), revision)
            yield url
    finally:
        db._engine(url).dispose()
        db._engine.cache_clear()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


DEV = "svn://example.invalid/repo/dev"
BASE = "svn://example.invalid/repo/stable"
DATE = "2026-12-01T03:15:18.528577Z"

STUB = """\
import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

directory = Path(__file__).parent
state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with (directory / "calls.txt").open("a", encoding="utf-8") as calls:
    print(json.dumps({"args": args, "stdin": sys.stdin.buffer.read().decode("utf-8")}), file=calls)

if state["fail"]:
    sys.exit("\\n开发服暂时离线\\n第二行不会显示")
if args[0] != "--non-interactive":
    sys.exit("缺少非交互选项")
if "mergeinfo" in args:
    print("\\n".join("r" + str(n) for n in state[args[args.index("--show-revs") + 1]]))
elif "info" in args:
    print(state["newest"])
elif "log" in args and "-q" in args:
    # Every commit on dev: the ones waiting to be merged, the merged ones and whatever the log holds.
    on_dev = {int(str(n).rstrip("*")) for n in [*state["eligible"], *state["merged"]]}
    if not state["raw_log"]:
        on_dev |= {int(entry.attrib["revision"]) for entry in ET.fromstring(state["log"])}
    first, last = args[args.index("-r") + 1].split(":")
    if last != "HEAD" or int(first) > state["newest"]:
        sys.exit("svn: E160006: No such revision " + first)
    root = ET.Element("log")
    root.extend(ET.Element("logentry", revision=str(n)) for n in sorted(on_dev) if int(first) <= n <= state["newest"])
    print(ET.tostring(root, encoding="unicode"))
elif "log" in args and "-l" in args and not state["raw_log"]:
    root = ET.fromstring(state["log"])
    entries = sorted(root, key=lambda entry: int(entry.attrib["revision"]), reverse="-r" not in args)
    if "-r" in args:
        first, last = args[args.index("-r") + 1].split(":")
        end = int(state["newest"] if last == "HEAD" else last)
        entries = [entry for entry in entries if int(first) <= int(entry.attrib["revision"]) <= end]
    root[:] = entries[:int(args[args.index("-l") + 1])]
    print(ET.tostring(root, encoding="unicode"))
elif "log" in args:
    print(state["log"])
else:
    sys.exit("不支持这个命令")
"""


def entry(revision, msg, files=(), *, dirs=(), author=None, at=DATE):
    row = ET.Element("logentry", revision=str(revision))
    if author is not None:
        ET.SubElement(row, "author").text = author
    if at is not None:
        ET.SubElement(row, "date").text = at
    paths = ET.SubElement(row, "paths")
    for kind, names in (("dir", dirs), ("file", files)):
        for name in names:
            node = ET.SubElement(paths, "path", {
                "action": "M", "kind": kind, "prop-mods": "false", "text-mods": "true" if kind == "file" else "false",
            })
            node.text = name
    ET.SubElement(row, "msg").text = msg
    return row


class Stub:
    """Each instance has its own answers and a record of every command it received."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.script = self.directory / "stub.py"
        self.script.write_text(STUB, encoding="utf-8")

    def answer(self, eligible=(), merged=(), entries=(), *, fail=False, log=None, newest=None):
        root = ET.Element("log")
        root.extend(entries)
        xml = ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")
        state = {
            "eligible": list(eligible), "merged": list(merged), "log": xml if log is None else log,
            "raw_log": log is not None, "fail": fail,
            "newest": max(
                (int(str(n).rstrip("*")) for n in [*eligible, *merged, *(row.attrib["revision"] for row in root)]),
                default=0,
            ) if newest is None else newest,
        }
        (self.directory / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def source(self, **auth):
        return svn.Source(DEV, BASE, command=(sys.executable, str(self.script)), **auth)

    def calls(self):
        calls = self.directory / "calls.txt"
        if not calls.exists():
            return []
        return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]


def whole_png(pixels: bytes = b"\x00") -> bytes:
    """A real one-row greyscale PNG, one pixel per byte: what the platform accepts as a picture."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", len(pixels), 1, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00" + pixels)) + chunk(b"IEND", b"")


def wired_bridge(aipm, http, token: str, agent: str = "Claude Code/9.9"):
    """An aipm bridge whose HTTP goes through `http` to the app under test instead of a socket.

    Its calls block, so run them with asyncio.to_thread from the test's own loop. Returns (bridge, asked), where
    `asked` collects the (method, URL) of everything the bridge sent.
    """
    import asyncio
    import io
    from email.message import Message
    from urllib.error import HTTPError

    loop = asyncio.get_running_loop()
    asked: list[tuple[str, str]] = []

    class Answer:
        def __init__(self, answer):
            self.status, self._raw = answer.status_code, answer.content
            self.headers = Message()
            self.headers["Content-Type"] = answer.headers.get("content-type", "application/json")
            for key in ("mcp-session-id",):
                if key in answer.headers:
                    self.headers[key] = answer.headers[key]

        def read(self, _limit: int = -1) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    class Wire:
        def open(self, request, timeout=None):
            asked.append((request.get_method(), request.full_url))
            answer = asyncio.run_coroutine_threadsafe(http.request(
                request.get_method(), request.full_url, content=request.data, headers=dict(request.header_items()),
            ), loop).result(30)
            if answer.status_code >= 400:
                headers = Message()
                headers["Content-Type"] = answer.headers.get("content-type", "application/json")
                raise HTTPError(request.full_url, answer.status_code, "", headers, io.BytesIO(answer.content))
            return Answer(answer)

    bridge = aipm.Bridge("http://127.0.0.1:18765", token)
    bridge.opener = Wire()
    bridge.agent = agent
    return bridge, asked
