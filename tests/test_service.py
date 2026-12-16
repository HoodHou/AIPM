import asyncio
import hashlib
import os
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.exc import OperationalError

from hub.app import create_app


@asynccontextmanager
async def serving():
    env = {"AIPM_TOKEN": "service-test-token", "AIPM_ACTOR": "本机测试员"}
    with patch.dict(os.environ, env):
        app = create_app()
    async with app.router.lifespan_context(app), httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://127.0.0.1:18765",
    ) as http:
        yield http


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_authentication_and_protocols(self):
        async with serving() as http:
            with patch.dict(os.environ):
                os.environ.pop("AIPM_DATABASE_URL", None)
                for headers in ({}, {"Authorization": "Bearer wrong"}):
                    response = await http.post("/mcp", headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
                    self.assertEqual(response.json()["detail"], "需要有效的个人令牌")
            http.headers["Authorization"] = "Bearer service-test-token"
            with patch("hub.app.database_ready", return_value=True):
                for mode in ("auto", "legacy"):
                    transport = streamable_http_client("http://127.0.0.1:18765/mcp", http_client=http)
                    async with Client(transport, mode=mode) as session:
                        listing = await session.list_tools()
                        self.assertEqual([t.name for t in listing.tools], [
                            "platform_status", "find_tasks", "list_tags", "get_task", "claim_task", "update_task", "hand_over_task",
                            "submit_task", "propose_breakdown", "find_skills", "load_skill", "propose_skill", "get_version",
                            "get_merge_list", "find_commits", "create_task", "edit_task", "comment_task",
                            "change_task_state", "create_version", "edit_version", "get_overview", "find_members",
                            "find_activity",
                            "get_pipeline_health", "get_pipeline", "save_pipeline", "apply_pipeline",
                            "upload_attachment", "list_attachments", "read_attachment",
                        ])
                        self.assertIn("提交说明里写上工作项编号（如 TASK-12）", session.instructions)
                        self.assertIn("find_commits 看开发分支上还没挂到工作项的提交", session.instructions)
                        self.assertIn("会产生提交的改动先有工作项再开工", session.instructions)
                        self.assertIn(
                            "- 工作项和版本可以排开始日期 starts_on。start_due 为 true 表示到了开始日期还没开工，"
                            "get_overview 的 start_due 列出这些工作项。", session.instructions.splitlines(),
                        )
                        self.assertIn("派给自己的工作项，开始日期可以自己改。", session.instructions)
                        for action in (
                            "确认草案", "通过或退回交付", "勾选发布清单", "标记版本已发布", "管理成员和令牌",
                            "采纳或不采纳经验", "忽略或恢复提交", "移除登记错的修订号",
                        ):
                            self.assertIn(action, session.instructions.splitlines()[-1])
                        identity_hint = next(line for line in session.instructions.splitlines() if "platform_status" in line)
                        self.assertIn("姓名", identity_hint)
                        self.assertIn("角色", identity_hint)
                        result = await session.call_tool("platform_status", {})
                        self.assertFalse(result.is_error)
                        self.assertEqual(result.structured_content["user"], "本机测试员")
                        self.assertEqual(result.structured_content["database"], "ready")

    async def test_configured_scanner_recovers_and_stops_at_shutdown(self):
        workers = []
        retried = threading.Event()

        def scan():
            workers.append(threading.current_thread())
            if len(workers) == 1:
                raise RuntimeError("模拟定时任务出错")
            retried.set()

        with (
            patch("hub.app.svn.source", return_value=object()),
            patch("hub.app.commits.scan", side_effect=scan),
            patch("hub.app.commits.EVERY", 0.01),
            self.assertLogs("hub.commits", level="ERROR"),
        ):
            async with serving():
                self.assertTrue(await asyncio.to_thread(retried.wait, 5))
        self.assertEqual(set(workers), {workers[0]})
        self.assertTrue(workers[0].daemon)
        self.assertFalse(workers[0].is_alive())

    async def test_unconfigured_platform_starts_no_scanner(self):
        with patch("hub.app.svn.source", return_value=None), patch("hub.app._scan_commits") as scanner:
            async with serving():
                pass
            scanner.assert_not_called()

    async def test_database_outage_and_liveness(self):
        async with serving() as http:
            with patch("hub.app.database_ready", return_value=False):
                self.assertEqual((await http.get("/health")).status_code, 200)
                self.assertEqual((await http.get("/ready")).status_code, 503)
            with patch("hub.people.database_engine", side_effect=OperationalError(None, None, None)):
                response = await http.post("/mcp", headers={"Authorization": "Bearer member-token"})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["detail"], "数据库暂时连不上，稍后再试")

    async def test_launcher_download_matches_bundled_bytes(self):
        async with serving() as http:
            response = await http.get("/client/launcher.py")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            source = Path(__file__).resolve().parents[1] / "client" / "launcher.py"
            self.assertEqual(response.content, source.read_bytes())

    async def test_manifest_never_serves_new_bytes_under_old_digest(self):
        async with serving() as http:
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory, "aipm.py")
                payload = b'VERSION = "1.2.3"\n'
                source.write_bytes(payload)
                with patch.dict(os.environ, {"AIPM_CLIENT_FILE": str(source)}):
                    manifest = (await http.get("/client/manifest.json")).json()
                    self.assertEqual(manifest["version"], "1.2.3")
                    self.assertEqual(manifest["size"], len(payload))
                    self.assertEqual(manifest["sha256"], hashlib.sha256(payload).hexdigest())
                    self.assertEqual((await http.get(manifest["path"])).content, payload)
                    source.write_bytes(b'VERSION = "1.2.4"\n')
                    self.assertEqual((await http.get(manifest["path"])).status_code, 404)
