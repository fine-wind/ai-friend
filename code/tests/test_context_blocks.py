"""上下文拼装测试。

发给模型的消息列表按「系统提示词 + 本次会话」拼：

    [
        {"role": "system", "content": 系统提示词 + 背景数据说明},
        ...本次会话
    ]

只有一条 system；长期记忆不自动注入 messages，需要时由模型调用
search_memory 检索。前缀在没有改系统提示词时必须逐字节稳定。工具定义
不写进 messages，通过请求的 tools 参数单独发送。知识库检索结果附在会话
最后一条用户消息后面。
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
        self.tools_calls = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls.append([dict(item) for item in messages])
        self.tools_calls.append(tools)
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

    def test_prefix_is_system_only_and_excludes_memory(self):
        self.friend.update_profile("小虾", "你是小虾。")
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        prefix = self.friend.build_prefix_messages()
        self.assertEqual([item["role"] for item in prefix], ["system"])

        system = prefix[0]["content"]
        self.assertIn("你是小虾", system)
        self.assertNotIn("## 工具", system)
        self.assertNotIn("<context>", system)
        self.assertNotIn("用户喜欢咖啡", system)

        # 会话变化不影响前缀
        self.friend.memory.append_message("user", "你好")
        self.friend.memory.append_message("ai", "你好呀")
        self.assertEqual(self.friend.build_prefix_messages(), prefix)

        # 换一轮对话后仍然一致
        list(self.friend.stream_message("再聊一句"))
        self.assertEqual(self.friend.build_prefix_messages(), prefix)

    def test_messages_are_prefix_then_session(self):
        self.friend.update_profile("小虾", "你是小虾。")
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        list(self.friend.stream_message("你好"))

        messages = self.adapter.calls[0]
        self.assertEqual(
            [item["role"] for item in messages],
            ["system", "user"],
        )
        self.assertIn("你是小虾", messages[0]["content"])
        self.assertEqual(messages[1]["content"], "你好")
        joined = "\n".join(str(item.get("content") or "") for item in messages)
        self.assertNotIn("用户喜欢咖啡", joined)
        self.assertNotIn("<context>", joined)

        # 第二轮：前缀不变，本次会话多出上一轮
        list(self.friend.stream_message("再说一句"))
        second = self.adapter.calls[1]
        self.assertEqual(second[:1], messages[:1])
        self.assertEqual(
            [item["role"] for item in second[1:]],
            ["user", "assistant", "user"],
        )

    def test_tools_are_sent_via_api_not_messages(self):
        self.friend.update_profile("小虾", "你是小虾。")
        list(self.friend.stream_message("你好"))

        system = self.adapter.calls[0][0]["content"]
        self.assertNotIn("## 工具", system)
        tools = self.adapter.tools_calls[0]
        self.assertTrue(tools)
        names = [tool["function"]["name"] for tool in tools]
        self.assertIn("get_current_time", names)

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

    def test_prefix_never_includes_context_message(self):
        self.assertEqual(self.friend._memory_block(), "")
        prefix = self.friend.build_prefix_messages()
        self.assertEqual(len(prefix), 1)
        self.assertEqual(prefix[0]["role"], "system")
        self.assertNotIn("<context>", prefix[0]["content"])

    def test_branch_system_prompt_excludes_memory(self):
        self.friend.update_profile("小虾", "你是小虾。")
        self.friend.memory.add_memories(["用户喜欢咖啡"])

        prompt = self.friend._branch_system_prompt()
        self.assertIn("你是小虾", prompt)
        self.assertNotIn("用户喜欢咖啡", prompt)
        self.assertNotIn("## 记忆（记录的事项）", prompt)

    def test_session_is_persisted(self):
        self.friend.memory.append_message("user", "你好")
        session_id = self.friend.memory.get_session()["id"]

        reloaded = self._new_friend()
        self.assertEqual(reloaded.memory.get_session()["id"], session_id)
        self.assertEqual(
            [item["content"] for item in reloaded.memory.get_recent_history(10)],
            ["你好"],
        )

    def test_single_main_session_does_not_create_new_conversations(self):
        self.friend.memory.append_message("user", "你好")
        reloaded = self._new_friend()
        self.assertEqual(reloaded.memory.get_session()["session_id"], "main")
        self.assertEqual(
            [item["content"] for item in reloaded.memory.get_recent_history(10)],
            ["你好"],
        )
        self.assertEqual(
            [item["id"] for item in reloaded.conversation_store.list_sessions(kind="live")],
            ["main"],
        )
        # /new 也是复用同一条 main 行：旧内容归档为历史会话，live 仍然只有 main。
        reloaded.new_conversation()
        self.assertEqual(reloaded.memory.get_recent_history(10), [])
        self.assertEqual(
            [item["id"] for item in reloaded.conversation_store.list_sessions(kind="live")],
            ["main"],
        )
        archived = reloaded.conversation_store.list_sessions(kind="archive")
        self.assertEqual(len(archived), 1)
        self.assertTrue(archived[0]["archived"])
        self.assertNotEqual(archived[0]["id"], "main")


if __name__ == "__main__":
    unittest.main()
