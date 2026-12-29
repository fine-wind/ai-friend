# -*- coding: utf-8 -*-
"""会话层级：主会话恒为 1；历史按 2、3、4……越旧层级越大。

/new、distill、修改会话内容都会把全部历史会话下移一层（历史层级 +1）。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend


class SessionLevelTestCase(unittest.TestCase):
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

    def tearDown(self):
        self.friend.wait_for_branches(5)
        self.friend.close()
        self._tmp.cleanup()

    def _execute(self, name, arguments):
        return json.loads(self.friend.tools.execute(name, arguments))

    def test_initial_level_is_one_and_history_shifts(self):
        store = self.friend.conversation_store
        self.assertEqual(store.current_level(), 1)
        self.assertEqual(store.get_session_row("main")["level"], 1)

        self.friend.memory.append_message("user", "会被复制的历史")
        archive_id = store.archive_session("main")["id"]
        deleted_id = store.archive_session("main")["id"]
        store.soft_delete_session(deleted_id)
        self.assertEqual(store.get_session_row(archive_id)["level"], 2)

        result = store.advance_levels("test")
        self.assertEqual(
            result,
            {
                "level": 1,
                "history_level": 2,
                "shifted_sessions": 2,
                "reason": "test",
            },
        )
        self.assertEqual(store.get_session_row("main")["level"], 1)
        self.assertEqual(store.get_session_row(archive_id)["level"], 3)
        # 回收站里的会话也一起下移。
        self.assertEqual(
            store.summarize_session(deleted_id, include_deleted=True)["level"], 3
        )
        self.assertEqual(self.friend.memory.get_session()["level"], 1)

    def test_new_conversation_archives_current_and_creates_history_level_two(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "旧问题")
        self.friend.memory.append_message("ai", "旧回答")
        old_memory_id = self.friend.memory.get_session()["id"]
        # 先放一条更早的历史，验证它会下移一层。
        self.friend.memory.replace_history([])
        old_archive_id = store.archive_session(
            "main", messages=[{"role": "user", "content": "更早的历史"}]
        )["id"]
        self.friend.memory.append_message("user", "旧问题")
        self.friend.memory.append_message("ai", "旧回答")

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertEqual(result["archived_messages"], 2)
        self.assertEqual(result["history_level"], 2)
        self.assertEqual(result["level"], 1)
        archived_id = result["archived_session_id"]
        self.assertTrue(archived_id)
        self.assertEqual(
            result["session"]["session_id"], "main"
        )
        self.assertEqual(result["session"]["level"], 1)
        self.assertNotEqual(result["session"]["id"], old_memory_id)
        self.assertEqual(self.friend.memory.get_recent_history(0), [])
        # 旧主会话内容保存在新的历史第 2 层。
        record = self.friend.archive_store.read(archived_id)
        self.assertEqual(record["level"], 2)
        self.assertEqual(
            [item["content"] for item in record["messages"]],
            ["旧问题", "旧回答"],
        )
        # 更早的历史下移到第 3 层。
        self.assertEqual(store.get_session_row(old_archive_id)["level"], 3)
        # 仍然只有一条可聊天的 live 主会话。
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")], ["main"]
        )

        # 再 /new 一次：这个历史继续下移到 3，新的归档是 2。
        self.friend.memory.append_message("user", "第二段问题")
        second = self.friend.new_conversation()
        self.assertEqual(second["archived_messages"], 1)
        self.assertEqual(store.get_session_row(archived_id)["level"], 3)
        self.assertEqual(store.get_session_row(old_archive_id)["level"], 4)
        self.assertEqual(store.get_session_row(second["archived_session_id"])["level"], 2)
        self.assertEqual(store.get_session_row("main")["level"], 1)
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

    def test_distill_creates_history_level_two_and_keeps_main_at_one(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "历史消息")
        archive_id = store.archive_session("main")["id"]
        self.friend.memory.replace_history([])
        self.friend.memory.append_message("user", "当前A")
        self.friend.memory.append_message("ai", "当前B")
        main_memory_id = self.friend.memory.get_session()["id"]
        source_id = self.friend.memory.get_recent_history(0)[0]["id"]

        result = self._execute(
            "distill",
            {"keep_latest": 1, "instruction": "压缩总结", "content_count": 1},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["level"], 1)
        self.assertEqual(result["history_level"], 2)
        self.assertTrue(result["archived_session_id"])
        self.assertEqual(result["session"]["session_id"], "main")
        self.assertEqual(result["session"]["id"], main_memory_id)
        self.assertEqual(result["session"]["level"], 1)
        # 旧历史（2→3）与新归档（层级 2）
        self.assertEqual(store.get_session_row(archive_id)["level"], 3)
        self.assertEqual(
            store.get_session_row(result["archived_session_id"])["level"], 2
        )
        self.assertEqual(store.current_level(), 1)
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")], ["main"]
        )
        self.assertEqual(
            [entry["content"] for entry in self.friend.memory.get_recent_history(0)],
            ["压缩总结", "当前B"],
        )
        summary_entry = self.friend.memory.get_recent_history(0)[0]
        self.assertEqual(summary_entry["kind"], "distill_summary")
        self.assertEqual(
            summary_entry["distill"]["source_ids"], [source_id]
        )
        self.assertEqual(
            summary_entry["distill"]["archived_session_id"],
            result["archived_session_id"],
        )
        # 被压缩的前缀成为可搜索的历史会话。
        archived = self.friend.archive_store.read(result["archived_session_id"])
        self.assertEqual(
            [item["content"] for item in archived["messages"]], ["当前A"]
        )
        self.assertEqual(archived["level"], 2)

        # 提炼记录带对应的历史层级（2）。
        latest = self._execute("read_distill", {})
        self.assertEqual(latest["level"], 2)

        # 历史工具返回层级结构与当前层级（1）。
        listed = self._execute("list_history_sessions", {})
        self.assertEqual(listed["current_level"], 1)
        self.assertIn({"level": 1, "count": 1}, listed["level_summary"])
        self.assertIn({"level": 2, "count": 1}, listed["level_summary"])
        self.assertIn({"level": 3, "count": 1}, listed["level_summary"])
        self.assertEqual(
            self._execute("list_history_sessions", {"level": 1})["total"], 1
        )
        self.assertEqual(
            self._execute("list_history_sessions", {"level": 2})["total"], 1
        )
        self.assertEqual(
            self._execute("list_history_sessions", {"level": 3})["total"], 1
        )

        read = self._execute(
            "read_history_session", {"id": archive_id, "limit": 5}
        )
        self.assertEqual(read["session"]["level"], 3)

        found = self._execute(
            "search_conversation_history", {"query": "历史消息"}
        )
        self.assertEqual(found["current_level"], 1)
        self.assertTrue(found["matches"])
        self.assertTrue(all(match["level"] == 3 for match in found["matches"]))
        self.assertEqual(
            self._execute(
                "search_conversation_history", {"query": "历史消息", "level": 3}
            )["total"],
            1,
        )
        self.assertEqual(
            self._execute(
                "search_conversation_history", {"query": "历史消息", "level": 2}
            )["total"],
            0,
        )

        # search_memory 的对话命中同样带 level，并支持层级过滤。
        memory_hits = self._execute("search_memory", {"query": "历史消息"})
        chat_hits = [
            item for item in memory_hits["results"]
            if str(item.get("source", "")).startswith("chat:")
        ]
        self.assertTrue(chat_hits)
        self.assertTrue(all(item.get("level") == 3 for item in chat_hits))
        filtered = self._execute(
            "search_memory", {"query": "历史消息", "level": 2}
        )
        self.assertFalse(
            any(
                str(item.get("source", "")).startswith("chat:")
                for item in filtered["results"]
            )
        )

    def test_conversation_edit_shifts_history_but_keeps_main_level_one(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "原始问题")
        self.friend.memory.append_message("ai", "原始回答")
        archive_id = store.archive_session("main")["id"]
        history = self.friend.memory.get_recent_history(0)
        result = self.friend.update_conversation(
            [{"id": history[0]["id"], "content": "改过的问题"}],
            [],
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["level"], 1)
        self.assertEqual(result["history_level"], 2)
        self.assertEqual(result["shifted_sessions"], 1)
        self.assertEqual(self.friend.memory.get_session()["level"], 1)
        self.assertEqual(store.get_session_row(archive_id)["level"], 3)

        # 没有实际修改时不改层级。
        unchanged = self.friend.update_conversation([], [])
        self.assertNotIn("level", unchanged)
        self.assertEqual(store.get_session_row(archive_id)["level"], 3)

    def test_invalid_level_argument_is_rejected(self):
        from code.core.tools import ToolRegistry

        registry = ToolRegistry(self.friend.memory)
        result = json.loads(
            registry.execute("list_history_sessions", {"level": 0})
        )
        self.assertFalse(result["ok"])
        self.assertIn("level", result["error"])


if __name__ == "__main__":
    unittest.main()
