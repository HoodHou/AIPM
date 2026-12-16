"""Exercise lesson handoffs and pipeline health through REST and real MCP sessions."""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation
from sqlalchemy import text

from hub.app import create_app
from hub.db import database_engine
from tests.support import temporary_database


class LearningTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(temporary_database())
        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        for name in ("spine-export", "贴图检查"):
            skill = Path(directory, name)
            skill.mkdir()
            (skill / "SKILL.md").write_text("---\ndescription: 导出时使用\n---\n核对纹理尺寸。\n", encoding="utf-8")

    async def asyncSetUp(self):
        self.operator = "operator-" + uuid4().hex
        self.token = "test-" + uuid4().hex
        with patch.dict(os.environ, {"AIPM_TOKEN": self.token, "AIPM_ACTOR": self.operator}):
            self.app = create_app()
        self.http = await self.enterAsyncContext(self.http_client(self.token))

    def http_client(self, token):
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {token}"},
        )

    @asynccontextmanager
    async def mcp(self, token):
        async with self.app.router.lifespan_context(self.app), self.http_client(token) as http:
            transport = streamable_http_client("http://127.0.0.1:18765/mcp", http_client=http)
            async with Client(transport, client_info=Implementation(name="codex", version="0.171")) as client:
                yield client

    async def call(self, client, name, **args):
        result = await client.call_tool(name, args)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def req(self, method, path, data=None, *, token=None, status=200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        response = await self.http.request(method, "/api/v1" + path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, f"{method} {path}: {response.text}")
        return response.json()

    async def member(self, name, role="member"):
        person = "user-" + uuid4().hex
        await self.req("POST", "/members", {"id": person, "name": name, "role": role}, status=201)
        issued = await self.req("POST", f"/members/{person}/tokens", {}, status=201)
        return person, issued["token"]

    async def reviewer(self):
        """Another manager, to review what the operator delivered itself."""
        if not getattr(self, "_reviewer", None):
            self._reviewer = (await self.member("审核人", role="manager"))[1]
        return self._reviewer

    async def item(self, **fields):
        return await self.req("POST", "/items", {"title": "动作资源", **fields}, status=201)

    async def flow(self, *steps):
        created = await self.req("POST", "/pipelines", {
            "name": "角色制作-" + uuid4().hex[:8], "steps": list(steps),
        }, status=201)
        return created["id"]

    async def add(self, item, lessons, *, token=None, status=201):
        return await self.req("POST", f"/items/{item}/lessons", {"lessons": lessons}, token=token, status=status)

    async def decide(self, lesson, status, *, token=None):
        return await self.req("PATCH", f"/lessons/{lesson['id']}", {"status": status}, token=token)

    async def test_lesson_permissions_validation_and_capacity(self):
        assignee, worker = await self.member("小林")
        _, other = await self.member("小周")
        draft = await self.item(assignee=assignee, draft=True)
        error = await self.add(draft["id"], ["核对尺寸"], token=worker, status=409)
        self.assertEqual(error["detail"], f"{draft['id']} 当前是「草案」，开工以后再记经验")

        item = await self.item(assignee=assignee)
        task = item["id"]
        error = await self.add(task, ["核对尺寸"], token=other, status=403)
        self.assertEqual(error["detail"], "经验由执行者本人或管理者来记")
        for entries, message in (
            (["", " \t\n"], "写一条经验：下次做这一步的人该知道什么"),
            (["字" * 501], "经验每条最长 500 个字"),
            ([str(i) for i in range(11)], "一次最多留 10 条经验"),
        ):
            with self.subTest(message=message):
                self.assertEqual((await self.add(task, entries, status=422))["detail"], message)

        recorded = await self.add(task, [" 核对\n   尺寸 ", "", "核对 尺寸"], token=worker)
        self.assertEqual(len(recorded["lessons"]), 1)
        lesson = recorded["lessons"][0]
        self.assertEqual(lesson, {
            "id": lesson["id"], "body": "核对 尺寸", "status": "open", "status_label": "待处理",
            "item": {"id": task, "title": item["title"]}, "pipeline_id": None, "step": "",
            "by": {"id": assignee, "name": "小林"}, "via": "web", "agent": "", "at": lesson["at"],
            "decided_by": None, "decided_at": None,
        })
        self.assertIsNotNone(datetime.fromisoformat(lesson["at"]).tzinfo)
        event = recorded["events"][0]
        self.assertEqual((event["kind"], event["item_id"], event["body"], event["data"]),
                         ("lesson.added", task, lesson["body"], {"lesson": lesson["id"]}))
        self.assertEqual((recorded["step_name"], recorded["step_lessons"]), ("", []))
        await self.decide(lesson, "dismissed")
        repeated = await self.add(task, ["核对 尺寸"], token=worker)
        self.assertEqual([e["kind"] for e in repeated["events"]].count("lesson.added"), 1)
        self.assertEqual(len(repeated["lessons"]), 1)

        for start in (1, 11, 21):
            entries = [f"检查 {i}" for i in range(start, min(start + 10, 30))]
            filled = await self.add(task, entries)
        self.assertEqual(len(filled["lessons"]), 30)
        self.assertEqual((await self.add(task, ["检查 1"]))["lessons"], filled["lessons"])
        error = await self.add(task, ["新增的检查"], status=409)
        self.assertEqual(error["detail"], f"{task} 已经记了 30 条经验，不再增加")
        self.assertEqual((await self.req("GET", f"/items/{task}"))["lessons"], filled["lessons"])

    async def test_status_decisions_and_audit(self):
        worker_id, worker = await self.member("小周")
        manager_id, manager = await self.member("负责人", role="manager")
        version = await self.req("POST", "/versions", {"label": "接入测试", "kind": "test"}, status=201)
        task = (await self.item(assignee=worker_id, version_id=version["version"]["id"]))["id"]
        lesson = (await self.add(task, ["先锁定导出版本"], token=worker))["lessons"][0]
        path = f"/lessons/{lesson['id']}"
        denied = await self.req("PATCH", path, {"status": "adopted"}, token=worker, status=403)
        self.assertEqual(denied["detail"], "采纳经验由管理者来做")
        for missing in (999999999, 0, 2 ** 63):
            unknown = await self.req("PATCH", f"/lessons/{missing}", {"status": "adopted"}, token=manager, status=404)
            self.assertEqual(unknown["detail"], "没有这条经验")
        invalid = await self.req("PATCH", path, {"status": "done"}, token=manager, status=422)
        self.assertEqual(invalid["detail"], "状态只能是 open、adopted、dismissed")
        self.assertEqual(await self.decide(lesson, "open", token=manager), lesson)
        for state, label in (("adopted", "已采纳"), ("dismissed", "未采纳"), ("open", "待处理")):
            decided = await self.decide(lesson, state, token=manager)
            self.assertEqual((decided["status"], decided["status_label"]), (state, label))
            self.assertEqual(decided["decided_by"], {"id": manager_id, "name": "负责人"})
            self.assertIsNotNone(datetime.fromisoformat(decided["decided_at"]).tzinfo)
            self.assertEqual(await self.decide(lesson, state), decided)
        detail = await self.req("GET", f"/items/{task}")
        self.assertEqual(detail["lessons"], [decided])
        events = [e for e in reversed(detail["events"]) if e["kind"].startswith("lesson.")]
        self.assertEqual([e["kind"] for e in events],
                         ["lesson.added", "lesson.adopted", "lesson.dismissed", "lesson.reopened"])
        for event in events:
            self.assertEqual((event["body"], event["data"], event["version_id"]),
                             (lesson["body"], {"lesson": lesson["id"]}, version["version"]["id"]))

    async def test_progress_and_delivery_are_atomic_with_lessons(self):
        member, worker = await self.member("执行者")
        task = (await self.item(assignee=member))["id"]
        path = f"/items/{task}"
        only = await self.req("POST", path + "/progress", {"lessons": ["先确认帧率"]}, token=worker)
        self.assertEqual((only["status"], [e["kind"] for e in only["events"]]), ("todo", ["lesson.added", "created"]))
        await self.req("POST", path + "/submit", {"summary": "已完成", "lessons": ["不应留下"]}, token=worker, status=409)
        claimed = await self.req("POST", path + "/claim", {}, token=worker)
        for action, fields in (("submit", {"summary": "已完成", "revisions": ["r12"]}), ("progress", {"blocker": "缺贴图"})):
            await self.req("POST", path + "/" + action, {**fields, "lessons": ["字" * 501]}, token=worker, status=422)
            after = await self.req("GET", path)
            for key in ("status", "blocker", "claim", "revisions", "events", "lessons"):
                self.assertEqual(after[key], claimed[key])
        reported = await self.req("POST", path + "/progress", {"note": "已导出", "lessons": ["先检查骨骼"]}, token=worker)
        self.assertEqual({e["kind"] for e in reported["events"][:2]}, {"progress", "lesson.added"})
        delivered = await self.req("POST", path + "/submit", {
            "summary": "已回归", "lessons": ["先确认帧率", "记录导出版本"],
        }, token=worker)
        self.assertEqual(delivered["status"], "reviewing")
        self.assertEqual([l["body"] for l in delivered["lessons"]], ["先确认帧率", "先检查骨骼", "记录导出版本"])
        self.assertEqual(delivered, await self.req("GET", path))

    async def test_step_lessons_follow_the_name_into_the_next_mcp_session(self):
        _, worker = await self.member("动画师")
        step = {"name": "Spine 动画", "after": []}
        other = {"name": "接入", "after": []}
        flow = await self.flow(step, other)
        previous = await self.item(title="龙" * 200, pipeline=flow)
        old = previous["subitems"][0]["id"]
        bodies = [f"导出检查 {i}" for i in range(10)]
        lessons = (await self.add(old, bodies))["lessons"]
        self.assertEqual((lessons[0]["pipeline_id"], lessons[0]["step"]), (flow, step["name"]))
        await self.decide(lessons[2], "adopted")
        await self.decide(lessons[0], "adopted")
        await self.decide(lessons[9], "dismissed")
        await self.add(previous["subitems"][1]["id"], ["其他步骤的经验"])
        await self.add(previous["id"], ["整条管线的经验"])
        await self.req("PATCH", f"/pipelines/{flow}", {"steps": [other, step]})
        next_item = await self.item(title="水龙 · 试作", pipeline=flow)
        self.assertEqual((next_item["step_name"], next_item["step_lessons"]), ("", []))
        task = next_item["subitems"][1]["id"]
        await self.add(task, ["本项自己留的经验"])
        expected = [bodies[i] for i in (0, 2, 8, 7, 6, 5, 4)]

        async with self.mcp(worker) as client:
            got = await self.call(client, "get_task", task=task)
            self.assertEqual([row["body"] for row in got["step_lessons"]], expected)
            self.assertEqual(got["step_name"], step["name"])
            self.assertEqual([row["body"] for row in got["lessons"]], ["本项自己留的经验"])
            claimed = await self.call(client, "claim_task", task=task)
            self.assertEqual(claimed["task"]["step_lessons"], got["step_lessons"])
            self.assertIn("task.step_lessons 是这一步以前留下的经验，动手前先看。", claimed["next"])
            updated = await self.call(client, "update_task", task=task, lessons=["留意 Spine 的版本"])
            self.assertEqual(updated["events"][0]["kind"], "lesson.added")
            await self.call(client, "submit_task", task=task, summary="已导出", lessons=["补齐源文件"])
            delivered = await self.call(client, "get_task", task=task)
            for view in (updated, delivered):
                self.assertEqual((view["step_name"], view["step_lessons"]), (step["name"], got["step_lessons"]))
            self.assertEqual([(row["body"], row["via"], row["agent"]) for row in delivered["lessons"][1:]],
                             [("留意 Spine 的版本", "mcp", "codex/0.171"), ("补齐源文件", "mcp", "codex/0.171")])

    async def test_health_by_revision_keeps_period_totals_and_uses_saved_steps(self):
        _, reader = await self.member("制作人")
        flow = await self.flow({"name": "草图", "skills": ["线稿规范"]})
        finished = await self.item(pipeline=flow)
        outside_period = await self.item(pipeline=flow)
        step = finished["subitems"][0]["id"]
        await self.req("POST", f"/items/{step}/claim", {})
        await self.req("POST", f"/items/{step}/submit", {"summary": "画完草图"})
        await self.req("POST", f"/items/{step}/approve", {}, token=await self.reviewer())
        await self.req("PATCH", f"/pipelines/{flow}", {"steps": [{"name": "成图"}]})
        await self.item(pipeline=flow)
        unknown = await self.item(pipeline=flow)
        with database_engine().begin() as conn:
            conn.execute(text("UPDATE work_items SET created_at = now() - interval '20 days' WHERE id = :id"),
                         {"id": outside_period["id"]})
            conn.execute(text("UPDATE work_items SET pipeline_revision = NULL WHERE id = :id OR parent_id = :id"),
                         {"id": unknown["id"]})

        revisions = [
            {"revision": 2, "items": 1, "finished": 0},
            {"revision": 1, "items": 1, "finished": 1},
            {"revision": None, "items": 1, "finished": 0},
        ]
        path = f"/pipelines/{flow}/health?days=7"
        combined = await self.req("GET", path, token=reader)
        self.assertIsNone(combined["revision"])
        self.assertEqual(combined["revisions"], revisions)
        self.assertEqual(combined["items"], {"finished": 1, "in_flight": 2})
        self.assertEqual([(s["name"], s["number"]) for s in combined["steps"]], [("成图", 1), ("草图", None)])
        older = await self.req("GET", path + "&revision=1", token=reader)
        self.assertEqual((older["revision"], older["revisions"]), (1, revisions))
        self.assertEqual(older["items"], {"finished": 1, "in_flight": 0})
        self.assertEqual([(s["name"], s["number"], s["finished"]) for s in older["steps"]], [("草图", 1, 1)])
        self.assertEqual(older["steps"][0]["skills"], [{"name": "线稿规范", "listed": True, "reads": 0}])
        async with self.mcp(reader) as client:
            self.assertEqual(await self.call(client, "get_pipeline_health", pipeline=flow, days=7), combined)
            self.assertEqual(await self.call(client, "get_pipeline_health", pipeline=flow, days=7, revision=1), older)

        unlimited = await self.req("GET", f"/pipelines/{flow}/health?days=0&revision=1")
        self.assertEqual(unlimited["items"], {"finished": 1, "in_flight": 1})
        self.assertEqual(unlimited["revisions"], [revisions[0], {"revision": 1, "items": 2, "finished": 1}, revisions[2]])

    async def test_health_follows_work_and_keeps_dismissed_lessons_for_managers(self):
        _, worker = await self.member("制作人")
        _, manager = await self.member("负责人", role="manager")
        art = {"name": "原画", "skills": ["spine-export", "线稿规范"]}
        model = {"name": "建模", "skills": ["模型规范"]}
        integration = {"name": "接入"}
        flow = await self.flow(art, model, integration)
        one = await self.item(title="角色甲", pipeline=flow)
        two = await self.item(title="角色乙", pipeline=flow)
        draw, build, last = [item["id"] for item in one["subitems"]]
        second_draw = two["subitems"][0]["id"]
        await self.req("PATCH", f"/pipelines/{flow}", {"steps": [art, integration, {"name": "优化"}]})
        step_lessons = (await self.add(draw, ["先查规范", "补充材质", "旧版参数", "补一张正面图"]))["lessons"]
        await self.decide(step_lessons[1], "adopted")
        await self.decide(step_lessons[2], "dismissed")
        global_lessons = (await self.add(one["id"], ["先开评审会", "取消中间评审"]))["lessons"]
        await self.decide(global_lessons[1], "dismissed")

        async with self.mcp(manager) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertTrue(tools["get_pipeline_health"].annotations.read_only_hint)
            claimed = await self.call(client, "claim_task", task=draw)
            self.assertEqual(claimed["task"]["claim"]["agent"], "codex/0.171")
            await self.call(client, "load_skill", skill="spine-export", task=draw)
            await self.call(client, "load_skill", skill="spine-export", task=draw)
            await self.call(client, "load_skill", skill="贴图检查", task=draw)
            await self.call(client, "load_skill", skill="贴图检查", task=second_draw)
            for reason in ("缺参考", "缺草稿", "缺三视图", "缺贴图"):
                await self.call(client, "update_task", task=draw, blocker=reason)
            await self.call(client, "submit_task", task=draw, summary="初版")
            await self.req("POST", f"/items/{draw}/reject", {"reason": "请补齐贴图"})
            await self.req("POST", f"/items/{draw}/claim", {}, token=manager)
            await self.req("POST", f"/items/{draw}/submit", {"summary": "已补齐"}, token=manager)
            await self.req("POST", f"/items/{draw}/approve", {})
            for attempt in range(2):
                if attempt:
                    await self.req("POST", f"/items/{build}/reopen", {"reason": "修正比例"})
                await self.req("POST", f"/items/{build}/claim", {}, token=worker)
                await self.req("POST", f"/items/{build}/submit", {"summary": "已建模"}, token=worker)
                await self.req("POST", f"/items/{build}/approve", {})
            await self.req("POST", f"/items/{last}/claim", {}, token=worker)
            await self.req("POST", f"/items/{last}/progress", {"blocker": "已取消"}, token=worker)
            await self.req("POST", f"/items/{last}/drop", {"reason": "本次取消接入"})
            report_path = f"/pipelines/{flow}/health"
            report = await self.req("GET", report_path, token=worker)
            self.assertEqual(await self.call(client, "get_pipeline_health", pipeline=flow), report)

        self.assertEqual(report["days"], 90)
        self.assertEqual(report["items"], {"finished": 1, "in_flight": 1})
        self.assertIsInstance(report["lead_seconds"], int)
        detail = await self.req("GET", f"/pipelines/{flow}")
        self.assertEqual(report["pipeline"], {k: detail[k] for k in ("id", "name", "revision", "active")})
        catalog = await self.req("GET", "/pipelines")
        self.assertEqual(next(row["open_lessons"] for row in catalog if row["id"] == flow), 3)
        self.assertEqual(detail["open_lessons"], 3)
        self.assertEqual([row["body"] for row in report["lessons"]], ["先开评审会"])
        self.assertEqual([(s["name"], s["number"]) for s in report["steps"]],
                         [("原画", 1), ("接入", 2), ("优化", 3), ("建模", None)])
        drawing, current, unused, removed = report["steps"]
        self.assertEqual((drawing["finished"], drawing["in_flight"], drawing["returned"], drawing["blocked"]),
                         (1, 1, 1, 4))
        self.assertEqual(drawing["active"], 0)  # The other item's step is still waiting to be claimed.
        self.assertEqual([(row["item"], row["text"]) for row in drawing["blockers"]],
                         [(draw, "缺贴图"), (draw, "缺三视图"), (draw, "缺草稿")])
        self.assertEqual(drawing["claims"], {"agent": 1, "manual": 1})
        self.assertEqual(drawing["agents"], [{"name": "codex", "claims": 1}])
        self.assertEqual(drawing["skills"], [
            {"name": "spine-export", "listed": True, "reads": 1},
            {"name": "线稿规范", "listed": True, "reads": 0},
            {"name": "贴图检查", "listed": False, "reads": 2},
        ])
        self.assertEqual([row["body"] for row in drawing["lessons"]], ["补充材质", "补一张正面图", "先查规范"])
        self.assertEqual((current["blocked"], current["claims"], current["in_flight"]),
                         (0, {"agent": 0, "manual": 0}, 1))
        self.assertEqual(unused, {
            "name": "优化", "number": 3, "finished": 0, "in_flight": 0, "active": 0,
            "wait_seconds": None, "work_seconds": None, "review_seconds": None,
            "blocked": 0, "returned": 0, "blockers": [], "claims": {"agent": 0, "manual": 0},
            "agents": [], "skills": [], "lessons": [], "lesson_counts": {"adopted": 0, "open": 0},
        })
        self.assertEqual(drawing["lesson_counts"], {"adopted": 1, "open": 2})
        self.assertEqual(report["lesson_counts"], {"adopted": 0, "open": 1})
        self.assertEqual((removed["returned"], removed["finished"], removed["in_flight"]), (1, 1, 1))
        self.assertEqual(removed["skills"], [{"name": "模型规范", "listed": True, "reads": 0}])
        self.assertEqual(await self.req("GET", report_path + "?dismissed=true", token=worker), report)
        full = await self.req("GET", report_path + "?dismissed=true", token=manager)
        self.assertEqual([row["body"] for row in full["steps"][0]["lessons"]],
                         ["补充材质", "补一张正面图", "先查规范", "旧版参数"])
        self.assertEqual([row["body"] for row in full["lessons"]], ["先开评审会", "取消中间评审"])
        for days in (-1, 3651):
            invalid = await self.req("GET", report_path + f"?days={days}", status=422)
            self.assertEqual(invalid["detail"], "days 填 0 到 3650，0 表示不限")
        await self.req("PATCH", f"/pipelines/{flow}", {"active": False})
        archived = await self.req("GET", report_path + "?days=3650")
        self.assertEqual(archived["days"], 3650)
        self.assertFalse(archived["pipeline"]["active"])

    async def test_exact_durations_use_confirmation_dependencies_and_both_reviews(self):
        flow = await self.flow({"name": "原画"}, {"name": "导出"})
        parent = await self.item(pipeline=flow, draft=True)
        first, second = [row["id"] for row in parent["subitems"]]
        external = (await self.item(title="外部资源"))["id"]
        await self.req("PATCH", f"/items/{second}", {"depends_on": [first, external]})
        await self.req("POST", f"/items/{parent['id']}/confirm")
        await self.req("POST", f"/items/{first}/claim", {})
        await self.req("POST", f"/items/{first}/submit", {"summary": "初稿"})
        await self.req("POST", f"/items/{first}/reject", {"reason": "细化"}, token=await self.reviewer())
        await self.req("POST", f"/items/{external}/drop", {"reason": "改用备用素材"})
        for task in (first, second):
            await self.req("POST", f"/items/{task}/claim", {})
            await self.req("POST", f"/items/{task}/submit", {"summary": "完成"})
            await self.req("POST", f"/items/{task}/approve", {}, token=await self.reviewer())
        note = (await self.add(first, ["保留原始画幅"]))["lessons"][0]
        # Arrival, claim, delivery and review are different instants even on a fast test server.
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        with database_engine().begin() as conn:
            conn.execute(text("UPDATE work_items SET created_at = :at WHERE id = :id"), {"at": start, "id": parent["id"]})
            for task, moments in (
                (first, [("confirmed", 5), ("claimed", 20), ("submitted", 50), ("rejected", 65),
                         ("claimed", 100), ("submitted", 160), ("approved", 190)]),
                (second, [("confirmed", 5), ("claimed", 250), ("submitted", 295), ("approved", 305)]),
                (external, [("dropped", 210)]),
            ):
                events = conn.execute(text(
                    "SELECT id, kind FROM work_events WHERE item_id = :task AND kind IN "
                    "('confirmed', 'claimed', 'submitted', 'approved', 'rejected', 'dropped') ORDER BY id"
                ), {"task": task}).all()
                self.assertEqual([event.kind for event in events], [kind for kind, seconds in moments])
                for event, (kind, seconds) in zip(events, moments):
                    conn.execute(text("UPDATE work_events SET at = :at WHERE id = :id"),
                                 {"at": start + timedelta(seconds=seconds), "id": event.id})
            for task, intervals in ((first, [(20, 50), (100, 160)]), (second, [(250, 295)])):
                ids = conn.scalars(text("SELECT id FROM work_claims WHERE item_id = :task ORDER BY id"),
                                   {"task": task}).all()
                self.assertEqual(len(ids), len(intervals))
                for cid, (opened, closed) in zip(ids, intervals):
                    conn.execute(text("UPDATE work_claims SET started_at = :start, ended_at = :end WHERE id = :id"), {
                        "start": start + timedelta(seconds=opened), "end": start + timedelta(seconds=closed), "id": cid,
                    })
        path = f"/pipelines/{flow}/health"
        report = await self.req("GET", path + "?days=0")
        self.assertEqual(report["lead_seconds"], 305)
        self.assertEqual(report["items"], {"finished": 1, "in_flight": 0})
        self.assertEqual([(s["wait_seconds"], s["work_seconds"], s["review_seconds"]) for s in report["steps"]],
                         [(15, 90, 45), (40, 45, 10)])
        recent = await self.req("GET", path)
        self.assertIsNone(recent["lead_seconds"])
        self.assertEqual(recent["items"], {"finished": 0, "in_flight": 0})
        self.assertEqual(recent["steps"][0]["lessons"], [note])

    async def test_adopted_handoff_keeps_the_oldest_thirty_across_items(self):
        holder_id, holder = await self.member("认领人")
        assignee_id, _ = await self.member("执行者")
        flow = await self.flow({"name": "导出"})
        sources = []
        for title in ("首批资源", "次批资源", "本次资源"):
            parent = await self.item(title=title, pipeline=flow)
            sources.append(parent["subitems"][0]["id"])
        first, second, task = sources
        await self.req("POST", f"/items/{task}/claim", {}, token=holder)
        with database_engine().begin() as conn:
            # The open claim is independent evidence of who is doing the work.
            conn.execute(text("UPDATE work_items SET assignee = :assignee WHERE id = :id"),
                         {"assignee": assignee_id, "id": task})
            # Interleave both sources so ordering by item or decision date produces the wrong handoff.
            conn.execute(text("""
                INSERT INTO work_lessons (at, item_id, pipeline_id, step_name, author, via, body, status, decided_by, decided_at)
                SELECT now() + n * interval '1 second', CASE WHEN n % 2 = 0 THEN :first ELSE :second END,
                       :flow, '导出', :actor, 'web', '检查 ' || n, 'adopted', :actor, now() + (64 - n) * interval '1 second'
                FROM generate_series(1, 32) AS series(n)
            """), {"first": first, "second": second, "flow": flow, "actor": self.operator})
        view = await self.add(task, ["补充导出格式"], token=holder)
        self.assertEqual(view["assignee"]["id"], assignee_id)
        self.assertEqual(view["claim"]["member"]["id"], holder_id)
        self.assertEqual([lesson["body"] for lesson in view["step_lessons"]], [f"检查 {n}" for n in range(1, 31)])
        self.assertEqual(view["lessons"][0]["by"]["id"], holder_id)
        await self.req("POST", f"/items/{task}/unclaim", {}, token=holder)
        await self.add(task, ["已释放认领"], token=holder, status=403)

    async def test_medians_count_finished_items_with_measurements(self):
        flow = await self.flow({"name": "交付"})
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        timings = [(10, 20, 30), (40, 50, 60), (700, 800, 900), (1, 2, 3)]
        for index, (wait, work, review) in enumerate(timings):
            parent = await self.item(pipeline=flow)
            task = parent["subitems"][0]["id"]
            path = f"/items/{task}"
            await self.req("POST", path + "/claim", {})
            await self.req("POST", path + "/submit", {"summary": "已完成"})
            await self.req("POST", path + "/approve", {}, token=await self.reviewer())
            if index == 3:
                await self.req("POST", path + "/reopen", {"reason": "正在返工"})
            with database_engine().begin() as conn:
                conn.execute(text("UPDATE work_items SET created_at = :at WHERE id = :id"),
                             {"at": start, "id": parent["id"]})
                for kind, seconds in (("created", 0), ("claimed", wait), ("submitted", wait + work),
                                      ("approved", wait + work + review)):
                    conn.execute(text("UPDATE work_events SET at = :at WHERE item_id = :task AND kind = :kind"),
                                 {"at": start + timedelta(seconds=seconds), "task": task, "kind": kind})
                conn.execute(text("UPDATE work_claims SET started_at = :start, ended_at = :end WHERE item_id = :task"), {
                    "start": start + timedelta(seconds=wait), "end": start + timedelta(seconds=wait + work), "task": task,
                })
        # The reopened one is taken up again: of the steps in flight, it is the one somebody has started.
        await self.req("POST", f"/items/{task}/claim", {})
        # A finished item with no claim or review history still counts as finished.
        legacy = await self.item(pipeline=flow)
        with database_engine().begin() as conn:
            conn.execute(text("UPDATE work_items SET status = 'done' WHERE id = :parent OR parent_id = :parent"),
                         {"parent": legacy["id"]})
        report = await self.req("GET", f"/pipelines/{flow}/health?days=0")
        self.assertEqual(report["items"], {"finished": 4, "in_flight": 1})
        self.assertEqual(report["lead_seconds"], 150)
        step = report["steps"][0]
        self.assertEqual((step["finished"], step["in_flight"], step["active"], step["returned"]), (4, 1, 1, 1))
        self.assertEqual((step["wait_seconds"], step["work_seconds"], step["review_seconds"]), (40, 50, 60))

    async def test_an_agent_gets_a_bounded_health_report(self):
        _, worker = await self.member("制作人")
        flow = await self.flow({"name": "导出"})
        task = (await self.item(pipeline=flow))["subitems"][0]["id"]
        with database_engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO work_lessons (at, item_id, pipeline_id, step_name, author, via, body, status)
                SELECT now() + n * interval '1 second', :task, :flow, '导出', :actor, 'web', '经验 ' || n,
                       CASE WHEN n <= 32 THEN 'adopted' ELSE 'open' END
                FROM generate_series(1, 40) AS series(n)
            """), {"task": task, "flow": flow, "actor": self.operator})
        # The web shows a manager everything there is to decide; an Agent gets what a claimer would be handed.
        full = (await self.req("GET", f"/pipelines/{flow}/health"))["steps"][0]
        self.assertEqual(len(full["lessons"]), 40)
        async with self.mcp(worker) as client:
            brief = (await self.call(client, "get_pipeline_health", pipeline=flow))["steps"][0]
        self.assertEqual([row["body"] for row in brief["lessons"]],
                         [f"经验 {n}" for n in (*range(1, 31), 40, 39, 38, 37, 36)])
        self.assertEqual(brief["lesson_counts"], {"adopted": 32, "open": 8})
        self.assertEqual(full["lesson_counts"], brief["lesson_counts"])

