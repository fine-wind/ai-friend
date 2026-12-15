"""主线人格（行为调整）测试。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.persona import PersonaStore


class PersonaStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "persona.md"

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_and_persist(self):
        store = PersonaStore(str(self.path))
        added = store.add_adjustments(["回答尽量简短", "称呼我为小明"])
        self.assertEqual(added, ["回答尽量简短", "称呼我为小明"])
        self.assertTrue(self.path.exists())

        reloaded = PersonaStore(str(self.path))
        self.assertEqual(
            [item["text"] for item in reloaded.adjustments],
            ["回答尽量简短", "称呼我为小明"],
        )
        self.assertTrue(reloaded.updated_at)

    def test_duplicate_adjustments_are_ignored(self):
        store = PersonaStore(str(self.path))
        store.add_adjustments(["回答尽量简短"])
        added = store.add_adjustments(["回答尽量简短", "回答尽量简短"])
        self.assertEqual(added, [])
        self.assertEqual(len(store.adjustments), 1)

    def test_render_includes_base_and_adjustments(self):
        store = PersonaStore(str(self.path))
        store.add_adjustments(["回答尽量简短"])
        text = store.render("你是一个温暖的朋友。", max_tokens=1000)
        self.assertIn("你是一个温暖的朋友。", text)
        self.assertIn("## 行为调整（从对话中沉淀）", text)
        self.assertIn("回答尽量简短", text)

    def test_render_respects_budget(self):
        store = PersonaStore(str(self.path))
        store.add_adjustments(["这是一条很长的行为调整" * 20])
        text = store.render("基础人格", max_tokens=40)
        self.assertLessEqual(len(text), 80)
        self.assertIn("基础人格", text)

    def test_empty_persona_file(self):
        store = PersonaStore(str(self.path))
        self.assertEqual(store.adjustments, [])
        self.assertEqual(store.render("基础人格", max_tokens=100), "基础人格")


if __name__ == "__main__":
    unittest.main()
