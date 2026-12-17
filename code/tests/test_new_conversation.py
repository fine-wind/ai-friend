"""点击朋友名称开启新会话：备份 -> 总结 -> 记忆/小黑板 -> 重开。"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.models.llm_adapter import LLMAdapter


class WrapupAdapter(LLMAdapter):
    """第一轮先给总结并调用工具，第二轮只做简短确认。"""

    def __init__(self, friend):
        super().__init__("fake")
        self.friend = friend
        self.calls = 0
        self.tool_names = []
        self.first_messages = []
        self.backup_seen_before_summary = False

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            self.first_messages = [
                dict(item) for item in messages
            ]
        self.tool_names = [
            tool["function"]["name"]
            for tool in (tools or [])
        ]
        if self.calls == 1:
            archive_dir = self.friend.memory.main_path.parent / "archive"
            self.backup_seen_before_summary = any(archive_dir.glob("*.json"))
            yield {
                "type": "text",
                "text": "旧会话总结：用户喜欢蓝色，待办是买牛奶。",
            }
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
            "text": "已完成。",
        }


class BlockingWrapupAdapter(LLMAdapter):
    """卡住后台总结，用来验证新会话不会等待总结结束。"""

    def __init__(self):
        super().__init__("fake")
        self.started = threading.Event()
        self.release = threading.Event()

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.started.set()
        self.release.wait(timeout=5)
        yield {"type": "text", "text": "阻塞后的总结"}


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
        self.assertTrue(result["summary_pending"])
        self.assertEqual(result["summary"], "")
        backup_path = Path(result["backup"])
        self.assertTrue(backup_path.is_file())
        self.assertNotEqual(
            self.friend.memory.get_session()["id"],
            old_session,
        )
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

        self.assertTrue(self.friend.wait_for_wrapups(5))
        final = self.friend.get_last_wrapup_result()
        self.assertIsNotNone(final)
        self.assertTrue(final["ok"], final)
        self.assertTrue(self.adapter.backup_seen_before_summary)
        self.assertEqual(
            self.adapter.tool_names,
            [
                tool["function"]["name"]
                for tool in self.friend.tools.definitions(mainline=True)
            ],
        )
        messages = self.adapter.first_messages
        prefix = self.friend.build_prefix_messages()
        self.assertEqual(messages[:len(prefix)], prefix)
        self.assertEqual(messages[len(prefix)]["content"], "我喜欢蓝色")
        self.assertEqual(messages[len(prefix) + 1]["content"], "记下了，要买牛奶。")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("收尾整理", messages[-1]["content"])
        self.assertIn("上面的本次会话", messages[-1]["content"])
        self.assertNotIn("我喜欢蓝色", messages[-1]["content"])

        backup = json.loads(backup_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["content"] for item in backup["messages"]],
            ["我喜欢蓝色", "记下了，要买牛奶。"],
        )

        self.assertEqual(final["summary"], "旧会话总结：用户喜欢蓝色，待办是买牛奶。")
        summary_path = Path(final["summary_file"])
        self.assertTrue(summary_path.is_file())
        summary_record = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary_record["提炼"], final["summary"])
        self.assertEqual(len(summary_record["原内容"]), 2)

        self.assertIn("用户喜欢蓝色", self.friend.memory.get_memories())
        self.assertEqual(final["saved_memories"], ["用户喜欢蓝色"])
        board = self.friend.blackboard.read()
        self.assertEqual(
            board["content"],
            "原有黑板内容\n待办：买牛奶",
        )
        self.assertEqual(board["updated_by"], "model")
        self.assertTrue(final["blackboard_updated"])

    def test_new_session_starts_before_background_summary_finishes(self):
        adapter = BlockingWrapupAdapter()
        self.friend.llm_adapter = adapter
        old_session = self.friend.memory.get_session()["id"]

        try:
            result = self.friend.new_conversation()

            self.assertTrue(result["summary_pending"])
            self.assertTrue(adapter.started.wait(3))
            self.assertNotEqual(
                self.friend.memory.get_session()["id"],
                old_session,
            )
            self.assertEqual(self.friend.memory.get_recent_history(0), [])
            self.assertTrue(Path(result["backup"]).is_file())
            self.assertIsNone(self.friend.get_last_wrapup_result())
        finally:
            adapter.release.set()

        self.assertTrue(self.friend.wait_for_wrapups(5))
        final = self.friend.get_last_wrapup_result()
        self.assertIsNotNone(final)
        self.assertTrue(final["ok"], final)
        self.assertEqual(final["summary"], "阻塞后的总结")

    def test_new_conversation_without_llm_still_backs_up_and_resets(self):
        self.friend.llm_adapter = None
        old_session = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertFalse(result["summary_pending"])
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
