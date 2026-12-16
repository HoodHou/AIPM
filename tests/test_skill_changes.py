"""Delivery proposals, web decisions and client process reports."""

import asyncio
import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select

from hub import skill_changes, skills
from hub.api import ProcessIn
from hub.app import create_app
from hub.db import session
from hub.models import Event, SkillFileVersion
from hub.people import Actor, Refused
from tests.support import temporary_database, whole_png, wired_bridge
from tests.test_bridge import call, load_bridge


class SkillChangeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory, "AIPM_TOKEN": "test-admin",
                                                 "AIPM_ACTOR": "manager"}))
        self.folder = Path(directory, "sample")
        self.folder.mkdir()
        self.path = self.folder / "SKILL.md"
        self.path.write_bytes(b"old\r\n")
        self.app = create_app()
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:18765/api/v1/",
            headers={"Authorization": "Bearer test-admin"},
        ))
        member = uuid4().hex
        await self.post("members", {"id": member}, status=201)
        token = await self.post(f"members/{member}/tokens", {}, status=201)
        self.worker = token["token"]
        self.item = (await self.post("items", {"title": "检查", "assignee": member}, status=201))["id"]
        self.route = f"items/{self.item}"
        await self.post(self.route + "/claim", {}, worker=True)
        self.entry = {"skill": "sample", "content": "new\n", "reason": " 加上  说明 "}

    async def post(self, path, data, *, worker=False, status=200):
        headers = {"Authorization": "Bearer " + self.worker} if worker else {}
        response = await self.http.post(path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text[:1000])
        return response.json()

    async def deliver(self, entries, status=200):
        return await self.post(self.route + "/submit", {"summary": "完成", "skill_changes": entries},
                               worker=True, status=status)

    async def test_mcp_proposes_at_delivery(self):
        self.http.headers["Authorization"] = "Bearer " + self.worker
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                tools = {t.name: t for t in (await client.list_tools()).tools}
                self.assertIn("skill_changes", tools["submit_task"].input_schema["properties"])
                self.assertFalse(any("adopt" in name or "restore" in name for name in tools))
                claim = await client.call_tool("claim_task", {"task": self.item})
                self.assertIn("skill_changes", claim.structured_content["next"])
                delivery = await client.call_tool("submit_task", {
                    "task": self.item, "summary": "完成", "skill_changes": [self.entry],
                })
                self.assertFalse(delivery.is_error, delivery.content)
                self.assertIn("采纳前技能库不变", delivery.structured_content["next"])
                self.assertNotIn("skill_changes", delivery.structured_content["task"])
                read = await client.call_tool("get_task", {"task": self.item})
                self.assertEqual(read.structured_content["skill_changes"][0]["via"], "mcp")

    async def put(self, path, data, *, worker=False, status=200):
        headers = {"Authorization": "Bearer " + self.worker} if worker else {}
        response = await self.http.put(path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text[:1000])
        return response.json()

    async def test_manager_saves_and_uploads(self):
        entry = "---\ndescription: 上传来的技能\ntags: 测试\n---\n正文\n"
        files = [{"file": "SKILL.md", "content": entry}, {"file": "references/how.md", "content": "附件\n"}]
        await self.put("skills/uploaded", {"files": files}, worker=True, status=403)
        await self.put("skills/uploaded", {"files": files[1:]}, status=422)  # 新技能要带 SKILL.md
        await self.put("skills/Bad_Name", {"files": files}, status=422)
        await self.put("skills/uploaded", {"files": [{"content": "---\nname: other\ndescription: x\n---\n"}]}, status=422)
        await self.put("skills/uploaded", {"files": [{"content": entry + 'password="abcdefg"\n'}]}, status=422)
        self.assertNotIn("uploaded", [skill.name for skill in skills.catalog()])
        saved = await self.put("skills/uploaded", {"files": files, "note": "从外面拿来的"})
        self.assertEqual((saved["new"], saved["written"], saved["unchanged"]), (True, ["SKILL.md", "references/how.md"], []))
        listed = {skill["name"]: skill for skill in (await self.http.get("skills")).json()["skills"]}
        self.assertEqual((listed["uploaded"]["description"], listed["uploaded"]["mirror"]), ("上传来的技能", False))
        # 再传一次：只写变了的那个文件，旧的一版留着，可以退回。
        files[1]["content"] = "附件改过\n"
        again = await self.put("skills/uploaded", {"files": files})
        self.assertEqual((again["new"], again["written"], again["unchanged"]), (False, ["references/how.md"], ["SKILL.md"]))
        await self.put("skills/uploaded", {"files": files}, status=422)  # 一点没变
        doc = (await self.http.get("skills/uploaded", params={"file": "references/how.md"})).json()
        self.assertEqual((doc["content"], len(doc["versions"])), ("附件改过\n", 2))
        with session() as db:
            event = db.scalar(select(Event).where(Event.kind == "skill.saved").order_by(Event.id.desc()))
            self.assertEqual((event.body, event.data["new"], event.data["files"][0]["file"]), ("uploaded", False, "references/how.md"))
        # 已有技能照现有的换行写回。
        await self.put("skills/sample", {"files": [{"content": "edited\n"}]})
        self.assertEqual(self.path.read_bytes(), b"edited\r\n")

    async def test_pictures(self):
        png = whole_png()
        encode = lambda payload: base64.b64encode(payload).decode()
        picture = {"file": "assets/style.png", "content": encode(png), "encoding": "base64"}
        route = "skills/sample"
        for bad in [
            {**picture, "encoding": "utf-8"},                                  # 图片要用 base64
            {"file": "notes.md", "content": encode(b"text"), "encoding": "base64"},  # 文本不用 base64
            {**picture, "content": "not base64!"},
            {**picture, "content": encode(b"GIF89a" + b"\0" * 8)},            # 内容和扩展名对不上
            {**picture, "content": encode(png + b"\0" * skills.MAX_IMAGE)},   # 太大
            {**picture, "file": "assets/vector.svg"},                          # 不收 svg
        ]:
            await self.put(route, {"files": [bad]}, status=422)
        await self.put(route, {"files": [picture]}, worker=True, status=403)
        saved = await self.put(route, {"files": [picture, {"file": "notes.md", "content": "看 assets/style.png\n"}]})
        self.assertEqual(saved["written"], ["assets/style.png", "notes.md"])
        self.assertEqual((self.folder / "assets/style.png").read_bytes(), png)
        self.assertEqual((await self.put(route, {"files": [picture, {"content": "edited\n"}]}))["unchanged"], ["assets/style.png"])
        # 网页：先拿到图片的说明，再单独取图。
        doc = (await self.http.get(route, params={"file": "assets/style.png"})).json()
        self.assertEqual((doc["image"], doc["content"], doc["versions"]), ({"content_type": "image/png", "size": len(png)}, "", []))
        raw = await self.http.get(route + "/raw", params={"file": "assets/style.png"})
        self.assertEqual((raw.status_code, raw.headers["content-type"], raw.content), (200, "image/png", png))
        self.assertEqual((await self.http.get(route + "/raw", params={"file": "notes.md"})).status_code, 404)
        self.assertEqual((await self.http.get(route, params={"file": "assets/style.png", "version": "x"})).status_code, 422)
        # Agent：读图片文件拿到的是一张图。
        self.http.headers["Authorization"] = "Bearer " + self.worker
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                read = await client.call_tool("load_skill", {"skill": "sample", "file": "assets/style.png", "task": self.item})
                self.assertFalse(read.is_error, read.content)
                kinds = [block.type for block in read.content]
                self.assertEqual(kinds, ["text", "image"])
                self.assertEqual((read.content[1].mime_type, base64.b64decode(read.content[1].data)), ("image/png", png))
                self.assertEqual(read.structured_content["image"]["size"], len(png))
                listed = await client.call_tool("load_skill", {"skill": "sample"})
                self.assertIn("assets/style.png", listed.structured_content["files"])
        self.http.headers["Authorization"] = "Bearer test-admin"
        # 一个技能的图片有上限。
        many = [{**picture, "file": f"assets/{n}.png", "content": encode(png + bytes([n]))} for n in range(skills.MAX_IMAGES)]
        await self.put(route, {"files": many}, status=422)
        # 删除：图片直接删，文本删之前留底，SKILL.md 不能删。
        delete = lambda file, status=200, **more: self.remove(route + "/files", file, status, **more)
        await delete("assets/style.png", 403, worker=True)
        await delete("SKILL.md", 422)
        await delete("assets/missing.png", 404)
        self.assertEqual((await delete("assets/style.png"))["removed"], "assets/style.png")
        self.assertFalse((self.folder / "assets/style.png").exists())
        await delete("notes.md")
        with session() as db:
            self.assertEqual(db.scalars(select(SkillFileVersion.content).where(
                SkillFileVersion.skill == "sample", SkillFileVersion.file == "notes.md")).all(), ["看 assets/style.png\n"])

    async def test_proposed_pictures(self):
        """An Agent proposes a skill that carries pictures; a manager sees them and adopts the lot."""
        png = whole_png()
        encode = lambda payload: base64.b64encode(payload).decode()
        entry = dict(skill="with-art", content="---\ndescription: 带参考图的做法\n---\n![好的](assets/good.png)\n", reason="带上参考图")
        picture = dict(skill="with-art", file="assets/good.png", content=encode(png), encoding="base64", reason="带上参考图")
        self.http.headers["Authorization"] = "Bearer " + self.worker
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                schema = (await client.list_tools()).tools
                proposing = next(tool for tool in schema if tool.name == "propose_skill")
                self.assertIn("base64", str(proposing.input_schema))
                for bad in [
                    {**picture, "encoding": "utf-8"},                              # 图片要写 encoding=base64
                    {**entry, "encoding": "base64"},                               # 文本不用 base64
                    {**picture, "content": "not base64!"},
                    {**picture, "content": encode(b"GIF89a" + b"\0" * 8)},        # 内容和扩展名对不上
                    {**picture, "content": encode(png + b"\0" * skills.MAX_IMAGE)},  # 太大
                    {**picture, "file": "assets/vector.svg"},                      # 不收 svg
                ]:
                    refused = await client.call_tool("propose_skill", {"changes": [entry, bad]})
                    self.assertTrue(refused.is_error, bad)
                alone = await client.call_tool("propose_skill", {"changes": [picture]})
                self.assertTrue(alone.is_error)  # 新技能的图片要等 SKILL.md。
                first = await client.call_tool("propose_skill", {"changes": [entry, picture]})
                self.assertFalse(first.is_error, first.content)
                # SKILL.md 还在等审批，接着再提附件也收。
                later = await client.call_tool("propose_skill", {"changes": [
                    dict(picture, file="assets/bad.png", content=encode(png + b"\1"), reason="再补一张反例")]})
                self.assertFalse(later.is_error, later.content)
        self.http.headers["Authorization"] = "Bearer test-admin"
        waiting = {c["file"]: c for c in (await self.http.get("skills")).json()["changes"] if c["skill"] == "with-art"}
        self.assertEqual(sorted(waiting), ["SKILL.md", "assets/bad.png", "assets/good.png"])
        shown = waiting["assets/good.png"]
        self.assertEqual((shown["kind"], shown["image"], shown["via"]), ("new-file", {"content_type": "image/png", "size": len(png)}, "mcp"))
        self.assertNotIn("diff", shown)
        raw = await self.http.get(f"skill-changes/{shown['id']}/raw")
        self.assertEqual((raw.status_code, raw.headers["content-type"], raw.content), (200, "image/png", png))
        self.assertEqual((await self.http.get(f"skill-changes/{waiting['SKILL.md']['id']}/raw")).status_code, 404)
        # 图片也要等 SKILL.md 先采纳；采纳后原样写进技能库。
        await self.post(f"skill-changes/{shown['id']}/adopt", {}, status=409)
        for file in ("SKILL.md", "assets/good.png", "assets/bad.png"):
            await self.post(f"skill-changes/{waiting[file]['id']}/adopt", {})
        folder = self.folder.parent / "with-art"
        self.assertEqual((folder / "assets/good.png").read_bytes(), png)
        self.assertEqual((await self.library())["with-art"]["pictures"], 2)
        # 换一张已有的图：提议之后技能库里的图变了，就过期。
        swap = (await self.deliver([dict(picture, content=encode(png + b"\2"), reason="换一张更清楚的")]))["skill_changes"][0]
        self.assertEqual((swap["kind"], swap["stale"]), ("edit", False))
        (folder / "assets/good.png").write_bytes(png + b"\3")
        await self.post(f"skill-changes/{swap['id']}/adopt", {}, status=409)
        self.assertEqual((folder / "assets/good.png").read_bytes(), png + b"\3")
        # 和现在一样的图不用提。
        await self.post(self.route + "/reject", {"reason": "重提"})
        await self.post(self.route + "/claim", {}, worker=True)
        await self.deliver([dict(picture, content=encode(png + b"\3"))], status=422)

    async def test_command_line_proposal(self):
        """Files go straight from a command line to the platform, pictures included, and wait for a manager."""
        png = whole_png()
        entry = "---\ndescription: 命令行提上来的\n---\n![图](assets/a.png)\n"
        worker = {"Authorization": "Bearer " + self.worker, "User-Agent": "curl/8.7.1"}
        form = {"skill": "from-cli", "reason": "文件多，直接传"}
        files = [("files", ("SKILL.md", entry.encode(), "text/markdown")), ("files", ("assets/a.png", png, "image/png"))]
        self.assertEqual((await self.http.post("skill-changes", data=form, files=files, headers={"Authorization": ""})).status_code, 401)
        self.assertEqual((await self.http.post("skill-changes", data=form, headers=worker)).status_code, 422)  # 没带文件
        binary = [("files", ("tool.bin", b"\xff\xfe\0", "application/octet-stream"))]
        self.assertEqual((await self.http.post("skill-changes", data=form, files=binary, headers=worker)).status_code, 422)
        sent = await self.http.post("skill-changes", data=form, files=files, headers=worker)
        self.assertEqual(sent.status_code, 201, sent.text)
        changes = {c["file"]: c for c in sent.json()["changes"]}
        self.assertEqual([(c["via"], c["agent"], c["item"]) for c in changes.values()], [("cli", "curl/8.7.1", None)] * 2)
        self.assertEqual(changes["assets/a.png"]["image"]["size"], len(png))
        self.assertNotIn("from-cli", [skill.name for skill in skills.catalog()])
        # JSON 和 MCP 的写法一样。
        again = await self.post("skill-changes", {"changes": [
            {"skill": "from-cli", "file": "notes.md", "content": "补充\n", "reason": "再补一份"}]}, worker=True, status=201)
        self.assertEqual(len(again["proposed"]), 1)
        await self.post("skill-changes", {"changes": []}, worker=True, status=422)
        for file in ("SKILL.md", "assets/a.png"):
            await self.post(f"skill-changes/{changes[file]['id']}/adopt", {})
        self.assertEqual((self.folder.parent / "from-cli/assets/a.png").read_bytes(), png)

    async def test_origin_and_history(self):
        """The library says how each skill came in and who changed it, and tells what happened lately."""
        # 直接放在技能库目录里的，平台没有它进库的记录。
        self.assertEqual((await self.library())["sample"]["origin"]["how"], "disk")
        # 网页上传的。
        await self.put("skills/uploaded", {"note": "从外面拿来的", "files": [
            {"file": "SKILL.md", "content": "---\ndescription: 上传来的技能\n---\n正文\n"}, {"file": "notes.md", "content": "附件\n"}]})
        # Agent 提议、管理者采纳的。
        proposal = dict(skill="proposed", content="---\ndescription: 提上来的技能\n---\n", reason="攒下的做法")
        first = (await self.deliver([proposal, dict(proposal, file="notes.md", content="附件\n")]))["skill_changes"]
        for change in sorted(first, key=lambda c: c["file"]):
            await self.post(f"skill-changes/{change['id']}/adopt", {})
        await self.patch("skills/proposed/meta", {"domain": "流程与交付"})
        listed = await self.library()
        uploaded, proposed = listed["uploaded"]["origin"], listed["proposed"]["origin"]
        self.assertEqual((uploaded["how"], uploaded["by"]["id"], uploaded["files"], uploaded["note"]), ("upload", "manager", 2, "从外面拿来的"))
        self.assertEqual((proposed["how"], proposed["adopted_by"]["id"], proposed["item"]["id"], proposed["reason"]),
                         ("proposal", "manager", self.item, "攒下的做法"))
        self.assertNotEqual(proposed["by"]["id"], "manager")  # 来源写的是提议的人，不是采纳的人。
        self.assertEqual((listed["proposed"]["last_change"]["kind"], listed["proposed"]["last_change"]["author"]["id"]),
                         ("skill.filed", "manager"))
        self.assertEqual(listed["uploaded"]["last_change"]["kind"], "skill.saved")
        story = (await self.http.get("skills/proposed/history")).json()["events"]
        self.assertEqual([event["kind"] for event in story],
                         ["skill.filed", "skill.changed", "skill.changed", "skill.proposed", "skill.proposed"])
        adopted = next(event for event in story if event["kind"] == "skill.changed" and event["files"] == ["SKILL.md"])
        self.assertEqual((adopted["new"], adopted["by"]["id"], adopted["proposal"]["by"]["id"], adopted["item"]["id"]),
                         (True, "manager", proposed["by"]["id"], self.item))
        self.assertEqual(story[0]["fields"], {"domain": "流程与交付"})
        recent = (await self.http.get("skills")).json()["activity"]
        self.assertEqual((recent[0]["kind"], recent[0]["skill"]), ("skill.filed", "proposed"))
        self.assertNotIn("skill.read", {event["kind"] for event in recent})
        self.assertEqual((await self.http.get("skills/unknown/history")).json()["events"], [])

    async def remove(self, path, file, status=200, *, worker=False):
        headers = {"Authorization": "Bearer " + self.worker} if worker else {}
        response = await self.http.delete(path, params={"file": file}, headers=headers)
        self.assertEqual(response.status_code, status, response.text[:1000])
        return response.json()

    async def patch(self, path, data, *, worker=False, status=200):
        headers = {"Authorization": "Bearer " + self.worker} if worker else {}
        response = await self.http.patch(path, json=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text[:1000])
        return response.json()

    async def library(self):
        return {skill["name"]: skill for skill in (await self.http.get("skills")).json()["skills"]}

    async def test_filing_and_discovery(self):
        entry = "---\ndescription: 画角色原画或验收美术资源时使用，写了头身比和描边\n---\n正文\n"
        await self.put("skills/art-guide", {"files": [{"content": entry}]})
        fresh = (await self.library())["art-guide"]
        # 刚进来的先待整理：没定领域，过不了启用。
        self.assertEqual((fresh["status"], fresh["scope"], fresh["domain"], fresh["cleanup"]), ("draft", "common", "", []))
        self.assertEqual({check["key"]: check["ok"] for check in fresh["checks"]},
                         {"description": True, "domain": False, "similar": True})
        meta = "skills/art-guide/meta"
        await self.patch(meta, {"status": "active"}, status=422)
        await self.patch(meta, {"scope": "wide"}, status=422)
        await self.patch(meta, {"domain": "界面与美术"}, worker=True, status=403)
        filed = await self.patch(meta, {"scope": "special", "domain": "界面与美术", "owner": "章圃",
                                        "applies": ["角色", "美术"], "status": "active"})
        self.assertEqual((filed["status"], filed["scope_label"], filed["for"]), ("active", "专项", ["角色", "美术"]))
        await self.patch(meta, {"owner": "章圃"}, status=422)  # 一点没变
        # 再传一次原来的文件，整理好的信息不丢，也不算改动。
        await self.put("skills/art-guide", {"files": [{"content": entry}]}, status=422)
        text = (await self.http.get("skills/art-guide")).json()["content"]
        self.assertIn("scope: special", text)
        self.assertEqual(len((await self.http.get("skills/art-guide")).json()["versions"]), 2)
        # 管线步骤点了它、Agent 读过它，都算在概览里。
        await self.post("pipelines", {"name": "角色制作", "steps": [{"name": "原画", "skills": ["art-guide"]}]}, status=201)
        tagged = (await self.post("items", {"title": "新角色", "tags": ["角色"]}, status=201))["id"]
        self.http.headers["Authorization"] = "Bearer " + self.worker
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                listed = (await client.call_tool("find_skills", {})).structured_content
                self.assertEqual([skill["name"] for skill in listed["skills"]], ["sample"])  # 专项不在默认清单里
                self.assertIn("1 个专项", listed["more"])
                found = (await client.call_tool("find_skills", {"query": "角色"})).structured_content
                self.assertEqual(([skill["name"] for skill in found["skills"]], "more" in found), (["art-guide"], False))
                claim = (await client.call_tool("claim_task", {"task": tagged})).structured_content
                self.assertEqual([skill["name"] for skill in claim["task"]["suggested_skills"]], ["art-guide"])
                self.assertIn("suggested_skills", claim["next"])
                self.assertNotIn("core_skills", claim["task"])  # 还没有通用技能
                # 通用技能每次认领都带上，不用步骤或标签点名；工作项上已经列了的不重复。
                await self.http.patch("skills/sample/meta", json={"scope": "core"}, headers={"Authorization": "Bearer test-admin"})
                await client.call_tool("update_task", {"task": tagged, "release": True})
                again = (await client.call_tool("claim_task", {"task": tagged})).structured_content
                self.assertEqual([skill["name"] for skill in again["task"]["core_skills"]], ["sample"])
                self.assertEqual([skill["name"] for skill in again["task"]["suggested_skills"]], ["art-guide"])
                self.assertIn("core_skills", again["next"])
                plain = (await client.call_tool("get_task", {"task": self.item})).structured_content
                self.assertNotIn("suggested_skills", plain)
                await client.call_tool("load_skill", {"skill": "art-guide", "task": tagged})
                # 退役的和待整理的，Agent 搜不到。
                admin = {"Authorization": "Bearer test-admin"}
                retired = await self.http.patch(meta, json={"status": "retired"}, headers=admin)
                self.assertEqual(retired.status_code, 200, retired.text)
                gone = (await client.call_tool("find_skills", {"query": "角色"})).structured_content
                self.assertEqual(gone["skills"], [])
        self.http.headers["Authorization"] = "Bearer test-admin"
        seen = (await self.library())["art-guide"]
        self.assertEqual((seen["reads"], seen["reads_recent"], [step["step_name"] for step in seen["steps"]]), (1, 1, ["原画"]))
        self.assertTrue(seen["last_read"] and seen["updated_at"])
        # 镜像：档位和领域可以定，说明和标签不行。
        self.path.write_bytes("---\ndescription: 镜像来的技能，改外部仓库时使用\nsource: client_repo/x\n---\n".encode())
        await self.patch("skills/sample/meta", {"description": "别的说明"}, status=422)
        self.assertEqual((await self.patch("skills/sample/meta", {"domain": "代码规范"}))["domain"], "代码规范")

    async def test_mirror_is_read_only(self):
        self.path.write_bytes("---\ndescription: 镜像\nsource: client_repo/.agents/skills/sample\n---\n".encode())
        await self.put("skills/sample", {"files": [{"content": "changed\n"}]}, status=422)
        await self.deliver([self.entry], status=422)
        self.assertTrue((await self.http.get("skills")).json()["skills"][0]["mirror"])

    async def test_proposal_without_work_item(self):
        entry = dict(skill="loose", content="---\ndescription: 不挂工作项\n---\n", reason="平时攒下的做法")
        self.http.headers["Authorization"] = "Bearer " + self.worker
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                first = await client.call_tool("propose_skill", {"changes": [entry]})
                self.assertFalse(first.is_error, first.content)
                second = await client.call_tool("propose_skill", {"changes": [dict(entry, reason="重提")]})
                bad = await client.call_tool("propose_skill", {"changes": [dict(entry, skill="Bad")]})
                self.assertTrue(bad.is_error)
        self.http.headers["Authorization"] = "Bearer test-admin"
        waiting = [c for c in (await self.http.get("skills")).json()["changes"] if c["skill"] == "loose"]
        change, = waiting  # 同一个人对同一个文件重提，之前那条作废。
        self.assertEqual((change["id"], change["item"], change["kind"], change["via"]),
                         (second.structured_content["proposed"][0], None, "new-skill", "mcp"))
        self.assertIn("+description: 不挂工作项", change["diff"])  # 没有工作项页可看，对比直接跟着列表给。
        self.assertNotIn("loose", [skill.name for skill in skills.catalog()])
        adopted = await self.post(f"skill-changes/{change['id']}/adopt", {})
        self.assertEqual((adopted["status"], adopted["item"]), ("adopted", None))
        self.assertIn("loose", [skill.name for skill in skills.catalog()])

    async def test_a_damaged_picture_is_stopped_before_it_waits_for_review(self):
        """Regression check: base64 copied out by a model lost characters, and the broken PNG went on to be adopted."""
        png = whole_png(bytes(range(256)) * 40)
        at = png.index(b"IDAT") + 30
        encode = lambda payload: base64.b64encode(payload).decode()
        picture = dict(skill="sample", file="assets/sheet.png", encoding="base64", reason="参考图")
        for broken in (png[:at] + bytes([png[at] ^ 0x20]) + png[at + 1:], png[:at] + png[at + 3:], png[:len(png) // 2]):
            refused = await self.post("skill-changes", {"changes": [dict(picture, content=encode(broken))]}, worker=True, status=422)
            self.assertIn("坏图", refused["detail"])
            self.assertIn("path", refused["detail"])
            # 管理者在网页上传的也一样。
            await self.put("skills/sample", {"files": [{"file": "assets/sheet.png", "content": encode(broken), "encoding": "base64"}]}, status=422)
        self.assertEqual([c for c in (await self.http.get("skills")).json()["changes"] if c["skill"] == "sample"], [])
        await self.post("skill-changes", {"changes": [dict(picture, content=encode(png))]}, worker=True, status=201)

    async def test_files_named_by_path_are_read_by_the_bridge_and_arrive_whole(self):
        aipm = load_bridge()
        self.assertEqual((aipm.MAX_SKILL_FILE, aipm.MAX_CHANGES, aipm.SKILL_ENTRY), (skills.MAX_IMAGE, skill_changes.MAX_PROPOSED, skills.ENTRY))
        self.assertEqual(set(aipm.PICTURES), set(skills.IMAGES))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"AIPM_HOME": str(root / "home")}))
        # 一个在本机写好的新技能目录：正文、两张几百 KB 的图、一个该跳过的隐藏文件。
        draft = root / "ui-sheets"
        (draft / "assets").mkdir(parents=True)
        (draft / "SKILL.md").write_text("---\ndescription: 界面切图对照\n---\n![按钮](assets/buttons.png)\n", encoding="utf-8")
        buttons, port = whole_png(os.urandom(350 * 1024)), whole_png(os.urandom(120 * 1024))
        (draft / "assets/buttons.png").write_bytes(buttons)
        (draft / "assets/port.png").write_bytes(port)
        (draft / ".DS_Store").write_bytes(b"\0\1\2")
        bridge, asked = wired_bridge(aipm, self.http, self.worker, agent="Antigravity/1.0")
        forward = lambda *message: asyncio.to_thread(bridge.forward, call(*message[:2], **message[2]))

        sent = await forward(1, "propose_skill", {"changes": [dict(skill="ui-sheets", path=str(draft), reason="整目录提交")]})
        self.assertFalse(sent["result"]["isError"], sent)
        answer = sent["result"]["structuredContent"]
        self.assertEqual([(entry["file"], entry["bytes"]) for entry in answer["files"]], [
            ("SKILL.md", (draft / "SKILL.md").stat().st_size), ("assets/buttons.png", len(buttons)), ("assets/port.png", len(port))])
        self.assertEqual(asked, [("POST", "http://127.0.0.1:18765/api/v1/skill-changes")])  # 不经 /mcp，一次发完
        waiting = {c["file"]: c for c in (await self.http.get("skills")).json()["changes"] if c["skill"] == "ui-sheets"}
        self.assertEqual([waiting[file]["id"] for file in ("SKILL.md", "assets/buttons.png", "assets/port.png")], answer["proposed"])
        # 记成这位 Agent 经 MCP 提的，不是命令行。
        self.assertEqual({(c["via"], c["agent"]) for c in waiting.values()}, {("mcp", "Antigravity/1.0")})
        for file in ("SKILL.md", "assets/buttons.png", "assets/port.png"):
            await self.post(f"skill-changes/{waiting[file]['id']}/adopt", {})
        kept = self.folder.parent / "ui-sheets"
        for file, payload in (("assets/buttons.png", buttons), ("assets/port.png", port)):
            self.assertEqual(hashlib.sha256((kept / file).read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())

        # 单个文件：file 说它放在技能里哪儿；现写的文本和它可以在同一次里。
        retouched = whole_png(os.urandom(80 * 1024))
        (root / "new-buttons.png").write_bytes(retouched)
        mixed = await forward(2, "propose_skill", {"changes": [
            dict(skill="ui-sheets", file="assets/buttons.png", path=str(root / "new-buttons.png"), reason="换成新版按钮"),
            dict(skill="ui-sheets", file="notes.md", content="按钮换了新版\n", reason="记一笔"),
        ]})
        self.assertFalse(mixed["result"]["isError"], mixed)
        swap, _ = mixed["result"]["structuredContent"]["proposed"]
        await self.post(f"skill-changes/{swap}/adopt", {})
        self.assertEqual((kept / "assets/buttons.png").read_bytes(), retouched)

        # 接入程序自己就能说清楚的拒绝，不去打扰平台。
        del asked[:]
        refusal = lambda answer: (answer["result"]["isError"], answer["result"]["content"][0]["text"])
        lone = dict(skill="ui-sheets", path=str(root / "new-buttons.png"), reason="没写放哪儿")
        self.assertIn("要写 file", refusal(await forward(3, "propose_skill", {"changes": [lone]}))[1])
        (root / "big.png").write_bytes(whole_png(os.urandom(skills.MAX_IMAGE)))
        big = dict(skill="ui-sheets", file="assets/big.png", path=str(root / "big.png"), reason="太大")
        self.assertIn("最大 1 MB", refusal(await forward(4, "propose_skill", {"changes": [big]}))[1])
        (root / "tool.bin").write_bytes(b"\xff\xfe\0")
        binary = dict(skill="ui-sheets", file="tool.bin", path=str(root / "tool.bin"), reason="不是文本")
        self.assertIn("不是 UTF-8 文本", refusal(await forward(5, "propose_skill", {"changes": [binary]}))[1])
        many = root / "many"
        many.mkdir()
        for n in range(skill_changes.MAX_PROPOSED + 1):
            (many / f"{n}.md").write_text("x", encoding="utf-8")
        self.assertIn("超过 20 个", refusal(await forward(6, "propose_skill", {"changes": [dict(skill="m", path=str(many), reason="太多")]}))[1])
        self.assertEqual(asked, [])
        # 平台的拒绝原样带回：和技能库里一样的图不用提。
        same = dict(skill="ui-sheets", file="assets/port.png", path=str(draft / "assets/port.png"), reason="没变")
        self.assertEqual(refusal(await forward(7, "propose_skill", {"changes": [same]})),
                         (True, "Error executing tool propose_skill: assets/port.png 和技能库里现在的图片一样，请提交改动后的图片"))

        # 随交付提的：文件填好后仍走 /mcp，和交付结论在同一次里。
        (root / "port-v2.png").write_bytes(whole_png(os.urandom(200 * 1024)))
        async with self.app.router.lifespan_context(self.app):
            del asked[:]
            delivered = await forward(8, "submit_task", dict(task=self.item, summary="换了港口图", skill_changes=[
                dict(skill="ui-sheets", file="assets/port.png", path=str(root / "port-v2.png"), reason="港口改版")]))
            self.assertFalse(delivered["result"].get("isError"), delivered)
            self.assertEqual(asked, [("POST", "http://127.0.0.1:18765/mcp")])
        change, = (await self.http.get(self.route)).json()["skill_changes"]
        self.assertEqual((change["file"], change["image"]["size"], change["agent"]),
                         ("assets/port.png", (root / "port-v2.png").stat().st_size, "Antigravity/1.0"))
        raw = await self.http.get(f"skill-changes/{change['id']}/raw")
        self.assertEqual(raw.content, (root / "port-v2.png").read_bytes())

    async def test_a_path_that_reaches_the_platform_is_answered_with_what_to_do(self):
        entry = dict(skill="sample", path="/tmp/SKILL.md", reason="没经过接入程序")
        direct = await self.post("skill-changes", {"changes": [entry]}, worker=True, status=422)
        self.assertIn("重启 Agent", direct["detail"])
        self.assertIn("/api/v1/skill-changes", direct["detail"])
        both = await self.post("skill-changes", {"changes": [dict(entry, content="x")]}, worker=True, status=422)
        self.assertIn("只填一个", both["detail"])
        self.assertIn("重启 Agent", (await self.deliver([entry], status=422))["detail"])

    async def test_adopt_and_restore(self):
        binary = self.folder / "image.bin"
        binary.write_bytes(b"\xff\0")
        other = self.folder / "notes"
        other.write_bytes(b"untouched")
        change, = (await self.deliver([self.entry]))["skill_changes"]
        self.assertEqual(change["diff"], "--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1 @@\n-old\n+new")
        self.assertEqual(change["reason"], "加上 说明")
        self.assertEqual(self.path.read_bytes(), b"old\r\n")
        route = f"skill-changes/{change['id']}/adopt"
        await self.post(route, {}, worker=True, status=403)
        restore = {"file": "SKILL.md", "version": change["base_version"]}
        await self.post("skills/sample/restore", restore, worker=True, status=403)
        with session() as db:
            mcp = Actor("manager", "管理者", "manager", via="mcp")
            for action, args in [(skill_changes.decide, (change["id"], "adopted")),
                                 (skill_changes.restore, ("sample", "SKILL.md", restore["version"]))]:
                with self.assertRaises(Refused) as caught:
                    action(db, mcp, *args)
                self.assertEqual(caught.exception.status, 403)
        # 技能库页把每项待处理的对比都带上，管理者在那里一次处理一批；工作台只要清单，不带对比。
        library = (await self.http.get("skills")).json()
        listed = next(c for c in library["changes"] if c["id"] == change["id"])
        self.assertEqual((listed["diff"], listed["added"], listed["removed"]), (change["diff"], 1, 1))
        overview = (await self.http.get("overview")).json()
        self.assertNotIn("diff", next(c for c in overview["skill_changes"] if c["id"] == change["id"]))
        decision = await self.post(route, {"note": "通过"})
        self.assertEqual((decision["status"], decision["note"]), ("adopted", "通过"))
        self.assertEqual(self.path.read_bytes(), b"new\r\n")
        digest = skills.version_of(b"new\r\n")
        self.assertEqual(decision["version"], digest)
        with session() as db:
            self.assertEqual(db.get(SkillFileVersion, ("sample", "SKILL.md", digest)).content, "new\r\n")
            event = db.scalar(select(Event).where(Event.item_id == self.item, Event.kind == "skill.changed"))
            self.assertEqual(event.data["to"], digest)
        self.assertEqual((await self.http.get("skills/sample")).json()["content"], "new\r\n")
        self.assertEqual((await self.post("skills/sample/restore", restore))["content"], "old\r\n")
        self.assertEqual(self.path.read_bytes(), b"old\r\n")
        self.assertEqual((binary.read_bytes(), other.read_bytes()), (b"\xff\0", b"untouched"))
        with session() as db:
            event = db.scalar(select(Event).where(Event.kind == "skill.restored").order_by(Event.id.desc()))
            self.assertEqual(event.data, {"from": digest, "to": restore["version"], "file": "SKILL.md"})
        await self.post("skills/sample/restore", restore, status=409)
        await self.post("skills/sample/restore", {**restore, "version": "missing"}, status=404)

    async def test_a_proposal_keeps_the_head_it_does_not_mention(self):
        # 外部仓库里的副本，文件头只有名字和说明；标签、怎么归档、管哪些文件只写在平台这一份里。
        kept = ("tags: 程序 界面\nscope: special\ndomain: 界面与美术\nowner: 章圃\nfor: 美术/表现\n"
                'paths: "client/Assets/**/*.cs"\n')
        full = "---\nname: sample\ndescription: 写示例时使用\n" + kept + "---\n旧正文\n"
        bare = "---\nname: sample\ndescription: 写示例时使用\n---\n"
        self.path.write_bytes(full.replace("\n", "\r\n").encode())
        aside = self.folder / "aside.md"
        aside.write_bytes("---\nkind: 附件\n---\n旧\n".encode())

        async def again(*entries):
            """Deliver once more, and the proposals of this delivery that are still waiting, newest first."""
            if (await self.http.get(self.route)).json()["status"] == "reviewing":
                await self.post(self.route + "/reject", {"reason": "再看"})
                await self.post(self.route + "/claim", {}, worker=True)
            return [c for c in (await self.deliver(list(entries)))["skill_changes"] if c["status"] == "open"]

        async def adopted(change):
            await self.post(f"skill-changes/{change['id']}/adopt", {})
            return self.path.read_bytes().decode()

        # 只少了那几行的，补上以后和现在的一样：不算改动。
        await self.deliver([dict(self.entry, content=bare + "旧正文\n")], status=422)
        other, change = await again(dict(self.entry, content=bare + "新正文\n"),
                                    dict(self.entry, file="aside.md", content="新\n"))
        # 待审批里看到的就是将来写入的：没提到的行不显示成被删。
        self.assertEqual((change["added"], change["removed"]), (1, 1))
        self.assertNotIn("-tags", change["diff"])
        self.assertIn("-kind: 附件", other["diff"])  # 只有 SKILL.md 的文件头这样对待，附件照提上来的写
        self.assertEqual(await adopted(change), full.replace("旧正文", "新正文").replace("\n", "\r\n"))
        await self.post(f"skill-changes/{other['id']}/adopt", {})
        self.assertEqual(aside.read_bytes(), "新\n".encode())
        # 提议里写了的以提议为准，写成空值就是去掉。
        said = "---\nname: sample\ndescription: 写示例和核对示例时使用\nowner:\nfor: 活动\n---\n新正文\n"
        change, = await again(dict(self.entry, content=said))
        head = skills._front_matter(skill_changes._lf(await adopted(change)))
        self.assertEqual((head["description"], head["owner"], head["for"]), ("写示例和核对示例时使用", "", "活动"))
        self.assertEqual((head["tags"], head["scope"], head["domain"], head["paths"]),
                         ("程序 界面", "special", "界面与美术", "client/Assets/**/*.cs"))
        # 这样入库之前提的、还在待审批里的：库里存的是原样，看差异和采纳时同样补上。
        with patch("hub.skills.carry_head", side_effect=lambda previous, text: text):
            earlier, = await again(dict(self.entry, content=bare + "第三版\n"))
            self.assertIn("-tags: 程序 界面", earlier["diff"])
        listed = next(c for c in (await self.http.get("skills")).json()["changes"] if c["id"] == earlier["id"])
        self.assertNotIn("-tags", listed["diff"])
        self.assertIn("-description: 写示例和核对示例时使用", listed["diff"])
        head = skills._front_matter(skill_changes._lf(await adopted(earlier)))
        self.assertEqual((head["description"], head["tags"], head["for"], head["paths"]),
                         ("写示例时使用", "程序 界面", "活动", "client/Assets/**/*.cs"))
        self.assertNotIn("owner", head)  # 空着的那一行没有可留的
        self.assertTrue(self.path.read_bytes().endswith("---\r\n第三版\r\n".encode()))
        # 采纳以后记下的是实际写入的：动态里的对比不再显示这些行被删。
        done = next(c for c in (await self.http.get(self.route)).json()["skill_changes"] if c["id"] == earlier["id"])
        self.assertNotIn("-tags", done["diff"])
        # 以前真丢了字段的那些提议，对比照当时写入的显示，不回头改写。
        with patch("hub.skills.carry_head", side_effect=lambda previous, text: text):
            lossy, = await again(dict(self.entry, content=bare + "第四版\n"))
            self.assertNotIn("tags", skills._front_matter(skill_changes._lf(await adopted(lossy))))
        done = next(c for c in (await self.http.get(self.route)).json()["skill_changes"] if c["id"] == lossy["id"])
        self.assertIn("-tags: 程序 界面", done["diff"])

    async def test_an_uploaded_folder_keeps_the_head_it_does_not_mention(self):
        # 整理对话框管的五项以外，标签、规则管哪些文件、技能包带哪些技能也只写在平台这一份里。
        filed = "scope: special\ndomain: 界面与美术\nowner: 章圃\nfor: 美术/表现\n"
        rest = 'tags: 程序 界面\npaths: "client/Assets/**/*.cs"\nincludes: other\nseparate: 实机复测\n'
        full = "---\nname: sample\ndescription: 写示例时使用\n" + filed + rest + "---\n旧正文\n"
        bare = "---\nname: sample\ndescription: 写示例时使用\n---\n"
        self.path.write_bytes(full.replace("\n", "\r\n").encode())

        def head():
            return skills._front_matter(skill_changes._lf(self.path.read_bytes().decode()))

        # 从别处拿来的文件夹：只少了那几行的不算改动，正文改了的换正文、文件头留着。
        await self.put("skills/sample?folder=1", {"files": [{"content": bare + "旧正文\n"}]}, status=422)
        saved = await self.put("skills/sample?folder=1", {"files": [
            {"content": bare + "新正文\n"}, {"file": "folder-aside.md", "content": "---\nkind: 附件\n---\n"}]})
        self.assertEqual((saved["new"], saved["written"]), (False, ["SKILL.md", "folder-aside.md"]))
        self.assertEqual(self.path.read_bytes().decode(), full.replace("旧正文", "新正文").replace("\n", "\r\n"))
        self.assertEqual((self.folder / "folder-aside.md").read_bytes(), "---\nkind: 附件\n---\n".encode())
        # 文件夹里写了的以它为准，写成空值就是去掉。
        said = "---\nname: sample\ndescription: 写示例和核对示例时使用\nowner:\ntags: 程序\n---\n新正文\n"
        await self.put("skills/sample?folder=true", {"files": [{"content": said}]})
        self.assertEqual((head()["description"], head()["owner"], head()["tags"]), ("写示例和核对示例时使用", "", "程序"))
        self.assertEqual((head()["scope"], head()["paths"], head()["includes"], head()["separate"]),
                         ("special", "client/Assets/**/*.cs", "other", "实机复测"))
        # 在页面上改的人看得到全文：删掉的行就是删掉，整理对话框管的那几项照旧留着。没带这个标记的旧页面也走这一条。
        shown = skill_changes._lf(self.path.read_bytes().decode())
        edited = "".join(line for line in shown.splitlines(keepends=True)
                         if not line.startswith(("tags:", "paths:", "scope:")))
        await self.put("skills/sample", {"files": [{"content": edited}]})
        self.assertEqual((head().get("tags"), head().get("paths"), head()["scope"], head()["includes"]),
                         (None, None, "special", "other"))
        await self.put("skills/sample?folder=0", {"files": [{"content": bare + "第三版\n"}]})
        self.assertEqual(sorted(head()), ["description", "domain", "for", "name", "scope"])
        # 新技能没有可留的：照传上来的写，先待整理。
        await self.put("skills/brought?folder=1", {"files": [{"content": "---\ndescription: 带来的技能\n---\n正文\n"}]})
        brought = skills._front_matter((self.folder.parent / "brought/SKILL.md").read_text())
        self.assertEqual(brought, {"description": "带来的技能", "status": "draft"})

    def test_the_head_that_is_carried(self):
        old = ("---\nname: s\ndescription: 旧\ntags: 甲 乙\nscope: core\nmeta:\n  nested: 1\n"
               "note: >\n  跨了两行\n---\n\n正文\n")
        bare = "---\nname: s\ndescription: 新\n---\n\n正文\n"
        carried = "---\nname: s\ndescription: 新\ntags: 甲 乙\nscope: core\n---\n\n正文\n"
        self.assertEqual(skills.carry_head(old, bare), carried)  # 值写到下面几行去的键不是一行，不带
        self.assertEqual(skills.carry_head(old, carried), carried)
        self.assertEqual(skills.carry_head(old, "﻿\n" + bare), carried)  # 标记和空行挡住了开头的 ---
        self.assertEqual(skills.carry_head(old.replace("\n", "\r\n"), bare.replace("\n", "\r\n")), carried.replace("\n", "\r\n"))
        self.assertEqual(skills.carry_head(old, "正文\n"),
                         "---\nname: s\ndescription: 旧\ntags: 甲 乙\nscope: core\n---\n\n正文\n")  # 整个文件头都没写
        self.assertEqual(skills.carry_head("没有文件头\n", bare), bare)

    async def test_stale_and_write_failure(self):
        change, = (await self.deliver([self.entry]))["skill_changes"]
        route = f"skill-changes/{change['id']}/adopt"
        with patch("hub.skills.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            await self.post(route, {})
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), b"old\r\n")
        self.path.write_bytes(b"external")
        await self.post(route, {}, status=409)
        self.assertEqual(self.path.read_bytes(), b"external")
        change, = (await self.http.get(self.route)).json()["skill_changes"]
        self.assertEqual((change["stale"], change["status"]), (True, "open"))

    async def test_new_skill_supersede_and_dismiss(self):
        entry = dict(skill="new-one", content="---\nname: new-one\ndescription: 测试\n---\n", reason="新流程")
        attachment = dict(entry, file="tips/example.txt", content="示例")
        first = (await self.deliver([entry, attachment]))["skill_changes"]
        await self.post(self.route + "/reject", {"reason": "再确认"})
        await self.post(self.route + "/claim", {}, worker=True)
        newer, prior, main = (await self.deliver([dict(self.entry, skill="new-one", content=entry["content"])]))[
            "skill_changes"]
        self.assertEqual([c["id"] for c in first], [prior["id"], main["id"]])
        self.assertEqual((newer["kind"], prior["kind"], main["status"]), ("new-skill", "new-file", "superseded"))
        self.assertFalse((self.folder.parent / "new-one").exists())
        await self.post(f"skill-changes/{main['id']}/adopt", {}, status=409)
        await self.post(f"skill-changes/{prior['id']}/adopt", {}, status=409)  # 新技能的附件要等 SKILL.md
        self.assertFalse((self.folder.parent / "new-one").exists())
        await self.post(f"skill-changes/{newer['id']}/adopt", {})
        self.assertIn("new-one", [skill.name for skill in skills.catalog()])
        dismissed = await self.post(f"skill-changes/{prior['id']}/dismiss", {"note": "下次"})
        self.assertEqual((dismissed["status"], dismissed["note"]), ("dismissed", "下次"))
        self.assertFalse((self.folder.parent / "new-one/tips/example.txt").exists())

    async def test_refusals_roll_back_delivery(self):
        (self.folder / "large").write_bytes(b"a" * (skills.MAX_FILE + 1))
        (self.folder / "binary").write_bytes(b"\xff")
        bad = [[self.entry] * count for count in (2, 6)]
        bad += [[dict(self.entry, file=file)] for file in (
            "", "/a", "a/", "a//b", ".", "a/../b", ".hidden", "C:/a", "a\\b", "x:", "a\x01",
            "name.", "name ", "con", "PRN.txt", "aux", "NUL.py", "com1.log", "lpt9", "a/b/c/d/e",
            "f" * 201, "binary", "large",
        )]
        bad += [[dict(self.entry, **fields)] for fields in (
            {"skill": "UPPER"}, {"skill": "-bad"}, {"skill": "a"*65}, {"content": ""}, {"content": "x\0"},
            {"content": "文" * 90000}, {"reason": "  "}, {"reason": "x"*501}, {"content": "old\n"},
            {"skill": "fresh", "file": "notes"}, {"skill": "fresh"},
            {"skill": "fresh", "content": "---\nname: wrong\ndescription: ok\n---"},
            {"skill": "fresh", "content": "---\nname: fresh\n---"}, {"content": 'password="abcdefg"'},
        )]
        for entries in bad:
            with self.subTest(fields=list(entries[0])):
                await self.deliver(entries, status=422)
        item = (await self.http.get(self.route)).json()
        self.assertEqual((item["status"], item["delivery"], item["skill_changes"]), ("doing", None, []))
        self.path.write_bytes(b"password=abcdefg\nold")
        await self.deliver([dict(self.entry, content="password=abcdefg\nnew")])

    async def test_process_scope_and_visibility(self):
        data = dict(hosts=["co\0dex"], sessions=1, tool_calls=5, errors=1, retries=1,
                    tools=[dict(name="sh\tell", calls=5, errors=1)], files=["file\n"], first_at="2026-01-01T01:02:03")
        route = self.route + "/process"
        await self.post(route, data, worker=True, status=409)
        await self.deliver([])
        await self.post(route, data, status=403)
        self.assertEqual(await self.post(route, data, worker=True), {"ok": True})
        item = (await self.http.get(self.route)).json()
        report = item["delivery"]["process"]
        self.assertEqual((report["hosts"], report["tools"][0]["name"], report["files"]), (["codex"], "shell", ["file"]))
        self.assertTrue(report["reported_at"])
        for events in (item["events"], (await self.http.get("events")).json(),
                       (await self.http.get("overview")).json()["events"]):
            self.assertNotIn("process.reported", [event["kind"] for event in events])
        with session() as db:
            event = db.scalar(select(Event).where(Event.item_id == self.item, Event.kind == "process.reported"))
            self.assertEqual(event.via, "client")
        await self.post(self.route + "/reject", {"reason": "补充"})
        await self.post(self.route + "/claim", {}, worker=True)
        self.assertIsNone((await self.deliver([]))["delivery"]["process"])


class ValidationTests(unittest.TestCase):
    def test_known_secrets_and_placeholders(self):
        for secret in ("-----BEGIN RSA PRIVATE KEY-----", "Authorization: Bearer " + "a"*12,
                       "ghp_" + "a"*36, "github_pat_" + "a"*40, "glpat-" + "a"*20, "sk-" + "a"*24,
                       "AKIA" + "X"*16, "AIza" + "x"*35, "xoxb-" + "2"*18, "'api_key': 'value123'"):
            self.assertTrue(skill_changes.find_secrets(secret))
        for example in ("uses Bearer authentication", "token: None", "max_token = 4096", "token: <example>",
                        'token = "${VAR}"', "secret: ******", "password=xxxxxx", "token: 从成员页签发的令牌"):
            self.assertFalse(skill_changes.find_secrets(example))

    def test_report_bounds(self):
        data = dict(hosts=[], sessions=0, tool_calls=0, errors=0, retries=0, tools=[], files=[])
        for extra in ({"unknown": 1}, {"hosts": ["x"]*5}, {"hosts": ["x"*41]}, {"sessions": 51}, {"sessions": -1},
                      {"errors": 1}, {"tool_calls": 100001}, {"retries": -1}, {"files": ["a"]*31},
                      {"files": ["a"*201]}, {"tools": [dict(name="x", calls=1, errors=0)]*11},
                      {"tools": [dict(name="x"*81, calls=0, errors=0)]}, {"tools": [dict(name="x", calls=-1, errors=0)]}):
            with self.subTest(fields=list(extra)), self.assertRaises(ValueError):
                ProcessIn.model_validate(data | extra)
