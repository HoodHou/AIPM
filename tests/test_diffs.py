"""Tests for unified .diff tracking, remote upload (JSON / multipart / raw text), cross-Agent handover diffs, and .md/.txt/.diff export."""

import asyncio
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hub import diffs
from hub.app import create_app
from tests.support import temporary_database, wired_bridge
from tests.test_bridge import call, load_bridge

SAMPLE_GIT_DIFF = """\
diff --git a/src/mod/battle/battle_mgr.erl b/src/mod/battle/battle_mgr.erl
index 1111111..2222222 100644
--- a/src/mod/battle/battle_mgr.erl
+++ b/src/mod/battle/battle_mgr.erl
@@ -38,6 +38,7 @@
 info_to_battle(RoleUid, Msg) ->
     case lookup(RoleUid) of
-        undefined -> ignore;
+        undefined -> {error, not_found};
+        {ok, Pid} -> Pid ! Msg
     end.
diff --git a/client/Assets/Scripts/NewHelper.cs b/client/Assets/Scripts/NewHelper.cs
new file mode 100644
--- /dev/null
+++ b/client/Assets/Scripts/NewHelper.cs
@@ -0,0 +1,3 @@
+namespace XD {
+    public static class NewHelper {}
+}
"""

SAMPLE_SVN_DIFF = """\
Index: lua/module/demo.lua
===================================================================
--- lua/module/demo.lua\t(revision 4513)
+++ lua/module/demo.lua\t(working copy)
@@ -1,2 +1,3 @@
 local a = 1
-local b = 2
+local b = 3
+return a + b
"""


class DiffParserUnitTests(unittest.TestCase):
    def test_git_and_svn_diff_stats_and_detection(self) -> None:
        self.assertTrue(diffs.looks_like_diff(SAMPLE_GIT_DIFF))
        self.assertTrue(diffs.looks_like_diff(SAMPLE_SVN_DIFF))
        self.assertFalse(diffs.looks_like_diff("只是普通文字说明"))

        gstats = diffs.parse_diff_stats(SAMPLE_GIT_DIFF)
        self.assertTrue(gstats["unified"])
        self.assertEqual((gstats["file_count"], gstats["additions"], gstats["deletions"]), (2, 5, 1))
        self.assertEqual(gstats["files"][0]["path"], "src/mod/battle/battle_mgr.erl")
        self.assertEqual(gstats["files"][0]["status"], "modified")
        self.assertEqual(gstats["files"][1]["path"], "client/Assets/Scripts/NewHelper.cs")
        self.assertEqual(gstats["files"][1]["status"], "added")

        sstats = diffs.parse_diff_stats(SAMPLE_SVN_DIFF)
        self.assertEqual((sstats["file_count"], sstats["additions"], sstats["deletions"]), (1, 2, 1))
        self.assertEqual(sstats["files"][0]["path"], "lua/module/demo.lua")


class DiffWorkflowTests(unittest.IsolatedAsyncioTestCase):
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
                yield http
            finally:
                self.http = None

    async def req(self, method: str, path: str, data=None, *, token: str | None = None, status: int = 200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        response = await self.http.request(method, "/api/v1" + path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, f"{method} {path}: {response.text}")
        return response.json()

    async def member(self, name: str, role: str = "member") -> tuple[str, str]:
        member_id = "m-" + uuid4().hex[:8]
        await self.req("POST", "/members", {"id": member_id, "name": name, "role": role}, status=201)
        token = (await self.req("POST", f"/members/{member_id}/tokens", {}, status=201))["token"]
        return member_id, token

    @asynccontextmanager
    async def mcp(self, token: str):
        async with httpx2.AsyncClient(
            transport=self.http._transport, base_url="http://127.0.0.1:18765",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=client)) as session:
                yield session

    async def test_handover_submit_remote_diff_upload_and_exports(self) -> None:
        async with self.serving():
            a_id, a_tok = await self.member("Codex执行者")
            b_id, b_tok = await self.member("Antigravity接手者")
            outsider_id, outsider_tok = await self.member("无关成员")
            del outsider_id

            created = await self.req("POST", "/items", {
                "title": "接入测试与补丁接力", "assignee": a_id,
                "acceptance": "能看到清晰的 Markdown 排版和专业 .diff 补丁",
                "checks": ["验证 diff 统计", "验证导出 md/txt/diff"],
            }, status=201)
            task_id = created["id"]

            # 1. Agent A claims, records progress + diff, and hands over with diff
            async with self.mcp(a_tok) as agent_a:
                await agent_a.call_tool("claim_task", {"task": task_id})
                progressed = await agent_a.call_tool("update_task", {
                    "task": task_id,
                    "note": "阶段性进度补丁",
                    "diff": SAMPLE_SVN_DIFF,
                })
                self.assertFalse(progressed.is_error)
                handed = await agent_a.call_tool("hand_over_task", {
                    "task": task_id,
                    "to": b_id,
                    "note": "### 第一段完成\n- 已修改 `lua/module/demo.lua`",
                    "diff": SAMPLE_SVN_DIFF,
                })
                self.assertFalse(handed.is_error)

            # 2. Agent B claims and immediately receives handover.diff & handover.diff_stats
            async with self.mcp(b_tok) as agent_b:
                claimed = await agent_b.call_tool("claim_task", {"task": task_id})
                self.assertFalse(claimed.is_error)
                ho = claimed.structured_content["task"]["handover"]
                self.assertEqual(ho["diff_stats"]["file_count"], 1)
                self.assertIn("lua/module/demo.lua", ho["diff"])

                # Submit with full git diff
                submitted = await agent_b.call_tool("submit_task", {
                    "task": task_id,
                    "summary": "### 交付结论\n已完成全部改动并通过验证。",
                    "changes": "调整 battle_mgr 返回值并新增 NewHelper.cs",
                    "diff": SAMPLE_GIT_DIFF,
                })
                self.assertFalse(submitted.is_error)

            detail = await self.req("GET", f"/items/{task_id}")
            self.assertEqual(detail["delivery"]["diff_stats"]["file_count"], 2)
            self.assertEqual(detail["delivery"]["diff_stats"]["additions"], 5)
            self.assertEqual(detail["delivery"]["diff_stats"]["deletions"], 1)

            # 3. Remote upload via raw text/plain (curl --data-binary style), multipart/form-data, and JSON
            raw_resp = await self.http.post(
                f"/api/v1/items/{task_id}/diff?filename=remote-svn.diff&note=远端管道上传",
                content=SAMPLE_SVN_DIFF.encode("utf-8"),
                headers={"Authorization": f"Bearer {b_tok}", "Content-Type": "text/plain"},
            )
            self.assertEqual(raw_resp.status_code, 201, raw_resp.text)
            raw_detail = raw_resp.json()
            self.assertEqual(raw_detail["diffs"][0]["filename"], "remote-svn.diff")
            self.assertEqual(raw_detail["diffs"][0]["kind"], "diff.uploaded")

            mp_resp = await self.http.post(
                f"/api/v1/items/{task_id}/diff",
                files={"file": ("hotfix.patch", SAMPLE_GIT_DIFF.encode("utf-8"), "text/x-diff")},
                data={"note": "multipart 上传"},
                headers={"Authorization": f"Bearer {b_tok}"},
            )
            self.assertEqual(mp_resp.status_code, 201, mp_resp.text)
            self.assertEqual(mp_resp.json()["diffs"][0]["filename"], "hotfix.patch")

            # Outsider cannot upload diff
            forbidden = await self.http.post(
                f"/api/v1/items/{task_id}/diff",
                json={"diff": SAMPLE_SVN_DIFF},
                headers={"Authorization": f"Bearer {outsider_tok}"},
            )
            self.assertEqual(forbidden.status_code, 403)

            # 4. Exports (.md / .txt / .diff)
            md_resp = await self.http.get(f"/api/v1/items/{task_id}/export?format=md")
            self.assertEqual(md_resp.status_code, 200)
            self.assertIn("text/markdown", md_resp.headers["content-type"])
            self.assertIn(f"# {task_id}", md_resp.text)
            self.assertIn("```diff", md_resp.text)

            txt_resp = await self.http.get(f"/api/v1/items/{task_id}/export?format=txt")
            self.assertEqual(txt_resp.status_code, 200)
            self.assertIn("[本次交付]", txt_resp.text)

            diff_resp = await self.http.get(f"/api/v1/items/{task_id}/export?format=diff&download=1")
            self.assertEqual(diff_resp.status_code, 200)
            self.assertIn(f'filename="{task_id}.diff"', diff_resp.headers["content-disposition"])
            self.assertIn("diff --git a/src/mod/battle/battle_mgr.erl", diff_resp.text)

    async def test_a_patch_named_by_path_is_read_by_the_bridge_and_kept_whole(self) -> None:
        aipm = load_bridge()
        self.assertEqual(aipm.MAX_DIFF, diffs.MAX_DIFF_CHARS)
        async with self.serving():
            dev_id, dev_tok = await self.member("执行者")
            peer_id, peer_tok = await self.member("接手人")
            task_id = (await self.req("POST", "/items", {"title": "补丁按路径给", "assignee": dev_id}, status=201))["id"]
            bridge, asked = wired_bridge(aipm, self.http, dev_tok)
            peer, _ = wired_bridge(aipm, self.http, peer_tok)

            with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"AIPM_HOME": str(Path(folder) / "home")}):
                # PowerShell 5 的 `git diff > 文件`：UTF-16、带 BOM、行尾是 CRLF。
                saved = Path(folder) / "task.diff"
                saved.write_bytes(SAMPLE_GIT_DIFF.replace("\n", "\r\n").encode("utf-16"))
                later = Path(folder) / "svn.diff"
                later.write_bytes(SAMPLE_SVN_DIFF.encode("utf-8"))

                async def step(number, tool, who=bridge, **arguments):
                    answer = await asyncio.to_thread(who.forward, call(number, tool, task=task_id, **arguments))
                    self.assertFalse(answer["result"].get("isError"), answer)
                    return answer["result"]["structuredContent"]

                await step(1, "claim_task")
                await step(2, "update_task", note="阶段补丁", diff_path=str(saved))
                await step(3, "hand_over_task", to=peer_id, note="接着做", diff_path=str(later))
                taken = await step(4, "claim_task", who=peer)
                self.assertEqual(taken["task"]["handover"]["diff"], SAMPLE_SVN_DIFF.strip("\n"))
                await step(5, "submit_task", who=peer, summary="好了", diff_path=str(saved))
                # 文件只在本机读，发给平台的只有 /mcp 上的工具调用。
                self.assertEqual({url for _, url in asked}, {"http://127.0.0.1:18765/mcp"})

                both = await asyncio.to_thread(
                    bridge.forward, call(6, "update_task", task=task_id, note="x", diff="--- a\n+++ b\n", diff_path=str(saved)),
                )
                self.assertTrue(both["result"]["isError"])
                self.assertIn("只填一个", both["result"]["content"][0]["text"])

            detail = await self.req("GET", f"/items/{task_id}")
            self.assertEqual(
                [detail["delivery"]["diff_stats"][key] for key in ("file_count", "additions", "deletions")], [2, 5, 1],
            )
            exported = await self.http.get(f"/api/v1/items/{task_id}/export?format=diff")
            self.assertEqual(exported.status_code, 200)
            self.assertIn(SAMPLE_GIT_DIFF.strip("\n"), exported.text)
            self.assertNotIn("\r", exported.text)

    async def test_the_tools_say_what_to_do_when_a_patch_path_reaches_the_platform(self) -> None:
        async with self.serving():
            dev_id, dev_tok = await self.member("直连的脚本")
            task_id = (await self.req("POST", "/items", {"title": "直连或旧接入程序", "assignee": dev_id}, status=201))["id"]
            async with self.mcp(dev_tok) as agent:
                listed = {tool.name: tool for tool in (await agent.list_tools()).tools}
                await agent.call_tool("claim_task", {"task": task_id})
                for tool, more in (
                    ("update_task", {"note": "一半"}), ("hand_over_task", {"to": dev_id, "note": "接着做"}),
                    ("submit_task", {"summary": "好了"}),
                ):
                    self.assertIn("diff_path", listed[tool].input_schema["properties"], tool)
                    self.assertNotIn("diff_path", listed[tool].input_schema.get("required", []), tool)
                    # 没经过会读文件的接入程序：告诉它怎么办，工作项保持原样。
                    unread = await agent.call_tool(tool, {"task": task_id, "diff_path": "/work/a.diff", **more})
                    self.assertTrue(unread.is_error, unread)
                    self.assertIn("重启 Agent", unread.content[0].text)
                    self.assertIn("/diff", unread.content[0].text)
                    both = await agent.call_tool(tool, {"task": task_id, "diff_path": "/work/a.diff", "diff": SAMPLE_SVN_DIFF, **more})
                    self.assertIn("只填一个", both.content[0].text)
            detail = await self.req("GET", f"/items/{task_id}")
            self.assertEqual((detail["status"], detail["diffs"]), ("doing", []))


if __name__ == "__main__":
    unittest.main()
