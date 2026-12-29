"""长期记忆（直接存在日历里）的日期、只追加与预算分配测试。

要点：
- 记忆直接写成日历里的 memory 事项，不读写 memory.md。
- 写入只追加；删除由日历页或 delete_memory 工具按 ID 进行。
- 预算不够时先砍旧的、保住最新的记忆（以前是反的：旧的占满预算，最新的被截掉）。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.context_budget import estimate_tokens
from code.core.memory import (
    SUPERSEDE_THRESHOLD,
    MemoryManager,
    memory_similarity,
    normalize_memory_text,
)


class MemoryDedupeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.memory = MemoryManager(
            memory_path=str(self.tmp / "memory.md"),
            main_path=str(self.tmp / "main.json"),
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_normalize_ignores_space_and_punctuation(self):
        self.assertEqual(
            normalize_memory_text("用户喜欢 咖啡。"),
            normalize_memory_text("用户喜欢咖啡"),
        )

    def test_similarity_detects_same_topic(self):
        old = "老大的环球旅行计划：北京→天津→土耳其→巴黎→伦敦→冰岛→青海湖→贝加尔湖→布达拉宫→杭州西湖（共十站），同行人为好兄弟。"
        new = (
            "老大与好兄弟同行的环球旅行计划（最终唯一版本）：十站路线——1.北京（2028年6月，第一站，"
            "核心愿望看一场升旗仪式）→ 2.天津（离北京近，顺路）→ 3.土耳其 → 4.法国巴黎 → 5.英国伦敦 → "
            "6.冰岛 → 7.青海湖 → 8.贝加尔湖 → 9.布达拉宫 → 10.杭州西湖（小住几天，终点）。"
        )
        other = "老大不喜欢同一个问题被反复追问。"
        self.assertGreaterEqual(memory_similarity(old, new), SUPERSEDE_THRESHOLD)
        self.assertLess(memory_similarity(old, other), SUPERSEDE_THRESHOLD)

    def test_add_memory_keeps_previous_similar_entry(self):
        first = "老大的环球旅行计划：第一站北京，看升旗仪式。"
        second = "老大的环球旅行计划：第一站北京看升旗仪式，第二站天津，第三站土耳其。"
        self.assertEqual(self.memory.add_memory(first), "saved")
        self.assertEqual(self.memory.add_memory(second), "saved")
        memories = self.memory.get_memories()
        self.assertEqual(memories, [first, second])

    def test_add_memory_skips_normalized_duplicate(self):
        self.assertEqual(self.memory.add_memory("用户喜欢 咖啡。"), "saved")
        self.assertEqual(self.memory.add_memory("用户喜欢咖啡"), "duplicate")
        self.assertEqual(len(self.memory.get_memories()), 1)

    def test_add_memories_skips_exact_duplicate_but_keeps_older_version(self):
        added = self.memory.add_memories(
            [
                "老大喜欢喝咖啡。",
                "老大喜欢喝咖啡",
                "老大的环球旅行计划：第一站北京。",
                "老大的环球旅行计划：第一站北京，第二站天津。",
            ]
        )
        self.assertEqual(len(added), 3)  # 咖啡 + 北京 + 北京天津（旧版本保留，等用户在日历里删）
        self.assertEqual(len(self.memory.get_memories()), 3)
        self.assertIn("第二站天津", self.memory.get_memories()[2])

    def test_consolidate_only_reports_duplicates_without_deleting(self):
        items = [
            "老大的旅行计划：2028年6月去北京，第一站看升旗仪式。",
            "老大的人生计划：环球旅行，第一站北京，时间2028年6月，核心愿望是看一场升旗仪式。",
            "老大的人生计划：环球旅行，第一站北京（2028年6月，看升旗仪式），第二站天津。",
            "老大不喜欢同一个问题被反复追问。",
            "老大的环球旅行计划（2028年6月开场），十站路线：北京→天津→土耳其。",
        ]
        self.memory.add_memories(items)
        report = self.memory.consolidate_memories()

        self.assertFalse(report["changed"])
        self.assertEqual(report["before"], 5)
        self.assertEqual(report["after"], 5)
        self.assertEqual(self.memory.get_memories(), items)
        self.assertEqual(report["merged_groups"], 0)
        self.assertEqual(report["duplicate_groups"], 1)

        # 再跑一次结果一致，仍然不删除
        again = self.memory.consolidate_memories()
        self.assertFalse(again["changed"])

    def test_memory_records_are_dated_and_deletable_by_id(self):
        self.memory.add_memory("第一天的记忆", date="2026-12-14")
        self.memory.add_memory("第二天的记忆", date="2026-12-16")
        records = self.memory.get_memory_records()
        self.assertEqual(
            [item["date"] for item in records],
            ["2026-12-14", "2026-12-16"],
        )
        self.assertEqual(
            [item["content"] for item in self.memory.get_memory_records_for_month(2026, 12)],
            ["第一天的记忆", "第二天的记忆"],
        )
        self.assertEqual(self.memory.get_memory_records_for_month(2027, 1), [])

        target = records[0]["id"]
        result = self.memory.delete_memory(target)
        self.assertTrue(result["ok"])
        self.assertEqual(
            [item["content"] for item in self.memory.get_memory_records()],
            ["第二天的记忆"],
        )
        with self.assertRaises(ValueError):
            self.memory.delete_memory(target)

    def test_dated_memory_survives_reload(self):
        self.memory.add_memory("按日期保存的记忆", date="2026-12-15")
        self.assertFalse((self.tmp / "memory.md").exists())
        self.assertTrue((self.tmp / "friend.db").exists())
        event = self.memory.calendar.list_events(event_type="memory")[0]
        self.assertEqual(event["type"], "memory")
        self.assertEqual(event["date"], "2026-12-15")

        reloaded = MemoryManager(
            memory_path=str(self.tmp / "memory.md"),
            main_path=str(self.tmp / "main.json"),
        )
        records = reloaded.get_memory_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["date"], "2026-12-15")
        self.assertEqual(records[0]["content"], "按日期保存的记忆")

    def test_all_memories_are_visible_beyond_calendar_list_limit(self):
        shard = self.tmp / "calendar" / "2026-12.json"
        shard.parent.mkdir(parents=True, exist_ok=True)
        events = [
            {
                "id": f"memory-{index}",
                "title": f"记忆{index}",
                "type": "memory",
                "date": "2026-12-01",
            }
            for index in range(520)
        ]
        shard.write_text(
            json.dumps(
                {
                    "version": "3.0",
                    "month": "2026-12",
                    "events": events,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        reloaded = MemoryManager(
            memory_path=str(self.tmp / "memory.md"),
            main_path=str(self.tmp / "main.json"),
        )
        self.assertEqual(len(reloaded.get_memory_records()), 520)

    def test_long_memory_content_is_kept_in_calendar_notes(self):
        content = "很长的记忆" * 100
        self.memory.add_memory(content, date="2026-12-16")
        event = self.memory.calendar.list_events(event_type="memory")[0]
        self.assertEqual(event["remind_minutes"], 0)
        self.assertLessEqual(len(event["title"]), 200)
        self.assertEqual(event["notes"], content)
        self.assertEqual(self.memory.get_memories(), [content])

    def test_render_keeps_newest_memories_when_budget_is_tight(self):
        for index in range(20):
            self.memory.add_memory(
                f"第{index}条独立事项：" + "内容" * 8
            )
        budget = 300
        block = self.memory.render_memory_block(budget)

        self.assertLessEqual(estimate_tokens(block), budget)
        self.assertIn("第19条独立事项", block)
        self.assertNotIn("第0条独立事项", block)
        self.assertIn("条更早的事项未显示", block)
        # 展示顺序仍然是旧的在前、新的在后
        self.assertLess(block.index("第10条"), block.index("第19条"))

    def test_render_keeps_preferences_and_events_first(self):
        self.memory.set_user_preference("称呼", "老大")
        self.memory.update_context(recent_events=["刚刚聊完代码评审"])
        for index in range(10):
            self.memory.add_memory(
                f"事项{index}：" + "很长很长" * 10
            )
        block = self.memory.render_memory_block(200)
        self.assertIn("- 偏好·称呼：老大", block)
        self.assertIn("刚刚聊完代码评审", block)

    def test_render_truncates_newest_when_it_alone_exceeds_budget(self):
        self.memory.add_memory("最新的一条：" + "内容" * 200)
        block = self.memory.render_memory_block(80)
        self.assertIn("最新的一条", block)
        self.assertLessEqual(estimate_tokens(block), 80)


if __name__ == "__main__":
    unittest.main()
