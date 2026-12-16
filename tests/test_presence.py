"""Which Agents each member has reached the platform with."""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import text

from hub import presence
from hub.app import create_app
from hub.db import session
from hub.people import Actor
from tests.support import temporary_database


class PresenceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"AIPM_TOKEN": "test-admin", "AIPM_ACTOR": "manager"}))
        self.app = create_app()
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:18765/api/v1/",
            headers={"Authorization": "Bearer test-admin"},
        ))
        self.member = uuid4().hex
        response = await self.http.post("members", json={"id": self.member})
        self.assertEqual(response.status_code, 201, response.text)

    async def roster(self):
        return {member["id"]: member for member in (await self.http.get("members")).json()}

    async def test_members_show_their_agents(self):
        fresh = (await self.roster())[self.member]
        self.assertEqual((fresh["agents"], fresh["tokens"]), ([], 0))
        token = (await self.http.post(f"members/{self.member}/tokens", json={})).json()["token"]
        self.assertEqual((await self.roster())[self.member]["tokens"], 1)
        who = Actor(self.member, "x", "member")
        # The bridge names the Agent, the machine and itself.
        presence.note(who, "claude-code/2.1.0", "DESK-1", "aipm/0.0.1")
        presence.note(who, "", "DESK-1")
        presence.note(who, "codex-mcp-client/0.9", " DESK-1 ", "python-httpx/1")
        seen = (await self.roster())[self.member]["agents"]
        self.assertEqual({(row["agent"], row["machine"], row["client"], row["outdated"]) for row in seen}, {
            ("claude-code/2.1.0", "DESK-1", "aipm/0.0.1", True), ("codex-mcp-client/0.9", "DESK-1", "", False),
        })
        self.assertTrue(all(row["first_seen"] and row["last_seen"] for row in seen))
        # A new version of the same Agent on the same machine replaces the old one, and counts at once.
        with session() as db:
            db.execute(text("UPDATE agent_connections SET last_seen = last_seen - interval '1 day'"))
        presence.note(who, "claude-code/2.2.0", "DESK-1")
        seen = (await self.roster())[self.member]["agents"]
        self.assertEqual([(row["agent"], row["client"]) for row in seen],
                         [("claude-code/2.2.0", "aipm/0.0.1"), ("codex-mcp-client/0.9", "")])
        self.assertGreater(seen[0]["last_seen"], seen[1]["last_seen"])
        # Within a minute the same Agent is not written again.
        with session() as db:
            db.execute(text("UPDATE agent_connections SET last_seen = last_seen - interval '1 day'"))
        before = (await self.roster())[self.member]["agents"]
        presence.note(who, "claude-code/2.2.0", "DESK-1")
        self.assertEqual((await self.roster())[self.member]["agents"], before)
        # Someone who is not a member yet is skipped without an error.
        presence.note(Actor("nobody-" + uuid4().hex, "x", "member"), "claude-code/1")

        # A real MCP call is noticed: by the tool call, and by the bridge's headers on any request.
        self.http.headers["Authorization"] = "Bearer " + token
        self.http.headers["AIPM-Agent"] = "zcode/0.17.1"
        self.http.headers["AIPM-Machine"] = "=?base64?5byg5LiJ55qE55S16ISR?="
        self.http.headers["User-Agent"] = "aipm/9.9.9"
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                await client.list_tools()
                await client.call_tool("find_tasks", {})
        del self.http.headers["AIPM-Agent"], self.http.headers["AIPM-Machine"]
        self.http.headers["Authorization"] = "Bearer test-admin"
        seen = (await self.roster())[self.member]["agents"]
        self.assertIn(("zcode/0.17.1", "张三的电脑", "aipm/9.9.9"), {(row["agent"], row["machine"], row["client"]) for row in seen})
        self.assertEqual(len(seen), 4, seen)  # the bridge's row, and the one the MCP session named itself


class BackfillTests(unittest.TestCase):
    def test_split(self):
        self.assertEqual(presence.split("codex-mcp-client/0.174.0-alpha.17"), ("codex-mcp-client", "0.174.0-alpha.17"))
        self.assertEqual(presence.split(" antigravity-sync "), ("antigravity-sync", ""))
