"""独立的 Embedding / 知识库配置持久化测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.rag_settings import RAGSettingsStore


class RAGSettingsStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "rag.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_and_reload(self):
        store = RAGSettingsStore(str(self.path))
        self.assertEqual(store.public()["base_url"], "")
        self.assertFalse(store.public()["rag_enabled"])

        store.save(
            "http://127.0.0.1:9000/v1/",
            "embed-model",
            True,
            "embed-secret",
        )
        reloaded = RAGSettingsStore(str(self.path))
        public = reloaded.public()
        self.assertEqual(public["base_url"], "http://127.0.0.1:9000/v1")
        self.assertEqual(public["embedding_model"], "embed-model")
        self.assertTrue(public["rag_enabled"])
        self.assertTrue(public["api_key_set"])
        self.assertEqual(reloaded.get_api_key(), "embed-secret")
        self.assertNotIn("embed-secret", json.dumps(public, ensure_ascii=False))
        self.assertNotIn("api_key", public)

        options = reloaded.to_rag_options()
        self.assertEqual(options["embedding_base_url"], "http://127.0.0.1:9000/v1")
        self.assertEqual(options["embedding_api_key"], "embed-secret")
        self.assertEqual(options["embedding_model"], "embed-model")
        self.assertTrue(options["rag_enabled"])

    def test_enabled_requires_own_url_and_model(self):
        store = RAGSettingsStore(str(self.path))
        with self.assertRaises(ValueError):
            store.save("", "embed-model", True, "")
        with self.assertRaises(ValueError):
            store.save("http://127.0.0.1:9000", "", True, "")
        self.assertFalse(self.path.exists())

        # 停用时允许先保存未填完整的配置。
        store.save("", "", False, "")
        self.assertFalse(store.public()["rag_enabled"])

    def test_invalid_json_is_ignored(self):
        self.path.write_text("not a config", encoding="utf-8")
        store = RAGSettingsStore(str(self.path))
        self.assertEqual(store.data, {})
        self.assertFalse(store.public()["rag_enabled"])

    def test_clear_only_removes_its_own_file(self):
        llm_path = Path(self._tmp.name) / "llm.json"
        llm_path.write_text('{"backend":"openai"}', encoding="utf-8")
        store = RAGSettingsStore(str(self.path))
        store.save("http://127.0.0.1:9000", "embed-model", True, "k")
        store.clear()
        self.assertFalse(self.path.exists())
        self.assertTrue(llm_path.exists())
        self.assertEqual(store.data, {})


if __name__ == "__main__":
    unittest.main()
