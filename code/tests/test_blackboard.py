"""看板存储测试：多条事项、旧格式迁移与逐次编辑备份。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.blackboard import (
    DEFAULT_BACKUP_DIR_NAME,
    DEFAULT_MAX_CHARS,
    MAX_MAX_CHARS,
    MIN_MAX_CHARS,
    BlackboardStore,
)


class BlackboardStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        # 新存储使用看板 JSON；传 .txt 路径时自动改用同名 .json。
        self.path = self.tmp / "blackboard.json"
        self.store = BlackboardStore(str(self.path))

    def tearDown(self):
        self._tmp.cleanup()

    def _backup_files(self):
        directory = self.store.backup_dir
        return set(directory.glob("*.txt")) if directory.exists() else set()

    def _assert_new_backup(self, before, expected_content):
        created = self._backup_files() - before
        self.assertEqual(len(created), 1)
        backup = created.pop()
        self.assertEqual(backup.parent.name, DEFAULT_BACKUP_DIR_NAME)
        self.assertEqual(backup.suffix, ".txt")
        self.assertEqual(backup.read_text(encoding="utf-8"), expected_content)
        return backup

    def test_empty_by_default(self):
        board = self.store.read()
        self.assertEqual(board["content"], "")
        self.assertEqual(board["items"], [])
        self.assertEqual(board["updated_by"], "")
        self.assertEqual(board["max_chars"], DEFAULT_MAX_CHARS)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.store.backup_dir.exists())

    def test_save_persists_items_and_reloads(self):
        saved = self.store.save("待办：确认行程", updated_by="user")
        self.assertEqual(saved["content"], "待办：确认行程")
        self.assertEqual(len(saved["items"]), 1)
        item = saved["items"][0]
        self.assertTrue(item["id"])
        self.assertEqual(item["content"], "待办：确认行程")
        self.assertEqual(item["updated_by"], "user")
        self.assertEqual(saved["updated_by"], "user")
        self.assertTrue(saved["updated_at"])
        # 存储文件是看板 JSON：items 列表 + 元信息。
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["updated_by"], "user")

        reloaded = BlackboardStore(str(self.path))
        board = reloaded.read()
        self.assertEqual(board["content"], "待办：确认行程")
        self.assertEqual(board["items"][0]["id"], item["id"])
        self.assertEqual(board["updated_at"], saved["updated_at"])

    def test_items_are_independent_records(self):
        before = self._backup_files()
        self.store.add_item("第一条", updated_by="model")
        self._assert_new_backup(before, "")

        self.store.add_item("第二条", updated_by="model")
        board = self.store.read()
        self.assertEqual(board["content"], "第一条\n第二条")
        self.assertEqual(len(board["items"]), 2)
        first_id = board["items"][0]["id"]
        second_id = board["items"][1]["id"]
        self.assertNotEqual(first_id, second_id)

        # 单独修改一条，另一条不受影响。
        self.store.update_item(first_id, "第一条（已改）", updated_by="user")
        board = self.store.read()
        self.assertEqual(board["content"], "第一条（已改）\n第二条")
        self.assertEqual(board["items"][0]["updated_by"], "user")
        self.assertEqual(board["items"][1]["updated_by"], "model")

        # 单独删除一条。
        self.store.delete_item(second_id, updated_by="model")
        board = self.store.read()
        self.assertEqual(board["content"], "第一条（已改）")
        self.assertEqual(len(board["items"]), 1)

        # 找不到事项时报错。
        with self.assertRaises(ValueError):
            self.store.update_item("不存在的id", "内容")
        with self.assertRaises(ValueError):
            self.store.delete_item("不存在的id")
        with self.assertRaises(ValueError):
            self.store.update_item("", "内容")
        with self.assertRaises(ValueError):
            self.store.delete_item(None)
        # 空内容不能新增/修改；删除请走 delete_item。
        with self.assertRaises(ValueError):
            self.store.add_item("   ")
        with self.assertRaises(ValueError):
            self.store.update_item(first_id, "")

        reloaded = BlackboardStore(str(self.path))
        self.assertEqual(reloaded.read()["content"], "第一条（已改）")

    def test_every_edit_backs_up_previous_content(self):
        before = self._backup_files()
        self.store.add_item("第一条", updated_by="model")
        self._assert_new_backup(before, "")

        before = self._backup_files()
        self.store.add_item("第二条", updated_by="model")
        self._assert_new_backup(before, "第一条")

        before = self._backup_files()
        self.store.save("覆盖后的内容", updated_by="user")
        self._assert_new_backup(before, "第一条\n第二条")

        before = self._backup_files()
        self.store.clear(updated_by="model")
        self.assertEqual(self.store.read()["content"], "")
        self.assertEqual(self.store.read()["items"], [])
        self._assert_new_backup(before, "覆盖后的内容")

        # 清空后再次编辑，先备份的是空黑板。
        before = self._backup_files()
        self.store.save("重新开始", updated_by="user")
        self._assert_new_backup(before, "")

        backups = sorted(self.store.backup_dir.glob("*.txt"))
        self.assertEqual(len(backups), 5)
        reloaded = BlackboardStore(str(self.path))
        self.assertEqual(reloaded.read()["content"], "重新开始")

    def test_backup_failure_aborts_edit(self):
        self.store.save("原文", updated_by="user")
        before = self._backup_files()
        with patch.object(
            self.store,
            "_backup_locked",
            side_effect=OSError("备份盘不可写"),
        ):
            with self.assertRaises(OSError):
                self.store.save("不能写入的新内容")
        self.assertEqual(self.store.read()["content"], "原文")
        self.assertEqual(self._backup_files(), before)

    def test_item_too_long_is_rejected(self):
        # 长度上限按单条事项计算。
        with self.assertRaises(ValueError):
            self.store.save("x" * (DEFAULT_MAX_CHARS + 1))
        with self.assertRaises(ValueError):
            self.store.add_item("x" * (DEFAULT_MAX_CHARS + 1))
        self.store.add_item("x" * DEFAULT_MAX_CHARS)
        backups_before = self._backup_files()
        with self.assertRaises(ValueError):
            self.store.add_item("超" * (DEFAULT_MAX_CHARS + 1))
        # 超长被拒，已有事项与备份都不受影响。
        self.assertEqual(len(self.store.read()["items"]), 1)
        self.assertEqual(self._backup_files(), backups_before)

    def test_max_chars_can_be_changed(self):
        self.store.add_item("x" * 150)
        self.assertEqual(self.store.set_max_chars(200), 200)
        self.assertEqual(self.store.read()["max_chars"], 200)
        self.store.add_item("x" * 200)
        with self.assertRaises(ValueError):
            self.store.add_item("x" * 201)

        # 上限不能小于当前最长事项。
        with self.assertRaises(ValueError):
            self.store.set_max_chars(100)
        with self.assertRaises(ValueError):
            self.store.set_max_chars(MIN_MAX_CHARS - 1)
        with self.assertRaises(ValueError):
            self.store.set_max_chars(MAX_MAX_CHARS + 1)

        reloaded = BlackboardStore(str(self.path), max_chars=200)
        self.assertEqual(reloaded.read()["max_chars"], 200)

    def test_legacy_txt_migrates_once_to_items(self):
        legacy = self.tmp / "legacy" / "blackboard.txt"
        legacy.parent.mkdir()
        legacy.write_text("旧看板内容\n第二行", encoding="utf-8")
        legacy.with_suffix(".meta.txt").write_text(
            "updated_at=2026-12-16T16:30:00\nupdated_by=model",
            encoding="utf-8",
        )
        target = legacy.with_suffix(".json")
        store = BlackboardStore(str(legacy))

        self.assertEqual(store.path, target)
        board = store.read()
        self.assertEqual(board["content"], "旧看板内容\n第二行")
        self.assertEqual(len(board["items"]), 1)
        self.assertEqual(board["items"][0]["content"], "旧看板内容\n第二行")
        self.assertEqual(board["updated_at"], "2026-12-16T16:30:00")
        self.assertEqual(board["updated_by"], "model")
        migrated = legacy.with_name(legacy.name + ".migrated")
        self.assertFalse(legacy.exists())
        self.assertTrue(migrated.is_file())
        # 迁移不算编辑，不产生备份；第一次真正编辑时才备份迁移来的原文。
        self.assertFalse(store.backup_dir.exists())
        store.save("迁移后的新内容", updated_by="user")
        backups = list(store.backup_dir.glob("*.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "旧看板内容\n第二行")
        self.assertEqual(store.read()["content"], "迁移后的新内容")

        reloaded = BlackboardStore(str(target))
        self.assertEqual(reloaded.read()["content"], "迁移后的新内容")
        self.assertFalse(legacy.exists())

    def test_legacy_empty_txt_is_migrated_without_items(self):
        legacy = self.tmp / "legacy_empty" / "blackboard.txt"
        legacy.parent.mkdir()
        legacy.write_text("   \n", encoding="utf-8")
        store = BlackboardStore(str(legacy))
        self.assertEqual(store.read()["items"], [])
        self.assertFalse(legacy.exists())
        self.assertTrue(legacy.with_name(legacy.name + ".migrated").is_file())

    def test_legacy_content_json_migrates_once_to_items(self):
        legacy = self.tmp / "legacy_json" / "blackboard.json"
        legacy.parent.mkdir()
        legacy.write_text(
            json.dumps(
                {
                    "content": "旧内容",
                    "updated_at": "2026-12-15T10:00:00",
                    "updated_by": "user",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        store = BlackboardStore(str(legacy))
        self.assertEqual(store.path, legacy)
        board = store.read()
        self.assertEqual(board["content"], "旧内容")
        self.assertEqual(len(board["items"]), 1)
        self.assertEqual(board["updated_by"], "user")
        # 旧文件改名保留，规范路径上是新的 items 格式。
        renamed = legacy.with_name(legacy.name + ".content-migrated")
        self.assertTrue(renamed.is_file())
        payload = json.loads(legacy.read_text(encoding="utf-8"))
        self.assertIn("items", payload)
        self.assertNotIn("content", payload)

        reloaded = BlackboardStore(str(legacy))
        self.assertEqual(reloaded.read()["content"], "旧内容")


if __name__ == "__main__":
    unittest.main()