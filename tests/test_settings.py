"""Configurable platform name and work-item ID prefix."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hub import commits, settings, skill_library, skills, tools
from hub.app import create_app


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIPM_PLATFORM_NAME", None)
            os.environ.pop("AIPM_ITEM_PREFIX", None)
            self.assertEqual(settings.platform_name(), "AIPM 研发平台")
            self.assertEqual(settings.item_prefix(), "TASK")
            self.assertEqual(settings.example_item(), "TASK-12")

    def test_custom_platform_name_and_prefix(self):
        with patch.dict(os.environ, {"AIPM_PLATFORM_NAME": "Acme 研发平台", "AIPM_ITEM_PREFIX": "proj-"}):
            self.assertEqual(settings.platform_name(), "Acme 研发平台")
            self.assertEqual(settings.item_prefix(), "PROJ")
            self.assertEqual(settings.example_item(7), "PROJ-7")
            self.assertEqual(commits.mentions("修复 proj007 与 PROJ-12，忽略 TASK-9"), ["PROJ-7", "PROJ-12"])
            self.assertIn("Acme 研发平台", tools.instructions())
            self.assertIn("PROJ-12", tools.instructions())

    def test_invalid_prefix_rejected(self):
        for bad in ("123", "A_B", "中文", "A" * 17):
            with patch.dict(os.environ, {"AIPM_ITEM_PREFIX": bad}):
                with self.assertRaises(ValueError):
                    settings.item_prefix()

    def test_skill_library_checks_follow_configured_prefix(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"AIPM_ITEM_PREFIX": "PROJ", "AIPM_SKILLS_DIR": folder}
        ):
            skill_dir = Path(folder) / "sample"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\ndescription: 用于验证自定义前缀的技能检查行为\ndomain: 流程与交付\n---\n"
                "格式示例用 PROJ-12；记录自 PROJ-45。\n",
                encoding="utf-8",
            )
            catalog = skills.catalog()
            results = {entry["key"]: entry for entry in skill_library.checks(skills.get("sample"), catalog)}
            self.assertFalse(results["work_items"]["ok"])
            self.assertIn("PROJ-45", results["work_items"]["text"])
            self.assertIn("格式示例用 PROJ-12", results["work_items"]["text"])

    def test_health_and_app_title_reflect_branding(self):
        env = {
            "AIPM_TOKEN": "test-token",
            "AIPM_ACTOR": "local-dev",
            "AIPM_PLATFORM_NAME": "Nova Hub",
            "AIPM_ITEM_PREFIX": "NV",
        }
        with patch.dict(os.environ, env):
            app = create_app()
            self.assertEqual(app.title, "Nova Hub")
            with TestClient(app) as client:
                body = client.get("/health").json()
                self.assertEqual(body["name"], "Nova Hub")
                self.assertEqual(body["item_prefix"], "NV")
                self.assertEqual(body["status"], "ok")


if __name__ == "__main__":
    unittest.main()
