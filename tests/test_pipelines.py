"""Exercise reusable pipelines through REST and MCP against a migrated PostgreSQL database."""

import asyncio
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation
from sqlalchemy import text

from hub.app import create_app
from hub.db import database_engine
from tests.support import temporary_database


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:8]}"


class PipelineTests(unittest.IsolatedAsyncioTestCase):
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
            info = Implementation(name="pipeline-tests", version="1")
            async with Client(transport, client_info=info, mode=mode) as client:
                yield client

    async def call(self, client, tool, **args):
        result = await client.call_tool(tool, args)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def tool_refused(self, client, tool, message, **args):
        result = await client.call_tool(tool, args)
        self.assertTrue(result.is_error, result.content)
        self.assertIn(message, result.content[0].text)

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
        return await self.req("POST", "/items", {"title": "Pipeline item", **fields}, token=token, status=201)

    async def version(self, *, token=None, **fields):
        detail = await self.req("POST", "/versions", {"label": "Pipeline version", "kind": "test", **fields}, token=token, status=201)
        return detail["version"]

    async def pipeline(self, *, token=None, name=None, steps=None, **fields):
        payload = {
            "name": name or _unique("管线"),
            "steps": steps if steps is not None else [
                {"name": "原画", "kind": "美术"},
                {"name": "建模", "kind": "美术"},
                {"name": "接入", "kind": "程序"},
            ],
            **fields,
        }
        return await self.req("POST", "/pipelines", payload, token=token, status=201)

    async def finish_step(self, step, worker, manager):
        path = f"/items/{step['id']}"
        await self.req("POST", path + "/claim", {}, token=worker)
        await self.req("POST", path + "/submit", {"summary": "完成并验证"}, token=worker)
        return await self.req("POST", path + "/approve", {}, token=manager)

    async def test_create_validation_and_lookup(self):
        manager_id, manager = await self.member(role="manager")
        _, worker = await self.member()
        name = _unique("角色制作")
        created = await self.pipeline(
            token=manager, name=name, kind="角色", description="标准角色流程",
            steps=[
                {"name": "原画", "kind": "美术", "goal": "三视图", "skills": ["art-guide"], "checks": ["比例"]},
                {"name": "建模", "kind": "美术", "deliverables": "FBX 模型"},
                {"name": "接入", "kind": "程序", "acceptance": "进包运行无报错"},
            ],
        )
        self.assertRegex(created["id"], r"^P-[1-9][0-9]*$")
        self.assertEqual((created["name"], created["kind"], created["description"]), (name, "角色", "标准角色流程"))
        self.assertEqual((created["active"], created["revision"], created["in_flight"]), (True, 1, 0))
        self.assertEqual(created["created_by"]["id"], manager_id)
        self.assertIsNotNone(created["created_at"])
        self.assertIsNotNone(created["updated_at"])
        self.assertEqual([(s["number"], s["name"], s["after"]) for s in created["steps"]], [
            (1, "原画", []), (2, "建模", [1]), (3, "接入", [2]),
        ])

        for ref in (created["id"], created["id"].lower(), quote(name, safe="")):
            fetched = await self.req("GET", f"/pipelines/{ref}", token=worker)
            self.assertEqual(fetched["id"], created["id"])

        missing = await self.req("GET", "/pipelines/P-999999", token=worker, status=404)
        self.assertIn(created["id"], missing["detail"])
        self.assertIn(name, missing["detail"])

        forbidden = await self.req(
            "POST", "/pipelines", {"name": _unique("无权"), "steps": [{"name": "步骤一"}]}, token=worker, status=403,
        )
        self.assertIn("管理者", forbidden["detail"])

        clash = await self.req(
            "POST", "/pipelines", {"name": name, "steps": [{"name": "步骤一"}]}, token=manager, status=409,
        )
        self.assertIn(created["id"], clash["detail"])
        self.assertIn(name, clash["detail"])

        for bad_steps, expected in (
            ([], "1 到 30"),
            ([{"name": "第一步", "after": [1]}], "第 1 步"),
            ([{"name": "第一步"}, {"name": "第二步", "after": [2]}], "第 2 步"),
            ([{"name": "第一步"}, {"name": "第二步", "after": [3]}, {"name": "第三步"}], "第 2 步"),
            ([{"name": "第一步"}, {"name": "第二步", "after": [0]}], "第 2 步"),
        ):
            with self.subTest(bad_steps=bad_steps):
                error = await self.req(
                    "POST", "/pipelines", {"name": _unique("非法"), "steps": bad_steps}, token=manager, status=422,
                )
                self.assertIn(expected, error["detail"])

        for method, path, body in (
            ("POST", "/pipelines", {"name": _unique("多余"), "steps": [{"name": "步"}], "unexpected": True}),
            ("POST", "/pipelines", {"name": _unique("多余"), "steps": [{"name": "步", "unexpected": 1}]}),
            ("PATCH", f"/pipelines/{created['id']}", {"unexpected": True}),
        ):
            with self.subTest(method=method, path=path):
                error = await self.req(method, path, body, token=manager, status=422)
                self.assertIn("extra_forbidden", [e["type"] for e in error["detail"]])

    async def test_edit_noop_archive_and_restore(self):
        manager_id, manager = await self.member(role="manager")
        name = _unique("道具流程")
        steps = [{"name": "原画", "kind": "美术"}, {"name": "建模", "kind": "美术"}]
        created = await self.pipeline(token=manager, name=name, steps=steps)
        pid = created["id"]
        path = f"/pipelines/{pid}"

        updated_steps = [
            {"name": "原画", "kind": "美术", "after": []},
            {"name": "建模", "kind": "美术", "after": [1]},
            {"name": "贴图", "kind": "美术", "after": [2]},
        ]
        edited = await self.req("PATCH", path, {"steps": updated_steps}, token=manager)
        self.assertEqual(edited["revision"], 2)
        self.assertEqual([s["name"] for s in edited["steps"]], ["原画", "建模", "贴图"])

        events_before = await self.req("GET", f"/events?actor={manager_id}")
        pipeline_events_before = [e for e in events_before if e["data"].get("pipeline") == pid]
        self.assertEqual([e["kind"] for e in pipeline_events_before], ["pipeline.edited", "pipeline.created"])

        # Saving equivalent content again bumps nothing and records no event.
        same = await self.req(
            "PATCH", path,
            {"name": name, "steps": [{"name": "原画", "kind": "美术"}, {"name": "建模", "kind": "美术"}, {"name": "贴图", "kind": "美术"}]},
            token=manager,
        )
        self.assertEqual(same["revision"], 2)
        self.assertEqual(same["versions"], edited["versions"])
        events_after = await self.req("GET", f"/events?actor={manager_id}")
        pipeline_events_after = [e for e in events_after if e["data"].get("pipeline") == pid]
        self.assertEqual(len(pipeline_events_after), len(pipeline_events_before))

        archived = await self.req("PATCH", path, {"active": False}, token=manager)
        self.assertEqual((archived["active"], archived["revision"]), (False, 2))
        self.assertEqual(archived["versions"], edited["versions"])
        active_ids = [row["id"] for row in await self.req("GET", "/pipelines", token=manager)]
        all_ids = [row["id"] for row in await self.req("GET", "/pipelines?archived=true", token=manager)]
        self.assertNotIn(pid, active_ids)
        self.assertIn(pid, all_ids)

        # Archiving frees the name for a new active pipeline.
        replacement = await self.pipeline(token=manager, name=name, steps=[{"name": "新步骤"}])
        self.assertEqual(replacement["name"], name)
        self.assertNotEqual(replacement["id"], pid)

        # Restoring the old one while the replacement is active is refused.
        refused = await self.req("PATCH", path, {"active": True}, token=manager, status=409)
        self.assertIn(replacement["id"], refused["detail"])
        self.assertIn(name, refused["detail"])

        # Archiving the replacement lets the original be restored without changing revision.
        await self.req("PATCH", f"/pipelines/{replacement['id']}", {"active": False}, token=manager)
        restored = await self.req("PATCH", path, {"active": True}, token=manager)
        self.assertEqual((restored["active"], restored["revision"]), (True, 2))
        self.assertEqual(restored["versions"], edited["versions"])
        trail = [e for e in await self.req("GET", f"/events?actor={manager_id}") if e["data"].get("pipeline") == pid]
        self.assertEqual([e["kind"] for e in trail], [
            "pipeline.restored", "pipeline.archived", "pipeline.edited", "pipeline.created",
        ])

    async def test_kept_versions_and_restore(self):
        manager_id, manager = await self.member(role="manager")
        _, reader = await self.member()
        flow = await self.pipeline(
            token=manager, steps=[{"name": "原画", "goal": "三视图"}], kind="美术", description="角色", note="初稿",
        )
        pid = flow["id"]
        path = f"/pipelines/{pid}"
        self.assertEqual(len(flow["versions"]), 1)
        first = flow["versions"][0]
        self.assertEqual(first, {
            "revision": 1, "current": True, "note": "初稿", "saved_by": flow["created_by"],
            "saved_at": flow["updated_at"], "items": 0, "step_count": 1, "changes": [],
        })
        parent = await self.item(pipeline=pid)
        await self.req("POST", f"/items/{parent['id']}/drop", {"reason": "取消制作"})
        new_name = _unique("新流程")
        edited = await self.req("PATCH", path, {
            "name": new_name, "kind": "程序", "description": "接入", "steps": [{"name": "实装"}], "note": "改为接入",
        }, token=manager)
        changed = ["改了名称", "改了工种", "改了说明", "新增步骤「实装」", "删除步骤「原画」"]
        self.assertEqual([v["revision"] for v in edited["versions"]], [2, 1])
        self.assertEqual(edited["versions"][0]["changes"], changed)
        self.assertEqual(edited["versions"][1], {**first, "current": False, "items": 1})
        old = await self.req("GET", path + "/versions/1", token=reader)
        self.assertEqual(old, {
            "id": pid, "name": flow["name"], "kind": "美术", "description": "角色", "steps": flow["steps"],
            "revision": 1, "current_revision": 2, "active": True, "saved_at": first["saved_at"],
            "saved_by": first["saved_by"], "note": "初稿", "changes": [],
        })
        for item in (parent, parent["subitems"][0]):
            view = await self.req("GET", f"/items/{item['id']}")
            self.assertEqual(view["pipeline"], {"id": pid, "name": new_name, "revision": 1})
            self.assertEqual(view["pipeline_revision"], 1)
        for note in ("原因\n另起一行", "长" * 501):
            await self.req("PATCH", path, {"description": "修改", "note": note}, status=422)
        await self.req("POST", path + "/restore", {"revision": 1}, token=reader, status=403)
        async with self.mcp(manager) as client:
            self.assertEqual(await self.call(client, "get_pipeline", pipeline=pid, revision=1), old)
            await self.tool_refused(client, "get_pipeline", "pipeline", revision=1)
            for extra in ({"steps": []}, {"description": ""}, {"kind": ""}):
                await self.tool_refused(client, "save_pipeline", "restore", pipeline=pid, restore=1, **extra)
            restored = await self.call(client, "save_pipeline", pipeline=pid, restore=1)
        self.assertEqual((restored["name"], restored["kind"], restored["description"], restored["steps"]),
                         (new_name, flow["kind"], flow["description"], flow["steps"]))
        self.assertEqual((restored["revision"], restored["versions"][0]["note"]), (3, "恢复第 1 版"))
        equal = await self.req("POST", path + "/restore", {"revision": 1}, token=manager, status=409)
        self.assertIn("相同", equal["detail"])
        fourth = await self.req("POST", path + "/restore", {"revision": 2, "note": "采用新版"}, token=manager)
        self.assertEqual(fourth["revision"], 4)
        trail = [e for e in await self.req("GET", f"/events?actor={manager_id}") if e["data"].get("pipeline") == pid]
        self.assertEqual([e["data"]["note"] for e in trail], ["采用新版", "恢复第 1 版", "改为接入", "初稿"])
        for method, endpoint, body in (("GET", "/versions/9", None), ("POST", "/restore", {"revision": 9})):
            await self.req(method, path + endpoint, body, status=404)

        # Reproduce a migrated pipeline whose first revision predates snapshot storage.
        with database_engine().begin() as conn:
            conn.execute(text("DELETE FROM pipeline_versions WHERE pipeline_id = :pid AND revision = 1"), {"pid": pid})
        for method, endpoint, body in (("GET", "/versions/1", None), ("POST", "/restore", {"revision": 1})):
            missing = await self.req(method, path + endpoint, body, status=409)
            self.assertIn("没有留底", missing["detail"])
        self.assertEqual((await self.req("GET", path + "/versions/2"))["changes"], [])

    async def test_apply_manager_dependencies_and_guards(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        version = (await self.version())["id"]
        flow = await self.pipeline(
            token=manager, name=_unique("英雄流程"),
            steps=[
                {"name": "原画", "kind": "美术", "goal": "完成设定", "deliverables": "设定图", "acceptance": "主美通过",
                 "skills": ["art"], "checks": ["配色"]},
                {"name": "建模", "kind": "美术", "goal": "完成高模"},
                {"name": "接入", "kind": "程序", "goal": "接入引擎"},
            ],
        )
        parent = await self.item(title="新英雄亚瑟", version_id=version, token=manager)
        applied = await self.req(
            "POST", f"/items/{parent['id']}/pipeline", {"pipeline": flow["id"]}, token=manager, status=201,
        )
        self.assertEqual(applied["parent"], parent["id"])
        self.assertEqual(applied["pipeline"], {"id": flow["id"], "name": flow["name"], "revision": 1})
        first, second, third = applied["items"]
        self.assertEqual([s["title"] for s in applied["items"]], [
            "新英雄亚瑟 · 原画", "新英雄亚瑟 · 建模", "新英雄亚瑟 · 接入",
        ])
        self.assertEqual([s["kind"] for s in applied["items"]], ["美术", "美术", "程序"])
        self.assertEqual([s["status"] for s in applied["items"]], ["todo", "todo", "todo"])
        for sub in applied["items"]:
            self.assertEqual((sub["parent_id"], sub["version"]["id"]), (parent["id"], version))

        first_detail = await self.req("GET", f"/items/{first['id']}")
        self.assertEqual(
            (first_detail["goal"], first_detail["deliverables"], first_detail["acceptance"], first_detail["checks"]),
            ("完成设定", "设定图", "主美通过", ["配色"]),
        )
        self.assertEqual([s["name"] for s in first_detail["skills"]], ["art"])

        # Applying twice to the parent or to a generated step subitem is refused.
        twice = await self.req("POST", f"/items/{parent['id']}/pipeline", {"pipeline": flow["id"]}, token=manager, status=409)
        self.assertIn(flow["id"], twice["detail"])
        on_step = await self.req("POST", f"/items/{third['id']}/pipeline", {"pipeline": flow["id"]}, token=manager, status=409)
        self.assertIn(flow["id"], on_step["detail"])

        # Second step is blocked until the first is delivered and approved.
        blocked = await self.req("POST", f"/items/{second['id']}/claim", {}, token=worker, status=409)
        self.assertIn(first["id"], blocked["detail"])
        await self.req("POST", f"/items/{first['id']}/claim", {}, token=worker)
        await self.req("POST", f"/items/{first['id']}/submit", {"summary": "原画完成"}, token=worker)
        await self.req("POST", f"/items/{second['id']}/claim", {}, token=worker, status=409)
        await self.req("POST", f"/items/{first['id']}/approve", {}, token=manager)
        claimed_second = await self.req("POST", f"/items/{second['id']}/claim", {}, token=worker)
        self.assertEqual(claimed_second["status"], "doing")

        # Editing the pipeline later never changes already-generated items.
        await self.req("PATCH", f"/pipelines/{flow['id']}", {"steps": [{"name": "改名原画", "kind": "策划"}]}, token=manager)
        still_first = await self.req("GET", f"/items/{first['id']}")
        self.assertEqual((still_first["title"], still_first["kind"]), ("新英雄亚瑟 · 原画", "美术"))

        claimed = await self.item(token=worker)
        await self.req("POST", f"/items/{claimed['id']}/claim", {}, token=worker)
        in_progress = await self.req(
            "POST", f"/items/{claimed['id']}/pipeline", {"pipeline": flow["id"]}, token=worker, status=409,
        )
        self.assertTrue(in_progress["detail"].startswith(f"{claimed['id']} 当前是「进行中」"), in_progress["detail"])

        # Applying to a dropped parent starts with its state.
        dropped = await self.item(token=manager)
        await self.req("POST", f"/items/{dropped['id']}/drop", {"reason": "取消"}, token=manager)
        dropped_err = await self.req("POST", f"/items/{dropped['id']}/pipeline", {"pipeline": flow["id"]}, token=manager, status=409)
        self.assertTrue(dropped_err["detail"].startswith(f"{dropped['id']} 当前是「已放弃」"), dropped_err["detail"])

        # Frozen version refuses new scope.
        frozen_parent = await self.item(version_id=version, token=manager)
        await self.req("PATCH", f"/versions/{version}", {"status": "frozen"}, token=manager)
        await self.req("POST", f"/items/{frozen_parent['id']}/pipeline", {"pipeline": flow["id"]}, token=manager, status=409)

        # Archived pipeline is refused.
        archived_flow = await self.pipeline(token=manager, name=_unique("已归档"))
        await self.req("PATCH", f"/pipelines/{archived_flow['id']}", {"active": False}, token=manager)
        fresh = await self.item(token=manager)
        await self.req("POST", f"/items/{fresh['id']}/pipeline", {"pipeline": archived_flow["id"]}, token=manager, status=409)

        # Long parent title shortens only the parent part and preserves the step name within 200 chars.
        long_title = "甲" * 190
        long_parent = await self.item(title=long_title, token=manager)
        long_step = "超长步骤名称" * 5
        long_flow = await self.pipeline(token=manager, name=_unique("长标题"), steps=[{"name": long_step}])
        long_applied = await self.req("POST", f"/items/{long_parent['id']}/pipeline", {"pipeline": long_flow["id"]}, token=manager, status=201)
        generated_title = long_applied["items"][0]["title"]
        self.assertLessEqual(len(generated_title), 200)
        self.assertTrue(generated_title.endswith(f" · {long_step}"), generated_title)

        # Extra JSON fields on apply are rejected.
        extra_err = await self.req(
            "POST", f"/items/{fresh['id']}/pipeline", {"pipeline": flow["id"], "unexpected": 1}, token=manager, status=422,
        )
        self.assertIn("extra_forbidden", [e["type"] for e in extra_err["detail"]])

    async def test_container_follows_step_claims(self):
        _, manager = await self.member(role="manager")
        worker_id, worker = await self.member()
        flow = await self.pipeline(token=manager)
        parent = await self.item(pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        first = f"/items/{parent['subitems'][0]['id']}"
        self.assertEqual((parent["status"], parent["steps"]), ("todo", {"total": 3, "finished": 0}))
        self.assertTrue(all(step["steps"] is None for step in parent["subitems"]))
        # Nobody claims the container itself, so it is not labelled as waiting to be claimed.
        self.assertEqual(parent["status_label"], "未开始")
        self.assertIsNone(parent["started_at"])
        self.assertIsNone(parent["finished_at"])
        self.assertEqual({step["status_label"] for step in parent["subitems"]}, {"待认领"})

        plain = await self.item(token=manager)
        unassigned = [row["id"] for row in (await self.req("GET", "/overview", token=worker))["unassigned"]]
        self.assertIn(plain["id"], unassigned)
        self.assertNotIn(parent["id"], unassigned)
        self.assertIsNone(plain["steps"])
        refused = await self.req("POST", path + "/claim", {}, token=worker, status=409)
        self.assertIn("步骤", refused["detail"])
        async with self.mcp(worker) as client:
            await self.tool_refused(client, "claim_task", refused["detail"], task=parent["id"])

        claimed = await self.req("POST", first + "/claim", {}, token=worker)
        first_start = claimed["claim"]["since"]
        self.assertEqual(claimed["started_at"], first_start)
        started = await self.req("GET", path, token=worker)
        self.assertEqual((started["status"], started["claim"]), ("doing", None))
        self.assertEqual(started["started_at"], first_start)
        self.assertNotEqual(started["updated_at"], parent["updated_at"])
        assigned = await self.req("PATCH", path, {"assignee": worker_id}, token=manager)
        self.assertEqual((assigned["assignee"]["id"], assigned["status"], assigned["claim"]), (worker_id, "doing", None))
        # A revision on the whole item would never reach the merge list: it belongs on the step that made the change.
        refused = await self.req("POST", path + "/revisions", {"revisions": ["r7"]}, token=worker, status=409)
        self.assertIn("修订号登记到具体步骤上", refused["detail"])
        async with self.mcp(manager) as client:
            # Progress belongs to the steps too, whatever state the whole item shows.
            for fields in ({"revisions": ["r7"]}, {"note": "原画完成"}, {"blocker": "缺素材"}):
                await self.tool_refused(client, "update_task", "进度和修订号都报到具体步骤上", task=parent["id"], **fields)
        self.assertEqual((await self.req("GET", path, token=worker))["revisions"], [])
        # The worker holds one step; the container assigned to them adds nothing to their load.
        load = {row["member"]["id"]: row["counts"] for row in await self.req("GET", "/workload", token=manager)}
        self.assertEqual(load[worker_id], {"draft": 0, "todo": 0, "doing": 1, "reviewing": 0})
        await self.req("POST", first + "/unclaim", {}, token=worker)
        idle = await self.req("GET", path, token=worker)
        self.assertEqual(idle["status"], "todo")
        self.assertEqual(idle["started_at"], first_start)
        followed = [(e["data"], e["body"]) for e in reversed(idle["events"]) if e["kind"] == "followed"]
        self.assertEqual(followed, [({"from": "todo", "to": "doing"}, ""), ({"from": "doing", "to": "todo"}, "")])

        claimed_again = await self.req("POST", first + "/claim", {}, token=worker)
        self.assertNotEqual(claimed_again["claim"]["since"], first_start)
        self.assertEqual(claimed_again["started_at"], first_start)
        await self.req("POST", first + "/submit", {"summary": "原画完成"}, token=worker)
        self.assertEqual((await self.req("GET", path, token=worker))["status"], "doing")
        rejected = await self.req("POST", first + "/reject", {"reason": "补充三视图"}, token=manager)
        self.assertEqual(rejected["parent"]["status"], "todo")
        await self.req("POST", first + "/claim", {}, token=worker)
        reassigned = await self.req("PATCH", first, {"assignee": None}, token=manager)
        self.assertEqual((reassigned["status"], reassigned["parent"]["status"]), ("todo", "todo"))

    async def test_container_follows_approval_rework_and_release(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        version = (await self.version(token=manager))["id"]
        flow = await self.pipeline(token=manager)
        parent = await self.item(version_id=version, pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        # A manual child's earlier claim and later approval lie outside the pipeline's actual work.
        manual_version = (await self.version(token=manager))["id"]
        manual = await self.item(version_id=manual_version, parent_id=parent["id"], token=manager)
        manual_path = f"/items/{manual['id']}"
        await self.req("POST", manual_path + "/claim", {}, token=worker)
        for step in parent["subitems"]:
            await self.finish_step(step, worker, manager)
        await self.req("POST", manual_path + "/submit", {"summary": "补充说明完成"}, token=worker)
        await self.req("POST", manual_path + "/approve", {}, token=manager)

        done = await self.req("GET", path, token=manager)
        first, _, last = [step for step in done["subitems"] if step["pipeline_step"] is not None]
        self.assertEqual(done["started_at"], first["started_at"])
        self.assertEqual(done["finished_at"], last["finished_at"])
        self.assertEqual((done["status"], done["steps"], done["claim"]), ("done", {"total": 3, "finished": 3}, None))
        self.assertNotIn("claimed", [event["kind"] for event in done["events"]])
        for action, body in (("select", None), ("reopen", {"reason": "补充验证"})):
            refused = await self.req("POST", path + "/" + action, body, token=manager, status=409)
            self.assertIn("步骤", refused["detail"])
        unticked = await self.req("POST", path + "/unselect", token=manager)
        self.assertFalse(unticked["selected"])

        rework = await self.req("POST", f"/items/{last['id']}/reopen", {"reason": "补充验证"}, token=manager)
        self.assertEqual(rework["parent"]["status"], "doing")
        self.assertIsNone(rework["finished_at"])
        self.assertIsNone((await self.req("GET", path))["finished_at"])
        approved = await self.finish_step(last, worker, manager)
        approved_at = approved["events"][0]["at"]
        self.assertEqual(approved["events"][0]["kind"], "approved")
        self.assertNotEqual(approved_at, last["finished_at"])
        self.assertEqual(approved["finished_at"], approved_at)
        for step in parent["subitems"]:
            await self.req("POST", f"/items/{step['id']}/select", token=manager)
        release = await self.req("POST", f"/versions/{version}/release", {}, token=manager)
        progress = release["version"]["progress"]
        self.assertEqual((progress["finished"], progress["total"], progress["by_status"]), (4, 4, {"live": 4}))
        self.assertEqual(release["release"]["items"], [step["id"] for step in parent["subitems"]])
        live = await self.req("GET", path, token=manager)
        self.assertEqual((live["status"], live["steps"]), ("live", {"total": 3, "finished": 3}))
        shipped = next(step for step in live["subitems"] if step["id"] == last["id"])
        self.assertEqual(shipped["finished_at"], approved_at)
        self.assertEqual((live["started_at"], live["finished_at"]), (first["started_at"], approved_at))
        followed = [event["data"] for event in reversed(live["events"]) if event["kind"] == "followed"]
        self.assertEqual(followed, [
            {"from": "todo", "to": "doing"}, {"from": "doing", "to": "done"}, {"from": "done", "to": "doing"},
            {"from": "doing", "to": "done"}, {"from": "done", "to": "live"},
        ])

    async def test_release_waits_for_every_step(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        version = (await self.version(token=manager))["id"]
        flow = await self.pipeline(token=manager)
        parent = await self.item(version_id=version, pipeline=flow["id"], token=manager)
        first, *later = parent["subitems"]
        await self.finish_step(first, worker, manager)
        await self.req("POST", f"/items/{first['id']}/select", token=manager)
        # The first step is done and ticked, but the item itself is not: its open steps hold the release back.
        view = await self.req("GET", f"/versions/{version}", token=manager)
        self.assertEqual(view["release"]["unfinished"], [step["id"] for step in later])
        refused = await self.req("POST", f"/versions/{version}/release", {}, token=manager, status=409)
        self.assertIn("、".join(step["id"] for step in later), refused["detail"])
        for step in later:
            await self.finish_step(step, worker, manager)
            await self.req("POST", f"/items/{step['id']}/select", token=manager)
        await self.req("POST", f"/versions/{version}/release", {}, token=manager)
        self.assertEqual((await self.req("GET", f"/items/{parent['id']}", token=manager))["status"], "live")

    async def test_container_follows_remaining_steps_after_reopening(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        flow = await self.pipeline(token=manager)
        parent = await self.item(pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        first, second, third = parent["subitems"]
        await self.item(title="手动子项", parent_id=parent["id"], token=manager)
        await self.finish_step(first, worker, manager)
        paused = await self.req("POST", path + "/shelve", {"reason": "暂停制作"}, token=manager)
        self.assertEqual((paused["status"], paused["steps"]), ("shelved", {"total": 3, "finished": 1}))
        self.assertEqual([s["status"] for s in paused["subitems"]], ["done", "shelved", "shelved", "todo"])
        resumed = await self.req("POST", path + "/reopen", {}, token=manager)
        self.assertEqual(resumed["status"], "doing")
        self.assertEqual([e["data"] for e in resumed["events"] if e["kind"] == "reopened"], [{"from": "shelved"}])

        await self.finish_step(second, worker, manager)
        await self.req("POST", f"/items/{third['id']}/drop", {"reason": "取消接入"}, token=manager)
        done = await self.req("GET", path, token=manager)
        self.assertEqual((done["status"], done["steps"]), ("done", {"total": 2, "finished": 2}))
        await self.req("POST", path + "/drop", {"reason": "取消制作"}, token=manager)
        await self.req("POST", f"/items/{second['id']}/drop", {"reason": "取消建模"}, token=manager)
        self.assertEqual((await self.req("GET", path, token=manager))["status"], "dropped")
        restored = await self.req("POST", path + "/reopen", {}, token=manager)
        self.assertEqual(restored["status"], "done")
        await self.req("POST", f"/items/{first['id']}/drop", {"reason": "取消原画"}, token=manager)
        empty = await self.req("GET", path, token=manager)
        self.assertEqual((empty["status"], empty["steps"]), ("done", {"total": 0, "finished": 0}))

    async def test_setting_aside_and_reopening_container_with_mixed_steps(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        flow = await self.pipeline(token=manager, steps=[
            {"name": name, "after": []} for name in ("原画", "建模", "动作", "特效", "配音")
        ])
        for action, status in (("shelve", "shelved"), ("drop", "dropped")):
            with self.subTest(action=action):
                version = (await self.version(token=manager))["id"]
                parent = await self.item(pipeline=flow["id"], version_id=version, token=manager)
                path = f"/items/{parent['id']}"
                todo, doing, reviewing, done, separate = [f"/items/{s['id']}" for s in parent["subitems"]]
                await self.req("POST", doing + "/claim", {}, token=worker)
                await self.req("POST", reviewing + "/claim", {}, token=worker)
                await self.req("POST", reviewing + "/submit", {"summary": "动作完成"}, token=worker)
                await self.finish_step(parent["subitems"][3], worker, manager)
                selected = await self.req("POST", done + "/select", token=manager)
                own = await self.req("POST", separate + "/" + action, {"reason": "配音另行处理"}, token=manager)

                paused = await self.req("POST", path + "/" + action, {"reason": "改期制作"}, token=manager)
                self.assertEqual(paused["status"], status)
                self.assertEqual([s["status"] for s in paused["subitems"]], [status, status, status, "done", status])
                self.assertIsNone(paused["subitems"][1]["claim"])
                for step in (todo, doing, reviewing, separate):
                    await self.req("POST", step + "/claim", {}, token=worker, status=409)
                await self.req("POST", doing + "/progress", {"note": "继续建模"}, token=worker, status=409)
                await self.req("POST", doing + "/submit", {"summary": "建模完成"}, token=worker, status=409)
                for step in (todo, done):
                    refused = await self.req("POST", step + "/reopen", {"reason": "继续制作"}, token=manager, status=409)
                    self.assertIn(parent["id"], refused["detail"])

                # A later, unrelated event must not hide the event that paused this step.
                await self.req("POST", todo + "/comment", {"body": "等排期"}, token=worker)
                resumed = await self.req("POST", path + "/reopen", {"reason": "继续制作"}, token=manager)
                self.assertEqual(resumed["status"], "doing")
                self.assertEqual([s["status"] for s in resumed["subitems"]], ["todo", "todo", "todo", "done", status])
                self.assertTrue(resumed["subitems"][3]["selected"])
                for step in (todo, doing, reviewing):
                    detail = await self.req("GET", step, token=manager)
                    trail = [(e["kind"], e["body"], e["data"]) for e in detail["events"] if e["kind"] in (status, "reopened")]
                    self.assertEqual(trail, [
                        ("reopened", "", {"from": status, "with": parent["id"]}),
                        (status, "改期制作", {"with": parent["id"]}),
                    ])
                for step, original in ((done, selected), (separate, own)):
                    self.assertEqual((await self.req("GET", step, token=manager))["events"], original["events"])

    async def test_draft_steps_reopen_to_todo_and_only_latest_shelving_counts(self):
        _, manager = await self.member(role="manager")
        flow = await self.pipeline(token=manager)
        parent = await self.item(draft=True, pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        self.assertEqual([s["status"] for s in parent["subitems"]], ["draft"] * 3)
        paused = await self.req("POST", path + "/shelve", {"reason": "等待确认"}, token=manager)
        self.assertEqual([s["status"] for s in paused["subitems"]], ["shelved"] * 3)
        resumed = await self.req("POST", path + "/reopen", {}, token=manager)
        self.assertEqual(resumed["status"], "todo")
        self.assertEqual([s["status"] for s in resumed["subitems"]], ["todo"] * 3)

        first = f"/items/{parent['subitems'][0]['id']}"
        await self.req("POST", first + "/shelve", {"reason": "这一步单独延期"}, token=manager)
        await self.req("POST", path + "/shelve", {"reason": "等待排期"}, token=manager)
        resumed = await self.req("POST", path + "/reopen", {}, token=manager)
        self.assertEqual([s["status"] for s in resumed["subitems"]], ["shelved", "todo", "todo"])

    async def test_branching_after_dependencies(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        flow = await self.pipeline(
            token=manager, name=_unique("分支管线"),
            steps=[
                {"name": "设定", "after": []},
                {"name": "模型", "after": [1]},
                {"name": "特效", "after": [1]},
                {"name": "合入", "after": [3, 2, 2]},
            ],
        )
        self.assertEqual([s["after"] for s in flow["steps"]], [[], [1], [1], [2, 3]])
        parent = await self.item(token=manager)
        applied = await self.req("POST", f"/items/{parent['id']}/pipeline", {"pipeline": flow["name"]}, token=manager, status=201)
        s1, s2, s3, s4 = applied["items"]
        self.assertEqual(s1["depends_on_ids"], [])
        self.assertEqual(s2["depends_on_ids"], [s1["id"]])
        self.assertEqual(s3["depends_on_ids"], [s1["id"]])
        self.assertCountEqual(s4["depends_on_ids"], [s2["id"], s3["id"]])

        # Complete step 1: both step 2 and step 3 become claimable, step 4 still blocked.
        await self.req("POST", f"/items/{s1['id']}/claim", {}, token=worker)
        await self.req("POST", f"/items/{s1['id']}/submit", {"summary": "done"}, token=worker)
        await self.req("POST", f"/items/{s1['id']}/approve", {}, token=manager)
        await self.req("POST", f"/items/{s2['id']}/claim", {}, token=worker)
        await self.req("POST", f"/items/{s3['id']}/claim", {}, token=worker)
        await self.req("POST", f"/items/{s4['id']}/claim", {}, token=worker, status=409)

        # Finish only step 2: step 4 still waits for step 3.
        await self.req("POST", f"/items/{s2['id']}/submit", {"summary": "done"}, token=worker)
        await self.req("POST", f"/items/{s2['id']}/approve", {}, token=manager)
        still_waiting = await self.req("POST", f"/items/{s4['id']}/claim", {}, token=worker, status=409)
        self.assertIn(s3["id"], still_waiting["detail"])

        # Finish step 3: step 4 can now be claimed.
        await self.req("POST", f"/items/{s3['id']}/submit", {"summary": "done"}, token=worker)
        await self.req("POST", f"/items/{s3['id']}/approve", {}, token=manager)
        claimed = await self.req("POST", f"/items/{s4['id']}/claim", {}, token=worker)
        self.assertEqual(claimed["status"], "doing")

    async def test_apply_assignees_and_validation(self):
        _, manager = await self.member(role="manager")
        artist_id, _ = await self.member(name=_unique("美术小王"))
        coder_name = _unique("程序小李")
        coder_id, _ = await self.member(name=coder_name)
        flow = await self.pipeline(token=manager, name=_unique("指派测试"))
        parent = await self.item(token=manager)
        path = f"/items/{parent['id']}/pipeline"

        bad_person = await self.req(
            "POST", path, {"pipeline": flow["id"], "assignees": {"1": "不存在的成员"}}, token=manager, status=422,
        )
        self.assertIn(artist_id, bad_person["detail"])
        self.assertIn(coder_name, bad_person["detail"])

        for bad_step in ("0", "4", "abc"):
            with self.subTest(bad_step=bad_step):
                bad = await self.req(
                    "POST", path, {"pipeline": flow["id"], "assignees": {bad_step: artist_id}}, token=manager, status=422,
                )
                self.assertIn("原画", bad["detail"])
                self.assertIn("接入", bad["detail"])

        applied = await self.req(
            "POST", path, {"pipeline": flow["id"], "assignees": {"1": artist_id, "3": coder_name}},
            token=manager, status=201,
        )
        self.assertEqual([s["assignee"]["id"] if s["assignee"] else None for s in applied["items"]], [
            artist_id, None, coder_id,
        ])

    async def test_apply_as_member_permissions_and_drafts(self):
        _, manager = await self.member(role="manager")
        author_id, author = await self.member(name=_unique("发起人"))
        assignee_id, assignee = await self.member(name=_unique("负责人"))
        _, outsider = await self.member()
        flow = await self.pipeline(token=manager, name=_unique("成员套用"))

        own_item = await self.item(token=author)
        await self.req("POST", f"/items/{own_item['id']}/pipeline", {"pipeline": flow["id"]}, token=outsider, status=403)

        applied = await self.req(
            "POST", f"/items/{own_item['id']}/pipeline",
            {"pipeline": flow["id"], "assignees": {"1": author_id, "3": assignee_id}},
            token=author, status=201,
        )
        self.assertEqual([(s["status"], s["assignee"]["id"] if s["assignee"] else None) for s in applied["items"]], [
            ("todo", author_id), ("todo", None), ("draft", assignee_id),
        ])

        # Member who is the assignee (not creator) may also apply a pipeline.
        assigned_item = await self.item(assignee=assignee_id, token=manager)
        by_assignee = await self.req(
            "POST", f"/items/{assigned_item['id']}/pipeline",
            {"pipeline": flow["id"], "assignees": {"1": assignee_id, "2": author_id}},
            token=assignee, status=201,
        )
        self.assertEqual([s["status"] for s in by_assignee["items"]], ["todo", "draft", "todo"])

        # On a draft parent, every generated subitem is a draft regardless of assignee.
        draft_parent = await self.item(draft=True, token=author)
        draft_applied = await self.req(
            "POST", f"/items/{draft_parent['id']}/pipeline",
            {"pipeline": flow["id"], "assignees": {"1": author_id}},
            token=author, status=201,
        )
        self.assertEqual([s["status"] for s in draft_applied["items"]], ["draft", "draft", "draft"])

    async def test_detail_items_cells_finished_and_in_flight(self):
        _, manager = await self.member(role="manager")
        flow = await self.pipeline(token=manager, name=_unique("进度追踪"))
        pid = flow["id"]
        parent = await self.item(title="追踪项", token=manager)
        applied = await self.req("POST", f"/items/{parent['id']}/pipeline", {"pipeline": pid}, token=manager, status=201)
        step_ids = [s["id"] for s in applied["items"]]
        # A manual subitem without pipeline_step must not show up as a pipeline cell.
        await self.item(title="手动补充子项", parent_id=parent["id"], token=manager)

        view = await self.req("GET", f"/pipelines/{pid}", token=manager)
        self.assertEqual(view["in_flight"], 1)
        self.assertEqual(len(view["items"]), 1)
        row = view["items"][0]
        self.assertEqual(row["item"]["id"], parent["id"])
        self.assertEqual([(cell["id"], cell["step"]) for cell in row["cells"]], list(zip(step_ids, (1, 2, 3))))

        catalog_entry = next(entry for entry in await self.req("GET", "/pipelines", token=manager) if entry["id"] == pid)
        self.assertEqual(catalog_entry["in_flight"], 1)

        await self.req("POST", f"/items/{parent['id']}/drop", {"reason": "不再制作"}, token=manager)
        after_drop = await self.req("GET", f"/pipelines/{pid}", token=manager)
        self.assertEqual((after_drop["in_flight"], after_drop["items"]), (0, []))

        with_finished = await self.req("GET", f"/pipelines/{pid}?finished=true", token=manager)
        self.assertEqual(with_finished["in_flight"], 0)
        self.assertEqual([r["item"]["id"] for r in with_finished["items"]], [parent["id"]])
        self.assertEqual([c["step"] for c in with_finished["items"][0]["cells"]], [1, 2, 3])

        catalog_after = next(entry for entry in await self.req("GET", "/pipelines", token=manager) if entry["id"] == pid)
        self.assertEqual(catalog_after["in_flight"], 0)

    async def test_create_item_with_pipeline(self):
        _, manager = await self.member(role="manager")
        author_id, author = await self.member()
        other_id, other = await self.member()
        flow = await self.pipeline(token=manager, name=_unique("建单即套用"))

        made = await self.item(title="新功能模块", pipeline=flow["id"], token=manager)
        self.assertEqual(made["pipeline"], {"id": flow["id"], "name": flow["name"], "revision": 1})
        self.assertEqual([(sub["title"], sub["pipeline_step"], sub["status"]) for sub in made["subitems"]], [
            ("新功能模块 · 原画", 1, "todo"), ("新功能模块 · 建模", 2, "todo"), ("新功能模块 · 接入", 3, "todo"),
        ])
        self.assertEqual(made["events"][0]["kind"], "pipeline.applied")

        # A step carries what its parent asks for, so whoever reads the step needs no second lookup.
        asked = await self.item(
            title="带目标的功能", goal="把接口超时时间调到 135ms", inputs="配置表", pipeline=flow["id"], token=manager,
        )
        step = await self.req("GET", f"/items/{asked['subitems'][0]['id']}", token=manager)
        self.assertEqual(step["parent"], {
            "id": asked["id"], "title": "带目标的功能", "status": "todo", "goal": "把接口超时时间调到 135ms", "inputs": "配置表",
        })
        self.assertEqual((step["goal"], step["inputs"]), ("", ""))

        # A pipeline that does not exist leaves nothing behind: the item is not created either.
        title = _unique("不该留下")
        await self.req("POST", "/items", {"title": title, "pipeline": "P-999999"}, token=manager, status=404)
        self.assertEqual(await self.req("GET", f"/items?q={quote(title)}", token=manager), [])
        # No pipeline named, or an empty one, is an ordinary work item.
        plain = await self.item(title="普通工作项", pipeline="", token=manager)
        self.assertEqual((plain["pipeline"], plain["subitems"]), (None, []))

        # A member's item for somebody else is a draft, and so is every step until a manager confirms the parent.
        suggested = await self.item(title="建议的功能", assignee=other_id, pipeline=flow["name"], token=author)
        self.assertEqual(suggested["status"], "draft")
        self.assertEqual({sub["status"] for sub in suggested["subitems"]}, {"draft"})
        first = f"/items/{suggested['subitems'][0]['id']}"
        await self.req("POST", first + "/confirm", token=manager)
        started = await self.req("POST", first + "/claim", {}, token=other)
        self.assertEqual(started["parent"]["status"], "draft")
        await self.req("POST", first + "/unclaim", {}, token=other)
        confirmed = await self.req("POST", f"/items/{suggested['id']}/confirm", token=manager)
        self.assertEqual(confirmed["status"], "todo")
        self.assertEqual([sub["status"] for sub in confirmed["subitems"]], ["todo", "todo", "todo"])

        async with self.mcp(author) as client:
            created = await self.call(client, "create_task", title="Agent 建的功能", pipeline=flow["id"], assignee=author_id)
            self.assertEqual(created["task"]["pipeline"]["id"], flow["id"])
            self.assertEqual(len(created["task"]["subitems"]), 3)
            self.assertIn("3 个子项", created["next"])
            self.assertNotIn("草案", created["next"])
            for fields, drafts in (({"pipeline_assignees": {"2": other_id}}, 1), ({"draft": True}, 3)):
                created = await self.call(client, "create_task", title="分步交付", pipeline=flow["id"], **fields)
                self.assertIn("3 个子项", created["next"])
                self.assertIn(f"{drafts} 个为草案", created["next"])
                self.assertIn("管理者", created["next"])
            await self.tool_refused(client, "create_task", "没有管线", title="找不到管线", pipeline="不存在的管线")

    async def test_container_version_moves_steps_and_clears_release_ticks(self):
        _, manager = await self.member(role="manager")
        _, worker = await self.member()
        a, b, c = [(await self.version(token=manager, label=label))["id"] for label in ("A", "B", "C")]
        flow = await self.pipeline(token=manager)
        parent = await self.item(version_id=a, pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        first, second, third = parent["subitems"]
        await self.finish_step(first, worker, manager)
        await self.req("POST", f"/items/{first['id']}/select", token=manager)
        await self.req("PATCH", f"/items/{third['id']}", {"version_id": c}, token=manager)

        same = await self.req("PATCH", path, {"version_id": a}, token=manager)
        self.assertTrue(same["subitems"][0]["selected"])
        moved = await self.req("PATCH", path, {"version_id": b}, token=manager)
        self.assertEqual([s["version"]["id"] for s in moved["subitems"]], [b, b, c])
        self.assertFalse(moved["subitems"][0]["selected"])

        # Ship only the first step: the open step leaves B first, since unfinished work holds a release back.
        # The shipped step's version and release tick then stay with that release.
        await self.req("POST", f"/items/{first['id']}/select", token=manager)
        await self.req("POST", f"/versions/{b}/release", {}, token=manager, status=409)
        await self.req("PATCH", f"/items/{second['id']}", {"version_id": None}, token=manager)
        await self.req("POST", f"/versions/{b}/release", {}, token=manager)
        unscheduled = await self.req("PATCH", path, {"version_id": None}, token=manager)
        live, waiting, separate = unscheduled["subitems"]
        self.assertEqual((live["status"], live["version"]["id"], live["selected"]), ("live", b, True))
        self.assertIsNone(waiting["version"])
        self.assertEqual(separate["version"]["id"], c)
        scheduled = await self.req("PATCH", path, {"version_id": a}, token=manager)
        self.assertEqual([s["version"]["id"] for s in scheduled["subitems"]], [b, a, c])

        for step, moves in ((first, [(a, b)]), (second, [(a, b), (None, a)]), (third, [])):
            detail = await self.req("GET", f"/items/{step['id']}", token=manager)
            edits = [e["data"] for e in reversed(detail["events"]) if e["kind"] == "edited" and "with" in e["data"]]
            self.assertEqual(edits, [
                {"fields": {"version_id": [old, new]}, "with": parent["id"]} for old, new in moves
            ])

    async def test_container_rename_keeps_step_names_and_manual_titles(self):
        _, manager = await self.member(role="manager")
        step_name = "原画 · 三视图"
        flow = await self.pipeline(token=manager, steps=[{"name": step_name}, {"name": "建模"}])
        parent = await self.item(title="模块A · 初版", pipeline=flow["id"], token=manager)
        path = f"/items/{parent['id']}"
        first, second = parent["subitems"]
        await self.req("PATCH", f"/items/{second['id']}", {"title": "独立的模型任务"}, token=manager)
        manual = await self.item(parent_id=parent["id"], title="模块A · 初版 · 手动子项", token=manager)

        version = (await self.version(token=manager))["id"]
        renamed = await self.req("PATCH", path, {"title": "新功能模块", "version_id": version}, token=manager)
        self.assertEqual([s["title"] for s in renamed["subitems"]], [
            f"新功能模块 · {step_name}", "独立的模型任务", manual["title"],
        ])
        long_title = "甲" * 200
        shortened = await self.req("PATCH", path, {"title": long_title}, token=manager)
        title = shortened["subitems"][0]["title"]
        self.assertLessEqual(len(title), 200)
        self.assertTrue(title.startswith("甲"))
        self.assertTrue(title.endswith(f"… · {step_name}"), title)
        title_edit = {"fields": {"title": True}, "with": parent["id"]}
        move = {"fields": {"version_id": [None, version]}, "with": parent["id"]}
        for step, expected in ((first, [move, title_edit, title_edit]), (second, [move]), (manual, [])):
            detail = await self.req("GET", f"/items/{step['id']}", token=manager)
            edits = [e["data"] for e in detail["events"] if e["kind"] == "edited" and "with" in e["data"]]
            self.assertCountEqual(edits, expected)

    async def test_pipeline_step_cannot_change_parent(self):
        _, manager = await self.member(role="manager")
        flow = await self.pipeline(token=manager)
        parent = await self.item(pipeline=flow["id"], token=manager)
        other = await self.item(token=manager)
        path = f"/items/{parent['subitems'][0]['id']}"
        for target in (other["id"], None):
            refused = await self.req("PATCH", path, {"parent_id": target}, token=manager, status=409)
            self.assertIn(parent["id"], refused["detail"])
        same = await self.req("PATCH", path, {"parent_id": parent["id"]}, token=manager)
        self.assertEqual(same["parent_id"], parent["id"])
        self.assertNotIn("edited", [e["kind"] for e in same["events"]])

    async def test_executor_schedules_an_assigned_pipeline_step(self):
        _, manager = await self.member(role="manager")
        member, worker = await self.member()
        _, other = await self.member()
        version = await self.version(token=manager, planned_on="2026-12-01")
        flow = await self.pipeline(token=manager)
        parent = await self.item(
            pipeline=flow["id"], pipeline_assignees={"1": member}, starts_on="2026-12-02",
            version_id=version["id"], token=manager,
        )
        self.assertEqual(parent["starts_on"], "2026-12-02")
        self.assertEqual([step["starts_on"] for step in parent["subitems"]], [None, None, None])

        step = parent["subitems"][0]
        path = f"/items/{step['id']}"
        schedule = {"starts_on": "2026-12-03"}
        await self.req("PATCH", path, schedule, token=other, status=403)
        await self.req("PATCH", path, {**schedule, "title": step["title"]}, token=worker, status=403)
        scheduled = await self.req("PATCH", path, schedule, token=worker)
        self.assertEqual((scheduled["status"], scheduled["starts_on"]), ("todo", "2026-12-03"))
        self.assertEqual(scheduled["events"][0]["data"], {"fields": {"starts_on": [None, "2026-12-03"]}})
        same = await self.req("PATCH", path, schedule, token=worker)
        self.assertEqual(same["events"], scheduled["events"])

        claimed = await self.req("POST", path + "/claim", {}, token=worker)
        self.assertEqual(claimed["starts_on"], "2026-12-03")
        cleared = await self.req("PATCH", path, {"starts_on": None}, token=worker)
        self.assertEqual((cleared["status"], cleared["starts_on"]), ("doing", None))
        self.assertEqual(cleared["events"][0]["data"], {"fields": {"starts_on": ["2026-12-03", None]}})
        await self.req("POST", path + "/submit", {"summary": "完成原画"}, token=worker)
        await self.req("PATCH", path, schedule, token=worker, status=403)
        await self.req("POST", path + "/approve", {}, token=manager)
        await self.req("POST", path + "/select", token=manager)
        for later in parent["subitems"][1:]:  # Not done yet, so not in this release.
            await self.req("PATCH", f"/items/{later['id']}", {"version_id": None}, token=manager)
        await self.req("POST", f"/versions/{version['id']}/release", {}, token=manager)
        await self.req("PATCH", path, schedule, token=manager, status=409)

    async def test_pipeline_notes_and_subitem_trail(self):
        _, manager = await self.member(role="manager")
        made = await self.item(title="带说明的工作项", pipeline_notes="只走前两步", token=manager)
        self.assertEqual((made["pipeline"], made["pipeline_notes"]), (None, "只走前两步"))
        edited = await self.req("PATCH", f"/items/{made['id']}", {"pipeline_notes": "三步都走"}, token=manager)
        self.assertEqual(edited["pipeline_notes"], "三步都走")
        self.assertEqual(edited["events"][0]["data"], {"fields": {"pipeline_notes": True}})

        child = await self.item(title="手动加的子项", parent_id=made["id"], token=manager)
        self.assertEqual(child["events"][0]["data"], {"parent": made["id"]})
        proposed = await self.req(
            "POST", f"/items/{made['id']}/breakdown",
            {"items": [{"title": "拆出来的子项", "pipeline_notes": "参考旧流程", "starts_on": "2026-12-03"}]},
            token=manager, status=201,
        )
        draft = await self.req("GET", f"/items/{proposed['drafts'][0]['id']}", token=manager)
        self.assertEqual(draft["pipeline_notes"], "参考旧流程")
        self.assertEqual((draft["status"], draft["starts_on"]), ("draft", "2026-12-03"))

    async def test_find_tasks_lists_claimable_steps_by_default(self):
        _, manager = await self.member(role="manager")
        owner, worker = await self.member()
        flow = await self.pipeline(token=manager)
        parent = await self.item(
            pipeline=flow["id"], assignee=owner, pipeline_assignees={"1": owner}, token=manager,
        )
        first = parent["subitems"][0]["id"]
        async with self.mcp(worker) as client:
            default = await self.call(client, "find_tasks")
            self.assertEqual([task["id"] for task in default["tasks"]], [first])
            explicit = await self.call(client, "find_tasks", status=["todo"])
            self.assertEqual([(task["id"], task["steps"]) for task in explicit["tasks"]], [
                (parent["id"], {"total": 3, "finished": 0}), (first, None),
            ])

    async def test_mcp_archived_pipeline_lookup_and_restore(self):
        _, manager = await self.member(role="manager")
        flow = await self.pipeline(token=manager)
        pid, name = flow["id"], flow["name"]

        async with self.mcp(manager) as client:
            await self.call(client, "save_pipeline", pipeline=pid, active=False)
            current = await self.call(client, "get_pipeline")
            self.assertNotIn(pid, [row["id"] for row in current["pipelines"]])
            catalog = await self.call(client, "get_pipeline", archived=True)
            self.assertIn((pid, False), [(row["id"], row["active"]) for row in catalog["pipelines"]])
            for reference in (pid, name):
                detail = await self.call(client, "get_pipeline", pipeline=reference)
                self.assertEqual((detail["id"], detail["active"]), (pid, False))
                restored = await self.call(client, "save_pipeline", pipeline=reference, active=True)
                self.assertEqual((restored["id"], restored["active"]), (pid, True))
                await self.call(client, "save_pipeline", pipeline=pid, active=False)

            restores = await asyncio.gather(*(
                self.call(client, "save_pipeline", pipeline=name, active=True) for _ in range(2)
            ))
            self.assertEqual([(row["id"], row["active"]) for row in restores], [(pid, True), (pid, True)])
            await self.call(client, "save_pipeline", pipeline=pid, active=False)
            replacement = await self.pipeline(token=manager, name=name)
            detail = await self.call(client, "get_pipeline", pipeline=name)
            self.assertEqual((detail["id"], detail["active"]), (replacement["id"], True))
            saved = await self.call(client, "save_pipeline", pipeline=name, active=True)
            self.assertEqual(saved["id"], replacement["id"])
            await self.call(client, "save_pipeline", pipeline=replacement["id"], active=False)
            await self.tool_refused(client, "save_pipeline", f"{pid}、{replacement['id']}", pipeline=name, active=True)

    async def test_mcp_pipeline_tools(self):
        _, manager = await self.member(role="manager")
        author_id, worker = await self.member(name=_unique("执行同学"))
        other_id, _ = await self.member(name=_unique("协作同学"))
        name = _unique("MCP管线")

        async with self.mcp(manager) as client:
            listing = await client.list_tools()
            health = next(tool for tool in listing.tools if tool.name == "get_pipeline_health")
            days = health.input_schema["properties"]["days"]
            self.assertEqual((days["minimum"], days["maximum"]), (0, 3650))
            for outside in (-1, 3651):
                await self.tool_refused(client, "get_pipeline_health", "days 填 0 到 3650", pipeline=name, days=outside)
            tool_names = [tool.name for tool in listing.tools]
            self.assertTrue({"get_pipeline", "save_pipeline", "apply_pipeline"}.issubset(tool_names))

            created = await self.call(
                client, "save_pipeline", name=name, kind="系统", description="MCP 测试管线",
                steps=[{"name": "设计", "kind": "策划"}, {"name": "实现", "kind": "程序"}],
            )
            pid = created["id"]
            self.assertEqual((created["revision"], len(created["steps"])), (1, 2))

            changed = await self.call(
                client, "save_pipeline", pipeline=pid,
                steps=[{"name": "设计", "kind": "策划"}, {"name": "实现", "kind": "程序"}, {"name": "验收", "kind": "测试"}],
            )
            self.assertEqual((changed["revision"], len(changed["steps"])), (2, 3))

            catalog = await self.call(client, "get_pipeline")
            self.assertIn(pid, [p["id"] for p in catalog["pipelines"]])
            one = await self.call(client, "get_pipeline", pipeline=name)
            self.assertEqual((one["id"], one["revision"]), (pid, 2))

            parent = await self.item(title="MCP工作项", token=manager)
            applied = await self.call(client, "apply_pipeline", task=parent["id"], pipeline=pid)
            self.assertEqual(len(applied["items"]), 3)
            self.assertIn("3", applied["next"])
            self.assertNotIn("草案", applied["next"])

        async with self.mcp(worker) as client:
            await self.tool_refused(client, "save_pipeline", "管理者", name=_unique("禁止"), steps=[{"name": "步"}])

            member_parent = await self.item(title="成员工作项", token=worker)
            applied_with_draft = await self.call(
                client, "apply_pipeline", task=member_parent["id"], pipeline=pid,
                assignees={"1": author_id, "2": other_id},
            )
            self.assertEqual([s["status"] for s in applied_with_draft["items"]], ["todo", "draft", "todo"])
            self.assertIn("草案", applied_with_draft["next"])
            self.assertIn("确认", applied_with_draft["next"])

    async def test_default_pipeline_uniqueness_ordering_and_archiving(self):
        manager_id, manager = await self.member(role="manager")
        first = await self.pipeline(token=manager, name=_unique("专职管线"))
        self.assertFalse(first["is_default"])

        second = await self.pipeline(token=manager, name=_unique("通用默认"), is_default=True)
        self.assertTrue(second["is_default"])
        self.assertEqual(second["revision"], 1)

        # Default pipeline sorts first ahead of lower-numbered pipelines.
        listing = await self.req("GET", "/pipelines", token=manager)
        self.assertEqual(listing[0]["id"], second["id"])
        self.assertTrue(listing[0]["is_default"])
        self.assertEqual(sum(1 for row in listing if row["is_default"]), 1)

        # Switching default to `first` clears `second` without bumping revision.
        promoted = await self.req("PATCH", f"/pipelines/{first['id']}", {"is_default": True}, token=manager)
        self.assertTrue(promoted["is_default"])
        self.assertEqual(promoted["revision"], 1)
        demoted = await self.req("GET", f"/pipelines/{second['id']}", token=manager)
        self.assertFalse(demoted["is_default"])
        listing_after = await self.req("GET", "/pipelines", token=manager)
        self.assertEqual(listing_after[0]["id"], first["id"])
        self.assertEqual(sum(1 for row in listing_after if row["is_default"]), 1)

        # Archiving the default pipeline automatically clears is_default.
        archived = await self.req("PATCH", f"/pipelines/{first['id']}", {"active": False}, token=manager)
        self.assertEqual((archived["active"], archived["is_default"]), (False, False))

        # Cannot set an archived pipeline as default.
        refused = await self.req("PATCH", f"/pipelines/{first['id']}", {"is_default": True}, token=manager, status=422)
        self.assertIn("已归档", refused["detail"])
        refused_both = await self.req(
            "PATCH", f"/pipelines/{second['id']}", {"active": False, "is_default": True}, token=manager, status=422,
        )
        self.assertIn("已归档", refused_both["detail"])

        # Restoring and setting default in the same request works via MCP as well.
        async with self.mcp(manager) as client:
            restored = await self.call(client, "save_pipeline", pipeline=first["id"], active=True, is_default=True)
            self.assertEqual((restored["active"], restored["is_default"], restored["revision"]), (True, True, 1))
            mcp_list = await self.call(client, "get_pipeline")
            self.assertEqual(mcp_list["pipelines"][0]["id"], first["id"])
            cleared = await self.call(client, "save_pipeline", pipeline=first["id"], is_default=False)
            self.assertFalse(cleared["is_default"])
            # Repeating is_default=False is a no-op.
            events_before = await self.req("GET", f"/events?actor={manager_id}")
            await self.call(client, "save_pipeline", pipeline=first["id"], is_default=False)
            events_after = await self.req("GET", f"/events?actor={manager_id}")
            self.assertEqual(len(events_after), len(events_before))
