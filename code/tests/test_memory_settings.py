"""记忆设置持久化测试。"""

import json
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
)
from code.core.memory_settings import MemorySettingsStore


class MemorySettingsStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "memory.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults_when_file_missing(self):
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(
            store.data["blackboard_max_chars"],
            DEFAULT_MAX_CHARS,
        )
        self.assertFalse(self.path.exists())

    def test_save_and_reload(self):
        store = MemorySettingsStore(str(self.path))
        store.save(blackboard_max_chars=6000)

        reloaded = MemorySettingsStore(str(self.path))
        self.assertEqual(reloaded.data["blackboard_max_chars"], 6000)
        self.assertTrue(reloaded.data["updated_at"])

        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["blackboard_max_chars"], 6000)
        self.assertEqual(
            set(saved),
            {"blackboard_max_chars", "updated_at"},
        )

    def test_partial_save_keeps_other_values(self):
        store = MemorySettingsStore(str(self.path))
        store.save(blackboard_max_chars=8000)
        store.save()

        self.assertEqual(store.data["blackboard_max_chars"], 8000)

    def test_invalid_save_raises(self):
        store = MemorySettingsStore(str(self.path))
        for value in (MIN_MAX_CHARS - 1, MAX_MAX_CHARS + 1, "abc"):
            with self.assertRaises(ValueError):
                store.save(blackboard_max_chars=value)

    def test_public(self):
        store = MemorySettingsStore(str(self.path))
        store.save(blackboard_max_chars=6000)
        public = store.public()
        self.assertEqual(public["blackboard_max_chars"], 6000)
        self.assertNotIn("memory_percent", public)

    def test_invalid_file_falls_back_to_defaults(self):
        self.path.write_text("not json", encoding="utf-8")
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(
            store.data["blackboard_max_chars"],
            DEFAULT_MAX_CHARS,
        )

    def test_out_of_range_file_values_are_clamped(self):
        self.path.write_text(
            json.dumps({"blackboard_max_chars": 1}),
            encoding="utf-8",
        )
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(store.data["blackboard_max_chars"], MIN_MAX_CHARS)

        self.path.write_text(
            json.dumps({"blackboard_max_chars": 999999}),
            encoding="utf-8",
        )
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(store.data["blackboard_max_chars"], MAX_MAX_CHARS)

    def test_legacy_memory_percent_is_ignored(self):
        self.path.write_text(
            json.dumps({"memory_percent": 50}),
            encoding="utf-8",
        )
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(
            store.data["blackboard_max_chars"],
            DEFAULT_MAX_CHARS,
        )
        self.assertNotIn("memory_percent", store.data)


if __name__ == "__main__":
    unittest.main()
