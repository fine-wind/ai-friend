"""上下文拼装测试。

发给模型的消息列表按「系统提示词 + 工具 + 人格 + 记忆 + 本次会话」拼：

    [
        {"role": "system", "content": 系统提示词 + 工具 + <context> 说明},
        {"role": "user",   "content": "<context> 人格 + 记忆 </context>"},
        ...本次会话
    ]

只有一条 system；人格/记忆放在 `<context>` 里作为背景资料。前缀在没有压缩、
没有改人格 / 记忆 / 工具时必须逐字节稳定。知识库检索结果附在会话最后一条用户
消息后面。
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.models.llm_adapter import LLMAdapter


class RecordingAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("fake")
        self.calls = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls.append([dict(item) for item in messages])
        yield {"type": "text", "text": "好的"}


class ContextBlocksTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.friend = self._new_friend()
        self.adapter = RecordingAdapter()
        self.friend.llm_adapter = self.adapter

    def tearDown(self):
        self.friend.wait_for_branches(5)
        self._tmp.cleanup()

    def _new_friend(self):
        return AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )

    def test_prefix_is_one_system_plus_context(self):
        self.friend.update_profile("小虾", "你是小虾。")
        self.friend.persona.add_adjustments(["回答尽量简短"])
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        prefix = self.friend.build_prefix_messages()
        self.assertEqual([item["role"] for item in prefix], ["system", "user"])

        system = prefix[0]["content"]
        self.assertIn("你是小虾", system)
        self.assertIn("## 工具", system)
        self.assertIn("<context>", system)

        context = prefix[1]["content"]
        self.assertTrue(context.startswith("<context>"))
        self.assertTrue(context.endswith("</context>"))
        self.assertIn("## 人格（内在感觉）", context)
        self.assertIn("回答尽量简短", context)
        self.assertIn("## 记忆（记录的事项）", context)
        self.assertIn("用户喜欢咖啡", context)

        # 会话变化不影响前缀
        self.friend.memory.append_message("user", "你好")
        self.friend.memory.append_message("ai", "你好呀")
        self.assertEqual(self.friend.build_prefix_messages(), prefix)

        # 换一轮对话后仍然一致
        list(self.friend.stream_message("再聊一句"))
        self.assertEqual(self.friend.build_prefix_messages(), prefix)

    def test_messages_are_prefix_then_session(self):
        self.friend.update_profile("小虾", "你是小虾。")
        self.friend.persona.add_adjustments(["回答尽量简短"])
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        list(self.friend.stream_message("你好"))

        messages = self.adapter.calls[0]
        self.assertEqual(
            [item["role"] for item in messages],
            ["system", "user", "user"],
        )
        self.assertIn("你是小虾", messages[0]["content"])
        self.assertTrue(messages[1]["content"].startswith("<context>"))
        self.assertEqual(messages[2]["content"], "你好")

        # 第二轮：前缀不变，本次会话多出上一轮
        list(self.friend.stream_message("再说一句"))
        second = self.adapter.calls[1]
        self.assertEqual(second[:2], messages[:2])
        self.assertEqual(
            [item["role"] for item in second[2:]],
            ["user", "assistant", "user"],
        )

    def test_rag_goes_into_last_user_message_not_prefix(self):
        self.friend.update_profile("小虾", "你是小虾。")
        before = self.friend.build_prefix_messages()
        self.friend.memory.append_message("user", "苹果是什么颜色？")

        messages = self.friend._build_messages([
            {"source": "fruit.md", "score": 0.9, "text": "苹果是一种红色的水果。"}
        ])

        self.assertEqual(messages[:len(before)], before)
        for item in before:
            self.assertNotIn("苹果是一种红色的水果", item["content"])
        self.assertIn("知识库检索结果", messages[-1]["content"])
        self.assertIn("苹果是一种红色的水果", messages[-1]["content"])

    def test_memory_block_excludes_mood(self):
        self.friend.memory.update_context(mood="happy")
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        block = self.friend._memory_block()
        self.assertIn("用户喜欢咖啡", block)
        self.assertNotIn("happy", block)
        self.assertNotIn("情绪", block)

    def test_context_message_omitted_when_nothing_recorded(self):
        self.assertEqual(self.friend._persona_block(), "")
        self.assertEqual(self.friend._memory_block(), "")
        prefix = self.friend.build_prefix_messages()
        self.assertEqual(len(prefix), 1)
        self.assertEqual(prefix[0]["role"], "system")
        self.assertNotIn("## 人格", prefix[0]["content"])

    def test_session_is_persisted(self):
        self.friend.memory.append_message("user", "你好")
        session_id = self.friend.memory.get_session()["id"]

        reloaded = self._new_friend()
        self.assertEqual(reloaded.memory.get_session()["id"], session_id)
        self.assertEqual(
            [item["content"] for item in reloaded.memory.get_recent_history(10)],
            ["你好"],
        )

    def test_new_conversation_changes_session(self):
        self.friend.memory.append_message("user", "你好")
        before = self.friend.memory.get_session()["id"]

        self.friend.new_conversation()

        self.assertNotEqual(self.friend.memory.get_session()["id"], before)
        self.assertEqual(self.friend.memory.get_recent_history(10), [])


if __name__ == "__main__":
    unittest.main()
