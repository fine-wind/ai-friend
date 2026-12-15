"""记忆与人格设置持久化测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.memory_settings import (
    DEFAULT_COMPRESS_PERCENT,
    DEFAULT_MEMORY_PERCENT,
    DEFAULT_PERSONA_PERCENT,
    MemorySettingsStore,
)


class MemorySettingsStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "memory.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults_when_file_missing(self):
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(store.data["compress_percent"], DEFAULT_COMPRESS_PERCENT)
        self.assertEqual(store.data["persona_percent"], DEFAULT_PERSONA_PERCENT)
        self.assertFalse(self.path.exists())

    def test_save_and_reload(self):
        store = MemorySettingsStore(str(self.path))
        store.save(compress_percent=15, persona_percent=25)

        reloaded = MemorySettingsStore(str(self.path))
        self.assertEqual(reloaded.data["compress_percent"], 15)
        self.assertEqual(reloaded.data["persona_percent"], 25)
        self.assertTrue(reloaded.data["updated_at"])

        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["compress_percent"], 15)
        self.assertEqual(saved["persona_percent"], 25)
        self.assertEqual(
            set(saved),
            {"compress_percent", "persona_percent", "memory_percent", "updated_at"},
        )

    def test_partial_save_keeps_other_values(self):
        store = MemorySettingsStore(str(self.path))
        store.save(compress_percent=12, persona_percent=30)
        store.save(persona_percent=35)

        self.assertEqual(store.data["compress_percent"], 12)
        self.assertEqual(store.data["persona_percent"], 35)

    def test_invalid_save_raises(self):
        store = MemorySettingsStore(str(self.path))
        with self.assertRaises(ValueError):
            store.save(compress_percent=0)
        with self.assertRaises(ValueError):
            store.save(compress_percent=101)
        with self.assertRaises(ValueError):
            store.save(persona_percent=101)

    def test_trigger_uses_context_percentage(self):
        store = MemorySettingsStore(str(self.path))
        store.save(compress_percent=10)
        self.assertEqual(store.trigger_tokens(100000), 10000)
        self.assertEqual(store.trigger_tokens(20000), 2000)
        self.assertIsNone(store.trigger_tokens(None))
        self.assertIsNone(store.trigger_tokens(0))

    def test_persona_budget(self):
        store = MemorySettingsStore(str(self.path))
        store.save(persona_percent=20)
        self.assertEqual(store.persona_budget_tokens(10000), 2000)
        self.assertIsNone(store.persona_budget_tokens(None))

    def test_memory_budget(self):
        store = MemorySettingsStore(str(self.path))
        store.save(memory_percent=30)
        self.assertEqual(store.memory_budget_tokens(10000), 3000)
        self.assertIsNone(store.memory_budget_tokens(None))
        self.assertEqual(store.public(10000)["memory_percent"], 30)

    def test_invalid_file_falls_back_to_defaults(self):
        self.path.write_text("not json", encoding="utf-8")
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(store.data["compress_percent"], DEFAULT_COMPRESS_PERCENT)

    def test_out_of_range_file_values_are_clamped(self):
        self.path.write_text(
            json.dumps({
                "compress_percent": 0,
                "persona_percent": 500,
            }),
            encoding="utf-8",
        )
        store = MemorySettingsStore(str(self.path))
        self.assertEqual(store.data["compress_percent"], 1)
        self.assertEqual(store.data["persona_percent"], 100)


if __name__ == "__main__":
    unittest.main()
