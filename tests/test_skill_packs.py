"""Skill packs: what an Agent chooses among when filing work, what a claim opens up, what a delivery is checked against."""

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

from hub import skill_library, skills
from hub.app import create_app
from tests.support import temporary_database

DIFF = """diff --git a/client/Assets/Battle/A.cs b/client/Assets/Battle/A.cs
--- a/client/Assets/Battle/A.cs
+++ b/client/Assets/Battle/A.cs
@@ -1 +1 @@
-a
+b
"""


def skill(description: str, **fields: str) -> str:
    head = {"description": description, "scope": "common", "domain": "流程与交付", "status": "active", **fields}
    return "---\n" + "".join(f"{key}: {value}\n" for key, value in head.items()) + "---\n正文\n"


LIBRARY = {
    "workspace": skill("改外部仓库之前使用：确认分支、登记要改的文件"),
    "code-rules": skill("修改或审阅 C# 代码时使用", paths="client/Assets/**/*.cs, *.csproj"),
    "run-battle": skill("改了战斗数值后要量影响时使用", **{"for": "缺陷/BUG"}),
    "loose": skill("还没归进任何包的常用技能，出包时使用"),
    "deliver": skill("每项工作交付前使用", scope="core"),
    "pack-bug-fix": skill(
        "修线上或测试提的缺陷时使用：先取证定位根因，再做最小修复", includes="workspace code-rules",
        separate="服务端同步、实机复测", **{"for": "缺陷/BUG 缺陷"},
    ),
    "pack-ui": skill("按参考图换皮或接入界面动效时使用", includes="[workspace]", **{"for": "界面"}),
}


class ParsingTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        self.root = Path(directory)
        for name, text in LIBRARY.items():
            (self.root / name).mkdir()
            (self.root / name / "SKILL.md").write_text(text, encoding="utf-8")

    def test_front_matter(self):
        pack = skills.get("pack-bug-fix")
        self.assertEqual((pack.pack, pack.includes, pack.separate), (True, ("workspace", "code-rules"), ("服务端同步", "实机复测")))
        self.assertEqual(skills.get("pack-ui").includes, ("workspace",))
        self.assertEqual((skills.get("workspace").pack, skills.get("code-rules").paths), (False, ("client/Assets/**/*.cs", "*.csproj")))
        view = pack.view()
        self.assertEqual((view["pack"], view["includes"], view["separate"]), (True, ["workspace", "code-rules"], ["服务端同步", "实机复测"]))
        # 包不把自己算进开工必读。
        (self.root / "pack-ui" / "SKILL.md").write_text(skill("换皮", includes="pack-ui workspace"), encoding="utf-8")
        self.assertEqual(skills.get("pack-ui").includes, ("workspace",))

    def test_choosing_and_matching(self):
        self.assertEqual([pack.name for pack in skills.packs()], ["pack-bug-fix", "pack-ui"])
        self.assertEqual([pack.name for pack in skills.packs(["缺陷/bug", "程序"])], ["pack-bug-fix"])
        self.assertEqual(skills.packs(["音频"]), [])
        self.assertEqual(skills.packed(), {"workspace": ["pack-bug-fix", "pack-ui"], "code-rules": ["pack-bug-fix"]})
        # 按标签推荐的是单个技能，包另外给。
        self.assertEqual([found.name for found in skills.suggest(["缺陷/BUG"], [])], ["run-battle"])
        hit = skills.touched(["client/Assets/Battle/A.cs", "./client/Assets/B.cs", "docs/a.md", "tools\\x\\y.csproj"])
        self.assertEqual(hit, {"code-rules": ["client/Assets/Battle/A.cs", "./client/Assets/B.cs", "tools\\x\\y.csproj"]})
        self.assertEqual(skills.touched(["server/A.cs", ".agents/a.py"]), {})

    def test_library_checks(self):
        catalog = skills.catalog()
        found = {check["key"]: check["ok"] for check in skill_library.checks(skills.get("pack-bug-fix"), catalog)}
        self.assertEqual((found["includes"], found["pack_size"], found["applies"]), (True, True, True))
        (self.root / "pack-ui" / "SKILL.md").write_text(
            skill("换皮", includes="workspace gone a b c"), encoding="utf-8")
        found = {check["key"]: check for check in skill_library.checks(skills.get("pack-ui"), skills.catalog())}
        self.assertFalse(found["includes"]["ok"])
        self.assertIn("gone、a、b、c", found["includes"]["text"])
        self.assertEqual((found["pack_size"]["ok"], found["applies"]["ok"]), (False, False))
        # 说明写得像的，就算名字不像也要提醒：Agent 是按说明选的。
        (self.root / "twin").mkdir()
        (self.root / "twin" / "SKILL.md").write_text(
            skill("修改或者审阅 C# 代码的时候使用", status="draft"), encoding="utf-8")
        alike = {check["key"]: check for check in skill_library.checks(skills.get("twin"), skills.catalog())}["similar"]
        self.assertEqual((alike["ok"], "code-rules" in alike["text"]), (False, True))


class PackTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory, "AIPM_TOKEN": "test-admin",
                                                 "AIPM_ACTOR": "manager"}))
        for name, text in LIBRARY.items():
            Path(directory, name).mkdir()
            Path(directory, name, "SKILL.md").write_text(text, encoding="utf-8")
        self.app = create_app()
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://127.0.0.1:18765/api/v1/",
            headers={"Authorization": "Bearer test-admin"},
        ))
        member = uuid4().hex
        response = await self.http.post("members", json={"id": member})
        self.assertEqual(response.status_code, 201, response.text)
        token = (await self.http.post(f"members/{member}/tokens", json={})).json()["token"]
        self.http.headers["Authorization"] = "Bearer " + token

    @asynccontextmanager
    async def agent(self):
        """The member's Agent, as a function that calls a tool and returns what it answered."""
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                async def call(tool, **arguments):
                    result = await client.call_tool(tool, arguments)
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content
                yield call

    async def test_the_default_list_is_packs(self):
        async with self.agent() as call:
            listed = await call("find_skills")
            self.assertEqual([pack["name"] for pack in listed["packs"]], ["pack-bug-fix", "pack-ui"])
            self.assertEqual(listed["packs"][0]["includes"], ["workspace", "code-rules"])
            # 通用的照列；归进包里的不再单列，还没归包的常用技能留着。
            self.assertEqual([found["name"] for found in listed["skills"]], ["deliver", "loose", "run-battle"])
            self.assertIn("2 个技能归在技能包里", listed["more"])
            suited = await call("find_skills", fits=["缺陷/BUG", "程序"])
            self.assertEqual([pack["name"] for pack in suited["packs"]], ["pack-bug-fix"])
            self.assertIn("另有 1 个技能包不适用", suited["more"])
            none = await call("find_skills", fits=["音频"])
            self.assertEqual(len(none["packs"]), 2)
            self.assertIn("没有技能包写明适用", none["more"])
            # 搜的时候什么都能搜到，包里的技能也在。
            found = await call("find_skills", query="外部仓库")
            self.assertEqual(([entry["name"] for entry in found["skills"]], "packs" in found), (["workspace"], False))

    async def test_filing_asks_for_a_pack(self):
        async with self.agent() as call:
            bare = await call("create_task", title="修掉落", tags=["缺陷/BUG"])
            self.assertEqual([pack["name"] for pack in bare["pack_choices"]], ["pack-bug-fix"])
            self.assertIn("还没选技能包", bare["next"])
            self.assertIn("只匹配到 pack-bug-fix 这一个", bare["next"])  # 留空的话认领时会挂上，先说一声
            untagged = await call("create_task", title="杂项")
            self.assertEqual(len(untagged["pack_choices"]), 2)  # 没有匹配到时给全部
            self.assertNotIn("这一个", untagged["next"])
            chosen = await call("create_task", title="修掉落", tags=["缺陷/BUG"], skills=["pack-bug-fix"])
            self.assertNotIn("pack_choices", chosen)
            self.assertNotIn("技能包", chosen["next"])
            self.assertEqual(chosen["task"]["skills"][0]["includes"], ["workspace", "code-rules"])
            # 认领没选包的：两个包都贴合时是要选的，只列出来；对不上标签的不提。
            torn = await call("create_task", title="修界面", tags=["缺陷/BUG", "界面"])
            self.assertNotIn("这一个", torn["next"])
            claimed = await call("claim_task", task=torn["task"]["id"])
            self.assertEqual([pack["name"] for pack in claimed["task"]["pack_choices"]], ["pack-bug-fix", "pack-ui"])
            self.assertNotIn("packs", claimed["task"])
            self.assertNotIn("auto_pack", claimed["task"])
            self.assertEqual(claimed["task"]["skills"], [])
            quiet = await call("claim_task", task=untagged["task"]["id"])
            self.assertNotIn("pack_choices", quiet["task"])
            self.assertEqual(quiet["task"]["skills"], [])

    async def test_a_claim_attaches_the_one_pack_that_suits(self):
        opening = lambda view: next(event for event in view["events"] if event["kind"] == "claimed")  # noqa: E731
        async with self.agent() as call:
            task = (await call("create_task", title="修掉落", tags=["缺陷/BUG"]))["task"]["id"]
            claimed = await call("claim_task", task=task)
            self.assertEqual(claimed["task"]["auto_pack"], "pack-bug-fix")
            self.assertEqual([entry["name"] for entry in claimed["task"]["skills"]], ["pack-bug-fix"])
            self.assertEqual([pack["name"] for pack in claimed["task"]["packs"]], ["pack-bug-fix"])
            self.assertNotIn("pack_choices", claimed["task"])
            self.assertIn("平台已经替它挂上", claimed["next"])
            self.assertIn("edit_task 把 skills 清空", claimed["next"])
            self.assertIn("task.packs", claimed["next"])
            self.assertEqual(opening(claimed["task"])["data"]["pack"], "pack-bug-fix")
            # 挂上的包和自己选的一样算数：没读的在交付时点名。
            self.assertEqual([gap["skill"] for gap in claimed["task"]["skill_gaps"]], ["pack-bug-fix", "workspace", "code-rules"])
            # 对不上就去掉。放开再认领，不会重新挂上，照旧只列出来。
            await call("edit_task", task=task, skills=[])
            await call("update_task", task=task, release=True, note="换人做")
            again = await call("claim_task", task=task)
            self.assertNotIn("auto_pack", again["task"])
            self.assertEqual(again["task"]["skills"], [])
            self.assertEqual([pack["name"] for pack in again["task"]["pack_choices"]], ["pack-bug-fix"])
            self.assertNotIn("pack", opening(again["task"])["data"])
            # 已经列了技能的，哪怕列的不是包，也不动。
            listed = (await call("create_task", title="修掉落", tags=["缺陷/BUG"], skills=["loose"]))["task"]["id"]
            kept = await call("claim_task", task=listed)
            self.assertNotIn("auto_pack", kept["task"])
            self.assertEqual([entry["name"] for entry in kept["task"]["skills"]], ["loose"])
            # 管线的步骤带着自己的技能，不替它挂。
            admin = {"Authorization": "Bearer test-admin"}
            flow = await self.http.post("pipelines", headers=admin, json={
                "name": "换皮" + uuid4().hex[:8], "steps": [{"name": "接入", "kind": "界面"}],
            })
            self.assertEqual(flow.status_code, 201, flow.text)
            parent = await call("create_task", title="商店换皮", pipeline=flow.json()["id"])
            step = await call("claim_task", task=parent["task"]["subitems"][0]["id"])
            self.assertEqual((step["task"]["kind"], step["task"]["skills"], "auto_pack" in step["task"]), ("界面", [], False))
            # 在网页上手工认领的不挂：读技能的是 Agent。
            by_hand = (await call("create_task", title="修掉落", tags=["缺陷/BUG"]))["task"]["id"]
        response = await self.http.post(f"items/{by_hand}/claim", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["skills"], "auto_pack" in response.json()), ([], False))
        self.assertNotIn("pack", opening(response.json())["data"])

    async def test_a_claim_opens_the_pack_and_delivery_checks_reading(self):
        async with self.agent() as call:
            task = (await call("create_task", title="修掉落", tags=["缺陷/BUG"], skills=["pack-bug-fix"]))["task"]["id"]
            self.assertEqual((await call("get_task", task=task))["skill_gaps"], [])  # 还没开工，不欠
            claimed = await call("claim_task", task=task)
            pack = claimed["task"]["packs"][0]
            self.assertEqual((pack["name"], [entry["name"] for entry in pack["includes"]], pack["separate"]),
                             ("pack-bug-fix", ["workspace", "code-rules"], ["服务端同步", "实机复测"]))
            self.assertTrue(all(entry["available"] and entry["description"] for entry in pack["includes"]))
            self.assertIn("task.packs", claimed["next"])
            self.assertIn("「服务端同步」「实机复测」", claimed["next"])
            self.assertEqual([entry["name"] for entry in claimed["task"]["core_skills"]], ["deliver"])
            self.assertEqual([entry["name"] for entry in claimed["task"]["suggested_skills"]], ["run-battle"])
            gaps = claimed["task"]["skill_gaps"]
            self.assertEqual([(gap["skill"], gap["why"]) for gap in gaps],
                             [("pack-bug-fix", "pack"), ("workspace", "pack"), ("code-rules", "pack")])
            await call("load_skill", skill="pack-bug-fix", task=task)
            await call("load_skill", skill="workspace", task=task)
            delivered = await call("submit_task", task=task, summary="修好了")
            self.assertEqual([gap["skill"] for gap in delivered["skill_gaps"]], ["code-rules"])
            self.assertIn("code-rules（技能包 pack-bug-fix 的开工必读）", delivered["next"])
            await call("load_skill", skill="code-rules", task=task)
            self.assertEqual((await call("get_task", task=task))["skill_gaps"], [])

    async def test_changed_files_call_for_their_rules(self):
        async with self.agent() as call:
            task = (await call("create_task", title="改战斗", skills=["loose"]))["task"]["id"]
            await call("claim_task", task=task)
            progress = await call("update_task", task=task, note="改了一半", diff=DIFF)
            self.assertEqual(progress["skill_gaps"], [{"skill": "code-rules", "why": "paths", "files": ["client/Assets/Battle/A.cs"]}])
            delivered = await call("submit_task", task=task, summary="改完了", diff=DIFF)
            self.assertIn("code-rules（改动里有它管的文件 client/Assets/Battle/A.cs）", delivered["next"])
            await call("load_skill", skill="code-rules", task=task)
            self.assertEqual((await call("get_task", task=task))["skill_gaps"], [])
            clean = (await call("create_task", title="写文档"))["task"]["id"]
            await call("claim_task", task=clean)
            quiet = await call("submit_task", task=clean, summary="写完了")
            self.assertNotIn("skill_gaps", quiet)
            self.assertNotIn("该读还没读", quiet["next"])

    async def test_a_delivery_without_the_two_sections_is_told_so(self):
        async with self.agent() as call:
            async def deliver(summary):
                task = (await call("create_task", title="写文档"))["task"]["id"]
                await call("claim_task", task=task)
                return await call("submit_task", task=task, summary=summary)
            bare = await deliver("写完了")
            self.assertEqual(bare["task"]["status"], "reviewing")  # 只提醒，不拦
            self.assertEqual(bare["missing_sections"], ["验收证据", "人工验收方式"])
            self.assertIn("没有「验收证据」「人工验收方式」这两栏", bare["next"])
            self.assertIn("comment_task", bare["next"])
            half = await deliver("## 验收证据\n- 编译退出码 0")
            self.assertEqual(half["task"]["status"], "reviewing")
            self.assertEqual(half["missing_sections"], ["人工验收方式"])
            self.assertIn("没有「人工验收方式」这一栏", half["next"])
            full = await deliver("## 验收证据\n- 编译退出码 0\n\n## 人工验收方式\n不需要人工验收：只改了文档。")
            self.assertNotIn("missing_sections", full)
            self.assertNotIn("交付结论里没有", full["next"])

    async def test_the_two_sections_are_named_where_an_agent_reads_before_delivering(self):
        from hub import tools
        async with self.app.router.lifespan_context(self.app):
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=self.http)) as client:
                listed = {tool.name: tool for tool in (await client.list_tools()).tools}
        told = listed["submit_task"].input_schema["properties"]["summary"]["description"]
        for name in tools.DELIVERY_SECTIONS:
            self.assertIn(f"「{name}」", told)
            self.assertIn(f"「{name}」", tools.INSTRUCTIONS)

    async def test_a_parted_item_is_not_asked_to_part_again(self):
        async with self.agent() as call:
            parent = (await call("create_task", title="修掉落", tags=["缺陷/BUG"], skills=["pack-bug-fix"]))["task"]["id"]
            child = (await call("create_task", title="服务端同步", parent=parent, skills=["pack-bug-fix"]))["task"]["id"]
            self.assertNotIn("单列成子项", (await call("claim_task", task=child))["next"])
            self.assertNotIn("单列成子项", (await call("claim_task", task=parent))["next"])

    async def test_the_library_page_tells_packs_apart(self):
        self.http.headers["Authorization"] = "Bearer test-admin"
        library = {entry["name"]: entry for entry in (await self.http.get("skills")).json()["skills"]}
        self.assertEqual((library["pack-bug-fix"]["pack"], library["pack-bug-fix"]["includes"]), (True, ["workspace", "code-rules"]))
        self.assertEqual((library["workspace"]["in_packs"], library["loose"]["in_packs"]), (["pack-bug-fix", "pack-ui"], []))
        self.assertEqual(library["pack-bug-fix"]["cleanup"], [])
