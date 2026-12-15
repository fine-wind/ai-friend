"""Embedding / RAG 索引测试（使用本地假 Embedding，不访问网络）。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.rag import RAGIndex, _split_text


def fake_embed(texts):
    vectors = []
    for text in texts:
        vectors.append([
            1.0 if "苹果" in text else 0.0,
            1.0 if "猫" in text else 0.0,
            1.0 if "火龙果" in text else 0.0,
            0.05,
        ])
    return vectors


class RAGIndexTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.knowledge_dir = self.root / "knowledge"
        self.index_path = self.root / "rag_index.json"
        self.knowledge_dir.mkdir()
        (self.knowledge_dir / "fruit.md").write_text(
            "苹果是一种水果。香蕉也是水果。", encoding="utf-8"
        )
        (self.knowledge_dir / "animal.md").write_text(
            "猫和狗都是宠物。", encoding="utf-8"
        )
        self.rag = RAGIndex(str(self.knowledge_dir), str(self.index_path))
        self.rag.configure(fake_embed, "fake-embed", "http://localhost:8000")

    def tearDown(self):
        self._tmp.cleanup()

    def test_rebuild_and_search(self):
        status = self.rag.rebuild()
        self.assertGreaterEqual(status["documents"], 2)
        self.assertGreaterEqual(status["chunks"], 2)

        results = self.rag.search("苹果", top_k=2)
        self.assertTrue(results)
        self.assertEqual(results[0]["source"], "fruit.md")

        results = self.rag.search("猫", top_k=2)
        self.assertTrue(results)
        self.assertEqual(results[0]["source"], "animal.md")

    def test_index_persists(self):
        self.rag.rebuild()

        reloaded = RAGIndex(str(self.knowledge_dir), str(self.index_path))
        reloaded.configure(fake_embed, "fake-embed", "http://localhost:8000")
        self.assertTrue(reloaded.chunks)

        results = reloaded.search("苹果")
        self.assertEqual(results[0]["source"], "fruit.md")

    def test_add_document_and_rebuild(self):
        self.rag.rebuild()
        self.rag.add_document("热带水果", "火龙果是一种热带水果。")

        self.assertTrue((self.knowledge_dir / "热带水果.md").exists())
        results = self.rag.search("火龙果", top_k=3)
        self.assertEqual(results[0]["source"], "热带水果.md")

    def test_stale_file_triggers_rebuild(self):
        self.rag.rebuild()
        old_chunks = len(self.rag.chunks)

        (self.knowledge_dir / "animal.md").write_text(
            "猫和狗都是宠物。兔子也是宠物。", encoding="utf-8"
        )
        results = self.rag.search("兔子", top_k=2)

        self.assertTrue(results)
        self.assertGreaterEqual(len(self.rag.chunks), old_chunks)

    def test_disabled_returns_empty(self):
        self.rag.configure(None, "", "")
        self.assertEqual(self.rag.search("苹果"), [])

    def test_split_text(self):
        chunks = _split_text("第一段。\n\n第二段。", max_chars=100)
        self.assertEqual(len(chunks), 1)
        self.assertIn("第一段", chunks[0])
        self.assertIn("第二段", chunks[0])

        long_chunks = _split_text("abcdefghij", max_chars=4, overlap=1)
        self.assertGreater(len(long_chunks), 1)
        self.assertTrue(all(len(chunk) <= 4 for chunk in long_chunks))


if __name__ == "__main__":
    unittest.main()
