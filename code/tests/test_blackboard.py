"""小黑板存储测试。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.blackboard import (
    DEFAULT_MAX_CHARS,
    MAX_MAX_CHARS,
    MIN_MAX_CHARS,
    BlackboardStore,
)


class BlackboardStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "blackboard.json"
        self.store = BlackboardStore(str(self.path))

    def tearDown(self):
        self._tmp.cleanup()

    def test_empty_by_default(self):
        board = self.store.read()
        self.assertEqual(board["content"], "")
        self.assertEqual(board["updated_by"], "")
        self.assertEqual(board["max_chars"], DEFAULT_MAX_CHARS)
        self.assertFalse(self.path.exists())

    def test_save_persists_and_reloads(self):
        saved = self.store.save("待办：确认行程", updated_by="user")
        self.assertEqual(saved["content"], "待办：确认行程")
        self.assertEqual(saved["updated_by"], "user")
        self.assertTrue(saved["updated_at"])

        reloaded = BlackboardStore(str(self.path))
        board = reloaded.read()
        self.assertEqual(board["content"], "待办：确认行程")
        self.assertEqual(board["updated_by"], "user")
        self.assertEqual(board["updated_at"], saved["updated_at"])

    def test_append_replace_and_clear(self):
        self.store.append("第一条", updated_by="model")
        self.store.append("第二条", updated_by="model")
        self.assertEqual(self.store.read()["content"], "第一条\n第二条")

        self.store.save("覆盖后的内容", updated_by="user")
        self.assertEqual(self.store.read()["content"], "覆盖后的内容")
        self.assertEqual(self.store.read()["updated_by"], "user")

        self.store.clear(updated_by="model")
        self.assertEqual(self.store.read()["content"], "")
        self.assertEqual(self.store.read()["updated_by"], "model")

    def test_content_too_long_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save("x" * (DEFAULT_MAX_CHARS + 1))
        self.store.append("x" * (DEFAULT_MAX_CHARS - 2))
        with self.assertRaises(ValueError):
            self.store.append("再多一点")
        self.assertLessEqual(
            len(self.store.read()["content"]),
            DEFAULT_MAX_CHARS,
        )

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


if __name__ == "__main__":
    unittest.main()
