"""点击朋友名称开启新会话：备份 -> 总结 -> 记忆/小黑板 -> 重开。"""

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


class WrapupAdapter(LLMAdapter):
    """第一轮调用 save_memory / write_blackboard，第二轮返回总结。"""

    def __init__(self, friend):
        super().__init__("fake")
        self.friend = friend
        self.calls = 0
        self.tool_names = []
        self.backup_seen_before_summary = False

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        self.tool_names = [
            tool["function"]["name"]
            for tool in (tools or [])
        ]
        if self.calls == 1:
            archive_dir = self.friend.memory.main_path.parent / "archive"
            self.backup_seen_before_summary = any(archive_dir.glob("*.json"))
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "save_1",
                        "name": "save_memory",
                        "arguments": {"content": "用户喜欢蓝色"},
                    },
                    {
                        "id": "board_1",
                        "name": "write_blackboard",
                        "arguments": {
                            "content": "待办：买牛奶",
                            "mode": "append",
                        },
                    },
                ],
            }
            return
        yield {
            "type": "text",
            "text": "旧会话总结：用户喜欢蓝色，待办是买牛奶。",
        }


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
        self.adapter = WrapupAdapter(self.friend)
        self.friend.llm_adapter = self.adapter

    def tearDown(self):
        self.friend.wait_for_branches(5)
        self._tmp.cleanup()

    def test_new_conversation_backs_up_summarizes_and_remembers(self):
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertEqual(result["archived_messages"], 2)
        self.assertTrue(self.adapter.backup_seen_before_summary)
        self.assertEqual(
            set(self.adapter.tool_names),
            {
                "search_memory",
                "save_memory",
                "read_blackboard",
                "write_blackboard",
            },
        )

        backup_path = Path(result["backup"])
        self.assertTrue(backup_path.is_file())
        backup = json.loads(backup_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["content"] for item in backup["messages"]],
            ["我喜欢蓝色", "记下了，要买牛奶。"],
        )

        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

        self.assertEqual(result["summary"], "旧会话总结：用户喜欢蓝色，待办是买牛奶。")
        summary_path = Path(result["summary_file"])
        self.assertTrue(summary_path.is_file())
        summary_record = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary_record["提炼"], result["summary"])
        self.assertEqual(len(summary_record["原内容"]), 2)

        self.assertIn("用户喜欢蓝色", self.friend.memory.get_memories())
        self.assertEqual(result["saved_memories"], ["用户喜欢蓝色"])
        board = self.friend.blackboard.read()
        self.assertEqual(
            board["content"],
            "原有黑板内容\n待办：买牛奶",
        )
        self.assertEqual(board["updated_by"], "model")
        self.assertTrue(result["blackboard_updated"])

    def test_new_conversation_without_llm_still_backs_up_and_resets(self):
        self.friend.llm_adapter = None
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertIn("未总结旧会话", result["summary_error"])
        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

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
