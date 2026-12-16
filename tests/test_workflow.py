"""Exercise the workflow through REST and MCP against migrated PostgreSQL databases."""

import asyncio
import hashlib
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import httpx2
from alembic import command
from alembic.config import Config
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from hub.app import create_app
from hub.db import SCHEMA_REVISION, database_engine
from hub.local import ROOT
from hub.models import ITEM_STATUSES
from tests.support import temporary_database
from tests.test_service import serving


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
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

    async def reviewer(self):
        """Another manager, to review what the operator delivered itself."""
        if not getattr(self, "_reviewer", None):
            self._reviewer = (await self.member(role="manager"))[1]
        return self._reviewer

    async def item(self, *, token=None, **fields):
        return await self.req("POST", "/items", {"title": "Workflow item", **fields}, token=token, status=201)

    async def version(self, **fields):
        detail = await self.req("POST", "/versions", {"label": "Workflow version", "kind": "test", **fields}, status=201)
        return detail["version"]

    async def test_a_version_can_hold_work_that_ships_with_no_release(self):
        made = await self.version(kind="unversioned", label="平台与工具")
        self.assertEqual((made["kind"], made["kind_label"]), ("unversioned", "非版本内容"))
        item = await self.item(version_id=made["id"])
        self.assertEqual(item["version"]["id"], made["id"])
        changed = await self.req("PATCH", f"/versions/{made['id']}", {"kind": "release"})
        self.assertEqual(changed["version"]["kind_label"], "版更")
        await self.req("POST", "/versions", {"label": "不认识的类型", "kind": "sideways"}, status=422)

    async def test_managers_choose_which_versions_the_schedule_lists(self):
        made = await self.version()
        self.assertTrue(made["scheduled"])
        _, member = await self.member()
        await self.req("PATCH", f"/versions/{made['id']}", {"scheduled": False}, token=member, status=403)
        off = await self.req("PATCH", f"/versions/{made['id']}", {"scheduled": False})
        self.assertFalse(off["version"]["scheduled"])
        listed = {version["id"]: version["scheduled"] for version in await self.req("GET", "/versions")}
        self.assertEqual(listed[made["id"]], False)
        # 改别的不会把它放回排期里。
        renamed = await self.req("PATCH", f"/versions/{made['id']}", {"label": "换个名字"})
        self.assertFalse(renamed["version"]["scheduled"])
        born_off = await self.version(label="平台与工具", scheduled=False)
        self.assertFalse(born_off["scheduled"])

    async def test_member_creates_items_and_tracks_proposals(self):
        author, token = await self.member()
        worker, worker_token = await self.member()
        _, manager = await self.member(role="manager")
        version = (await self.version())["id"]
        parent = await self.item(version_id=version)
        for assignee in (author, None):
            item = await self.item(token=token, assignee=assignee, parent_id=parent["id"])
            self.assertEqual((item["status"], item["version"]["id"], item["created_by"]["id"]),
                             ("todo", version, author))
            self.assertEqual(item["events"][0]["kind"], "created")

        draft = await self.item(token=token, assignee=worker, version_id=version)
        self.assertEqual((draft["status"], draft["events"][0]["kind"]), ("draft", "drafted"))
        own_draft = await self.item(token=token, assignee=author, draft=True)
        await self.item(token=worker_token, assignee=author)
        proposed = (await self.req("GET", "/overview", token=token))["proposed"]
        self.assertEqual([row["id"] for row in proposed], [draft["id"], own_draft["id"]])
        path = f"/items/{draft['id']}"
        await self.req("POST", path + "/claim", {}, token=worker_token, status=409)
        confirmed = await self.req("POST", path + "/confirm", token=manager)
        self.assertEqual(confirmed["status"], "todo")
        claimed = await self.req("POST", path + "/claim", {}, token=worker_token)
        self.assertEqual(claimed["claim"]["member"]["id"], worker)
        remaining = (await self.req("GET", "/overview", token=token))["proposed"]
        self.assertEqual([row["id"] for row in remaining], [own_draft["id"]])
        trail = await self.req("GET", f"/events?item={draft['id']}&actor={author}", token=worker_token)
        self.assertEqual([(row["kind"], row["actor"]["id"]) for row in trail], [("drafted", author)])

        await self.req("PATCH", f"/versions/{version}", {"status": "frozen"}, token=manager)
        for scope in ({"version_id": version}, {"parent_id": parent["id"]}):
            await self.req("POST", "/items", {"title": "Late addition", **scope}, token=token, status=409)

    async def test_member_edits_own_item_before_delivery(self):
        owner, token = await self.member()
        other, _ = await self.member(name="Other executor")
        _, manager = await self.member(role="manager")
        task = await self.item(token=token)
        path = f"/items/{task['id']}"
        edited = await self.req("PATCH", path, {"goal": "Ready", "assignee": owner}, token=token)
        self.assertEqual((edited["goal"], edited["assignee"]["id"]), ("Ready", owner))
        error = await self.req("PATCH", path, {"assignee": other}, token=token, status=403)
        self.assertIn("管理者", error["detail"])
        await self.req("PATCH", path, {"assignee": other}, token=manager)
        error = await self.req("PATCH", path, {"assignee": owner}, token=token, status=403)
        self.assertIn("Other executor", error["detail"])
        await self.req("PATCH", path, {"assignee": owner}, token=manager)
        await self.req("POST", path + "/claim", {}, token=token)
        cleared = await self.req("PATCH", path, {"assignee": None}, token=token)
        self.assertEqual((cleared["status"], cleared["assignee"], cleared["claim"]), ("todo", None, None))
        await self.req("POST", path + "/claim", {}, token=token)
        await self.req("POST", path + "/submit", {"summary": "Ready"}, token=token)
        error = await self.req("PATCH", path, {"goal": "Revised"}, token=token, status=403)
        self.assertIn("交付", error["detail"])

        draft = await self.item(token=token, draft=True)
        draft_path = f"/items/{draft['id']}"
        suggested = await self.req("PATCH", draft_path, {"assignee": other}, token=token)
        self.assertEqual((suggested["status"], suggested["assignee"]["id"]), ("draft", other))
        edited = await self.req("PATCH", draft_path, {"title": "Revised draft"}, token=token)
        self.assertEqual((edited["status"], edited["title"]), ("draft", "Revised draft"))

    async def test_confirm_pipeline_step_drafts(self):
        manager_id, manager = await self.member(role="manager")
        parent = (await self.item(draft=True))["id"]
        first, second, manual = [(await self.item(parent_id=parent, draft=True))["id"] for _ in range(3)]
        ready = (await self.item(parent_id=parent))["id"]
        pipeline = "pipeline-" + uuid4().hex
        with database_engine().begin() as conn:
            conn.execute(text("INSERT INTO pipelines (id, name) VALUES (:id, 'Build')"), {"id": pipeline})
            conn.execute(text("UPDATE work_items SET pipeline_id=:id WHERE id=:parent"),
                         {"id": pipeline, "parent": parent})
            for step, task in enumerate((first, second, ready), 1):
                conn.execute(text("UPDATE work_items SET pipeline_id=:id, pipeline_step=:step WHERE id=:task"),
                             {"id": None if task == second else pipeline, "step": step, "task": task})
        result = await self.req("POST", f"/items/{parent}/confirm", token=manager)
        self.assertEqual(result["pipeline"], {"id": pipeline, "name": "Build", "revision": None})
        subitems = await self.req("GET", f"/items?parent={parent}")
        self.assertEqual([(row["id"], row["status"], row["pipeline_id"], row["pipeline_step"]) for row in subitems], [
            (first, "todo", pipeline, 1), (second, "todo", None, 2),
            (manual, "draft", None, None), (ready, "todo", pipeline, 3),
        ])
        self.assertIsNone((await self.req("GET", f"/items/{manual}"))["pipeline"])
        trail = await self.req("GET", f"/events?actor={manager_id}")
        self.assertCountEqual([row["item_id"] for row in trail if row["kind"] == "confirmed"], [parent, first, second])

    async def test_version_start_due_only_in_planning_on_or_after_start(self):
        self.enterContext(patch("hub.planning.today", return_value=date(2026, 12, 3)))
        version = await self.version()
        path = f"/versions/{version['id']}"
        self.assertFalse(version["start_due"])
        for starts_on, expected in (("2026-12-04", False), ("2026-12-03", True), ("2026-12-02", True)):
            with self.subTest(starts_on=starts_on):
                detail = await self.req("PATCH", path, {"starts_on": starts_on})
                self.assertIs(detail["version"]["start_due"], expected)
        for stage in ("developing", "frozen", "accepting"):
            with self.subTest(stage=stage):
                detail = await self.req("PATCH", path, {"status": stage})
                self.assertFalse(detail["version"]["start_due"])

    async def test_version_flow_after_returning_to_earlier_stages(self):
        version = await self.version()
        path = f"/versions/{version['id']}"
        for stage in ("developing", "frozen", "developing"):
            detail = await self.req("PATCH", path, {"status": stage})
        flow = detail["version"]["flow"]
        self.assertEqual([(row["status"], row["label"]) for row in flow], [
            ("planning", "规划中"), ("developing", "开发中"), ("frozen", "冻结"),
            ("accepting", "验收中"), ("released", "已发布"), ("reviewed", "已复盘"),
        ])
        self.assertEqual([row["at"] for row in flow], [version["created_at"], detail["events"][0]["at"]] + [None] * 4)
        detail = await self.req("PATCH", path, {"status": "planning"})
        versions = await self.req("GET", "/versions")
        current = next(row for row in versions if row["id"] == version["id"])
        self.assertEqual([row["at"] for row in current["flow"]], [detail["events"][0]["at"]] + [None] * 5)

    async def test_workload_counts_assignments_for_active_members(self):
        owner, token = await self.member(name="Executor")
        idle, _ = await self.member()
        inactive, _ = await self.member()
        await self.req("PATCH", f"/members/{inactive}", {"active": False})
        await self.item(assignee=owner, draft=True)
        await self.item(assignee=owner)
        for status in ("doing", "reviewing", "done"):
            task = (await self.item(assignee=owner))["id"]
            await self.req("POST", f"/items/{task}/claim", {}, token=token)
            if status != "doing":
                await self.req("POST", f"/items/{task}/submit", {"summary": "Ready"}, token=token)
            if status == "done":
                await self.req("POST", f"/items/{task}/approve", {})
        members = await self.req("GET", "/members", token=token)
        workload = await self.req("GET", "/workload", token=token)
        self.assertEqual([row["member"] for row in workload], [
            {key: member[key] for key in ("id", "name", "role", "role_label")} for member in members if member["active"]
        ])
        counts = {row["member"]["id"]: row["counts"] for row in workload}
        self.assertEqual(counts[owner], {"draft": 1, "todo": 1, "doing": 1, "reviewing": 1})
        self.assertEqual(counts[idle], {"draft": 0, "todo": 0, "doing": 0, "reviewing": 0})

    async def test_claim_prerequisites_handover_and_open_claim_constraint(self):
        owner, token = await self.member()
        _, other = await self.member()
        prerequisites = [(await self.item())["id"] for _ in range(2)]
        item = await self.item(assignee=owner, depends_on=prerequisites[::-1])
        task = item["id"]
        path = f"/items/{task}"

        await self.req("POST", path + "/claim", {}, token=other, status=403)
        refused = await self.req("POST", path + "/claim", {}, token=token, status=409)
        self.assertEqual(set(refused), {"detail"})
        for prerequisite in prerequisites:
            self.assertIn(prerequisite, refused["detail"])
            await self.req("POST", f"/items/{prerequisite}/drop", {"reason": "No longer needed"})
        listed, = await self.req("GET", f"/items?assignee={owner}")
        self.assertEqual((listed["depends_on_ids"], listed["waiting_on"]), (prerequisites, []))

        async with self.mcp(token) as client:
            first = {"agent": "editor", "machine": "laptop", "session": "first"}
            claimed = await self.call(client, "claim_task", task=task.lower(), **first)
            self.assertIn(task, claimed["next"])
            self.assertIn("提交说明", claimed["next"])
            self.assertIn("自动登记修订号", claimed["next"])
            await self.call(client, "claim_task", task=task, **first)
            await self.req("POST", path + "/claim", {}, token=other, status=409)
            second = {"agent": "builder", "machine": "desktop", "session": "second"}
            handover = (await self.call(client, "claim_task", task=task, **second))["task"]
        self.assertEqual(handover["status"], "doing")
        self.assertEqual(handover["claim"]["member"]["id"], owner)
        # The Agent the session states wins over the one the model names; the rest is the caller's word.
        self.assertEqual(handover["claim"]["agent"], "workflow-tests/1")
        for field in ("machine", "session"):
            self.assertEqual(handover["claim"][field], second[field])

        with database_engine().connect() as conn:
            rows = conn.execute(text(
                "SELECT session, outcome, ended_at IS NULL FROM work_claims WHERE item_id=:task ORDER BY id"
            ), {"task": task}).all()
            self.assertEqual(rows, [("first", "handed-over", False), ("second", "", True)])
            with self.assertRaises(IntegrityError) as refused, conn.begin_nested():
                conn.execute(text(
                    "INSERT INTO work_claims (item_id, member_id) VALUES (:task, :owner)"
                ), {"task": task, "owner": owner})
            self.assertEqual(refused.exception.orig.diag.constraint_name, "one_open_claim_per_item")

    async def test_prerequisites_in_done_live_and_dropped_allow_claim(self):
        version = (await self.version())["id"]
        finished = await self.item(version_id=version)
        shipped = await self.item(version_id=version)
        dropped = await self.item()
        prerequisites = [finished["id"], shipped["id"], dropped["id"]]
        task = await self.item(depends_on=prerequisites)
        for item in (finished, shipped):
            path = f"/items/{item['id']}"
            await self.req("POST", path + "/claim", {})
            await self.req("POST", path + "/submit", {"summary": "Complete"})
            await self.req("POST", path + "/approve", {}, token=await self.reviewer())
        await self.req("POST", f"/items/{shipped['id']}/select")
        await self.req("POST", f"/versions/{version}/release", {})
        await self.req("POST", f"/items/{dropped['id']}/drop", {"reason": "Superseded"})
        claimed = await self.req("POST", f"/items/{task['id']}/claim", {})
        self.assertEqual((claimed["status"], claimed["waiting_on"]), ("doing", []))
        self.assertEqual({p["status"] for p in claimed["depends_on"]}, {"done", "live", "dropped"})

    async def test_competing_claims_assign_one_worker(self):
        workers = [await self.member() for _ in range(2)]
        task = (await self.item())["id"]
        responses = await asyncio.gather(*(
            self.http.post(f"/api/v1/items/{task}/claim", json={}, headers={"Authorization": f"Bearer {token}"})
            for _, token in workers
        ))
        self.assertCountEqual([response.status_code for response in responses], [200, 409])
        winner = next(member for (member, _), response in zip(workers, responses) if response.status_code == 200)
        item = await self.req("GET", f"/items/{task}")
        self.assertEqual(item["assignee"]["id"], winner)
        self.assertEqual(item["claim"]["member"]["id"], winner)

    async def test_concurrent_creation_of_same_member(self):
        _, admin = await self.member(role="admin")
        member_id = "user-" + uuid4().hex
        engine = database_engine()
        writers = Barrier(2)

        def overlap_inserts(conn, statement, multiparams, params, options):
            # Let both requests reach the write, even if one worker is slower to authenticate.
            if statement.is_insert and statement.table.name == "members":
                writers.wait(timeout=5)

        event.listen(engine, "before_execute", overlap_inserts)
        try:
            async with self.http_client(admin) as http:
                responses = await asyncio.gather(*(
                    http.post("/api/v1/members", json={"id": member_id, "name": name})
                    for name in ("First applicant", "Second applicant")
                ))
        finally:
            event.remove(engine, "before_execute", overlap_inserts)
        self.assertCountEqual([response.status_code for response in responses], [201, 409])
        conflict = next(response for response in responses if response.status_code == 409)
        self.assertEqual(conflict.json(), {"detail": f"成员 {member_id} 已存在"})

    async def test_delivery_revisions_and_audit(self):
        owner, token = await self.member()
        reviewer, manager = await self.member(role="manager")
        _, other = await self.member()
        task = (await self.item(assignee=owner))["id"]
        path = f"/items/{task}"
        await self.req("POST", path + "/progress", {"note": "Not started"}, token=token, status=409)
        await self.req("POST", path + "/submit", {"summary": "Not started"}, token=token, status=409)

        async with self.mcp(token) as client:
            await self.call(client, "claim_task", task=task, agent="editor")
            await self.req("POST", path + "/progress", {"note": "Other worker"}, token=other, status=403)
            await self.req("POST", path + "/submit", {"summary": "Other worker"}, token=other, status=403)
            blocked = await self.call(client, "update_task", task=task, note="Waiting for art", blocker="Sprites")
            self.assertEqual(blocked["blocker"], "Sprites")
            await self.req("POST", path + "/submit", {"summary": "  "}, token=token, status=422)
            invalid = await self.req("POST", path + "/revisions", {"revisions": ["123x"]}, token=token, status=422)
            self.assertIn("修订号", invalid["detail"])
            refused = await client.call_tool("submit_task", {
                "task": task, "summary": "Ready", "revisions": ["r100", "100x"],
            })
            self.assertTrue(refused.is_error)
            self.assertIn("修订号", refused.content[0].text)
            current = await self.call(client, "get_task", task=task)
            self.assertEqual((current["status"], current["revisions"]), ("doing", []))
            delivered = (await self.call(
                client, "submit_task", task=task, summary="Ready", changes="Updated sprites",
                revisions=["r123", "R123", "123"],
            ))["task"]
            self.assertEqual(delivered, {"id": task, "title": "Workflow item", "status": "reviewing", "revisions": ["123"]})
            delivered = await self.req("GET", path)
            self.assertIsNone(delivered["claim"])
            self.assertEqual(delivered["blocker"], "")
            self.assertEqual(delivered["delivery"]["summary"], "Ready")
            self.assertEqual(delivered["delivery"]["changes"], "Updated sprites")
            self.assertEqual(delivered["delivery"]["by"]["id"], owner)
            await self.req("POST", path + "/progress", {"revisions": ["125"]}, token=other, status=403)
            await self.req(
                "POST", path + "/progress", {"blocker": "Waiting again", "revisions": ["125"]},
                token=token, status=409,
            )
            updated = await self.call(client, "update_task", task=task, revisions=["R124"])
            self.assertEqual(updated["revisions"], ["123", "124"])

        with database_engine().connect() as conn:
            claim = conn.execute(text(
                "SELECT outcome, ended_at IS NOT NULL FROM work_claims WHERE item_id=:task"
            ), {"task": task}).one()
            self.assertEqual(claim, ("submitted", True))

        await self.req("POST", path + "/revisions", {"revisions": ["125"]}, token=other, status=403)
        await self.req("DELETE", path + "/revisions/123", token=other, status=403)
        await self.req("POST", path + "/progress", {"note": "Still working"}, token=token, status=409)
        await self.req("POST", path + "/revisions", {"revisions": ["125"]}, token=manager)
        await self.req("DELETE", path + "/revisions/R124", token=token)
        approved = await self.req("POST", path + "/approve", {}, token=manager)
        self.assertEqual((approved["status"], approved["revisions"]), ("done", ["123", "125"]))
        updated = await self.req("DELETE", path + "/revisions/r125", token=manager)
        self.assertEqual(updated["revisions"], ["123"])

        trail = await self.req("GET", f"/events?item={task}")
        ids = [event["id"] for event in trail]
        self.assertEqual(ids, sorted(ids, reverse=True))
        by_kind = {event["kind"]: event for event in trail}
        for kind in ("claimed", "blocked", "submitted"):
            event = by_kind[kind]
            self.assertEqual((event["actor"]["id"], event["via"], event["agent"]), (owner, "mcp", "workflow-tests/1"))
        self.assertEqual(by_kind["claimed"]["data"]["agent"], "workflow-tests/1")
        self.assertEqual((by_kind["approved"]["actor"]["id"], by_kind["approved"]["via"]), (reviewer, "web"))
        self.assertEqual(by_kind["approved"]["agent"], "")

    async def test_mcp_registers_revisions_without_changing_the_claim(self):
        owner, worker = await self.member()
        manager_id, manager = await self.member(role="manager")
        task = (await self.item(assignee=owner))["id"]
        path = f"/items/{task}"
        async with self.mcp(worker) as client:
            await self.call(client, "claim_task", task=task)
            recorded = await self.call(client, "update_task", task=task, revisions=["r10"], note="已提交")
            self.assertEqual(recorded["events"][0]["kind"], "progress")
            # The number is already there (SVN may have linked it first): on its own it changes nothing ...
            self.assertEqual(await self.call(client, "update_task", task=task, revisions=["10"]), recorded)
            # ... and a note that comes with it is still kept.
            noted = await self.call(client, "update_task", task=task, revisions=["10"], note="第二部分也提交了")
            event = noted["events"][0]
            self.assertEqual((event["kind"], event["body"], event["data"]["revisions"]), ("progress", "第二部分也提交了", []))
            self.assertEqual(noted["revisions"], recorded["revisions"])
            recorded = noted

        _, outsider = await self.member()
        async with self.mcp(outsider) as client:
            await self.tool_refused(client, "update_task", "修订号由执行者本人或管理者登记", task=task, revisions=["11"])
            await self.tool_refused(client, "update_task", "不是你的认领", task=task, note="路过看看")
        async with self.mcp(manager) as client:
            await self.tool_refused(client, "update_task", "不是你的认领", task=task, blocker="", revisions=["11"])
            seen = await self.call(client, "get_task", task=task)
            self.assertIn("notice", seen)  # Someone else holds the claim.
            self.assertEqual({key: value for key, value in seen.items() if key != "notice"}, recorded)
            for state, number in (("doing", "11"), ("reviewing", "12"), ("done", "13")):
                if state == "reviewing":
                    await self.req("POST", path + "/submit", {"summary": "已验证"}, token=worker)
                if state == "done":
                    await self.req("POST", path + "/approve", {}, token=manager)
                before = await self.call(client, "get_task", task=task)
                recorded = await self.call(client, "update_task", task=task, note="补登开发服提交", revisions=[number])
                event = recorded["events"][0]
                self.assertEqual((recorded["status"], recorded["claim"]), (state, before["claim"]))
                self.assertEqual(recorded["revisions"], [*before["revisions"], number])
                self.assertEqual((event["kind"], event["body"], event["data"], event["actor"]["id"], event["via"]),
                                 ("revisions", "补登开发服提交", {"revisions": [number]}, manager_id, "mcp"))
                # Reporting the same number again changes nothing; a remark that comes with it is kept as a comment.
                self.assertEqual(await self.call(client, "update_task", task=task, revisions=["r" + number]), recorded)
                remarked = await self.call(client, "update_task", task=task, note="和上一个修订一起合", revisions=[number])
                self.assertEqual(remarked["revisions"], recorded["revisions"])
                self.assertEqual((remarked["events"][0]["kind"], remarked["events"][0]["body"]), ("comment", "和上一个修订一起合"))

    async def test_mcp_releasing_a_claim_with_lessons(self):
        owner, worker = await self.member()
        _, manager = await self.member(role="manager")
        task = (await self.item(assignee=owner))["id"]
        await self.req("POST", f"/items/{task}/claim", {}, token=worker)
        async with self.mcp(manager) as client:
            before = await self.call(client, "get_task", task=task)
            for fields in ({"revisions": ["123"]}, {"blocker": "缺素材"}, {"blocker": ""}):
                await self.tool_refused(
                    client, "update_task", "先单独调用 update_task", task=task, release=True,
                    note="换人接手", lessons=["先检查素材"], **fields,
                )
                self.assertEqual(await self.call(client, "get_task", task=task), before)
            # An empty list is how some hosts send "not given"; nothing would be dropped, so it is let through.
            released = await self.call(
                client, "update_task", task=task, release=True, note="换人接手", lessons=["先检查素材"], revisions=[],
            )
            self.assertEqual((released["status"], released["claim"]), ("todo", None))
            self.assertEqual([row["body"] for row in released["lessons"]], ["先检查素材"])
            self.assertEqual((released["events"][0]["kind"], released["events"][0]["body"]), ("unclaimed", "换人接手"))

    async def test_mcp_progress_refusals_follow_the_item_state(self):
        owner, worker = await self.member()
        version = (await self.version())["id"]
        task = (await self.item(assignee=owner, version_id=version, draft=True))["id"]
        path = f"/items/{task}"
        async with self.mcp(worker) as client:
            async def refused(label, hint):
                await self.tool_refused(client, "update_task", f"{task} 当前是「{label}」{hint}", task=task, note="上报进度")

            await refused("草案", "，不能上报进度")
            await self.req("POST", path + "/confirm")
            await refused("待认领", "。先认领，才能上报进度")
            for action, label in (("shelve", "已搁置"), ("drop", "已放弃")):
                await self.req("POST", path + "/" + action, {"reason": "暂缓"})
                await refused(label, "，不能上报进度")
                await self.req("POST", path + "/reopen", {})
            await self.call(client, "claim_task", task=task)
            await self.call(client, "submit_task", task=task, summary="已验证")
            delivered = "。已经交付，不能上报进度或修改阻塞。仍可单独传 revisions 补登修订号"
            await refused("待审核", delivered)
            await self.req("POST", path + "/approve", {})
            await refused("已完成", delivered)
            await self.req("POST", path + "/select")
            await self.req("POST", f"/versions/{version}/release", {})
            await refused("已上线", "，不能上报进度")

    async def test_return_reason_lasts_until_redelivery(self):
        owner, token = await self.member()
        task = (await self.item(assignee=owner))["id"]
        path = f"/items/{task}"
        await self.req("POST", path + "/claim", {}, token=token)
        await self.req("POST", path + "/submit", {"summary": "First delivery"}, token=token)
        await self.req("POST", path + "/reject", {"reason": " "}, status=422)
        reason = "Missing the signed build"
        rejected = await self.req("POST", path + "/reject", {"reason": reason})
        self.assertEqual((rejected["status"], rejected["returned"]), ("todo", reason))
        handoffs = (await self.req("GET", "/overview", token=token))["handoffs"]
        self.assertEqual([(e["item_id"], e["kind"]) for e in handoffs[:3]],
                         [(task, "rejected"), (task, "submitted"), (task, "claimed")])
        _, other_token = await self.member()
        self.assertEqual((await self.req("GET", "/overview", token=other_token))["handoffs"], [])

        async with self.mcp(token) as client:
            async def returned(status):
                listing = await self.call(client, "find_tasks", status=[status], query=task)
                return next(row["returned"] for row in listing["tasks"] if row["id"] == task)

            await self.req("POST", path + "/shelve", {"reason": "Waiting for release window"})
            self.assertEqual(await returned("shelved"), reason)
            await self.req("POST", path + "/reopen", {"reason": "Window open"})
            self.assertEqual(await returned("todo"), reason)
            await self.call(client, "claim_task", task=task)
            self.assertEqual(await returned("doing"), reason)
            await self.call(client, "submit_task", task=task, summary="Signed build attached")
            self.assertEqual(await returned("reviewing"), "")

    async def test_releasing_closing_and_reopening_claims(self):
        owner, token = await self.member()
        _, manager = await self.member(role="manager")
        _, other = await self.member()
        version = (await self.version())["id"]
        task = (await self.item(assignee=owner, version_id=version))["id"]
        path = f"/items/{task}"

        await self.req("POST", path + "/claim", {}, token=token)
        await self.req("POST", path + "/unclaim", {}, token=other, status=403)
        for holder in (token, manager):
            unclaimed = await self.req("POST", path + "/unclaim", {}, token=holder)
            self.assertEqual(unclaimed["status"], "todo")
            self.assertIsNone(unclaimed["claim"])
            await self.req("POST", path + "/claim", {}, token=token)
        for action, status in (("shelve", "shelved"), ("drop", "dropped")):
            await self.req("POST", path + "/" + action, {"reason": "  "}, token=manager, status=422)
            item = await self.req("POST", path + "/" + action, {"reason": "Park it"}, token=manager)
            self.assertEqual(item["status"], status)
            self.assertIsNone(item["claim"])
            await self.req("POST", path + "/claim", {}, token=token, status=409)
            reopened = await self.req("POST", path + "/reopen", {}, token=manager)
            self.assertEqual(reopened["status"], "todo")
            await self.req("POST", path + "/claim", {}, token=token)
        await self.req("POST", path + "/submit", {"summary": "Final"}, token=token)
        await self.req("POST", path + "/approve", {}, token=manager)
        selected = await self.req("POST", path + "/select", token=manager)
        self.assertTrue(selected["selected"])
        # Work that had passed review comes back only with a reason, and the reason stays in view like a rejection.
        await self.req("POST", path + "/reopen", {}, token=manager, status=422)
        reopened = await self.req("POST", path + "/reopen", {"reason": "Regression in the build"}, token=manager)
        self.assertEqual((reopened["status"], reopened["returned"]), ("todo", "Regression in the build"))
        self.assertFalse(reopened["selected"])
        with database_engine().connect() as conn:
            outcomes = conn.scalars(text(
                "SELECT outcome FROM work_claims WHERE item_id=:task AND ended_at IS NOT NULL ORDER BY id"
            ), {"task": task}).all()
        self.assertEqual(outcomes, ["released", "released", "shelved", "dropped", "submitted"])


    async def test_version_stages_and_scheduling(self):
        version = await self.version()
        self.assertRegex(version["id"], r"^V-[1-9][0-9]*$")
        path = f"/versions/{version['id']}"
        parent = await self.item(version_id=version["id"])
        self.assertRegex(parent["id"], r"^TASK-[1-9][0-9]*$")
        child = await self.item(parent_id=parent["id"])
        self.assertEqual(child["version"]["id"], version["id"])
        backlog = await self.item()
        for stage in ("accepting", "planning", "frozen", "developing", "accepting"):
            view = await self.req("PATCH", path, {"status": stage})
            self.assertEqual(view["version"]["status"], stage)
            if stage == "developing":
                edited = await self.req("PATCH", f"/items/{backlog['id']}", {"version_id": version["id"]})
                self.assertEqual(edited["version"]["id"], version["id"])
                await self.req("PATCH", f"/items/{backlog['id']}", {"version_id": None})
        for stage in ("released", "reviewed"):
            await self.req("PATCH", path, {"status": stage}, status=409)
        for method, target, data in (
            ("POST", "/items", {"title": "Late addition", "version_id": version["id"]}),
            ("PATCH", f"/items/{backlog['id']}", {"version_id": version["id"]}),
            ("POST", "/items", {"title": "Late child", "parent_id": parent["id"]}),
            ("POST", f"/items/{parent['id']}/breakdown", {"items": [{"title": "Late draft"}]}),
        ):
            with self.subTest(method=method, target=target, data=data):
                await self.req(method, target, data, status=409)
        children = await self.req("GET", f"/items?parent={parent['id']}")
        self.assertEqual([item["id"] for item in children], [child["id"]])

    async def test_release_snapshot_and_live_guards(self):
        _, manager = await self.member(role="manager")
        detail = await self.req("POST", "/versions", {"label": "Ship", "kind": "release"}, token=manager, status=201)
        version = detail["version"]["id"]
        path = f"/versions/{version}"
        await self.req("POST", path + "/release", {}, token=manager, status=409)
        selected = await self.req("POST", "/items", {"title": "Selected", "version_id": version}, token=manager, status=201)
        unticked = await self.item(version_id=version)
        ready = f"/items/{selected['id']}"
        later = f"/items/{unticked['id']}"
        await self.req("POST", ready + "/select", token=manager, status=409)
        for item_path, revision in ((ready, "301"), (later, "302")):
            await self.req("POST", item_path + "/claim", {})
            await self.req("POST", item_path + "/submit", {"summary": "Verified", "revisions": [revision]})
            await self.req("POST", item_path + "/approve", {}, token=manager)
        await self.req("POST", later + "/select", token=manager)
        self.assertFalse((await self.req("POST", later + "/unselect", token=manager))["selected"])
        self.assertTrue((await self.req("POST", ready + "/select", token=manager))["selected"])
        result = await self.req("POST", path + "/release", {"note": "Shipped"}, token=manager)
        self.assertEqual(result["version"]["status"], "released")
        self.assertIsNotNone(result["version"]["released_at"])
        self.assertEqual(result["version"]["flow"][4]["at"], result["version"]["released_at"])
        self.assertEqual({item["id"]: item["status"] for item in result["items"]},
                         {selected["id"]: "live", unticked["id"]: "done"})
        snapshot = result["shipped"]
        self.assertEqual(snapshot["items"], [{"id": selected["id"], "title": "Selected", "revisions": ["301"]}])
        self.assertEqual((snapshot["revisions"], snapshot["notes"]), (["301"], "Shipped"))
        for method, target, data in (
            ("PATCH", ready, {"title": "Changed"}),
            ("POST", ready + "/select", None),
            ("POST", ready + "/unselect", None),
            ("DELETE", ready + "/revisions/301", None),
            ("POST", ready + "/revisions", {"revisions": ["303"]}),
            ("POST", later + "/select", None),
            ("POST", path + "/release", {}),
            ("PATCH", path, {"status": "developing"}),
        ):
            with self.subTest(method=method, target=target):
                await self.req(method, target, data, token=manager, status=409)
        await self.req("PATCH", path, {"status": "reviewed"}, token=manager)
        await self.req("PATCH", path, {"status": "planning"}, token=manager, status=409)
        async with self.mcp(manager) as client:
            view = await self.call(client, "get_version", version=version)
            self.assertEqual(view["version"]["status"], "reviewed")
            self.assertEqual(view["shipped"], snapshot)
            open_versions = await self.call(client, "get_version")
            self.assertNotIn(version, [row["id"] for row in open_versions["versions"]])

    async def test_release_refuses_an_unfinished_selected_item(self):
        version = (await self.version())["id"]
        item = await self.item(version_id=version)
        # The public select route prevents this state. Seed a stale tick to test the release guard itself.
        with database_engine().begin() as conn:
            conn.execute(text("UPDATE work_items SET selected_by = created_by WHERE id = :item"), {"item": item["id"]})
        path = f"/versions/{version}"
        error = await self.req("POST", path + "/release", {}, status=409)
        self.assertIn(item["id"], error["detail"])
        detail = await self.req("GET", path)
        self.assertEqual(detail["version"]["status"], "planning")
        self.assertIsNone(detail["shipped"])
        self.assertIsNone(detail["version"]["released_at"])

    async def test_release_waits_for_unfinished_work(self):
        _, manager = await self.member(role="manager")
        version = (await self.version())["id"]
        path = f"/versions/{version}"
        ready, late, aside = [await self.item(version_id=version) for _ in range(3)]
        ready_path = f"/items/{ready['id']}"
        await self.req("POST", ready_path + "/claim", {})
        await self.req("POST", ready_path + "/submit", {"summary": "Verified"})
        await self.req("POST", ready_path + "/approve", {}, token=manager)
        await self.req("POST", ready_path + "/select", token=manager)
        await self.req("POST", f"/items/{late['id']}/claim", {})
        view = await self.req("GET", path)
        self.assertEqual(view["release"]["unfinished"], [late["id"], aside["id"]])
        refused = await self.req("POST", path + "/release", {}, token=manager, status=409)
        self.assertIn("还有 2 项没完成", refused["detail"])
        self.assertIn(f"{late['id']}、{aside['id']}", refused["detail"])
        self.assertEqual((await self.req("GET", path))["version"]["status"], view["version"]["status"])
        # What missed this version moves to the next one or is set aside; then the release goes ahead.
        next_version = (await self.version())["id"]
        await self.req("PATCH", f"/items/{late['id']}", {"version_id": next_version}, token=manager)
        await self.req("POST", f"/items/{aside['id']}/shelve", {"reason": "Not this time"}, token=manager)
        result = await self.req("POST", path + "/release", {}, token=manager)
        self.assertEqual(result["version"]["status"], "released")
        self.assertEqual(result["release"]["unfinished"], [])
        self.assertEqual({item["id"]: item["status"] for item in result["items"]},
                         {ready["id"]: "live", aside["id"]: "shelved"})

    async def test_propose_breakdown_and_confirm_dependencies(self):
        owner, token = await self.member(name="Build specialist")
        _, manager = await self.member(role="manager")
        _, outsider = await self.member()
        version = (await self.version())["id"]
        parent = await self.item(assignee=owner, version_id=version)
        prerequisite = await self.item()
        parent_id = parent["id"]
        path = f"/items/{parent_id}/breakdown"
        suggestions = [
            {"title": "Prepare", "assignee": owner},
            {"title": "Verify", "assignee": "Build specialist", "after": [1], "depends_on": [prerequisite["id"]]},
        ]
        await self.req("POST", path, {"items": suggestions}, token=outsider, status=403)
        error = await self.req("POST", path, {"items": [suggestions[0], {"title": "Test", "assignee": "unknown"}]},
                               token=token, status=422)
        self.assertIn(owner, error["detail"])
        self.assertIn("Build specialist", error["detail"])
        await self.req("POST", path, {"items": [{"title": "A", "after": [2]}, {"title": "B", "after": [1]}]},
                       token=manager, status=422)
        self.assertEqual(await self.req("GET", f"/items?parent={parent_id}"), [])
        async with self.mcp(token) as client:
            proposed = await self.call(client, "propose_breakdown", task=parent_id, items=suggestions)
            first, second = proposed["drafts"]
            for draft in (first, second):
                self.assertEqual((draft["status"], draft["parent_id"], draft["version"]["id"], draft["assignee"]["id"]),
                                 ("draft", parent_id, version, owner))
            detail = await self.call(client, "get_task", task=second["id"])
            self.assertEqual({row["id"] for row in detail["depends_on"]}, {first["id"], prerequisite["id"]})
            refused = await client.call_tool("claim_task", {"task": first["id"]})
            self.assertTrue(refused.is_error)
            self.assertIn("草案", refused.content[0].text)
            await self.req("POST", f"/items/{first['id']}/confirm", token=manager)
            claimed = await self.call(client, "claim_task", task=first["id"])
            self.assertEqual(claimed["task"]["status"], "doing")
        managed = await self.req("POST", path, {"items": [{"title": "Manager suggestion"}]}, token=manager, status=201)
        self.assertEqual(managed["drafts"][0]["status"], "draft")

    async def test_parent_and_dependency_cycles(self):
        root = await self.item()
        child = await self.item(parent_id=root["id"], depends_on=[root["id"]])
        leaf = await self.item(parent_id=child["id"], depends_on=[child["id"]])
        path = f"/items/{root['id']}"
        for target in (root["id"], leaf["id"]):
            for payload in ({"parent_id": target}, {"depends_on": [target]}):
                with self.subTest(payload=payload):
                    await self.req("PATCH", path, payload, status=422)
        detail = await self.req("GET", path)
        self.assertIsNone(detail["parent"])
        self.assertEqual(detail["depends_on"], [])

    async def test_filtered_subtask_has_its_current_parent_title(self):
        parent = await self.item(title="原目标")
        child = await self.item(title="修改配置", parent_id=parent["id"])
        leaf = await self.item(title="核对记录", parent_id=child["id"])
        await self.req("PATCH", f"/items/{parent['id']}", {"title": "调整后的目标"})
        only_child = await self.req("GET", f"/items?parent={parent['id']}&limit=1")
        self.assertEqual([(row["id"], row["parent_title"], row["children"]) for row in only_child],
                         [(child["id"], "调整后的目标", 1)])
        only_leaf = await self.req("GET", f"/items?parent={child['id']}")
        self.assertEqual((only_leaf[0]["id"], only_leaf[0]["parent_title"]), (leaf["id"], "修改配置"))

    async def test_operator_materializes_on_first_workflow_request(self):
        def stored_role():
            with database_engine().connect() as conn:
                return conn.scalar(text("SELECT role FROM members WHERE id=:id"), {"id": self.operator})

        self.assertIsNone(stored_role())
        async with self.mcp(self.operator_token) as client:
            status = await self.call(client, "platform_status")
            self.assertEqual((status["user"], status["role"], status["database"]), (self.operator, "admin", "ready"))
            with patch.dict(os.environ):
                del os.environ["AIPM_DATABASE_URL"]
                status = await self.call(client, "platform_status")
                self.assertEqual((status["user"], status["database"]), (self.operator, "unavailable"))
        self.assertIsNone(stored_role())
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"AIPM_SKILLS_DIR": temp}):
            guide = Path(temp, "guide")
            guide.mkdir()
            (guide / "SKILL.md").write_bytes(b"A fixture guide")
            self.assertEqual((await self.req("GET", "/skills/guide"))["content"], "A fixture guide")
        self.assertEqual(stored_role(), "admin")
        me = await self.req("GET", "/me")
        self.assertEqual((me["id"], me["role"], me["operator"]), (self.operator, "admin", True))
        events = await self.req("GET", "/events")
        self.assertEqual([(e["kind"], e["via"]) for e in events if e["actor"]["id"] == self.operator],
                         [("member.added", "web")])

    async def test_appearance_is_scoped_to_the_member_and_patch_preserves_other_choices(self):
        member, token = await self.member()
        second = (await self.req("POST", f"/members/{member}/tokens", {}, token=token, status=201))["token"]
        _, other = await self.member()
        await self.req("PATCH", "/me/appearance", {"theme": "dark", "motion": "off", "accent": "#3b79ac",
                                                   "tint": "strong"}, token=token)
        await self.req("PATCH", "/me/appearance", {"density": "compact"}, token=second)
        await self.req("PATCH", "/me/appearance", {"theme": "unknown"}, token=token, status=422)
        for invalid in ({"accent": "red"}, {"accent": "#12345678"}, {"tint": "unknown"}):
            await self.req("PATCH", "/me/appearance", invalid, token=token, status=422)
        await self.req("PATCH", "/me/appearance", {"member": member}, token=other, status=422)
        self.assertEqual((await self.req("GET", "/me", token=token))["appearance"],
                         {"theme": "dark", "density": "compact", "motion": "off", "accent": "#3b79ac", "tint": "strong"})
        self.assertEqual((await self.req("GET", "/me", token=other))["appearance"], {})

    async def test_work_view_filters_and_orders_before_the_limit(self):
        version = (await self.version())["id"]
        path = f"/items?version={version}&limit=1"
        first = await self.item(version_id=version)
        blocked = await self.item(version_id=version, starts_on="2026-12-10")
        early = await self.item(version_id=version, starts_on="2026-12-07")
        await self.req("POST", f"/items/{blocked['id']}/claim", {})
        await self.req("POST", f"/items/{blocked['id']}/progress", {"blocker": "等待双端日志"})
        self.assertEqual((await self.req("GET", path))[0]["id"], first["id"])
        self.assertEqual((await self.req("GET", path + "&order=start"))[0]["id"], early["id"])
        self.assertEqual((await self.req("GET", path + "&order=updated"))[0]["id"], blocked["id"])
        self.assertEqual((await self.req("GET", path + "&blocked=true"))[0]["id"], blocked["id"])
        self.assertEqual(await self.req("GET", path + "&blocked=true&status=todo"), [])
        await self.req("GET", path + "&order=unknown", status=422)

    async def test_personal_identity_and_token_lifecycle(self):
        owner, original = await self.member(name="Planner")
        path = f"/members/{owner}/tokens"
        issued = await self.req("POST", path, {"label": "Laptop"}, token=original, status=201)
        token = issued["token"]
        digest = hashlib.sha256(token.encode()).hexdigest()
        self.assertEqual(issued["id"], digest)
        listing = await self.req("GET", path, token=original)
        listed = next(row for row in listing if row["label"] == "Laptop")
        self.assertEqual(listed["id"], digest)
        self.assertNotIn("token", listed)
        with database_engine().connect() as conn:
            stored = conn.execute(text("SELECT * FROM member_tokens WHERE member_id=:id"), {"id": owner}).all()
            self.assertEqual({r.digest for r in stored}, {digest, hashlib.sha256(original.encode()).hexdigest()})
            self.assertTrue(all(token not in tuple(r) and original not in tuple(r) for r in stored))
        me = await self.req("GET", "/me", token=token)
        self.assertEqual((me["id"], me["name"], me["role"], me["operator"]), (owner, "Planner", "member", False))
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                async with self.mcp(token, mode) as client:
                    identity = await self.call(client, "platform_status")
                    self.assertEqual((identity["user"], identity["name"], identity["role"]), (owner, "Planner", "member"))
        revoked = await self.req("DELETE", f"{path}/{digest}", token=original)
        self.assertIsNotNone(revoked["revoked_at"])
        self.assertNotIn("token", revoked)
        await self.req("PATCH", f"/members/{owner}", {"active": False})
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1") as http:
            for credential in (None, "Basic abc", "Bearer", "Bearer ", "Bearer unknown", f"Bearer {digest}",
                               f"Bearer {token}", f"Bearer {original}"):
                headers = {"Authorization": credential} if credential is not None else {}
                for method, endpoint in (("GET", "/api/v1/me"), ("POST", "/mcp")):
                    response = await http.request(method, endpoint, headers=headers)
                    self.assertEqual(response.status_code, 401, endpoint)
                    self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
        await self.req("PATCH", f"/members/{owner}", {"active": True})
        await self.req("GET", "/me", token=original)
        for invalid in (digest, token):
            await self.req("GET", "/me", token=invalid, status=401)
            async with self.http_client(invalid) as http:
                self.assertEqual((await http.post("/mcp")).status_code, 401)

    async def test_member_and_token_administration(self):
        owner, token = await self.member()
        _, manager = await self.member(role="manager")
        _, other = await self.member()
        digest = hashlib.sha256(token.encode()).hexdigest()
        for acting_token in (other, manager):
            for method, path, data in (
                ("POST", "/members", {"id": "new-member"}),
                ("PATCH", f"/members/{owner}", {"name": "Changed"}),
                ("GET", f"/members/{owner}/tokens", None),
                ("POST", f"/members/{owner}/tokens", {}),
                ("DELETE", f"/members/{owner}/tokens/{digest}", None),
            ):
                with self.subTest(method=method, path=path):
                    error = await self.req(method, path, data, token=acting_token, status=403)
                    self.assertEqual(set(error), {"detail"})
                    self.assertIsInstance(error["detail"], str)
        me = await self.req("GET", "/me", token=token)
        self.assertEqual((me["id"], me["name"]), (owner, owner))
        self.assertEqual(len(await self.req("GET", f"/members/{owner}/tokens")), 1)
        await self.req("POST", "/members", {"id": owner}, status=409)

    async def test_manager_actions_require_management_role(self):
        owner, token = await self.member()
        _, manager = await self.member(role="manager")
        version = (await self.version())["id"]
        task = (await self.item(assignee=owner, version_id=version, draft=True))["id"]
        path = f"/items/{task}"
        for method, endpoint, body in (
            ("POST", "/versions", {"label": "Forbidden", "kind": "test"}),
            ("PATCH", f"/versions/{version}", {"status": "developing"}),
            ("POST", f"/versions/{version}/release", {}),
            ("PATCH", path, {"goal": "Changed"}),
            ("POST", path + "/confirm", None),
            ("POST", path + "/approve", {}),
            ("POST", path + "/reject", {"reason": "Rejected"}),
            ("POST", path + "/select", None),
            ("POST", path + "/unselect", None),
            ("POST", path + "/shelve", {"reason": "Shelved"}),
            ("POST", path + "/drop", {"reason": "Dropped"}),
            ("POST", path + "/reopen", {}),
        ):
            with self.subTest(method=method, endpoint=endpoint):
                error = await self.req(method, endpoint, body, token=token, status=403)
                self.assertEqual(set(error), {"detail"})
        self.assertEqual((await self.req("GET", path))["status"], "draft")
        edited = await self.req("PATCH", path, {"goal": "Ready for review"}, token=manager)
        self.assertEqual(edited["goal"], "Ready for review")
        await self.req("POST", path + "/confirm", token=manager)
        await self.req("POST", path + "/claim", {}, token=token)
        await self.req("POST", path + "/submit", {"summary": "Candidate"}, token=token)
        rejected = await self.req("POST", path + "/reject", {"reason": "Changes needed"}, token=manager)
        self.assertEqual((rejected["status"], rejected["returned"]), ("todo", "Changes needed"))

    async def test_unknown_json_fields(self):
        task = (await self.item())["id"]
        for method, path, data in (
            ("POST", "/members", {"id": "invalid", "unexpected": True}),
            ("PATCH", f"/items/{task}", {"status": "checking"}),
            ("POST", f"/items/{task}/breakdown", {"items": [{"title": "Child", "unexpected": "value"}]}),
            ("POST", f"/items/{task}/confirm", {"unexpected": True}),
            ("POST", f"/items/{task}/select", {"unexpected": True}),
            ("POST", f"/items/{task}/unselect", {"unexpected": True}),
        ):
            with self.subTest(method=method, path=path):
                errors = await self.req(method, path, data, status=422)
                self.assertIn("extra_forbidden", [e["type"] for e in errors["detail"]])
        self.assertEqual((await self.req("GET", f"/items/{task}"))["status"], "todo")

    async def test_skill_search_content_and_read_history(self):
        member, token = await self.member()
        task = (await self.item())["id"]
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"AIPM_SKILLS_DIR": temp}):
            guide = Path(temp, "build-guide")
            guide.mkdir()
            entry = b"---\ndescription: publish packages\ntags: [engine, qa]\n---\nBuild guide\n"
            (guide / "SKILL.md").write_bytes(entry)
            extra = "检查构建\r\n".encode()
            (guide / "notes").mkdir()
            (guide / "notes" / "checks.txt").write_bytes(extra)
            other = Path(temp, "publish")
            other.mkdir()
            (other / "SKILL.md").write_text("---\ntags: qa\n---\n", encoding="utf-8")
            async with self.mcp(token) as client:
                found = await self.call(client, "find_skills", query="BUILD publish Engine", tag="Qa")
                self.assertEqual([s["name"] for s in found["skills"]], ["build-guide"])
                self.assertEqual(found["skills"][0]["version"], hashlib.sha256(entry).hexdigest()[:12])
                for query, tag in (("build missing", ""), ("publish", "eng")):
                    result = await self.call(client, "find_skills", query=query, tag=tag)
                    self.assertEqual(result["skills"], [])
                main = await self.call(client, "load_skill", skill="build-guide", task=task)
                self.assertEqual(main["content"], entry.decode())
                skill_version = found["skills"][0]["version"]
                self.assertEqual((main["version"], main["file_version"]), (skill_version, skill_version))
                notes = await self.call(client, "load_skill", skill="build-guide", file="notes/checks.txt", task=task)
                self.assertEqual(notes["content"], extra.decode())
                self.assertEqual(notes["version"], skill_version)
                self.assertEqual(notes["file_version"], hashlib.sha256(extra).hexdigest()[:12])
                for args, expected in (
                    ({"skill": "missing"}, ("现有", "build-guide", "publish")),
                    ({"skill": "build-guide", "file": "../publish/SKILL.md"}, ("可读", "SKILL.md", "notes/checks.txt")),
                ):
                    error = await client.call_tool("load_skill", args)
                    self.assertTrue(error.is_error)
                    for detail in expected:
                        self.assertIn(detail, error.content[0].text)
            linked = await self.item(title="Explicit skill assignment", skills=["build-guide"])
            catalog = await self.req("GET", "/skills", token=token)
            guide_items = next(s["items"] for s in catalog["skills"] if s["name"] == "build-guide")
            self.assertIn({"id": linked["id"], "title": linked["title"]}, guide_items)
            self.assertNotIn(task, [row["id"] for row in guide_items])
            reads = [r for r in catalog["reads"] if r["by"]["id"] == member]
            self.assertEqual(
                [(r["item_id"], r["skill"], r["file"], r["version"]) for r in reads],
                [(task, "build-guide", "notes/checks.txt", notes["file_version"]),
                 (task, "build-guide", "SKILL.md", main["file_version"])],
            )
            events = await self.req("GET", f"/events?item={task}", token=token)
            read_events = [e for e in events if e["kind"] == "skill.read"]
            self.assertEqual([(e["actor"]["id"], e["via"]) for e in read_events], [(member, "mcp"), (member, "mcp")])
            self.assertEqual([e["data"] for e in read_events], [
                {"file": notes["file"], "version": notes["file_version"]},
                {"file": main["file"], "version": main["file_version"]},
            ])

    async def test_viewer_reads_skills_and_leaves_no_trace(self):
        member, token = await self.member()
        bot, viewer = await self.member(role="viewer")
        task = (await self.item())["id"]
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"AIPM_SKILLS_DIR": temp}):
            guide = Path(temp, "viewer-guide")
            guide.mkdir()
            (guide / "SKILL.md").write_text("---\ndescription: for the bot\n---\nGuide\n", encoding="utf-8")
            async with self.mcp(viewer) as client:
                # Kept when the platform started: the viewer's read-only transaction has nothing to add.
                main = await self.call(client, "load_skill", skill="viewer-guide", task=task)
                self.assertEqual((main["content"], main["current"]), ("---\ndescription: for the bot\n---\nGuide\n", True))
                self.assertEqual([v["version"] for v in main["versions"]], [main["file_version"]])
                # Written after startup, so nobody has kept it: the viewer still reads what is on disk.
                (guide / "late.txt").write_text("late\n", encoding="utf-8")
                late = await self.call(client, "load_skill", skill="viewer-guide", file="late.txt")
                self.assertEqual((late["content"], late["current"], late["versions"]), ("late\n", True, []))
                old = await self.call(client, "load_skill", skill="viewer-guide", version=main["file_version"])
                self.assertEqual(old["content"], main["content"])
            catalog = await self.req("GET", "/skills", token=token)
            self.assertEqual([r for r in catalog["reads"] if r["by"]["id"] == bot], [])
            events = await self.req("GET", f"/events?item={task}", token=token)
            self.assertEqual([e for e in events if e["kind"] == "skill.read"], [])
            async with self.mcp(token) as client:
                # The next member to read it keeps the version the viewer could not, and is noted as usual.
                again = await self.call(client, "load_skill", skill="viewer-guide", file="late.txt", task=task)
                self.assertEqual([v["version"] for v in again["versions"]], [late["file_version"]])
            catalog = await self.req("GET", "/skills", token=token)
            self.assertEqual(
                [(r["item_id"], r["file"]) for r in catalog["reads"] if r["by"]["id"] == member], [(task, "late.txt")],
            )

    async def test_skill_versions_at_startup_and_on_reads(self):
        member, token = await self.member()
        task = (await self.item())["id"]
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        guide = Path(directory, "kept-guide")
        guide.mkdir()
        (guide / "SKILL.md").write_text("---\ndescription: 构建\n---\n正文", encoding="utf-8")
        file = guide / "checks.txt"
        file.write_bytes(b"startup\r\n")
        startup = hashlib.sha256(file.read_bytes()).hexdigest()[:12]
        args = {"skill": guide.name, "file": file.name}
        path = f"/skills/{guide.name}?file={file.name}"

        async with self.mcp(token) as client:
            file.write_bytes(b"read through MCP")
            first = await self.req("GET", f"{path}&version={startup}")
            self.assertEqual((first["content"], first["file_version"], first["current"]), ("startup\r\n", startup, False))
            self.assertEqual(first["name"], guide.name)
            self.assertEqual(first["description"], "构建")
            self.assertEqual([(v["version"], v["current"], v["reads"]) for v in first["versions"]], [(startup, False, 0)])
            self.assertTrue(first["versions"][0]["first_seen"])

            used = await self.call(client, "load_skill", **args, task=task)
            current = used["file_version"]
            self.assertTrue(used["current"])
            self.assertEqual(used["versions"][0]["reads"], 1)
            used_again = await self.call(client, "load_skill", **args, task=task)
            self.assertEqual(
                [(v["version"], v["current"], v["reads"]) for v in used_again["versions"]],
                [(current, True, 2), (startup, False, 0)],
            )
            self.assertEqual(used_again["versions"][0]["first_seen"], used["versions"][0]["first_seen"])
            history = await self.call(client, "load_skill", **args, version=current)
            self.assertTrue(history["current"])  # It is the text on disk now, yet looking it up by fingerprint is not a use.
            self.assertEqual(history["versions"], used_again["versions"])
            await self.tool_refused(client, "load_skill", "工作项", **args, version=startup, task=task)
            missing = await self.req("GET", f"{path}&version=000000000000", status=404)
            self.assertIn("这一版的留底", missing["detail"])

            file.write_bytes(b"read through web")
            web = await self.req("GET", path)
            self.assertTrue(web["current"])
            self.assertEqual(web["versions"][0]["reads"], 0)
            file.unlink()
            history = await self.call(client, "load_skill", **args, version=web["file_version"])
            self.assertEqual(history["content"], "read through web")
            self.assertFalse(history["current"])
            self.assertFalse(any(v["current"] for v in history["versions"]))
            self.assertEqual((await self.call(client, "load_skill", **args, version=startup))["content"], "startup\r\n")

        reads = (await self.req("GET", "/skills"))["reads"]
        self.assertEqual([r["version"] for r in reads if r["by"]["id"] == member], [current, current])
        events = await self.req("GET", f"/events?actor={member}")
        self.assertEqual([e["data"]["version"] for e in events if e["kind"] == "skill.read"], [current, current])

    async def test_skill_history_list_is_limited_but_earlier_text_is_kept(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        guide = Path(directory, "long-history")
        guide.mkdir()
        file = guide / "SKILL.md"
        path = f"/skills/{guide.name}"
        digests = []
        for index in range(21):
            file.write_bytes(f"content {index}".encode())
            view = await self.req("GET", path)
            digests.append(view["file_version"])
        self.assertEqual([v["version"] for v in view["versions"]], digests[:0:-1])
        earlier = await self.req("GET", f"{path}?version={digests[0]}")
        self.assertEqual(earlier["content"], "content 0")

    async def test_skill_snapshot_failure_allows_startup(self):
        with patch("hub.app.skills.keep_library", side_effect=RuntimeError("测试读取失败")), self.assertLogs("hub.skills"):
            async with self.app.router.lifespan_context(self.app):
                self.assertEqual((await self.http.get("/health")).status_code, 200)

    async def test_skill_snapshot_skips_unreadable_files(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        guide = Path(directory, "mixed-library")
        guide.mkdir()
        (guide / "SKILL.md").write_bytes(b"Guide")
        (guide / "a.bin").write_bytes(b"\xff")
        file = guide / "b.txt"
        file.write_bytes(b"Unread text")
        digest = hashlib.sha256(file.read_bytes()).hexdigest()[:12]
        # A file the platform does not hand out is skipped quietly: it is expected, not a fault.
        with self.assertNoLogs("hub.skills", level="WARNING"):
            async with self.app.router.lifespan_context(self.app):
                file.unlink()
                result = await self.req("GET", f"/skills/{guide.name}?file=b.txt&version={digest}")
                self.assertEqual(result["content"], "Unread text")

    async def test_skill_catalog_limits_keep_the_entry_readable(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"AIPM_SKILLS_DIR": temp}):
            guide = Path(temp, "guide")
            guide.mkdir()
            (guide / "SKILL.md").write_bytes(b"Guide")
            for i in range(200):
                (guide / f"{i:03}.txt").touch()
            (guide / "000.txt").write_bytes(b"x" * (512 * 1024 + 1))
            (guide / "001.txt").write_bytes(b"y" * (512 * 1024))
            entry = await self.req("GET", "/skills/guide")
            self.assertEqual(entry["content"], "Guide")
            self.assertEqual(len(entry["files"]), 200)
            self.assertEqual(entry["files"][0], "SKILL.md")
            await self.req("GET", "/skills/guide?file=000.txt", status=413)
            allowed = await self.req("GET", "/skills/guide?file=001.txt")
            self.assertEqual(len(allowed["content"]), 512 * 1024)

    async def test_skill_catalog_stays_within_each_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp, "library")
            guide = library / "guide"
            guide.mkdir(parents=True)
            (guide / "SKILL.md").write_bytes(b"Guide")
            shared = Path(temp, "other-fixture")
            shared.mkdir()
            (shared / "SKILL.md").write_bytes(b"Other fixture")
            for link in (library / "alias", guide / "nested"):
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(shared), str(link))
                else:
                    link.symlink_to(shared, target_is_directory=True)
            with patch.dict(os.environ, {"AIPM_SKILLS_DIR": str(library)}):
                result = await self.req("GET", "/skills")
                self.assertEqual([(s["name"], s["files"]) for s in result["skills"]], [("guide", ["SKILL.md"])])

    async def tool_refused(self, client, tool, message, **args):
        result = await client.call_tool(tool, args)
        self.assertTrue(result.is_error, result.content)
        self.assertIn(message, result.content[0].text)

    async def test_mcp_create_edit_and_find_tasks(self):
        owner, token = await self.member(name="构建负责人")
        reviewer, manager = await self.member(role="manager")
        version = (await self.version())["id"]
        async with self.mcp(manager) as client:
            created = await self.call(client, "create_task", title="Parent", version=version, assignee=owner)
            self.assertEqual(created["task"]["status"], "todo")
            self.assertIn("等待 构建负责人 认领", created["next"])
            self.assertNotIn("claim_task", created["next"])
            parent = created["task"]["id"]

        async with self.mcp(token) as client:
            created = await self.call(
                client, "create_task", title="Build", version=version, parent=parent, assignee=owner,
                goal="Ship the fix", checks=["Smoke test"], depends_on=[parent],
            )
            task = created["task"]["id"]
            self.assertEqual((created["task"]["status"], created["task"]["created_by"]["id"]), ("todo", owner))
            self.assertIn(parent, created["next"])
            self.assertIn("尚未完成", created["next"])
            self.assertNotIn("claim_task", created["next"])
            proposed = await self.call(client, "create_task", title="Verify", parent=parent, assignee=reviewer)
            draft = proposed["task"]["id"]
            self.assertEqual(proposed["task"]["status"], "draft")
            for word in ("草案", "管理者", "确认", "认领"):
                self.assertIn(word, proposed["next"])
            ready = await self.call(client, "create_task", title="Triage", parent=parent)
            self.assertIn("可用 claim_task 认领", ready["next"])
            unassigned = ready["task"]["id"]
            for filters, expected in (
                ({"assignee": reviewer}, draft),
                ({"mine": False, "assignee": "-"}, unassigned),
                ({"mine": False, "status": ["draft"], "assignee": reviewer}, draft),
            ):
                listing = await self.call(client, "find_tasks", parent=parent, **filters)
                self.assertEqual([row["id"] for row in listing["tasks"]], [expected])

            await self.tool_refused(client, "edit_task", "修改", task=task)
            await self.tool_refused(client, "edit_task", "管理者", task=task, assignee=reviewer)
            edited = await self.call(client, "edit_task", task=task, title="Build fix")
            self.assertEqual((edited["version"]["id"], edited["parent_id"], edited["assignee"]["id"]),
                             (version, parent, owner))
            cleared = await self.call(client, "edit_task", task=task, version="-", parent="-", assignee="-")
            self.assertEqual((cleared["version"], cleared["parent_id"], cleared["assignee"]), (None, None, None))
            self.assertEqual((cleared["title"], cleared["goal"], cleared["checks"], cleared["depends_on_ids"]),
                             ("Build fix", "Ship the fix", ["Smoke test"], [parent]))

            overview = await self.call(client, "get_overview")
            self.assertEqual([row["id"] for row in overview["proposed"]], [draft])
            full = await self.req("GET", "/overview", token=token)
            self.assertEqual(overview["events"], full["events"][:12])
            team = (await self.call(client, "find_members"))["members"]
            workload = {row["member"]["id"]: row["counts"] for row in team}
            self.assertEqual(workload[reviewer], {"draft": 1, "todo": 0, "doing": 0, "reviewing": 0})
            self.assertEqual(workload[owner]["todo"], 1)

        async with self.mcp(manager) as client:
            managed = await self.call(client, "edit_task", task=task, assignee=reviewer, checks=[], depends_on=[])
            self.assertEqual((managed["assignee"]["id"], managed["checks"], managed["depends_on_ids"]),
                             (reviewer, [], []))

    async def test_mcp_find_tasks_defaults_filters_and_more(self):
        owner, token = await self.member()
        other_name = "查找执行者"
        other, worker = await self.member(name=other_name)
        version = (await self.version())["id"]
        parent = (await self.item(version_id=version))["id"]
        unscheduled = (await self.item(assignee=owner))["id"]
        own = (await self.item(assignee=owner, parent_id=parent))["id"]
        todo = (await self.item(assignee=other, parent_id=parent))["id"]
        doing = (await self.item(assignee=other, parent_id=parent))["id"]
        await self.req("POST", f"/items/{doing}/claim", {}, token=worker)

        async with self.mcp(token) as client:
            search = next(tool for tool in (await client.list_tools()).tools if tool.name == "find_tasks")
            variants = search.input_schema["properties"]["status"]["anyOf"]
            statuses = next(option["items"]["enum"] for option in variants if option["type"] == "array")
            self.assertCountEqual(statuses, ITEM_STATUSES)
            await self.tool_refused(client, "find_tasks", "工作项状态请填列表", status=["typo"])
            for filters, expected in (
                ({}, [unscheduled, own]),
                ({"query": "   "}, [unscheduled, own]),
                ({"query": doing}, [doing]),
                ({"parent": parent}, [own, todo, doing]),
                # Looking at someone else shows what they have in hand, not only what they could claim.
                ({"assignee": other}, [todo, doing]),
                ({"assignee": other_name}, [todo, doing]),
                ({"assignee": other_name, "status": ["todo"]}, [todo]),
                # An empty list is how some hosts send "not given", so it keeps the defaults.
                ({"status": []}, [unscheduled, own]),
                ({"assignee": other_name, "status": []}, [todo, doing]),
                ({"assignee": other, "mine": True}, [unscheduled, own]),
                ({"query": doing, "mine": True}, []),
                ({"parent": parent, "status": ["doing"]}, [doing]),
                ({"version": version}, [own]),
                ({"version": "-"}, [unscheduled]),
            ):
                with self.subTest(filters=filters):
                    found = await self.call(client, "find_tasks", **filters)
                    self.assertEqual([task["id"] for task in found["tasks"]], expected)
                    self.assertEqual(found["count"], len(expected))
                    self.assertFalse(found["more"])
            # Nobody's work: what anyone could claim. Other tests leave such items behind too.
            loose = (await self.call(client, "find_tasks", assignee="-", limit=100))["tasks"]
            self.assertIn(parent, [task["id"] for task in loose])
            self.assertTrue(all(task["assignee"] is None and task["status"] == "todo" for task in loose))
            for limit, more in ((2, True), (3, False)):
                page = await self.call(client, "find_tasks", parent=parent, limit=limit)
                self.assertEqual([task["id"] for task in page["tasks"]], [own, todo, doing][:limit])
                self.assertEqual((page["count"], page["more"]), (limit, more))

    async def test_mcp_member_names_for_work_and_activity(self):
        name = "负责验收"
        owner, worker = await self.member(name=name)
        same_name = "同名成员"
        first, _ = await self.member(name=same_name)
        second, _ = await self.member(name=same_name)
        async with self.mcp(self.operator_token) as client:
            created = await self.call(client, "create_task", title="验收", assignee=name)
            task = created["task"]["id"]
            self.assertEqual(created["task"]["assignee"]["id"], owner)
            await self.call(client, "edit_task", task=task, assignee=first)
            edited = await self.call(client, "edit_task", task=task, assignee=name)
            self.assertEqual(edited["assignee"]["id"], owner)
            await self.req("POST", f"/items/{task}/comment", {"body": "已验收"}, token=worker)
            trail = await self.call(client, "find_activity", task=task, member=name)
            self.assertEqual([event["body"] for event in trail["events"]], ["已验收"])

            flow = (await self.call(client, "save_pipeline", name="查找执行者的流程", steps=[{"name": "验收"}]))["id"]
            for reference in (same_name, "未登记的成员"):
                for tool, args in (
                    ("create_task", {"title": "验收", "assignee": reference}),
                    ("edit_task", {"task": task, "assignee": reference}),
                    ("find_tasks", {"assignee": reference}),
                    ("find_activity", {"member": reference}),
                    ("apply_pipeline", {"task": task, "pipeline": flow, "assignees": {"1": reference}}),
                    ("create_task", {"title": "流水线", "pipeline": flow, "pipeline_assignees": {"1": reference}}),
                    ("propose_breakdown", {"task": task, "items": [{"title": "核对", "assignee": reference}]}),
                ):
                    with self.subTest(tool=tool, reference=reference):
                        reply = await client.call_tool(tool, args)
                        self.assertTrue(reply.is_error, reply.content)
                        message = reply.content[0].text
                        self.assertIn(reference, message)
                        for clue in ((first, second) if reference == same_name else ("find_members",)):
                            self.assertIn(clue, message)

            await self.req("PATCH", f"/members/{owner}", {"active": False})
            history = await self.call(client, "find_activity", task=task, member=owner)
            self.assertEqual(history, trail)
            assigned = await self.call(client, "find_tasks", assignee=owner)
            self.assertEqual([item["id"] for item in assigned["tasks"]], [task])

    async def test_mcp_task_states_comments_and_activity(self):
        owner, token = await self.member()
        _, manager = await self.member(role="manager")
        version = (await self.version())["id"]
        task = (await self.item(assignee=owner, version_id=version))["id"]
        other = (await self.item(version_id=version))["id"]
        async with self.mcp(token) as client:
            await self.tool_refused(client, "change_task_state", "管理者", task=task, state="shelved", reason="Delay")
            for body in ("Which build?", "Who verifies?"):
                detail = await self.call(client, "comment_task", task=task, body=body)
                event = detail["events"][0]
                self.assertEqual((event["kind"], event["body"], event["actor"]["id"], event["via"]),
                                 ("comment", body, owner, "mcp"))
            await self.call(client, "comment_task", task=other, body="Another question")

        async with self.mcp(manager) as client:
            for state in ("shelved", "todo", "dropped", "todo"):
                changed = await self.call(client, "change_task_state", task=task, state=state, reason="Scope review")
                self.assertEqual(changed["status"], state)
            filters = {"task": task, "version": version, "member": owner}
            trail = (await self.call(client, "find_activity", **filters))["events"]
            self.assertEqual([row["body"] for row in trail], ["Who verifies?", "Which build?"])
            latest = await self.call(client, "find_activity", limit=1, **filters)
            self.assertEqual(latest["events"], trail[:1])
            wrong_version = (await self.version())["id"]
            self.assertEqual((await self.call(client, "find_activity", task=task, version=wrong_version))["events"], [])

    async def test_reading_claimed_work_says_where_to_put_your_own(self):
        owner, token = await self.member()
        _, other = await self.member()
        task = (await self.item(assignee=owner))["id"]
        async with self.mcp(token) as client:
            self.assertNotIn("notice", await self.call(client, "get_task", task=task))
            await self.call(client, "claim_task", task=task)
            self.assertNotIn("notice", await self.call(client, "get_task", task=task))
        async with self.mcp(other) as client:
            notice = (await self.call(client, "get_task", task=task))["notice"]
            self.assertIn(f'parent="{task}"', notice)

    async def test_work_items_named_in_comments_and_progress_hear_of_it(self):
        owner, token = await self.member()
        task = (await self.item(assignee=owner))["id"]
        named = (await self.item())["id"]
        child = (await self.item(parent_id=task))["id"]
        async with self.mcp(token) as client:
            await self.call(client, "claim_task", task=task)
            await self.call(client, "update_task", task=task, note=f"排查发现 {named} 有残留，{child} 和 {task} 正常，TASK-999999 不存在")
            await self.call(client, "comment_task", task=task, body=f"{named} 还要再看")
            heard = [e for e in (await self.call(client, "get_task", task=named))["events"] if e["kind"] == "mentioned"]
            self.assertEqual([(e["data"], e["actor"]["id"]) for e in heard], [({"from": task, "where": "progress"}, owner)])
            self.assertIn(named, heard[0]["body"])
            for quiet in (child, task):
                kinds = [e["kind"] for e in (await self.call(client, "get_task", task=quiet))["events"]]
                self.assertNotIn("mentioned", kinds)

    async def test_version_start_dates_through_rest_and_mcp(self):
        invalid = await self.req("POST", "/versions", {
            "label": "测试版本", "kind": "test", "starts_on": "2026-12-06", "planned_on": "2026-12-05",
        }, status=422)
        self.assertEqual(invalid["detail"], "开始日期不能晚于计划日期")
        version = await self.version(starts_on="2026-12-05", planned_on="2026-12-05")
        self.assertEqual(version["starts_on"], "2026-12-05")
        path = f"/versions/{version['id']}"
        for change in ({"starts_on": "2026-12-06"}, {"planned_on": "2026-12-04"}):
            with self.subTest(change=change):
                refused = await self.req("PATCH", path, change, status=422)
                self.assertEqual(refused["detail"], "开始日期不能晚于计划日期")
                self.assertEqual((await self.req("GET", path))["version"], version)
        edited = await self.req("PATCH", path, {"starts_on": "2026-12-07", "planned_on": "2026-12-10"})
        self.assertEqual(edited["version"]["starts_on"], "2026-12-07")
        self.assertEqual(edited["events"][0]["kind"], "version.edited")
        self.assertCountEqual(edited["events"][0]["data"]["fields"], ["starts_on", "planned_on"])
        cleared = await self.req("PATCH", path, {"starts_on": None})
        self.assertIsNone(cleared["version"]["starts_on"])
        self.assertEqual(cleared["version"]["planned_on"], "2026-12-10")

        async with self.mcp(self.operator_token) as client:
            created = await self.call(client, "create_version", label="热更", kind="hotfix", starts_on="2026-12-05")
            self.assertEqual(created["version"]["starts_on"], "2026-12-05")
            for value, expected in (("2026-12-06", "2026-12-06"), ("-", None)):
                edited = await self.call(client, "edit_version", version=created["version"]["id"], starts_on=value)
                self.assertEqual(edited["version"]["starts_on"], expected)
                self.assertEqual(edited["events"][0]["data"]["fields"], ["starts_on"])

    async def test_version_freeze_times_through_rest_and_mcp(self):
        def local(value):  # a time written without a zone is meant on the platform machine's clock
            return datetime.fromisoformat(value).astimezone()

        def moment(version):
            return datetime.fromisoformat(version["freezes_at"])

        for dates, message in (
            ({"starts_on": "2026-12-06", "freezes_at": "2026-12-05T18:00"}, "开始日期不能晚于预期封版时间"),
            ({"freezes_at": "2026-12-11T00:30", "planned_on": "2026-12-10"}, "预期封版时间不能晚于计划日期"),
        ):
            with self.subTest(dates=dates):
                invalid = await self.req("POST", "/versions", {"label": "测试版本", "kind": "test", **dates}, status=422)
                self.assertEqual(invalid["detail"], message)
        await self.req("POST", "/versions", {"label": "只写了日期", "kind": "test", "freezes_at": "2026-12-08"}, status=422)
        self.assertIsNone((await self.version())["freezes_at"])
        version = await self.version(starts_on="2026-12-05", freezes_at="2026-12-08T18:30", planned_on="2026-12-10")
        self.assertEqual(moment(version), local("2026-12-08T18:30"))
        # The hour reads as it was planned: reported on the platform machine's clock, not in UTC.
        self.assertEqual(moment(version).utcoffset(), local("2026-12-08T18:30").utcoffset())
        path = f"/versions/{version['id']}"
        listed = {row["id"]: row for row in await self.req("GET", "/versions")}
        self.assertEqual(listed[version["id"]]["freezes_at"], version["freezes_at"])
        for change, message in (
            ({"freezes_at": "2026-12-04T23:59"}, "开始日期不能晚于预期封版时间"),
            ({"freezes_at": "2026-12-11T00:00"}, "预期封版时间不能晚于计划日期"),
            ({"starts_on": "2026-12-09"}, "开始日期不能晚于预期封版时间"),
            ({"planned_on": "2026-12-07"}, "预期封版时间不能晚于计划日期"),
        ):
            with self.subTest(change=change):
                refused = await self.req("PATCH", path, change, status=422)
                self.assertEqual(refused["detail"], message)
                self.assertEqual((await self.req("GET", path))["version"], version)
        # Any hour of the planned day will do, and a time that names its zone is taken as written.
        aware = local("2026-12-10T23:59").astimezone(timezone.utc).isoformat()
        edited = await self.req("PATCH", path, {"freezes_at": aware})
        self.assertEqual(moment(edited["version"]), local("2026-12-10T23:59"))
        self.assertEqual(edited["events"][0]["kind"], "version.edited")
        self.assertEqual(edited["events"][0]["data"]["fields"], ["freezes_at"])
        same = await self.req("PATCH", path, {"freezes_at": "2026-12-10T23:59"})
        self.assertEqual(same["events"], edited["events"])
        # The expected time is a plan only: entering the freeze stage neither needs it nor rewrites it.
        frozen = await self.req("PATCH", path, {"status": "frozen"})
        self.assertEqual(frozen["version"]["status"], "frozen")
        self.assertEqual(moment(frozen["version"]), local("2026-12-10T23:59"))
        cleared = await self.req("PATCH", path, {"freezes_at": None})
        self.assertIsNone(cleared["version"]["freezes_at"])
        self.assertEqual(cleared["version"]["planned_on"], "2026-12-10")

        async with self.mcp(self.operator_token) as client:
            created = await self.call(client, "create_version", label="热更", kind="hotfix", freezes_at="2026-12-05T18:00")
            self.assertEqual(moment(created["version"]), local("2026-12-05T18:00"))
            for value in ("2026-12-06T09:30", "2026-12-07 20:00"):
                edited = await self.call(client, "edit_version", version=created["version"]["id"], freezes_at=value)
                self.assertEqual(moment(edited["version"]), local(value))
                self.assertEqual(edited["events"][0]["data"]["fields"], ["freezes_at"])
            bare = await client.call_tool("edit_version", {"version": created["version"]["id"], "freezes_at": "2026-12-08"})
            self.assertTrue(bare.is_error)
            self.assertIn("要写到几点", str(bare.content))
            cleared = await self.call(client, "edit_version", version=created["version"]["id"], freezes_at="-")
            self.assertIsNone(cleared["version"]["freezes_at"])

    async def test_item_start_dates_through_rest_and_mcp(self):
        version = await self.version(starts_on="2026-12-05", planned_on="2026-12-10")
        item = await self.item(version_id=version["id"], starts_on="2026-12-01")
        self.assertEqual(item["starts_on"], "2026-12-01")
        path = f"/items/{item['id']}"
        edited = await self.req("PATCH", path, {"starts_on": "2026-12-11"})
        self.assertEqual(edited["starts_on"], "2026-12-11")
        self.assertEqual(edited["events"][0]["kind"], "edited")
        self.assertEqual(edited["events"][0]["data"]["fields"], {"starts_on": ["2026-12-01", "2026-12-11"]})
        cleared = await self.req("PATCH", path, {"starts_on": None})
        self.assertIsNone(cleared["starts_on"])
        self.assertEqual(cleared["events"][0]["data"]["fields"], {"starts_on": ["2026-12-11", None]})

        async with self.mcp(self.operator_token) as client:
            result = await self.call(client, "create_task", title="更新配置", starts_on="2026-12-05")
            task = result["task"]
            self.assertEqual(task["starts_on"], "2026-12-05")
            for value, expected in (("2026-12-06", "2026-12-06"), ("-", None)):
                task = await self.call(client, "edit_task", task=task["id"], starts_on=value)
                self.assertEqual(task["starts_on"], expected)
            scheduled = await self.call(client, "edit_task", task=task["id"], starts_on="2026-12-07")
            self.assertEqual(scheduled["events"][0]["data"]["fields"], {"starts_on": [None, "2026-12-07"]})

    async def test_mcp_version_content_and_stages(self):
        _, token = await self.member()
        _, manager = await self.member(role="manager")
        async with self.mcp(manager) as client:
            created = await self.call(client, "create_version", label="Test build", kind="test", batch="A",
                                      planned_on="2026-12-10", notes="Internal")
            version = created["version"]["id"]
            path = f"/versions/{version}"
            self.assertEqual(created, await self.req("GET", path))
            self.assertEqual(created["version"]["planned_on"], "2026-12-10")

        async with self.mcp(token) as client:
            await self.tool_refused(client, "create_version", "管理者", label="New release", kind="release")
            await self.tool_refused(client, "edit_version", "管理者", version=version, notes="Override")

        async with self.mcp(manager) as client:
            edited = await self.call(client, "edit_version", version=version, stage="developing", label="Hotfix",
                                     kind="hotfix", batch="B", notes="Ready")
            row = edited["version"]
            self.assertEqual((row["label"], row["kind"], row["batch"], row["notes"], row["status"], row["planned_on"]),
                             ("Hotfix", "hotfix", "B", "Ready", "developing", "2026-12-10"))
            for value, expected in (("2026-12-12", "2026-12-12"), ("-", None)):
                edited = await self.call(client, "edit_version", version=version, planned_on=value)
                self.assertEqual(edited["version"]["planned_on"], expected)
            await self.tool_refused(client, "edit_version", "请至少填一个要修改的字段", version=version)
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            stage = tools["edit_version"].input_schema["properties"]["stage"]
            self.assertEqual(
                stage["anyOf"][0]["enum"],
                ["planning", "developing", "frozen", "accepting", "reviewed", "blocked", "shelved", "dropped"],
            )
            await self.tool_refused(client, "edit_version", "标记已发布", version=version, stage="released")
            # A frozen version takes nothing new: a manager is told to reopen it, an executor whom to ask or where else to file.
            await self.call(client, "edit_version", version=version, stage="frozen")
            await self.tool_refused(
                client, "create_task", "范围已定。要加内容，先把版本调回开发中", version=version, title="冻结后加活",
            )
            async with self.mcp(token) as executor:
                await self.tool_refused(
                    executor, "create_task", "请管理者先把版本调回开发中，或者排到其他版本", version=version, title="冻结后加活",
                )
            await self.call(client, "edit_version", version=version, stage="developing")

            task = (await self.item(version_id=version))["id"]
            item_path = f"/items/{task}"
            await self.req("POST", item_path + "/claim", {})
            await self.req("POST", item_path + "/submit", {"summary": "Ready"})
            await self.req("POST", item_path + "/approve", {}, token=await self.reviewer())
            await self.req("POST", item_path + "/select")
            await self.req("POST", path + "/release", {})
            async def check_listing(status):
                current = await self.call(client, "get_version")
                self.assertNotIn(version, [row["id"] for row in current["versions"]])
                history = await self.call(client, "get_version", released=True)
                self.assertIn((version, status), [(row["id"], row["status"]) for row in history["versions"]])

            await check_listing("released")
            await self.tool_refused(client, "create_task", "新内容请排到其他版本", version=version, title="后续工作")
            reviewed = await self.call(client, "edit_version", version=version, stage="reviewed")
            self.assertEqual(reviewed["version"]["status"], "reviewed")
            await check_listing("reviewed")
            full = await self.req("GET", path)
            self.assertGreater(len(full["events"]), 12)
            self.assertEqual(reviewed, {**full, "events": full["events"][:12]})
        async with self.mcp(token) as client:
            # An executor can file new work in another version too, so the hint does not send them to a manager.
            await self.tool_refused(client, "create_task", "范围已定。新内容请排到其他版本", version=version, title="后续工作")


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(temporary_database("0001"))
        skills = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": skills}))

    async def test_legacy_assignees_and_ids_survive_round_trip(self):
        config = Config(str(ROOT / "alembic.ini"))
        engine = database_engine()
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO release_versions VALUES ('V-1', 'Existing version', 'test')"))
            conn.execute(text("INSERT INTO work_items (id, title, version_id, assignee) "
                              "VALUES (:id, 'Old item', 'V-1', :person)"),
                         [{"id": "TASK-1", "person": "Old User"}, {"id": "legacy", "person": "Old User"},
                          {"id": "free", "person": None}, {"id": "legacy-2", "person": "李"}])
        for cycle in (1, 2):
            with self.subTest(upgrade=cycle):
                command.upgrade(config, "head")
                with engine.connect() as conn:
                    self.assertEqual(conn.scalar(text("SELECT version_num FROM alembic_version")), SCHEMA_REVISION)
                    members = conn.execute(text("SELECT id, name, role FROM members"))
                    self.assertEqual({tuple(r) for r in members}, {("Old User", "Old User", "member"), ("李", "李", "member")})
                if cycle == 1:
                    command.downgrade(config, "0001")
                    with engine.connect() as conn:
                        self.assertEqual(conn.scalar(text("SELECT version_num FROM alembic_version")), "0001")
                        self.assertIsNone(conn.scalar(text("SELECT to_regclass('members')")))
                        self.assertEqual(dict(conn.execute(text("SELECT id, assignee FROM work_items")).all()),
                                         {"TASK-1": "Old User", "legacy": "Old User", "free": None, "legacy-2": "李"})
        async with serving() as http:
            http.headers["Authorization"] = "Bearer service-test-token"
            version = await http.post("/api/v1/versions", json={"label": "Next", "kind": "test"})
            self.assertEqual(version.status_code, 201, version.text)
            item = await http.post("/api/v1/items", json={"title": "Next item"})
            self.assertEqual(item.status_code, 201, item.text)

