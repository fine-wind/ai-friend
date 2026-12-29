"""对话提炼记录存取测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.distill_store import DistillStore


class DistillStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name) / "distill"
        self.store = DistillStore(str(self.directory))
        self.messages = [
            {"role": "user", "content": "消息A"},
            {"role": "ai", "content": "消息B"},
        ]

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_uses_time_filename_and_exact_json_shape(self):
        saved = self.store.save(
            "提炼结果",
            self.messages,
            when="20261216-110308",
        )
        self.assertEqual(saved["time"], "20261216-110308")
        path = self.directory / "20261216-110308.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"提炼", "原内容"})
        self.assertEqual(data["提炼"], "提炼结果")
        self.assertEqual(data["原内容"], self.messages)

        # 同一秒再保存一次，不覆盖旧记录。
        again = self.store.save(
            "第二份",
            {"messages": self.messages},
            when="20261216-110308",
        )
        self.assertEqual(again["time"], "20261216-110308-1")
        self.assertEqual(
            self.store.times(),
            ["20261216-110308", "20261216-110308-1"],
        )
        self.assertEqual(self.store.read()["提炼"], "第二份")
        self.assertEqual(self.store.read()["原内容"], {"messages": self.messages})
        self.assertEqual(
            self.store.read("20261216-110308")["提炼"],
            "提炼结果",
        )

    def test_read_supports_loose_time_and_full_path(self):
        saved = self.store.save(
            "总结",
            self.messages,
            when="20261216-110308",
        )
        for ref in (
            "20261216-110308",
            "20261216-110308.json",
            "2026-12-16 11:03:08",
            saved["file"],
        ):
            record = self.store.read(ref)
            self.assertTrue(record["is_latest"])
            self.assertEqual(record["提炼"], "总结")
            self.assertEqual(record["原内容"], self.messages)

        outside = Path(self._tmp.name) / "secret.json"
        outside.write_text('{"提炼":"不该读到"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.read(str(outside))

    def test_read_accepts_draft_field_names_and_rejects_empty_store(self):
        with self.assertRaises(ValueError):
            self.store.read()

        self.directory.mkdir(parents=True)
        (self.directory / "legacy.json").write_text(
            json.dumps(
                {
                    "提炼的结果": "旧字段总结",
                    "提炼的原始消息": self.messages,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        record = self.store.read()
        self.assertEqual(record["提炼"], "旧字段总结")
        self.assertEqual(record["原内容"], self.messages)

    def test_save_requires_summary(self):
        with self.assertRaises(ValueError):
            self.store.save("   ", self.messages)

    def test_metadata_records_provenance_and_can_be_updated(self):
        saved = self.store.save(
            "提炼结果",
            self.messages,
            when="20261216-110308",
            metadata={
                "summary_message_id": "summary-1",
                "source_message_ids": ["m1", "m2"],
                "source_count": 2,
            },
        )
        data = json.loads(
            (self.directory / "20261216-110308.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["summary_message_id"], "summary-1")
        self.assertEqual(data["source_message_ids"], ["m1", "m2"])

        # 归档会话 id 在归档完成后补写，不改动总结和原消息。
        updated = self.store.update_metadata(
            saved["time"], {"archived_session_id": "main-20261216-110308"}
        )
        self.assertEqual(updated["archived_session_id"], "main-20261216-110308")
        self.assertEqual(updated["提炼"], "提炼结果")
        self.assertEqual(updated["原内容"], self.messages)
        self.assertEqual(updated["summary_message_id"], "summary-1")
        self.assertTrue(updated["is_latest"])

        with self.assertRaises(ValueError):
            self.store.update_metadata(saved["time"], {"提炼": "不许覆盖"})


if __name__ == "__main__":
    unittest.main()
