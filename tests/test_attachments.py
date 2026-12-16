"""Tests for work-item attachments (.diff, .md, binary), MCP upload/list/read tools, and archive+7d expiry."""

import asyncio
import base64
import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hub import attachment_routes, attachments
from hub.app import create_app
from hub.people import now
from tests.support import temporary_database, wired_bridge
from tests.test_bridge import call, load_bridge

SAMPLE_DIFF = """\
diff --git a/client/Assets/Scripts/Demo.cs b/client/Assets/Scripts/Demo.cs
index 1111111..2222222 100644
--- a/client/Assets/Scripts/Demo.cs
+++ b/client/Assets/Scripts/Demo.cs
@@ -1,3 +1,4 @@
 public class Demo {
-    public int Value => 1;
+    public int Value => 2;
+    public string Tag => "DG";
 }
"""

SAMPLE_MD = """\
# 战斗同步排查记录

- 现象：切后台后帧率抖动
- 结论：调整 `BattleCoreState` 步进上限

```csharp
var maxSteps = 4;
```
"""

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class AttachmentWorkflowTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.enterClassContext(temporary_database())
        cls.skills_dir = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.att_dir = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {
            "AIPM_SKILLS_DIR": cls.skills_dir,
            "AIPM_ATTACHMENTS_DIR": cls.att_dir,
            "AIPM_ATTACHMENT_RETENTION_DAYS": "7",
        }))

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

    async def test_mcp_and_http_attachments_with_archive_plus_7d_retention(self) -> None:
        async with self.serving():
            dev_id, dev_tok = await self.member("执行者A")
            peer_id, peer_tok = await self.member("协作读取者B")
            del peer_id

            created = await self.req("POST", "/items", {
                "title": "跨 Agent 关键材料远端传达",
                "assignee": dev_id,
                "acceptance": "支持上传 .diff/.md/图片并在任务归档后保留 7 天自动清理",
            }, status=201)
            task_id = created["id"]

            # 1. Agent uploads .diff, .markdown, and base64 .png via MCP tools
            async with self.mcp(dev_tok) as agent:
                await agent.call_tool("claim_task", {"task": task_id})

                up_diff = await agent.call_tool("upload_attachment", {
                    "task": task_id,
                    "filename": "battle-fix.diff",
                    "content": SAMPLE_DIFF,
                    "note": "战斗步进补丁",
                })
                self.assertFalse(up_diff.is_error, up_diff)
                diff_att = up_diff.structured_content["attachment"]
                self.assertEqual(diff_att["kind"], "diff")
                self.assertEqual(diff_att["meta"]["diff_stats"]["additions"], 2)
                self.assertIsNone(diff_att["expires_at"])  # active task never expires

                up_md = await agent.call_tool("upload_attachment", {
                    "task": task_id,
                    "filename": "排查方案.markdown",
                    "content": SAMPLE_MD,
                    "note": "供下游 Agent 接手的排查文档",
                })
                self.assertFalse(up_md.is_error, up_md)
                md_att = up_md.structured_content["attachment"]
                self.assertEqual(md_att["kind"], "markdown")

                up_png = await agent.call_tool("upload_attachment", {
                    "task": task_id,
                    "filename": "ui-proof.png",
                    "content": base64.b64encode(TINY_PNG).decode("ascii"),
                    "encoding": "base64",
                    "note": "界面截图",
                })
                self.assertFalse(up_png.is_error, up_png)
                png_att = up_png.structured_content["attachment"]
                self.assertEqual(png_att["kind"], "image")

            # 2. Peer member cannot upload or delete someone else's assigned task attachment, but CAN list/read/download
            async with self.mcp(peer_tok) as peer_agent:
                denied = await peer_agent.call_tool("upload_attachment", {
                    "task": task_id,
                    "filename": "intrude.txt",
                    "content": "should fail",
                })
                self.assertTrue(denied.is_error)

                listed = await peer_agent.call_tool("list_attachments", {"task": task_id})
                self.assertFalse(listed.is_error)
                self.assertEqual(listed.structured_content["count"], 3)

                # Read markdown with line slicing
                slice_read = await peer_agent.call_tool("read_attachment", {
                    "attachment_id": md_att["id"],
                    "start_line": 1,
                    "end_line": 3,
                })
                self.assertFalse(slice_read.is_error)
                self.assertTrue(slice_read.structured_content["truncated"])
                self.assertEqual(slice_read.structured_content["next_start_line"], 4)
                self.assertIn("战斗同步排查记录", slice_read.structured_content["content"])

                # Read image metadata & base64
                bin_meta = await peer_agent.call_tool("read_attachment", {"attachment_id": png_att["id"]})
                self.assertTrue(bin_meta.structured_content["binary"])
                bin_b64 = await peer_agent.call_tool("read_attachment", {
                    "attachment_id": png_att["id"], "as_base64": True,
                })
                self.assertEqual(base64.b64decode(bin_b64.structured_content["content_base64"]), TINY_PNG)

            # 3. HTTP multipart upload + raw markdown upload + download + export?format=diff fallback
            mp_resp = await self.http.post(
                f"/api/v1/items/{task_id}/attachments",
                files={"file": ("日志说明.txt", "line1\nline2\n".encode("utf-8"), "text/plain")},
                data={"note": "远端表单上传"},
                headers={"Authorization": f"Bearer {dev_tok}"},
            )
            self.assertEqual(mp_resp.status_code, 201, mp_resp.text)
            txt_att = mp_resp.json()
            self.assertEqual(txt_att["kind"], "text")

            dl_png = await self.http.get(
                f"/api/v1/attachments/{png_att['id']}/download",
                headers={"Authorization": f"Bearer {peer_tok}"},
            )
            self.assertEqual(dl_png.status_code, 200)
            self.assertEqual(dl_png.content, TINY_PNG)

            export_diff = await self.http.get(f"/api/v1/items/{task_id}/export?format=diff")
            self.assertEqual(export_diff.status_code, 200)
            self.assertIn("client/Assets/Scripts/Demo.cs", export_diff.text)

            export_md = await self.http.get(f"/api/v1/items/{task_id}/export?format=md")
            self.assertIn("附件与远端传达", export_md.text)
            self.assertIn("排查方案.markdown", export_md.text)

            # Peer cannot delete dev's attachment
            del_denied = await self.http.delete(
                f"/api/v1/attachments/{txt_att['id']}",
                headers={"Authorization": f"Bearer {peer_tok}"},
            )
            self.assertEqual(del_denied.status_code, 403)

            # 4. While task is still active, even 30 days later nothing expires!
            still_alive = attachments.purge_expired(reference_time=now() + timedelta(days=30))
            self.assertEqual(still_alive["purged"], 0)
            self.assertTrue(list(Path(self.att_dir).rglob("*.blob")))

            # 5. Submit & Approve (done -> archived): expiry is scheduled at +7 days
            await self.req("POST", f"/items/{task_id}/submit", {
                "summary": "全部完成并已附带补丁和说明文档",
            }, token=dev_tok)
            approved = await self.req("POST", f"/items/{task_id}/approve", {"note": "通过"})
            self.assertEqual(approved["status"], "done")
            self.assertEqual(len(approved["attachments"]), 4)
            for entry in approved["attachments"]:
                self.assertIsNotNone(entry["expires_at"])

            # At +6 days, still NOT expired
            day6 = attachments.purge_expired(reference_time=now() + timedelta(days=6))
            self.assertEqual(day6["purged"], 0)

            # 6. Reopening before expiry clears expires_at so files stay alive indefinitely again
            reopened = await self.req("POST", f"/items/{task_id}/reopen", {"reason": "补充一个边界场景"})
            self.assertEqual(reopened["status"], "todo")
            for entry in reopened["attachments"]:
                self.assertIsNone(entry["expires_at"])
            self.assertEqual(attachments.purge_expired(reference_time=now() + timedelta(days=30))["purged"], 0)

            # 7. Dropping (or completing) starts the 7-day countdown; at +8 days blobs are purged from disk
            dropped = await self.req("POST", f"/items/{task_id}/drop", {"reason": "测试归档过期清理"})
            self.assertEqual(dropped["status"], "dropped")
            for entry in dropped["attachments"]:
                self.assertIsNotNone(entry["expires_at"])

            # Uploading onto archived dropped item is rejected (409)
            blocked_up = await self.http.post(
                f"/api/v1/items/{task_id}/attachments",
                json={"filename": "late.md", "content": "too late"},
            )
            self.assertEqual(blocked_up.status_code, 409)

            # Purge at +8 days deletes physical files and returns 410 on read/download
            cleaned = attachments.purge_expired(reference_time=now() + timedelta(days=8))
            self.assertEqual(cleaned["purged"], 4)
            self.assertGreater(cleaned["freed_bytes"], 0)
            self.assertEqual(list(Path(self.att_dir).rglob("*.blob")), [])

            gone_read = await self.http.get(f"/api/v1/attachments/{md_att['id']}")
            self.assertEqual(gone_read.status_code, 410)
            gone_dl = await self.http.get(f"/api/v1/attachments/{png_att['id']}/download")
            self.assertEqual(gone_dl.status_code, 410)

            # Active list is now empty, while include_expired=1 preserves audit trail
            active_list = await self.req("GET", f"/items/{task_id}/attachments")
            self.assertEqual(active_list["attachments"], [])
            hist_list = await self.req("GET", f"/items/{task_id}/attachments?include_expired=1")
            self.assertEqual(len(hist_list["attachments"]), 4)
            self.assertTrue(all(entry["expired"] for entry in hist_list["attachments"]))

    async def test_video_plays_in_place_through_ranges_and_short_lived_tickets(self) -> None:
        # 不是真能播的视频，只是带空字节的一段数据：这里验证的是下发方式，不是解码。
        video = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 600
        async with self.serving(), httpx2.AsyncClient(
            transport=self.http._transport, base_url="http://127.0.0.1:18765",
        ) as anonymous:
            dev_id, dev_tok = await self.member("执行者A")
            _, viewer_tok = await self.member("只读成员", role="viewer")
            task_id = (await self.req("POST", "/items", {"title": "录屏复现", "assignee": dev_id}, status=201))["id"]

            async def upload(name: str, payload: bytes, mime: str) -> dict:
                response = await self.http.post(
                    f"/api/v1/items/{task_id}/attachments", files={"file": (name, payload, mime)},
                    headers={"Authorization": f"Bearer {dev_tok}"},
                )
                self.assertEqual(response.status_code, 201, response.text)
                return response.json()

            mp4 = await upload("复现.mp4", video, "video/mp4")
            self.assertEqual((mp4["kind"], mp4["content_type"], mp4["playable"]), ("binary", "video/mp4", True))
            for name, mime in (("clip.webm", "video/webm"), ("clip.mov", "video/quicktime")):
                other = await upload(name, video, "application/octet-stream")
                self.assertEqual((other["content_type"], other["playable"]), (mime, True))
            # 浏览器播不了的容器、压缩包、图片：都不算可播放，保持下载。
            avi = await upload("clip.avi", video, "video/x-msvideo")
            archive = await upload("logs.zip", video, "application/zip")
            png = await upload("shot.png", TINY_PNG, "image/png")
            self.assertEqual([avi["playable"], archive["playable"], png["playable"]], [False, False, False])
            listed = (await self.req("GET", f"/items/{task_id}"))["attachments"]
            self.assertEqual({entry["filename"]: entry["playable"] for entry in listed}, {
                "复现.mp4": True, "clip.webm": True, "clip.mov": True,
                "clip.avi": False, "logs.zip": False, "shot.png": False,
            })

            # 带令牌的下载：整段不变，另外支持 Range。
            download = f"/api/v1/attachments/{mp4['id']}/download"
            whole = await self.http.get(download)
            self.assertEqual((whole.status_code, whole.content), (200, video))
            self.assertEqual(whole.headers["content-type"], "video/mp4")
            self.assertEqual(whole.headers["accept-ranges"], "bytes")
            self.assertTrue(whole.headers["content-disposition"].startswith("attachment;"))
            self.assertEqual(whole.headers["cache-control"], "private, no-store")
            self.assertEqual(whole.headers["x-content-type-options"], "nosniff")
            part = await self.http.get(download, headers={"Range": "bytes=10-19"})
            self.assertEqual((part.status_code, part.content), (206, video[10:20]))
            self.assertEqual(part.headers["content-range"], f"bytes 10-19/{len(video)}")
            self.assertEqual((await anonymous.get(download)).status_code, 401)
            self.assertEqual((await anonymous.get(download, headers={"Range": "bytes=0-9"})).status_code, 401)
            # 图片照旧整段内联返回。
            inline_png = await self.http.get(f"/api/v1/attachments/{png['id']}/download?inline=1")
            self.assertEqual((inline_png.status_code, inline_png.content), (200, TINY_PNG))
            self.assertTrue(inline_png.headers["content-disposition"].startswith("inline;"))

            # 领播放地址要先登录；只读成员也能看；不是视频的不给。
            play = f"/api/v1/attachments/{mp4['id']}/play"
            self.assertEqual((await anonymous.post(play)).status_code, 401)
            self.assertEqual((await anonymous.post(play, headers={"Authorization": "Bearer nope"})).status_code, 401)
            await self.req("POST", f"/attachments/{archive['id']}/play", status=415)
            await self.req("POST", f"/attachments/{png['id']}/play", status=415)
            await self.req("POST", "/attachments/999999/play", status=404)
            await self.req("POST", f"/attachments/{mp4['id']}/play", token=viewer_tok)
            ticket = await self.req("POST", f"/attachments/{mp4['id']}/play", token=dev_tok)
            self.assertEqual(ticket["content_type"], "video/mp4")
            self.assertNotIn(dev_tok, ticket["url"])

            # 播放地址不需要头，支持整段、分段、开放区间、后缀区间，越界给 416。
            url = ticket["url"]
            full = await anonymous.get(url)
            self.assertEqual((full.status_code, full.content), (200, video))
            self.assertEqual(full.headers["content-type"], "video/mp4")
            self.assertTrue(full.headers["content-disposition"].startswith("inline;"))
            self.assertEqual(full.headers["cache-control"], "private, no-store")
            first = await anonymous.get(url, headers={"Range": "bytes=0-1"})
            self.assertEqual((first.status_code, first.content), (206, video[:2]))
            self.assertEqual(first.headers["content-range"], f"bytes 0-1/{len(video)}")
            self.assertEqual(first.headers["content-length"], "2")
            rest = await anonymous.get(url, headers={"Range": "bytes=150000-"})
            self.assertEqual((rest.status_code, rest.content), (206, video[150000:]))
            tail = await anonymous.get(url, headers={"Range": "bytes=-100"})
            self.assertEqual((tail.status_code, tail.content), (206, video[-100:]))
            beyond = await anonymous.get(url, headers={"Range": f"bytes={len(video)}-"})
            self.assertEqual(beyond.status_code, 416)
            self.assertEqual(beyond.headers["content-range"], f"bytes */{len(video)}")

            # 票据只认这一个附件，改不得，也不能没有。
            stream = f"/api/v1/attachments/{mp4['id']}/stream"
            value = url.split("ticket=", 1)[1]
            expires, member, signature = value.split(".")
            forged = [
                "", "x", "a.b.c", f"{int(expires) + 60}.{member}.{signature}",
                f"{expires}.{member}.{signature[:-2]}AA", f"{expires}.{member}.",
            ]
            for bad in forged:
                self.assertEqual((await anonymous.get(stream, params={"ticket": bad})).status_code, 401, bad)
            self.assertEqual((await anonymous.get(stream)).status_code, 401)
            elsewhere = await anonymous.get(f"/api/v1/attachments/{archive['id']}/stream", params={"ticket": value})
            self.assertEqual(elsewhere.status_code, 401)
            # 就算签名对得上，流地址也只出视频。
            self.assertEqual((await anonymous.get(stream.replace("/stream", ""), params={"ticket": value})).status_code, 401)

            # 过期作废。
            with patch("hub.attachment_routes.time.time", return_value=time.time() + attachment_routes.PLAY_TICKET_SECONDS + 1):
                self.assertEqual((await anonymous.get(url)).status_code, 401)
            self.assertEqual((await anonymous.get(url)).status_code, 200)

            # 人被停用后，没过期的票据也不再放行。
            await self.req("PATCH", f"/members/{dev_id}", {"active": False})
            self.assertEqual((await anonymous.get(url)).status_code, 401)
            self.assertEqual((await anonymous.get(url, headers={"Range": "bytes=0-1"})).status_code, 401)

            # 附件删掉以后，别人手里还没过期的地址也取不到内容。
            mine = (await self.req("POST", f"/attachments/{mp4['id']}/play"))["url"]
            self.assertEqual((await anonymous.get(mine)).status_code, 200)
            await self.req("DELETE", f"/attachments/{mp4['id']}")
            self.assertEqual((await anonymous.get(mine)).status_code, 410)

    def bridge(self, aipm, token: str):
        return wired_bridge(aipm, self.http, token)

    async def test_a_file_named_by_path_goes_from_the_bridge_straight_to_the_platform(self) -> None:
        aipm = load_bridge()
        self.assertEqual(aipm.MAX_UPLOAD, attachments.MAX_FILE_BYTES)
        async with self.serving():
            dev_id, dev_tok = await self.member("执行者A")
            _, peer_tok = await self.member("旁人B")
            task_id = (await self.req("POST", "/items", {"title": "按路径传截图和录屏", "assignee": dev_id}, status=201))["id"]
            bridge, asked = self.bridge(aipm, dev_tok)

            with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"AIPM_HOME": str(Path(folder) / "home")}):
                # 比 MCP 通道的 2 MB 和 /mcp 请求体的 4 MiB 都大：只有不经模型、不走 /mcp 才传得上来。
                picture = TINY_PNG + os.urandom(5 * 1024 * 1024)
                shot = Path(folder) / '战斗 "结算" 截图.png'
                shot.write_bytes(picture)
                clip = Path(folder) / "录屏.mp4"
                clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + os.urandom(3 * 1024 * 1024))
                notes = Path(folder) / "排查.md"
                notes.write_bytes("# 结论\r\n\r\n没问题\r\n".encode("utf-8"))

                sent = await asyncio.to_thread(bridge.forward, call(1, "upload_attachment", task=task_id, path=str(shot), note="结算界面"))
                self.assertFalse(sent["result"]["isError"], sent)
                stored = sent["result"]["structuredContent"]["attachment"]
                self.assertEqual(asked, [("POST", f"http://127.0.0.1:18765/api/v1/items/{task_id}/attachments")])
                self.assertEqual(
                    (stored["kind"], stored["size_bytes"], stored["sha256"], stored["note"]),
                    ("image", len(picture), hashlib.sha256(picture).hexdigest(), "结算界面"),
                )
                self.assertEqual(stored["filename"], "战斗 结算 截图.png")  # 引号是平台整理文件名时去掉的
                # 记成这位 Agent 经 MCP 传的，不是网页上传。
                self.assertEqual((stored["via"], stored["agent"], stored["by"]["id"]), ("mcp", "Claude Code/9.9", dev_id))
                self.assertIn(f"#{stored['id']}", sent["result"]["content"][0]["text"])

                video = (await asyncio.to_thread(
                    bridge.forward, call(2, "upload_attachment", task=task_id, path=str(clip), filename="功能演示.mp4"),
                ))["result"]["structuredContent"]["attachment"]
                self.assertEqual((video["filename"], video["content_type"], video["playable"]), ("功能演示.mp4", "video/mp4", True))
                self.assertEqual(video["sha256"], hashlib.sha256(clip.read_bytes()).hexdigest())

                text = (await asyncio.to_thread(
                    bridge.forward, call(3, "upload_attachment", task=task_id, path=str(notes), kind="markdown"),
                ))["result"]["structuredContent"]["attachment"]
                self.assertEqual((text["kind"], text["meta"]["line_count"]), ("markdown", 3))

                # 平台的拒绝原样变成工具的失败，Agent 读得到原因。
                outsider, _ = self.bridge(aipm, peer_tok)
                refused = await asyncio.to_thread(outsider.forward, call(4, "upload_attachment", task=task_id, path=str(shot)))
                self.assertTrue(refused["result"]["isError"])
                self.assertIn("附件由执行者、当前认领人、创建者或管理者上传", refused["result"]["content"][0]["text"])
                missing = await asyncio.to_thread(bridge.forward, call(5, "upload_attachment", task="TASK-999999", path=str(shot)))
                self.assertIn("找不到工作项", missing["result"]["content"][0]["text"])

            kept = (await self.req("GET", f"/items/{task_id}/attachments", token=peer_tok))["attachments"]
            self.assertEqual([entry["id"] for entry in kept], [text["id"], video["id"], stored["id"]])
            for entry in kept:  # 同一个类里别的用例要数磁盘上剩下的文件
                await self.req("DELETE", f"/attachments/{entry['id']}")

    async def test_the_tool_says_what_to_do_when_a_path_reaches_the_platform(self) -> None:
        async with self.serving():
            dev_id, dev_tok = await self.member("执行者A")
            task_id = (await self.req("POST", "/items", {"title": "直连或旧接入程序", "assignee": dev_id}, status=201))["id"]
            async with self.mcp(dev_tok) as agent:
                listed = {tool.name: tool for tool in (await agent.list_tools()).tools}
                schema = listed["upload_attachment"].input_schema
                self.assertEqual(schema["required"], ["task"])
                self.assertIn("path", schema["properties"])

                async def refusal(**arguments) -> str:
                    result = await agent.call_tool("upload_attachment", {"task": task_id, **arguments})
                    self.assertTrue(result.is_error, result)
                    return result.content[0].text

                # 没经过会读文件的接入程序：告诉它怎么办，而不是报参数不对。
                direct = await refusal(path="/tmp/shot.png")
                self.assertIn("重启 Agent", direct)
                self.assertIn("curl", direct)
                self.assertIn("只填一个", await refusal(path="/tmp/shot.png", filename="a.txt", content="x"))
                self.assertIn("请填 path", await refusal())
                self.assertIn("要填 filename", await refusal(content="x"))
                too_big = await refusal(filename="big.txt", content="a" * (attachments.MAX_MCP_BYTES + 1))
                self.assertIn("改填 path", too_big)
                self.assertIn("20 MB", too_big)
            self.assertEqual((await self.req("GET", f"/items/{task_id}/attachments", token=dev_tok))["attachments"], [])


if __name__ == "__main__":
    unittest.main()
