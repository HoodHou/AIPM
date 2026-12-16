"""What the library tells a manager about a skill's body: the work item numbers it should not carry."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2

from hub import skill_library, skills
from hub.app import create_app
from tests.support import temporary_database

DELIVER = "工作项做完准备交付前使用：逐条核对验收标准，把验收证据写全"
SOUND = "给角色配音效或换背景音乐时使用，写了命名和响度"
LOGS = "排查线上报错日志、要定位到具体脚本和行号时使用，写了日志在哪"


def entry(body: str, description: str = DELIVER, status: str = "active") -> str:
    return f"---\ndescription: {description}\nscope: common\ndomain: 流程与交付\nstatus: {status}\n---\n{body}\n"


def write(root: Path, name: str, files: dict[str, str | bytes]) -> None:
    for file, content in files.items():
        path = root / name / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def told(files: str) -> str:
    return f"正文带着具体工作项编号：{files}。出处写进提议的原因，格式示例用 TASK-12"


class WorkItemCheckTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory}))
        self.root = Path(directory)

    def check(self, files: dict[str, str | bytes]) -> dict | None:
        """Add or replace files of the one skill, and return the check as the library now gives it."""
        write(self.root, "deliver", files)
        found = {check["key"]: check for check in skill_library.checks(skills.get("deliver"), skills.catalog())}
        return found.get("work_items")

    def test_a_body_naming_work_items_is_told_which_file_and_which_numbers(self):
        found = self.check({
            "SKILL.md": entry("沉淀自 TASK-107、TASK-92。TASK-9 因缺截图被退回，TASK-92 也是。\n提交说明里写上编号（如 TASK-12）。"),
            "references/pitfalls.md": "跨服功能在本地服验不了（TASK-144）。",
            "references/steps.md": "照着做即可。",
        })
        # 按文件列，编号从小到大、不重复；占位编号和没带编号的文件不列。
        self.assertEqual((found["ok"], found["text"]),
                         (False, told("SKILL.md（TASK-9、TASK-92、TASK-107）、references/pitfalls.md（TASK-144）")))

    def test_the_placeholder_and_lookalikes_are_not_work_items(self):
        # 只有格式示例：列出来，算通过。
        found = self.check({"SKILL.md": entry("提交说明里写上工作项编号（如 TASK-12），补丁存成 TASK-12.diff。"),
                            "references/notes.md": "目录用 XTASK-12，分支叫 TASK-12a，都不是工作项。"})
        self.assertEqual((found["ok"], found["text"]), (True, "正文里的工作项编号只有格式示例用的 TASK-12"))
        # 长得像但不是编号的不算。
        self.assertIsNone(self.check({"SKILL.md": entry("XTASK-345 和 TASK-345a 不是工作项，task345 也不是。"),
                                      "references/notes.md": "没有编号。"}))
        # TASK-120 不会被当成 TASK-12 放过。
        found = self.check({"SKILL.md": entry("见 TASK-120。")})
        self.assertEqual((found["ok"], found["text"]), (False, told("SKILL.md（TASK-120）")))

    def test_a_body_without_numbers_lists_no_such_check(self):
        self.assertIsNone(self.check({"SKILL.md": entry("照着做即可。")}))

    def test_only_the_markdown_body_is_read(self):
        self.assertIsNone(self.check({
            "SKILL.md": entry("见 [示意图](references/shot.png)。"), "scripts/fix.py": "# TASK-345 的修法\n",
            "references/shot.png": b"\x89PNG\r\n\x1a\n TASK-345", "references/data.json": '{"item": "TASK-345"}',
        }))
        # references 下面一层层的 Markdown 都算正文。
        found = self.check({"references/ui/窗口.md": "TASK-345 量过。"})
        self.assertEqual((found["ok"], found["text"]), (False, told("references/ui/窗口.md（TASK-345）")))

    def test_a_long_list_is_counted_instead_of_spelled_out(self):
        files = {"SKILL.md": entry("、".join(f"TASK-{number}" for number in range(107, 100, -1)))}
        files |= {f"references/{at}.md": f"TASK-{200 + at}" for at in range(1, 7)}
        text = self.check(files)["text"]
        self.assertIn("SKILL.md（TASK-101、TASK-102、TASK-103、TASK-104、TASK-105 等 7 个）", text)
        # 列 5 个文件（SKILL.md 和前 4 个附件），其余只报总数。
        self.assertIn("references/4.md（TASK-204） 等 7 个文件。", text)
        self.assertNotIn("references/5.md", text)


class LibraryPageTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AIPM_SKILLS_DIR": directory, "AIPM_TOKEN": "test-admin",
                                                 "AIPM_ACTOR": "manager"}))
        self.root = Path(directory)
        self.http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=create_app()), base_url="http://127.0.0.1:18765/api/v1/",
            headers={"Authorization": "Bearer test-admin"},
        ))

    async def library(self):
        return {skill["name"]: skill for skill in (await self.http.get("skills")).json()["skills"]}

    async def test_the_page_lists_it_and_nothing_is_refused(self):
        write(self.root, "deliver", {"SKILL.md": entry("沉淀自 TASK-92。")})
        write(self.root, "sound", {"SKILL.md": entry("照着做即可。", SOUND)})
        write(self.root, "logs", {"SKILL.md": entry("沉淀自 TASK-93。", LOGS, status="draft")})
        listed = await self.library()
        failed = {"key": "work_items", "ok": False, "text": told("SKILL.md（TASK-92）")}
        self.assertIn(failed, listed["deliver"]["checks"])
        # 启用中的进「该清理」；没带编号的不多出一项，旧页面看到的和以前一样。
        self.assertEqual((listed["deliver"]["cleanup"], listed["sound"]["cleanup"]), ([failed["text"]], []))
        self.assertEqual([check["key"] for check in listed["sound"]["checks"]], ["description", "domain"])
        # 待整理的只在检查里写着，照样能启用：这一项只提示。
        self.assertEqual([check["key"] for check in listed["logs"]["checks"] if not check["ok"]], ["work_items"])
        self.assertEqual(listed["logs"]["cleanup"], [])
        response = await self.http.patch("skills/logs/meta", json={"status": "active"})
        self.assertEqual((response.status_code, response.json()["status"]), (200, "active"))
        # 带编号的正文照样能提、能采纳，采纳后在「该清理」里看得到。
        change = {"skill": "sound", "content": entry("照着做即可。TASK-94 踩过这个坑。", SOUND), "reason": "补一条坑"}
        response = await self.http.post("skill-changes", json={"changes": [change]})
        self.assertEqual(response.status_code, 201, response.text[:500])
        response = await self.http.post(f"skill-changes/{response.json()['proposed'][0]}/adopt", json={})
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertEqual((await self.library())["sound"]["cleanup"], [told("SKILL.md（TASK-94）")])
