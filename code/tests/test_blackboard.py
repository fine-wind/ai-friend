"""小黑板纯文本存储、旧 JSON 迁移与逐次编辑备份测试。"""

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
        self.path = self.tmp / "blackboard.txt"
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
        self.assertEqual(board["updated_by"], "")
        self.assertEqual(board["max_chars"], DEFAULT_MAX_CHARS)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.store.backup_dir.exists())

    def test_save_persists_plain_text_and_reloads(self):
        saved = self.store.save("待办：确认行程", updated_by="user")
        self.assertEqual(saved["content"], "待办：确认行程")
        self.assertEqual(saved["updated_by"], "user")
        self.assertTrue(saved["updated_at"])
        # 正文文件只有原文，没有 JSON 包装；元信息也是普通 key=value 文本。
        self.assertEqual(self.path.read_text(encoding="utf-8"), "待办：确认行程")
        self.assertNotIn("{", self.path.read_text(encoding="utf-8"))
        meta = self.store.meta_path.read_text(encoding="utf-8")
        self.assertIn("updated_by=user", meta)
        self.assertNotIn("{", meta)
        self.assertFalse(self.path.with_suffix(".json").exists())

        reloaded = BlackboardStore(str(self.path))
        board = reloaded.read()
        self.assertEqual(board["content"], "待办：确认行程")
        self.assertEqual(board["updated_by"], "user")
        self.assertEqual(board["updated_at"], saved["updated_at"])

    def test_every_edit_backs_up_previous_content(self):
        before = self._backup_files()
        self.store.append("第一条", updated_by="model")
        self._assert_new_backup(before, "")

        before = self._backup_files()
        self.store.append("第二条", updated_by="model")
        self.assertEqual(self.store.read()["content"], "第一条\n第二条")
        self._assert_new_backup(before, "第一条")

        before = self._backup_files()
        self.store.save("覆盖后的内容", updated_by="user")
        self.assertEqual(self.store.read()["content"], "覆盖后的内容")
        self.assertEqual(self.store.read()["updated_by"], "user")
        self._assert_new_backup(before, "第一条\n第二条")

        before = self._backup_files()
        self.store.clear(updated_by="model")
        self.assertEqual(self.store.read()["content"], "")
        self.assertEqual(self.store.read()["updated_by"], "model")
        self._assert_new_backup(before, "覆盖后的内容")

        # 清空后再次编辑，先备份的是空黑板。
        before = self._backup_files()
        self.store.save("重新开始", updated_by="user")
        self._assert_new_backup(before, "")

        backups = sorted(self.store.backup_dir.glob("*.txt"))
        self.assertEqual(len(backups), 5)
        self.assertEqual(
            self.path.read_text(encoding="utf-8"),
            "重新开始",
        )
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
        self.assertEqual(self.path.read_text(encoding="utf-8"), "原文")
        self.assertEqual(self.store.read()["content"], "原文")
        self.assertEqual(self._backup_files(), before)

    def test_content_too_long_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save("x" * (DEFAULT_MAX_CHARS + 1))
        self.store.append("x" * (DEFAULT_MAX_CHARS - 2))
        backups_before = self._backup_files()
        with self.assertRaises(ValueError):
            self.store.append("再多一点")
        self.assertLessEqual(
            len(self.store.read()["content"]),
            DEFAULT_MAX_CHARS,
        )
        self.assertEqual(self._backup_files(), backups_before)

    def test_max_chars_can_be_changed(self):
        self.assertEqual(self.store.set_max_chars(200), 200)
        self.assertEqual(self.store.read()["max_chars"], 200)
        self.store.save("x" * 200)
        with self.assertRaises(ValueError):
            self.store.save("x" * 201)

        self.store.save("x" * 150)
        with self.assertRaises(ValueError):
            self.store.set_max_chars(100)
        with self.assertRaises(ValueError):
            self.store.set_max_chars(MIN_MAX_CHARS - 1)
        with self.assertRaises(ValueError):
            self.store.set_max_chars(MAX_MAX_CHARS + 1)

        reloaded = BlackboardStore(str(self.path), max_chars=200)
        self.assertEqual(reloaded.read()["max_chars"], 200)

    def test_legacy_json_migrates_once_to_plain_text(self):
        legacy = self.tmp / "legacy" / "blackboard.json"
        legacy.parent.mkdir()
        legacy.write_text(
            json.dumps(
                {
                    "content": "旧小黑板内容\n第二行",
                    "updated_at": "2026-12-16T16:30:00",
                    "updated_by": "model",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        target = legacy.with_suffix(".txt")
        store = BlackboardStore(str(target))

        self.assertEqual(store.path, target)
        self.assertEqual(store.path.read_text(encoding="utf-8"), "旧小黑板内容\n第二行")
        board = store.read()
        self.assertEqual(board["content"], "旧小黑板内容\n第二行")
        self.assertEqual(board["updated_at"], "2026-12-16T16:30:00")
        self.assertEqual(board["updated_by"], "model")
        migrated = legacy.with_name(legacy.name + ".migrated")
        self.assertFalse(legacy.exists())
        self.assertTrue(migrated.is_file())
        self.assertEqual(
            json.loads(migrated.read_text(encoding="utf-8"))["content"],
            "旧小黑板内容\n第二行",
        )
        # 迁移不算编辑，不产生备份；第一次真正编辑时才备份迁移来的原文。
        self.assertFalse(store.backup_dir.exists())
        store.save("迁移后的新内容", updated_by="user")
        backups = list(store.backup_dir.glob("*.txt"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "旧小黑板内容\n第二行")
        self.assertEqual(target.read_text(encoding="utf-8"), "迁移后的新内容")

        reloaded = BlackboardStore(str(target))
        self.assertEqual(reloaded.read()["content"], "迁移后的新内容")
        self.assertFalse(legacy.exists())

    def test_old_json_argument_uses_txt_storage(self):
        legacy = self.tmp / "legacy_arg" / "blackboard.json"
        legacy.parent.mkdir()
        legacy.write_text(
            json.dumps({"content": "旧内容", "updated_by": "user"}, ensure_ascii=False),
            encoding="utf-8",
        )
        store = BlackboardStore(str(legacy))
        self.assertEqual(store.path, legacy.with_suffix(".txt"))
        self.assertEqual(store.read()["content"], "旧内容")
        self.assertFalse(legacy.exists())
        store.save("新内容")
        self.assertEqual(
            legacy.with_suffix(".txt").read_text(encoding="utf-8"),
            "新内容",
        )


if __name__ == "__main__":
    unittest.main()
