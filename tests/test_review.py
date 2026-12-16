"""Managers may manually review their own delivery on the web, and the review event marks it as self-review."""

import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx2

from hub.app import create_app
from tests.support import temporary_database


class OwnDeliveryReviewTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(temporary_database())
        skills = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": skills}))

    async def asyncSetUp(self):
        self.operator_token = "test-" + uuid4().hex
        with patch.dict(os.environ, {"AIPM_TOKEN": self.operator_token, "AIPM_ACTOR": "operator-" + uuid4().hex}):
            app = create_app()
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {self.operator_token}"},
        ))

    async def req(self, method, path, data=None, *, token=None, status=200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        response = await self.http.request(method, "/api/v1" + path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, f"{method} {path}: {response.text}")
        return response.json()

    async def delivered(self) -> str:
        """An item the operator claimed and delivered."""
        task = (await self.req("POST", "/items", {"title": "Own work"}, status=201))["id"]
        await self.req("POST", f"/items/{task}/claim", {})
        await self.req("POST", f"/items/{task}/submit", {"summary": "做完了"})
        return task

    async def test_manager_can_manually_review_own_delivery_even_with_other_managers(self):
        alone = await self.delivered()
        approved = await self.req("POST", f"/items/{alone}/approve", {})
        self.assertEqual((approved["status"], approved["events"][0]["kind"], approved["events"][0]["data"]),
                         ("done", "approved", {"self": True}))
        handoff = (await self.req("GET", "/overview"))["handoffs"][0]
        self.assertEqual((handoff["kind"], handoff["data"]), ("approved", {"self": True}))

        mine, second, other_reviewed = await self.delivered(), await self.delivered(), await self.delivered()
        other = "manager-" + uuid4().hex
        await self.req("POST", "/members", {"id": other, "name": "另一位管理者", "role": "manager"}, status=201)
        token = (await self.req("POST", f"/members/{other}/tokens", {}, status=201))["token"]

        # Even when another active manager exists, self-approve and self-reject are allowed and marked as self-review.
        self_approved = await self.req("POST", f"/items/{mine}/approve", {"note": "人工自审通过"})
        self.assertEqual((self_approved["status"], self_approved["events"][0]["kind"], self_approved["events"][0]["data"]),
                         ("done", "approved", {"self": True}))

        self_rejected = await self.req("POST", f"/items/{second}/reject", {"reason": "自查补改"})
        self.assertEqual((self_rejected["status"], self_rejected["events"][0]["kind"], self_rejected["events"][0]["data"]),
                         ("todo", "rejected", {"self": True}))

        # Review by another manager does not carry {"self": True}.
        reviewed = await self.req("POST", f"/items/{other_reviewed}/reject", {"reason": "补上截图"}, token=token)
        self.assertEqual((reviewed["status"], reviewed["events"][0]["data"]), ("todo", {}))
        self.assertNotIn("data", (await self.req("GET", "/overview"))["handoffs"][0])


if __name__ == "__main__":
    unittest.main()
