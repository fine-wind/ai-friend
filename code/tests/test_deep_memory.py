"""深度记忆归档测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.deep_memory import DeepMemoryArchive


class DeepMemoryArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.archive = DeepMemoryArchive(str(Path(self._tmp.name) / "deep_memory"))

    def tearDown(self):
        self._tmp.cleanup()

    def _add(self):
        return self.archive.add_record(
            brief="用户喜欢早上喝咖啡。",
            overview="用户提到自己喜欢早上喝咖啡，通常在工作前喝一杯。",
            detail="- 用户喜欢咖啡\n- 通常在早上喝\n- 不喜欢加糖",
            raw=[
                {"role": "user", "content": "我喜欢早上喝咖啡", "timestamp": "t1"},
                {"role": "ai", "content": "那很不错", "timestamp": "t2"},
            ],
            topic="咖啡偏好",
            behavior_changes=["回答尽量简短"],
        )

    def test_add_list_get_and_status(self):
        record = self._add()
        self.assertTrue(record["id"])
        self.assertEqual(record["message_count"], 2)
        self.assertEqual(record["levels"]["brief"], "用户喜欢早上喝咖啡。")
        self.assertEqual(record["behavior_changes"], ["回答尽量简短"])

        summaries = self.archive.list_records()
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["topic"], "咖啡偏好")

        loaded = self.archive.get_record(record["id"])
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["levels"]["overview"], record["levels"]["overview"])
        self.assertIsNone(self.archive.get_record("../escape"))

        status = self.archive.status()
        self.assertEqual(status["records"], 1)
        self.assertEqual(status["messages"], 2)
        self.assertTrue(status["latest_at"])

    def test_each_level_is_a_file_in_date_folder(self):
        record = self._add()
        date_dir = self.archive.archive_dir / record["created_at"][:10]
        record_dir = date_dir / record["id"]

        self.assertTrue(record_dir.is_dir())
        for filename in ("brief.md", "overview.md", "detail.md", "raw.json", "meta.json"):
            self.assertTrue((record_dir / filename).is_file(), filename)

        self.assertEqual(
            (record_dir / "brief.md").read_text(encoding="utf-8").strip(),
            "用户喜欢早上喝咖啡。",
        )
        self.assertEqual(
            (record_dir / "overview.md").read_text(encoding="utf-8").strip(),
            "用户提到自己喜欢早上喝咖啡，通常在工作前喝一杯。",
        )
        self.assertIn(
            "不喜欢加糖",
            (record_dir / "detail.md").read_text(encoding="utf-8"),
        )
        raw = json.loads((record_dir / "raw.json").read_text(encoding="utf-8"))
        self.assertEqual(raw[0]["content"], "我喜欢早上喝咖啡")
        meta = json.loads((record_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["id"], record["id"])
        self.assertEqual(meta["topic"], "咖啡偏好")
        self.assertEqual(meta["version"], "2.0")
        self.assertEqual(list(self.archive.archive_dir.glob("*.json")), [])

    def test_legacy_single_json_is_migrated(self):
        legacy_id = "20261213-100000-abcdef"
        legacy = {
            "version": "1.0",
            "id": legacy_id,
            "created_at": "2026-12-13T10:00:00",
            "topic": "旧记录",
            "message_count": 1,
            "behavior_changes": [],
            "levels": {
                "brief": "旧简要",
                "overview": "旧概况",
                "detail": "旧详细",
                "raw": [{"role": "user", "content": "旧消息"}],
            },
        }
        self.archive.archive_dir.mkdir(parents=True, exist_ok=True)
        legacy_path = self.archive.archive_dir / f"{legacy_id}.json"
        legacy_path.write_text(
            json.dumps(legacy, ensure_ascii=False),
            encoding="utf-8",
        )

        migrated = DeepMemoryArchive(str(self.archive.archive_dir))
        record = migrated.get_record(legacy_id)
        self.assertIsNotNone(record)
        self.assertEqual(record["levels"]["brief"], "旧简要")
        self.assertIn("旧详细", self.archive.render_level(record, "detail"))

        record_dir = migrated.archive_dir / "2026-12-13" / legacy_id
        self.assertTrue((record_dir / "brief.md").is_file())
        self.assertTrue((record_dir / "raw.json").is_file())
        self.assertTrue((migrated.archive_dir / "_legacy" / f"{legacy_id}.json").is_file())
        self.assertEqual(list(migrated.archive_dir.glob("*.json")), [])

    def test_render_four_levels(self):
        record = self._add()
        self.assertIn("咖啡", self.archive.render_level(record, "brief"))
        self.assertIn("工作前", self.archive.render_level(record, "overview"))
        self.assertIn("不喜欢加糖", self.archive.render_level(record, "detail"))

        raw = self.archive.render_level(record, "raw")
        self.assertIn("[用户", raw)
        self.assertIn("我喜欢早上喝咖啡", raw)
        self.assertIn("[朋友", raw)

    def test_search_by_chinese_and_level(self):
        self._add()
        results = self.archive.search("咖啡", level="overview", top_k=3)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["level"], "overview")
        self.assertIn("早上喝咖啡", results[0]["content"])
        self.assertEqual(
            set(results[0]["available_levels"]),
            {"brief", "overview", "detail", "raw"},
        )

        detail = self.archive.search("加糖", level="detail")
        self.assertEqual(len(detail), 1)
        self.assertIn("不喜欢加糖", detail[0]["content"])

        raw = self.archive.search("工作前", level="raw")
        self.assertEqual(len(raw), 1)
        self.assertIn("我喜欢早上喝咖啡", raw[0]["content"])

    def test_search_no_match(self):
        self._add()
        self.assertEqual(self.archive.search("不存在的主题"), [])
        self.assertEqual(self.archive.search(""), [])

    def test_multiple_records_ordered(self):
        first = self._add()
        second = self.archive.add_record(
            brief="用户养了一只猫。",
            overview="用户养了一只叫团子的猫。",
            detail="- 猫叫团子",
            raw=[{"role": "user", "content": "我养了一只猫"}],
            topic="宠物",
        )
        summaries = self.archive.list_records()
        self.assertEqual(len(summaries), 2)
        self.assertEqual(summaries[0]["id"], second["id"])
        self.assertIn(first["id"], [item["id"] for item in summaries])


if __name__ == "__main__":
    unittest.main()
