"""Tests for blocked, shelved, and dropped version statuses, reasons, guards, visibility, and MCP tools."""

import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hub.app import create_app
from tests.support import temporary_database


class VersionStatusTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.enterClassContext(temporary_database())
        skills = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": skills}))

    @asynccontextmanager
    async def serving(self):
        self.operator_token = "test-" + uuid4().hex
        with patch.dict(os.environ, {"AIPM_TOKEN": self.operator_token, "AIPM_ACTOR": "operator-" + uuid4().hex}):
            app = create_app()
        async with app.router.lifespan_context(app), httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {self.operator_token}"},
        ) as http:
            self.http = http
            self.app = app
            try:
                yield
            finally:
                self.http = None
                self.app = None

    async def req(self, method: str, path: str, body: dict | None = None, *, token: str | None = None, status: int = 200):
        headers = {"Authorization": f"Bearer {token}"} if token else None
        response = await self.http.request(method, "/api/v1" + path, json=body, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    @asynccontextmanager
    async def mcp(self, token: str):
        async with httpx2.AsyncClient(
            transport=self.http._transport, base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {token}"},
        ) as transport_http:
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=transport_http)) as client:
                yield client

    async def call(self, client: Client, tool: str, **arguments):
        result = await client.call_tool(tool, arguments)
        if result.is_error:
            raise AssertionError(f"{tool} failed: {result.content[0].text}")
        return json.loads(result.content[0].text)

    async def make_member(self, role: str = "member") -> tuple[str, str]:
        member_id = f"u-{uuid4().hex[:8]}"
        await self.req("POST", "/members", {"id": member_id, "name": member_id, "role": role}, status=201)
        issued = await self.req("POST", f"/members/{member_id}/tokens", {"label": "test"}, status=201)
        return member_id, issued["token"]

    async def test_pause_reason_guards_resume_and_item_preservation(self):
        async with self.serving():
            manager_id, manager = await self.make_member("manager")
            _, executor = await self.make_member("member")

            created = await self.req(
                "POST", "/versions", {"label": "261208 热更", "kind": "hotfix", "planned_on": "2026-12-08"},
                token=manager, status=201,
            )
            vid = created["version"]["id"]
            vpath = f"/versions/{vid}"

            # Put two items into the version while open; finish one of them.
            todo_item = await self.req("POST", "/items", {"title": "待做项", "version_id": vid}, token=manager, status=201)
            done_item = await self.req("POST", "/items", {"title": "已完成项", "version_id": vid}, token=manager, status=201)
            await self.req("POST", f"/items/{done_item['id']}/claim", {}, token=executor)
            await self.req("POST", f"/items/{done_item['id']}/submit", {"summary": "done", "revisions": ["4518"]}, token=executor)
            await self.req("POST", f"/items/{done_item['id']}/approve", {}, token=manager)

            # Advance through developing -> accepting.
            await self.req("PATCH", vpath, {"status": "developing"}, token=manager)
            await self.req("PATCH", vpath, {"status": "accepting"}, token=manager)

            # Non-manager cannot shelve/block/drop.
            await self.req("PATCH", vpath, {"status": "shelved", "reason": "越权"}, token=executor, status=403)

            # Pausing without reason is refused (422).
            for target in ("blocked", "shelved", "dropped"):
                await self.req("PATCH", vpath, {"status": target}, token=manager, status=422)
                await self.req("PATCH", vpath, {"status": target, "reason": "   "}, token=manager, status=422)

            # Passing reason without being paused is refused (409).
            await self.req("PATCH", vpath, {"reason": "不应接受"}, token=manager, status=409)

            # Block the version from accepting.
            blocked = await self.req(
                "PATCH", vpath, {"status": "blocked", "reason": "服务端 attr_atom=0 导致增伤不生效"},
                token=manager,
            )
            bv = blocked["version"]
            self.assertEqual(bv["status"], "blocked")
            self.assertEqual(bv["status_label"], "阻塞中")
            self.assertEqual(bv["status_reason"], "服务端 attr_atom=0 导致增伤不生效")
            self.assertEqual(bv["previous_status"], "accepting")
            self.assertEqual(bv["previous_status_label"], "验收中")
            self.assertEqual(bv["status_by"]["id"], manager_id)
            self.assertIsNotNone(bv["status_at"])
            # Flow stays 6 stages and remembers timestamps up to accepting.
            self.assertEqual(len(bv["flow"]), 6)
            self.assertIsNotNone(bv["flow"][3]["at"])
            self.assertIsNone(bv["flow"][4]["at"])

            # Work items remain untouched!
            self.assertEqual(
                {row["id"]: row["status"] for row in blocked["items"]},
                {todo_item["id"]: "todo", done_item["id"]: "done"},
            )

            # Blocked versions STILL show in overview() so team sees the blocker immediately.
            overview = await self.req("GET", "/overview", token=manager)
            self.assertIn(vid, [row["id"] for row in overview["versions"]])

            # While blocked: cannot add item, cannot move item in, cannot select for release, cannot release.
            err_add = await self.req("POST", "/items", {"title": "新增", "version_id": vid}, token=manager, status=409)
            self.assertIn("阻塞中", err_add["detail"])
            loose = await self.req("POST", "/items", {"title": "散项"}, token=manager, status=201)
            await self.req("PATCH", f"/items/{loose['id']}", {"version_id": vid}, token=manager, status=409)
            err_sel = await self.req("POST", f"/items/{done_item['id']}/select", {}, token=manager, status=409)
            self.assertIn("阻塞中", err_sel["detail"])
            err_rel = await self.req("POST", vpath + "/release", {}, token=manager, status=409)
            self.assertIn("阻塞中", err_rel["detail"])
            merge = await self.req("GET", vpath + "/merge-list", token=manager)
            self.assertEqual(merge["command"], "")

            # Transition blocked -> shelved preserves previous_status = accepting.
            shelved = await self.req(
                "PATCH", vpath, {"status": "shelved", "reason": "本周先不发，下周一再评估"},
                token=manager,
            )
            sv = shelved["version"]
            self.assertEqual((sv["status"], sv["status_label"]), ("shelved", "已搁置"))
            self.assertEqual(sv["previous_status"], "accepting")
            self.assertEqual(sv["status_reason"], "本周先不发，下周一再评估")

            # Shelved versions leave active overview() but remain in /versions.
            overview = await self.req("GET", "/overview", token=manager)
            self.assertNotIn(vid, [row["id"] for row in overview["versions"]])
            all_versions = await self.req("GET", "/versions", token=manager)
            self.assertIn(vid, [row["id"] for row in all_versions])

            # Update reason while staying shelved.
            await self.req("PATCH", vpath, {"reason": "   "}, token=manager, status=422)
            updated_reason = await self.req(
                "PATCH", vpath, {"reason": "改到 12-15 0 点划断前再重启"},
                token=manager,
            )
            self.assertEqual(updated_reason["version"]["status_reason"], "改到 12-15 0 点划断前再重启")
            self.assertEqual(updated_reason["events"][0]["kind"], "version.edited")
            self.assertEqual(updated_reason["events"][0]["body"], "改到 12-15 0 点划断前再重启")

            # Existing work item CAN be moved OUT of a shelved version to unscheduled!
            moved = await self.req("PATCH", f"/items/{todo_item['id']}", {"version_id": None}, token=manager)
            self.assertIsNone(moved["version"])

            # Transition shelved -> dropped still keeps previous_status = accepting.
            dropped = await self.req(
                "PATCH", vpath, {"status": "dropped", "reason": "合入 12-14 版更，热更取消"},
                token=manager,
            )
            self.assertEqual(dropped["version"]["status"], "dropped")
            self.assertEqual(dropped["version"]["status_label"], "已取消")
            self.assertEqual(dropped["version"]["previous_status"], "accepting")

            # Resume from dropped -> accepting clears status_reason and previous_status.
            resumed = await self.req(
                "PATCH", vpath, {"status": "accepting", "reason": "服务端已修完，决定照常热更"},
                token=manager,
            )
            rv = resumed["version"]
            self.assertEqual(rv["status"], "accepting")
            self.assertEqual(rv["status_reason"], "")
            self.assertIsNone(rv["previous_status"])
            self.assertIsNone(rv["previous_status_label"])
            self.assertTrue(resumed["events"][0]["data"].get("resumed"))
            self.assertEqual(resumed["events"][0]["body"], "服务端已修完，决定照常热更")

            # Now select and release works normally!
            await self.req("POST", f"/items/{done_item['id']}/select", {}, token=manager)
            shipped = await self.req("POST", vpath + "/release", {"note": "已发"}, token=manager)
            self.assertEqual(shipped["version"]["status"], "released")

            # Once released, cannot transition to blocked / shelved / dropped.
            for target in ("blocked", "shelved", "dropped"):
                await self.req("PATCH", vpath, {"status": target, "reason": "太晚了"}, token=manager, status=409)

    async def test_mcp_edit_version_and_get_version_for_paused_states(self):
        async with self.serving():
            _, manager = await self.make_member("manager")
            async with self.mcp(manager) as client:
                made = await self.call(client, "create_version", label="MCP 搁置测试", kind="hotfix")
                vid = made["version"]["id"]

                # Missing reason triggers MCP tool error.
                bad = await client.call_tool("edit_version", {"version": vid, "stage": "shelved"})
                self.assertTrue(bad.is_error)
                self.assertIn("原因", bad.content[0].text)

                # Block via MCP.
                blocked = await self.call(
                    client, "edit_version", version=vid, stage="blocked", reason="等待渠道包体审核",
                )
                self.assertEqual(blocked["version"]["status"], "blocked")
                self.assertEqual(blocked["version"]["status_reason"], "等待渠道包体审核")

                # Default get_version() includes blocked.
                active_list = await self.call(client, "get_version")
                self.assertIn(vid, [row["id"] for row in active_list["versions"]])

                # Shelve via MCP.
                shelved = await self.call(
                    client, "edit_version", version=vid, stage="shelved", reason="先搁置到下周",
                )
                self.assertEqual(shelved["version"]["status"], "shelved")
                self.assertEqual(shelved["version"]["status_reason"], "先搁置到下周")

                # Default get_version() excludes shelved; released=True includes it.
                active_list = await self.call(client, "get_version")
                self.assertNotIn(vid, [row["id"] for row in active_list["versions"]])
                full_list = await self.call(client, "get_version", released=True)
                self.assertIn(vid, [row["id"] for row in full_list["versions"]])

                # Update reason alone via MCP.
                edited = await self.call(client, "edit_version", version=vid, reason="补充：等策划确认排期")
                self.assertEqual(edited["version"]["status_reason"], "补充：等策划确认排期")

                # Resume via MCP.
                resumed = await self.call(
                    client, "edit_version", version=vid, stage="developing", reason="排期确认，恢复开发",
                )
                self.assertEqual(resumed["version"]["status"], "developing")
                self.assertEqual(resumed["version"]["status_reason"], "")
                self.assertIsNone(resumed["version"]["previous_status"])
