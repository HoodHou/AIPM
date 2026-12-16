"""Tests for work item tags, tag catalog CRUD, rich item filtering/sorting, and MCP tag tools."""

import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hub.app import create_app
from tests.support import temporary_database


class TagAndFilterTests(unittest.IsolatedAsyncioTestCase):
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
            try:
                yield
            finally:
                self.http = None

    async def req(self, method: str, path: str, body: dict | None = None, *, token: str | None = None, status: int = 200):
        headers = {"Authorization": f"Bearer {token}"} if token else None
        response = await self.http.request(method, "/api/v1" + path, json=body, headers=headers)
        self.assertEqual(response.status_code, status, f"{method} {path}: {response.text}")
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
        member_id = f"m-{uuid4().hex[:8]}"
        await self.req("POST", "/members", {"id": member_id, "name": member_id, "role": role}, status=201)
        issued = await self.req("POST", f"/members/{member_id}/tokens", {"label": "test"}, status=201)
        return member_id, issued["token"]

    async def test_tag_crud_slash_rename_delete_and_permissions(self):
        async with self.serving():
            _, manager = await self.make_member("manager")
            _, member = await self.make_member("member")

            catalog = await self.req("GET", "/tags", token=member)
            names = {entry["name"] for entry in catalog}
            self.assertTrue({"缺陷/BUG", "需求", "优化", "客户端", "服务端"} <= names)

            # Member can create a new tag; duplicate is 409; invalid color is 422.
            created = await self.req(
                "POST", "/tags", {"name": "热更紧急", "color": "red", "category": "类型"},
                token=member, status=201,
            )
            self.assertEqual((created["name"], created["color"], created["count"]), ("热更紧急", "red", 0))
            await self.req("POST", "/tags", {"name": "热更紧急"}, token=member, status=409)
            await self.req("POST", "/tags", {"name": "坏颜色", "color": "pink"}, token=member, status=422)

            # Create an item with slash tag + brand-new ad-hoc tag (auto-registered!).
            item = await self.req(
                "POST", "/items",
                {"title": "技能冷却异常", "tags": ["缺陷/BUG", "客户端", "临时专项"]},
                token=manager, status=201,
            )
            self.assertEqual(item["tags"], ["缺陷/BUG", "客户端", "临时专项"])
            catalog = await self.req("GET", "/tags", token=manager)
            by_name = {entry["name"]: entry for entry in catalog}
            self.assertEqual(by_name["临时专项"]["category"], "自定义")
            self.assertEqual(by_name["缺陷/BUG"]["count"], 1)

            # Non-manager cannot rename or delete tags.
            bug_path = "/tags/" + quote("缺陷/BUG", safe="")
            await self.req("PATCH", bug_path, {"color": "amber"}, token=member, status=403)
            await self.req("DELETE", bug_path, token=member, status=403)

            # Manager renames slash-containing tag -> propagates to work items!
            renamed = await self.req(
                "PATCH", bug_path, {"name": "线上/BUG", "color": "red", "category": "类型"},
                token=manager,
            )
            self.assertEqual((renamed["name"], renamed["count"]), ("线上/BUG", 1))
            refreshed = await self.req("GET", f"/items/{item['id']}", token=manager)
            self.assertEqual(refreshed["tags"], ["线上/BUG", "客户端", "临时专项"])

            # Delete propagates removal from work items.
            del_res = await self.req("DELETE", "/tags/" + quote("线上/BUG", safe=""), token=manager)
            self.assertEqual(del_res, {"deleted": "线上/BUG", "removed_from": 1})
            refreshed = await self.req("GET", f"/items/{item['id']}", token=manager)
            self.assertEqual(refreshed["tags"], ["客户端", "临时专项"])

            # Export includes tags.
            md = await self.http.get(
                f"/api/v1/items/{item['id']}/export?format=md",
                headers={"Authorization": f"Bearer {manager}"},
            )
            self.assertEqual(md.status_code, 200)
            self.assertIn("客户端", md.text)

    async def test_rich_filters_flags_sorting_and_mcp_tags(self):
        self.enterContext(patch("hub.planning.today", return_value=date(2026, 12, 8)))
        async with self.serving():
            _, manager = await self.make_member("manager")
            exec_id, executor = await self.make_member("member")
            ver = (await self.req("POST", "/versions", {"label": "筛选测试版", "kind": "release"}, token=manager, status=201))["version"]["id"]

            # 1: blocked + has_revision + tags=[核心模块, 客户端] + kind=程序 + starts_on=12-10
            i1 = await self.req("POST", "/items", {
                "title": "核心模块重构", "version_id": ver, "assignee": exec_id,
                "kind": "程序", "tags": ["核心模块", "客户端"], "starts_on": "2026-12-10",
            }, token=manager, status=201)
            await self.req("POST", f"/items/{i1['id']}/claim", {}, token=executor)
            await self.req("POST", f"/items/{i1['id']}/progress", {"blocker": "等服务端接口", "revisions": ["4500"]}, token=executor)

            # 2: returned + tags=[配置, 客户端] + kind=策划 + starts_on=12-07 (start_due!)
            i2 = await self.req("POST", "/items", {
                "title": "配置步长修正", "version_id": ver, "assignee": exec_id,
                "kind": "策划", "tags": ["配置", "客户端"], "starts_on": "2026-12-07",
            }, token=manager, status=201)
            await self.req("POST", f"/items/{i2['id']}/claim", {}, token=executor)
            await self.req("POST", f"/items/{i2['id']}/submit", {"summary": "初版"}, token=executor)
            await self.req("POST", f"/items/{i2['id']}/reject", {"reason": "数值不达标"}, token=manager)

            # 3: waiting on i1 + untagged + kind=""
            i3 = await self.req("POST", "/items", {
                "title": "联调验证", "version_id": ver, "depends_on": [i1["id"]],
            }, token=manager, status=201)

            # 4: done + selected + has_revision + tags=[核心模块, 配置] + kind=程序
            i4 = await self.req("POST", "/items", {
                "title": "模块配置联动", "version_id": ver, "assignee": exec_id,
                "kind": "程序", "tags": ["核心模块", "配置"], "starts_on": "2026-12-05",
            }, token=manager, status=201)
            await self.req("POST", f"/items/{i4['id']}/claim", {}, token=executor)
            await self.req("POST", f"/items/{i4['id']}/submit", {"summary": "已验", "revisions": ["4501", "4502"]}, token=executor)
            await self.req("POST", f"/items/{i4['id']}/approve", {}, token=manager)
            await self.req("POST", f"/items/{i4['id']}/select", {}, token=manager)

            ids = lambda rows: [r["id"] for r in rows]

            # Tag filtering: any vs all
            any_rows = await self.req("GET", f"/items?version={ver}&tag={quote('核心模块')}&tag={quote('配置')}&tag_mode=any", token=manager)
            self.assertEqual(ids(any_rows), [i1["id"], i2["id"], i4["id"]])
            all_rows = await self.req("GET", f"/items?version={ver}&tag={quote('核心模块')}&tag={quote('配置')}&tag_mode=all", token=manager)
            self.assertEqual(ids(all_rows), [i4["id"]])

            # Kind filtering
            prog_rows = await self.req("GET", f"/items?version={ver}&kind={quote('程序')}", token=manager)
            self.assertEqual(ids(prog_rows), [i1["id"], i4["id"]])
            empty_kind = await self.req("GET", f"/items?version={ver}&kind=-", token=manager)
            self.assertEqual(ids(empty_kind), [i3["id"]])

            # Quick flags (all 8!)
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=blocked", token=manager)), [i1["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=returned", token=manager)), [i2["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=start_due", token=manager)), [i2["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=waiting", token=manager)), [i3["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=selected", token=manager)), [i4["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=untagged", token=manager)), [i3["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=has_revision", token=manager)), [i1["id"], i4["id"]])
            self.assertEqual(ids(await self.req("GET", f"/items?version={ver}&flag=no_revision", token=manager)), [i2["id"], i3["id"]])

            # Combined flags
            combo = await self.req("GET", f"/items?version={ver}&flag=returned&flag=no_revision", token=manager)
            self.assertEqual(ids(combo), [i2["id"]])

            # Sorting
            by_start = await self.req("GET", f"/items?version={ver}&sort=starts_on", token=manager)
            self.assertEqual(ids(by_start), [i4["id"], i2["id"], i1["id"], i3["id"]])
            by_status = await self.req("GET", f"/items?version={ver}&sort=status", token=manager)
            self.assertEqual(ids(by_status), [i2["id"], i3["id"], i1["id"], i4["id"]])

            # Query matches tag names too
            by_q = await self.req("GET", f"/items?version={ver}&q={quote('客户端')}", token=manager)
            self.assertEqual(ids(by_q), [i1["id"], i2["id"]])

            # MCP list_tags, create_task, edit_task, find_tasks with tags/flags/sort
            async with self.mcp(manager) as client:
                tag_list = await self.call(client, "list_tags")
                self.assertIn("核心模块", [t["name"] for t in tag_list["tags"]])
                created = await self.call(
                    client, "create_task", title="MCP 标签任务", version=ver, tags=["配置", "优化"], kind="程序",
                )
                tid = created["task"]["id"]
                self.assertEqual(created["task"]["tags"], ["配置", "优化"])
                edited = await self.call(client, "edit_task", task=tid, tags=["配置", "核心模块"])
                self.assertEqual(edited["tags"], ["配置", "核心模块"])
                found = await self.call(
                    client, "find_tasks", version=ver, tags=["核心模块", "配置"], tag_mode="all", sort="starts_on",
                )
                self.assertEqual(ids(found["tasks"]), [i4["id"], tid])
                blocked_mcp = await self.call(client, "find_tasks", version=ver, flags=["blocked"])
                self.assertEqual(ids(blocked_mcp["tasks"]), [i1["id"]])
