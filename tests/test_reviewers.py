"""Named reviewers on work items and pipeline steps."""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx2

from hub.app import create_app
from tests.support import temporary_database


class ReviewerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"AIPM_TOKEN": "test-admin", "AIPM_ACTOR": "admin"}))
        self.app = create_app()
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:18765/api/v1/",
            headers={"Authorization": "Bearer test-admin"},
        ))
        self.tokens = {}
        self.people = {}
        for name, role in (("worker", "member"), ("art", "member"), ("lead", "manager"), ("other", "manager")):
            member = f"{name}-{uuid4().hex[:8]}"
            await self.call("post", "members", {"id": member, "name": member, "role": role}, status=201)
            self.tokens[name] = (await self.call("post", f"members/{member}/tokens", {}, status=201))["token"]
            self.people[name] = member

    async def call(self, method, path, data=None, *, by=None, status=200):
        headers = {"Authorization": "Bearer " + self.tokens[by]} if by else {}
        response = await self.http.request(method.upper(), path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text[:600])
        return response.json()

    async def delivered(self, **fields):
        item = (await self.call("post", "items", {"title": "检查", "assignee": self.people["worker"], **fields}, status=201))["id"]
        await self.call("post", f"items/{item}/claim", {}, by="worker")
        await self.call("post", f"items/{item}/submit", {"summary": "完成"}, by="worker")
        return item

    async def test_a_problem_raised_at_review_leaves_the_item_in_review(self):
        art, worker = self.people["art"], self.people["worker"]
        item = await self.delivered(reviewers=[art])
        tags = ["审核问题", "缺陷/BUG"]
        # A reviewer who is a plain member proposes it for the executor: a draft until a manager confirms.
        raised = await self.call(
            "post", "items", {"title": "红点不消失", "parent_id": item, "assignee": worker, "tags": tags}, by="art", status=201,
        )
        self.assertEqual(raised["status"], "draft")
        direct = await self.call("post", "items", {"title": "边框错位", "parent_id": item, "assignee": worker, "tags": tags}, status=201)
        self.assertEqual(direct["status"], "todo")
        self.assertEqual((await self.call("get", f"items/{item}"))["status"], "reviewing")
        # The board lists them for anyone, each with the item it was found on and who raised it.
        board = await self.call("get", "issues", by="worker")
        self.assertEqual(board["tag"], "审核问题")
        rows = {row["id"]: row for row in board["issues"]}
        self.assertEqual(rows[raised["id"]]["source"]["id"], item)
        self.assertEqual(rows[raised["id"]]["source"]["status"], "reviewing")
        self.assertEqual(rows[raised["id"]]["raised_by"]["id"], art)
        self.assertEqual(rows[direct["id"]]["assignee"]["id"], worker)
        # One raised without an item under review has no source; work without the tag stays off the board.
        loose = await self.call("post", "items", {"title": "验收时发现", "tags": ["审核问题"]}, status=201)
        plain = await self.call("post", "items", {"title": "普通缺陷", "tags": ["缺陷/BUG"]}, status=201)
        rows = {row["id"]: row for row in (await self.call("get", "issues"))["issues"]}
        self.assertIsNone(rows[loose["id"]]["source"])
        self.assertNotIn(plain["id"], rows)
        # The item under review can still pass while its problems are open.
        self.assertEqual((await self.call("post", f"items/{item}/approve", {"note": ""}, by="art"))["status"], "done")
        rows = {row["id"]: row for row in (await self.call("get", "issues"))["issues"]}
        self.assertEqual(rows[direct["id"]]["source"]["status"], "done")

    async def test_named_reviewers_decide(self):
        art, lead, other, worker = (self.people[name] for name in ("art", "lead", "other", "worker"))
        # Only a manager names reviewers; names and ids both work, and repeats fold.
        await self.call("post", "items", {"title": "自己指定", "reviewers": [art]}, by="worker", status=403)
        await self.call("post", "items", {"title": "找不到人", "reviewers": ["nobody"]}, status=422)
        item = await self.delivered(reviewers=[art, lead, art])
        detail = await self.call("get", f"items/{item}")
        self.assertEqual([person["id"] for person in detail["reviewers"]], [art, lead])
        # It shows up for each reviewer, whatever their role, and not for a manager who was not named.
        self.assertEqual([row["id"] for row in (await self.call("get", "overview", by="art"))["to_review"]], [item])
        self.assertEqual((await self.call("get", "overview", by="other"))["to_review"], [])
        # A manager who was not named cannot decide; the executor cannot either.
        refusal = await self.call("post", f"items/{item}/approve", {"note": ""}, by="other", status=403)
        self.assertIn("指定了审核员", refusal["detail"])
        await self.call("post", f"items/{item}/reject", {"reason": "不行"}, by="worker", status=403)
        # One of them is enough, and a plain member can be that one.
        done = await self.call("post", f"items/{item}/approve", {"note": "看过了"}, by="art")
        self.assertEqual(done["status"], "done")
        self.assertNotIn("proxy", done["events"][0]["data"])

        # Any reviewer can send it back; an admin standing in is recorded as such.
        again = await self.delivered(reviewers=[art, lead])
        back = await self.call("post", f"items/{again}/reject", {"reason": "缺图"}, by="lead")
        self.assertEqual(back["status"], "todo")
        await self.call("post", f"items/{again}/claim", {}, by="worker")
        await self.call("post", f"items/{again}/submit", {"summary": "补了"}, by="worker")
        stood_in = await self.call("post", f"items/{again}/approve", {"note": ""})
        self.assertEqual((stood_in["status"], stood_in["events"][0]["data"].get("proxy")), ("done", True))

        # Without reviewers it is any manager's call, and not a member's.
        plain = await self.delivered()
        await self.call("post", f"items/{plain}/approve", {"note": ""}, by="art", status=403)
        self.assertEqual((await self.call("post", f"items/{plain}/approve", {"note": ""}, by="other"))["status"], "done")

        # Changing reviewers is a manager's edit and is recorded; clearing them returns to the old rule.
        open_item = await self.delivered(reviewers=[art])
        await self.call("patch", f"items/{open_item}", {"reviewers": []}, by="worker", status=403)
        cleared = await self.call("patch", f"items/{open_item}", {"reviewers": []}, by="lead")
        self.assertEqual(cleared["reviewers"], [])
        self.assertEqual(cleared["events"][0]["data"]["fields"]["reviewers"], [[art], []])
        self.assertEqual((await self.call("post", f"items/{open_item}/approve", {"note": ""}, by="other"))["status"], "done")

    async def test_pipeline_steps_name_reviewers(self):
        art, lead = self.people["art"], self.people["lead"]
        flow = await self.call("post", "pipelines", {"name": "流程-" + uuid4().hex[:6], "steps": [
            {"name": "原画", "reviewers": [art, lead]}, {"name": "验收"},
        ]}, status=201)
        self.assertEqual([step.get("reviewers") for step in flow["steps"]], [[art, lead], []])
        await self.call("post", "pipelines", {"name": "坏-" + uuid4().hex[:6], "steps": [{"name": "a", "reviewers": ["nobody"]}]},
                        status=422)
        # A reviewer who leaves is dropped when the pipeline is next used, not a reason to refuse.
        await self.call("patch", f"members/{lead}", {"active": False})
        parent = (await self.call("post", "items", {"title": "新模块", "pipeline": flow["id"]}, status=201))
        steps = {child["title"].rsplit(" · ", 1)[-1]: child for child in parent["subitems"]}
        self.assertEqual([person["id"] for person in steps["原画"]["reviewers"]], [art])
        self.assertEqual(steps["验收"]["reviewers"], [])
