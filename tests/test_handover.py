"""Work-item handover through REST, MCP, and the delivery window in aipm."""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

from client import aipm
from hub.app import create_app
from tests.support import temporary_database


class HandoverTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(temporary_database())
        skills = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": skills}))

    async def asyncSetUp(self):
        self.operator = "operator-" + uuid4().hex
        self.operator_token = "test-" + uuid4().hex
        self.app = self.make_app()
        self.http = await self.enterAsyncContext(self.http_client(self.operator_token))

    def make_app(self):
        with patch.dict(os.environ, {"AIPM_TOKEN": self.operator_token, "AIPM_ACTOR": self.operator}):
            return create_app()

    def http_client(self, token, app=None):
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app or self.app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {token}"},
        )

    @asynccontextmanager
    async def mcp(self, token, mode="auto"):
        app = self.make_app()
        async with app.router.lifespan_context(app), self.http_client(token, app) as http:
            transport = streamable_http_client("http://127.0.0.1:18765/mcp", http_client=http)
            info = Implementation(name="workflow-tests", version="1")
            async with Client(transport, client_info=info, mode=mode) as client:
                yield client

    async def call(self, client, tool, **args):
        result = await client.call_tool(tool, args)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def req(self, method, path, data=None, *, token=None, status=200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        response = await self.http.request(method, "/api/v1" + path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, f"{method} {path}: {response.text}")
        return response.json()

    async def member(self, role="member", name=None):
        member_id = "user-" + uuid4().hex
        await self.req("POST", "/members", {"id": member_id, "name": name or member_id, "role": role}, status=201)
        issued = await self.req("POST", f"/members/{member_id}/tokens", {}, status=201)
        return member_id, issued["token"]

    async def item(self, *, token=None, **fields):
        return await self.req("POST", "/items", {"title": "Workflow item", **fields}, token=token, status=201)

    async def test_recipient_continues_then_submits(self):
        a, first = await self.member(name="原执行者")
        b, second = await self.member(name="接手人")
        task = (await self.item(assignee=a))["id"]
        path = f"/items/{task}"
        await self.req("POST", path + "/claim", {}, token=first)
        await self.req("POST", path + "/progress", {"note": "导出已跑通"}, token=first)
        note = "已提交 r4317，剩下场景验收"
        async with self.mcp(first) as agent:
            result = await self.call(agent, "hand_over_task", task=task, to="接手人", note=note, lessons=["先查导出版本"])
        self.assertEqual(result["next"], "已转给 接手人。对方认领时会看到你的交接说明。")
        # The Agent gets a receipt, not the item it has just written back.
        self.assertEqual(result["task"], {
            "id": task, "title": "Workflow item", "status": "todo", "revisions": [],
            "assignee": {"id": b, "name": "接手人"},
        })
        detail = await self.req("GET", path)
        self.assertEqual((detail["status"], detail["assignee"]["id"], detail["claim"]), ("todo", b, None))
        self.assertEqual(detail["lessons"][0]["body"], "先查导出版本")
        event = detail["events"][0]
        self.assertEqual((event["kind"], event["body"], event["data"]), ("handed", note, {"from": a, "to": b}))
        recent = (await self.req("GET", "/overview"))["handoffs"]
        self.assertEqual((recent[0]["kind"], recent[0]["item_id"], recent[0]["data"]), ("handed", task, {"from": a, "to": b}))
        self.assertNotIn("data", recent[1])
        async with self.mcp(second) as agent:
            self.assertIn(task, [row["id"] for row in (await self.call(agent, "find_tasks"))["tasks"]])
            result = await self.call(agent, "claim_task", task=task)
            self.assertTrue(result["next"].startswith("这是 原执行者 转给你的"))
            self.assertEqual(result["task"]["handover"], {
                "at": event["at"], "from": {"id": a, "name": "原执行者"}, "by": {"id": a, "name": "原执行者"},
                "to": {"id": b, "name": "接手人"}, "note": note,
            })
            self.assertIn("导出已跑通", [event["body"] for event in result["task"]["events"]])
            submitted = await self.call(agent, "submit_task", task=task, summary="已验收")
            self.assertEqual(submitted["task"], {"id": task, "title": "Workflow item", "status": "reviewing", "revisions": []})
            self.assertIsNone((await self.call(agent, "get_task", task=task))["handover"])
        returned = await self.req("POST", path + "/reject", {"reason": "补上截图"})
        self.assertEqual(returned["status"], "todo")
        self.assertIsNone(returned["handover"])

    async def test_invalid_transfers_preserve_claim(self):
        a, first = await self.member()
        b, second = await self.member()
        inactive, _ = await self.member()
        await self.req("PATCH", f"/members/{inactive}", {"active": False})
        task = (await self.item(assignee=a))["id"]
        path = f"/items/{task}"
        await self.req("POST", path + "/claim", {}, token=first)
        for target, note, token, code, message in (
            (b, "  ", first, 422, "转交要写交接说明：做到哪了、还剩什么"),
            (b, "字" * 4001, first, 422, "4000"),
            (a, "待验收", first, 409, "本人"),
            (inactive, "待验收", first, 422, "在职成员"),
            ("missing", "待验收", first, 422, "在职成员"),
            (a, "待验收", second, 403, "当前认领人"),
        ):
            with self.subTest(target=target, code=code, message=message):
                error = await self.req("POST", path + "/hand-over", {"to": target, "note": note}, token=token, status=code)
                self.assertIn(message, error["detail"])
        detail = await self.req("GET", path)
        self.assertEqual(detail["claim"]["member"]["id"], a)
        self.assertIsNone(detail["handover"])

    async def test_manager_and_todo_assignee_can_transfer(self):
        manager, leader = await self.member(role="manager")
        a, first = await self.member()
        b, second = await self.member()
        task = (await self.item())["id"]
        path = f"/items/{task}"
        initial = await self.req("POST", path + "/hand-over", {"to": a, "note": "先查配置"}, token=leader)
        self.assertIsNone(initial["handover"]["from"])
        await self.req("POST", path + "/hand-over", {"to": b, "note": "继续配置"}, token=second, status=403)
        await self.req("POST", path + "/hand-over", {"to": b, "note": "继续配置"}, token=first)
        await self.req("POST", path + "/claim", {}, token=second)
        detail = await self.req("POST", path + "/hand-over", {"to": a, "note": "请验收"}, token=leader)
        handover = detail["handover"]
        self.assertEqual((handover["from"]["id"], handover["by"]["id"], handover["note"]), (b, manager, "请验收"))
        restored = await self.req("PATCH", path, {"assignee": b}, token=leader)
        self.assertEqual(restored["assignee"]["id"], b)

    async def test_reviewing_and_done_refuse_transfer(self):
        a, first = await self.member()
        b, _ = await self.member()
        path = "/items/" + (await self.item(assignee=a))["id"]
        await self.req("POST", path + "/claim", {}, token=first)
        await self.req("POST", path + "/submit", {"summary": "已验收"}, token=first)
        for state in ("待审核", "已完成"):
            if state == "已完成":
                await self.req("POST", path + "/approve", {})
            error = await self.req("POST", path + "/hand-over", {"to": b, "note": "请复核"}, status=409)
            self.assertIn(state, error["detail"])

    async def test_pipeline_follows_handed_step(self):
        a, first = await self.member()
        b, _ = await self.member()
        flow = await self.req("POST", "/pipelines", {"name": "验收管线", "steps": [{"name": "验收"}]}, status=201)
        parent = await self.item(pipeline=flow["id"], pipeline_assignees={"1": a})
        path = "/items/" + parent["id"]
        step = "/items/" + parent["subitems"][0]["id"]
        transfer = {"to": b, "note": "待查配置"}
        error = await self.req("POST", path + "/hand-over", transfer, status=409)
        self.assertIn("具体步骤", error["detail"])
        await self.req("POST", step + "/claim", {}, token=first)
        self.assertEqual((await self.req("GET", path))["status"], "doing")
        detail = await self.req("POST", step + "/hand-over", transfer, token=first)
        self.assertEqual((detail["status"], detail["assignee"]["id"], detail["parent"]["status"]), ("todo", b, "todo"))


class HandoverWindowTests(unittest.TestCase):
    def test_delivery_window_starts_at_recipient_claim(self):
        events = [
            {"kind": kind, "at": aipm.stamp(seconds)}
            for kind, seconds in [("submitted", 500), ("resumed", 400), ("claimed", 300), ("handed", 200), ("claimed", 100)]
        ]
        self.assertEqual(aipm.window_start(events), 300)
