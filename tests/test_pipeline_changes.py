import unittest

from hub.models import PipelineVersion
from hub.pipelines import changes


def snapshot(revision, *steps, name="角色", kind="美术", description="流程"):
    return PipelineVersion(revision=revision, name=name, kind=kind, description=description, steps=list(steps))


class PipelineChangesTests(unittest.TestCase):
    def test_changes_in_display_order(self):
        old = snapshot(3, {"name": "设计"}, {"name": "草稿"}, {"name": "验收", "after": [1]})
        new = snapshot(
            4, {"name": "验收", "kind": "测试", "deliverables": "截图", "skills": ["验收"], "checks": ["签字"]},
            {"name": "定稿"}, {"name": "设计", "goal": "交付", "acceptance": "可导入"},
            name="角色制作", kind="综合", description="新流程",
        )
        self.assertEqual(changes(old, new), [
            "改了名称", "改了工种", "改了说明", "新增步骤「定稿」", "删除步骤「草稿」",
            "「验收」改了工种、产出、技能、检查项、前置", "「设计」改了目标、验收标准", "调整了步骤顺序",
        ])

    def test_dependencies_follow_step_names_after_insertion_and_reordering(self):
        old = snapshot(1, {"name": "原画"}, {"name": "模型"}, {"name": "测试", "after": [1, 2]})
        new = snapshot(2, {"name": "需求"}, {"name": "原画"}, {"name": "模型"}, {"name": "测试", "after": [2, 3]})
        self.assertEqual(changes(old, new), ["新增步骤「需求」"])
        reordered = snapshot(3, {"name": "需求"}, {"name": "模型"}, {"name": "原画"}, {"name": "测试", "after": [2, 3]})
        self.assertEqual(changes(new, reordered), ["调整了步骤顺序"])

    def test_repeated_step_names(self):
        old = snapshot(1, {"name": "校验"}, {"name": "校验", "after": [1]}, {"name": "发布", "after": [1]})
        new = snapshot(2, {"name": "校验"}, {"name": "校验", "after": [1]}, {"name": "发布", "after": [2]})
        self.assertEqual(changes(old, new), ["「发布」改了前置"])

    def test_missing_immediate_predecessor(self):
        latest = snapshot(4, {"name": "设计"})
        self.assertEqual(changes(None, latest), [])
        self.assertEqual(changes(snapshot(2, {"name": "草图"}), latest), [])
