"""主线记忆压缩测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.deep_memory import DeepMemoryArchive
from code.core.memory import MemoryManager
from code.core.memory_compression import MemoryCompressor
from code.core.memory_settings import MemorySettingsStore
from code.core.persona import PersonaStore
from code.models.llm_adapter import LLMAdapter


class ArchiveAdapter(LLMAdapter):
    """压缩时返回四层 JSON，其他调用返回普通文本。"""

    def __init__(self):
        super().__init__("archive")
        self.archive_calls = 0
        self.general_calls = 0

    def can_use(self):
        return True

    def get_context_window(self, force=False):
        return 10000

    def generate(self, prompt, history=None):
        return "普通回复"

    def stream_chat(self, messages, tools=None):
        system = str(messages[0].get("content", "")) if messages else ""
        if "深度记忆归档器" in system:
            self.archive_calls += 1
            yield {
                "type": "text",
                "text": json.dumps(
                    {
                        "topic": "咖啡与回答风格",
                        "brief": "用户喜欢早上喝咖啡，并希望回答简短。",
                        "overview": "用户说自己喜欢早上喝咖啡，同时要求以后回答尽量简短。",
                        "detail": "- 用户喜欢早上喝咖啡\n- 要求以后回答简短",
                        "behavior_changes": ["以后回答尽量简短"],
                    },
                    ensure_ascii=False,
                ),
            }
            return
        self.general_calls += 1
        yield {"type": "text", "text": "普通回复"}


class FallbackAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("fallback")

    def can_use(self):
        return True

    def get_context_window(self, force=False):
        return 10000

    def generate(self, prompt, history=None):
        return "不是 JSON"

    def stream_chat(self, messages, tools=None):
        yield {"type": "text", "text": "这不是 JSON"}


class MemoryCompressionTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.memory = MemoryManager(str(self.tmp / "memory.md"))
        self.archive = DeepMemoryArchive(str(self.tmp / "deep_memory"))
        self.persona = PersonaStore(str(self.tmp / "persona.md"))
        self.settings = MemorySettingsStore(str(self.tmp / "memory.json"))
        self.compressor = MemoryCompressor(
            self.memory, self.archive, self.persona, self.settings
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _fill(self, count=6, text="这是较早的一段对话内容。"):
        for index in range(count):
            role = "user" if index % 2 == 0 else "ai"
            self.memory.append_message(role, f"{text}{index}")

    def test_force_compression_archives_session_and_starts_new_one(self):
        self._fill(6)
        before = len(self.memory.get_recent_history(0))
        before_session = self.memory.get_session()["id"]
        adapter = ArchiveAdapter()

        result = self.compressor.maybe_compress(adapter, force=True)

        self.assertIsNotNone(result)
        self.assertEqual(result["count"], 1)
        self.assertEqual(adapter.archive_calls, 1)
        # 整段会话都被归档，不保留摘要消息
        self.assertEqual(result["messages_archived"], before)
        self.assertEqual(result["behavior_changes"], ["以后回答尽量简短"])

        history = self.memory.get_recent_history(0)
        self.assertEqual(history, [])
        self.assertNotEqual(self.memory.get_session()["id"], before_session)

        # 行为调整写进人格，会话纪要写进记忆
        self.assertEqual(len(self.persona.adjustments), 1)
        self.assertIn("回答尽量简短", self.persona.adjustments[0]["text"])
        memories = self.memory.get_memories()
        self.assertTrue(any("会话纪要" in item for item in memories))
        self.assertTrue(
            any(result["archive_ids"][0] in item for item in memories)
        )

        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        record = self.archive.get_record(result["archive_ids"][0])
        self.assertIsNotNone(record)
        self.assertEqual(record["levels"]["brief"], "用户喜欢早上喝咖啡，并希望回答简短。")
        self.assertEqual(record["message_count"], before)
        self.assertEqual(len(record["levels"]["raw"]), before)

        main = json.loads((self.tmp / "main.json").read_text(encoding="utf-8"))
        self.assertEqual(main["messages"], [])
        self.assertEqual(main["session"]["id"], self.memory.get_session()["id"])

    def test_keep_tail_leaves_current_user_message(self):
        self._fill(5)
        self.memory.append_message("user", "这是刚收到的新消息")
        adapter = ArchiveAdapter()

        result = self.compressor.maybe_compress(adapter, force=True, keep_tail=1)

        self.assertIsNotNone(result)
        self.assertEqual(result["messages_archived"], 5)
        history = self.memory.get_recent_history(0)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "这是刚收到的新消息")

    def test_threshold_triggers_compression(self):
        self.settings.save(compress_percent=5)
        self._fill(6, text="长" * 100)
        adapter = ArchiveAdapter()
        self.assertTrue(self.compressor.should_compress(adapter))

        result = self.compressor.maybe_compress(adapter)

        self.assertIsNotNone(result)
        self.assertGreaterEqual(result["count"], 1)
        self.assertLess(
            self.compressor.mainline_tokens(),
            result["records"][0]["mainline_tokens_before"],
        )

    def test_no_compression_under_threshold(self):
        self.settings.save(compress_percent=10)
        self._fill(4, text="短")
        adapter = ArchiveAdapter()
        self.assertFalse(self.compressor.should_compress(adapter))
        self.assertIsNone(self.compressor.maybe_compress(adapter))

    def test_fallback_summary_when_model_returns_non_json(self):
        self.memory.append_message("user", "以后回答尽量简短")
        self._fill(6)
        result = self.compressor.maybe_compress(FallbackAdapter(), force=True)

        self.assertIsNotNone(result)
        record = self.archive.get_record(result["archive_ids"][0])
        self.assertIsNotNone(record)
        self.assertTrue(record["levels"]["brief"])
        self.assertTrue(record["levels"]["overview"])
        self.assertTrue(record["levels"]["detail"])
        self.assertTrue(record["levels"]["raw"])
        # 没有可解析的 JSON 时，用规则从用户消息里提取行为调整
        self.assertTrue(
            any("简短" in item["text"] for item in self.persona.adjustments)
        )

    def test_search_returns_archived_levels(self):
        self._fill(6)
        result = self.compressor.maybe_compress(ArchiveAdapter(), force=True)
        self.assertIsNotNone(result)

        hits = self.archive.search("咖啡", level="overview")
        self.assertEqual(len(hits), 1)
        self.assertIn("咖啡", hits[0]["content"])
        raw_hits = self.archive.search("对话内容", level="raw")
        self.assertEqual(len(raw_hits), 1)
        self.assertIn("对话内容", raw_hits[0]["content"])


if __name__ == "__main__":
    unittest.main()
