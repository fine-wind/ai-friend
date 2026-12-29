"""Embedding / RAG 索引测试（使用本地假 Embedding，不访问网络）。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.rag import RAGIndex, _split_text
from code.core.ai_friend import AIFriend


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
        status = self.rag.add_document("热带水果", "火龙果是一种热带水果。")

        self.assertTrue((self.knowledge_dir / "热带水果.md").exists())
        added = status["document"]
        self.assertTrue(added["id"].startswith("kb-"))
        self.assertFalse(added["deleted"])
        results = self.rag.search("火龙果", top_k=3)
        self.assertEqual(results[0]["source"], "热带水果.md")
        self.assertEqual(results[0]["id"], added["id"])
        self.assertEqual(results[0]["title"], "热带水果")

        # 同名新增不会覆盖旧文档，而是分配新的文件名和 ID。
        second = self.rag.add_document("热带水果", "芒果也是一种热带水果。")
        self.assertNotEqual(second["document"]["id"], added["id"])
        self.assertNotEqual(second["document"]["source"], added["source"])
        self.assertIn("火龙果", (self.knowledge_dir / "热带水果.md").read_text(encoding="utf-8"))
        self.assertTrue((self.knowledge_dir / second["document"]["source"]).exists())

    def test_list_and_get_documents_with_stable_ids(self):
        documents = self.rag.list_documents()
        self.assertEqual({item["source"] for item in documents}, {"fruit.md", "animal.md"})
        by_source = {item["source"]: item for item in documents}
        self.assertTrue(by_source["fruit.md"]["id"].startswith("kb-"))
        self.assertNotIn("content", by_source["fruit.md"])
        self.assertIn("苹果", by_source["fruit.md"]["preview"])
        self.assertGreaterEqual(by_source["fruit.md"]["chunk_count"], 1)

        detail = self.rag.get_document(by_source["fruit.md"]["id"])
        self.assertIn("苹果是一种水果", detail["content"])
        self.assertFalse(detail["deleted"])

        by_keyword = self.rag.list_documents(query="宠物")
        self.assertEqual([item["source"] for item in by_keyword], ["animal.md"])
        by_title = self.rag.list_documents(query="水果")
        self.assertEqual([item["source"] for item in by_title], ["fruit.md"])

        reloaded = RAGIndex(str(self.knowledge_dir), str(self.index_path))
        by_source_again = {
            item["source"]: item for item in reloaded.list_documents()
        }
        self.assertEqual(
            by_source_again["fruit.md"]["id"],
            by_source["fruit.md"]["id"],
        )

    def test_update_document_reindexes_without_changing_identity(self):
        self.rag.rebuild()
        fruit = next(
            item for item in self.rag.list_documents()
            if item["source"] == "fruit.md"
        )
        old_path = self.knowledge_dir / "fruit.md"
        status = self.rag.update_document(
            fruit["id"],
            title="水果知识",
            content="苹果是一种水果。更新后加入了火龙果。",
        )

        self.assertTrue(old_path.exists())
        self.assertEqual(status["document"]["id"], fruit["id"])
        self.assertEqual(status["document"]["title"], "水果知识")
        self.assertEqual(status["document"]["source"], "fruit.md")
        self.assertIn("火龙果", old_path.read_text(encoding="utf-8"))
        listed = [
            item for item in self.rag.list_documents()
            if item["source"] == "fruit.md"
        ]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["title"], "水果知识")

        results = self.rag.search("火龙果", top_k=3)
        self.assertTrue(results)
        self.assertEqual(results[0]["id"], fruit["id"])
        self.assertEqual(results[0]["title"], "水果知识")
        self.assertIn("火龙果", results[0]["text"])
        self.assertFalse(any("苹果是一种水果。香蕉" in item["text"] for item in results))

        # 只修改标题也会刷新检索结果中携带的标题。
        self.rag.update_document(fruit["id"], title="苹果资料")
        titled = self.rag.search("苹果", top_k=3)
        self.assertEqual(titled[0]["title"], "苹果资料")

    def test_logical_delete_preserves_file_and_excludes_search(self):
        self.rag.rebuild()
        fruit = next(
            item for item in self.rag.list_documents()
            if item["source"] == "fruit.md"
        )
        path = self.knowledge_dir / "fruit.md"
        original_bytes = path.read_bytes()

        status = self.rag.delete_document(fruit["id"])
        self.assertTrue(status["document"]["deleted"])
        self.assertIn("deleted_at", status["document"])
        self.assertTrue(path.exists(), "逻辑删除不能移除底层知识文件")
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertEqual(status["deleted_documents"], 1)
        self.assertEqual(status["documents"], 1)

        active_ids = [item["id"] for item in self.rag.list_documents()]
        self.assertNotIn(fruit["id"], active_ids)
        self.assertIn("animal.md", [item["source"] for item in self.rag.list_documents()])
        deleted = self.rag.list_documents(include_deleted=True)
        self.assertEqual(len(deleted), 2)
        self.assertTrue(next(item for item in deleted if item["id"] == fruit["id"])["deleted"])
        self.assertTrue(all(item["id"] != fruit["id"] for item in self.rag.search("苹果", top_k=10)))
        with self.assertRaises(KeyError):
            self.rag.get_document(fruit["id"])
        with self.assertRaises(ValueError):
            self.rag.update_document(fruit["id"], content="不应写入")
        self.assertEqual(path.read_bytes(), original_bytes)

        deleted_payload = self.rag.get_document(fruit["id"], include_deleted=True)
        self.assertTrue(deleted_payload["deleted"])
        self.assertIn("苹果", deleted_payload["content"])

        # 重复删除幂等，不改变原删除时间。
        again = self.rag.delete_document(fruit["id"])
        self.assertTrue(again["already_deleted"])
        self.assertEqual(again["document"]["deleted_at"], status["document"]["deleted_at"])
        self.assertTrue(path.exists())

    def test_logical_delete_and_restore_persist_across_reload(self):
        self.rag.rebuild()
        fruit = next(
            item for item in self.rag.list_documents()
            if item["source"] == "fruit.md"
        )
        self.rag.delete_document(fruit["id"])

        reloaded = RAGIndex(str(self.knowledge_dir), str(self.index_path))
        reloaded.configure(fake_embed, "fake-embed", "http://localhost:8000")
        self.assertEqual(
            [item["source"] for item in reloaded.list_documents()],
            ["animal.md"],
        )
        self.assertTrue(all(item["id"] != fruit["id"] for item in reloaded.search("苹果", top_k=10)))
        self.assertEqual(reloaded.status()["deleted_documents"], 1)

        status = reloaded.restore_document(fruit["id"])
        self.assertFalse(status["document"]["deleted"])
        self.assertTrue((self.knowledge_dir / "fruit.md").exists())
        self.assertIn(fruit["id"], [item["id"] for item in reloaded.search("苹果", top_k=10)])
        self.assertEqual(reloaded.status()["deleted_documents"], 0)

    def test_deletion_while_disabled_is_applied_after_enabling(self):
        self.rag.rebuild()
        fruit = next(
            item for item in self.rag.list_documents()
            if item["source"] == "fruit.md"
        )
        self.rag.configure(None, "fake-embed", "http://localhost:8000")
        self.rag.delete_document(fruit["id"])
        self.assertTrue((self.knowledge_dir / "fruit.md").exists())
        self.assertFalse(self.rag.enabled)

        self.rag.configure(fake_embed, "fake-embed", "http://localhost:8000")
        self.assertTrue(self.rag.enabled)
        self.assertTrue(all(item["id"] != fruit["id"] for item in self.rag.search("苹果", top_k=10)))
        self.assertFalse(any(chunk.get("doc_id") == fruit["id"] for chunk in self.rag.chunks))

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


class IndependentEmbeddingBackendTestCase(unittest.TestCase):
    def test_embedding_uses_own_backend_without_any_llm(self):
        with tempfile.TemporaryDirectory() as tmp_text:
            tmp = Path(tmp_text)
            calls = []

            def fake_request(base_url, api_key, model, texts):
                calls.append((base_url, api_key, model, list(texts)))
                return fake_embed(texts)

            with patch(
                "code.core.ai_friend.request_embeddings",
                side_effect=fake_request,
            ):
                friend = AIFriend(
                    memory_path=str(tmp / "memory.md"),
                    profile_path=str(tmp / "friend.json"),
                    branch_dir=str(tmp / "branches"),
                    workspace_dir=str(tmp / "work"),
                    knowledge_dir=str(tmp / "knowledge"),
                    rag_index_path=str(tmp / "rag_index.json"),
                    knowledge_catalog_path=str(tmp / "knowledge_catalog.json"),
                    llm_backend="none",
                    llm_use_env=False,
                    embedding_model="embed-model",
                    rag_enabled=True,
                    embedding_base_url="http://embed-only.invalid:9000/v1",
                    embedding_api_key="rag-secret",
                )
                try:
                    self.assertIsNone(friend.llm_adapter)
                    self.assertTrue(friend.rag_enabled)
                    status = friend.add_knowledge("水果", "苹果是一种水果。")
                    self.assertEqual(status["chunks"], 1)
                    self.assertTrue(calls)
                    self.assertEqual(calls[0][0], "http://embed-only.invalid:9000/v1")
                    self.assertEqual(calls[0][1], "rag-secret")
                    self.assertEqual(calls[0][2], "embed-model")

                    # 清除 LLM 不影响独立的知识库配置与已建索引。
                    friend.clear_llm()
                    self.assertIsNone(friend.llm_adapter)
                    self.assertTrue(friend.rag_enabled)
                    self.assertTrue(friend.rag.search("苹果"))

                    # 修改知识库地址/密钥后使用新的独立配置。
                    calls.clear()
                    friend.configure_rag(
                        "embed-model-2",
                        True,
                        "http://embed-other.invalid:9100/v1",
                        "rag-secret-2",
                    )
                    friend.rag.rebuild()
                    self.assertTrue(calls)
                    self.assertEqual(calls[0][0], "http://embed-other.invalid:9100/v1")
                    self.assertEqual(calls[0][1], "rag-secret-2")
                    self.assertEqual(calls[0][2], "embed-model-2")

                    # 仅关闭开关时不丢失地址/密钥，之后可再次启用。
                    friend.configure_rag("embed-model-2", False)
                    self.assertFalse(friend.rag_enabled)
                    self.assertEqual(
                        friend.embedding_base_url,
                        "http://embed-other.invalid:9100/v1",
                    )
                    self.assertEqual(friend.embedding_api_key, "rag-secret-2")
                    friend.configure_rag("embed-model-2", True)
                    self.assertTrue(friend.rag_enabled)
                finally:
                    friend.close()


if __name__ == "__main__":
    unittest.main()
