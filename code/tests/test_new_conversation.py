"""开启新会话：备份旧会话 -> 立即重开，不自动总结、不主动发消息。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.models.llm_adapter import LLMAdapter


class CountingAdapter(LLMAdapter):
    """记录是否被调用；新会话流程不应调用它做自动总结或自动回复。"""

    def __init__(self):
        super().__init__("fake")
        self.calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        self.calls += 1
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        yield {"type": "text", "text": "不应该被调用"}


class NewConversationTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.friend = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        self.friend.blackboard.save("原有黑板内容", updated_by="user")
        self.friend.memory.append_message("user", "我喜欢蓝色")
        self.friend.memory.append_message("ai", "记下了，要买牛奶。")
        self.adapter = CountingAdapter()
        self.friend.llm_adapter = self.adapter

    def tearDown(self):
        self.friend.wait_for_branches(5)
        self._tmp.cleanup()

    def test_new_conversation_backs_up_and_resets_without_auto_summary(self):
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertEqual(result["archived_messages"], 2)
        backup_path = Path(result["backup"])
        self.assertTrue(backup_path.is_file())
        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

        backup = json.loads(backup_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["content"] for item in backup["messages"]],
            ["我喜欢蓝色", "记下了，要买牛奶。"],
        )

        # 删除自动总结：不开后台线程、不调用模型、不写 distill / 记忆 / 小黑板。
        self.assertTrue(self.friend.wait_for_branches(0.2))
        self.assertEqual(self.adapter.calls, 0)
        for key in (
            "summary_pending",
            "summary",
            "summary_time",
            "summary_file",
            "summary_error",
            "saved_memories",
            "blackboard_updated",
            "wrapup_tool_calls",
        ):
            self.assertNotIn(key, result)
        self.assertFalse((self.tmp / "distill").exists())
        self.assertEqual(self.friend.memory.get_memories(), [])
        self.assertEqual(
            self.friend.blackboard.read()["content"],
            "原有黑板内容",
        )

        # 旧会话仍可在归档和模型工具里读取。
        sessions = self.friend.archive_store.list_sessions()
        self.assertEqual(len(sessions), 1)
        record = self.friend.archive_store.read(sessions[0]["id"])
        self.assertEqual(
            [item["content"] for item in record["messages"]],
            ["我喜欢蓝色", "记下了，要买牛奶。"],
        )

    def test_new_conversation_without_llm_still_backs_up_and_resets(self):
        self.friend.llm_adapter = None
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertNotIn("summary_error", result)
        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

    def test_new_conversation_with_no_history_creates_no_archive(self):
        # 先开一次会把 setUp 里的消息归档；第二次在新会话为空时什么都不备份。
        self.friend.new_conversation()
        archive_count = len(list((self.tmp / "archive").glob("*.json")))
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertEqual(result["archived_messages"], 0)
        self.assertIsNone(result["backup"])
        self.assertEqual(
            len(list((self.tmp / "archive").glob("*.json"))),
            archive_count,
        )
        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.adapter.calls, 0)

    def test_backup_failure_keeps_old_session(self):
        old_session = self.friend.memory.get_session()["id"]

        with patch.object(
            self.friend.memory,
            "archive_main_history",
            return_value=None,
        ):
            with self.assertRaises(RuntimeError):
                self.friend.new_conversation()

        self.assertEqual(self.adapter.calls, 0)
        self.assertEqual(self.friend.memory.get_session()["id"], old_session)
        self.assertEqual(
            [entry["content"] for entry in self.friend.memory.get_recent_history(0)],
            ["我喜欢蓝色", "记下了，要买牛奶。"],
        )


if __name__ == "__main__":
    unittest.main()
