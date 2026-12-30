# -*- coding: utf-8 -*-
"""会话模型（level 已移除）：主会话唯一且用 id=='main' 区分，历史会话用 kind=='archive'。

/new、distill 都会把一段消息归档成历史会话；历史按时间从新到旧排序；
list_history_sessions、search_conversation_history、search_memory、read_distill
等工具不再有 level 参数，也不再返回层级信息。
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend


class SessionModelTestCase(unittest.TestCase):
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

    def test_main_session_is_unique_and_live(self):
        store = self.friend.conversation_store
        row = store.get_session_row("main")
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "live")
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")], ["main"]
        )
        self.assertEqual(self.friend.memory.get_session()["session_id"], "main")

    def test_new_conversation_archives_current_and_resets_main(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "旧问题")
        self.friend.memory.append_message("ai", "旧回答")
        old_memory_id = self.friend.memory.get_session()["id"]

        result = self.friend.new_conversation()

        self.assertTrue(result["success"])
        self.assertEqual(result["archived_messages"], 2)
        self.assertNotIn("level", result)
        self.assertNotIn("history_level", result)
        archived_id = result["archived_session_id"]
        self.assertTrue(archived_id)
        self.assertEqual(result["session"]["session_id"], "main")
        self.assertNotEqual(result["session"]["id"], old_memory_id)
        self.assertEqual(self.friend.memory.get_recent_history(0), [])
        # 旧主会话内容保存在 kind=archive 的历史会话里。
        record = self.friend.archive_store.read(archived_id)
        self.assertEqual(record["kind"], "archive")
        self.assertTrue(record["archived"])
        self.assertEqual(
            [item["content"] for item in record["messages"]],
            ["旧问题", "旧回答"],
        )
        # 仍然只有一条可聊天的 live 主会话。
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")], ["main"]
        )

        # 再 /new 一次：两条归档并存，都是 kind=archive，不做任何层级下移。
        self.friend.memory.append_message("user", "第二段问题")
        second = self.friend.new_conversation()
        self.assertEqual(second["archived_messages"], 1)
        self.assertEqual(
            store.get_session_row(archived_id)["kind"], "archive"
        )
        self.assertEqual(
            store.get_session_row(second["archived_session_id"])["kind"], "archive"
        )
        self.assertEqual(store.get_session_row("main")["kind"], "live")
        self.assertEqual(self.friend.memory.get_recent_history(0), [])

    def test_history_is_sorted_newest_first(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "第一段")
        first_id = store.archive_session("main")["id"]
        time.sleep(0.01)
        self.friend.memory.replace_history([])
        self.friend.memory.append_message("user", "第二段")
        second_id = store.archive_session("main")["id"]

        listed = self._execute("list_history_sessions", {})
        self.assertTrue(listed["ok"])
        ids = [item["id"] for item in listed["sessions"]]
        # 主会话与历史一起列出，按最近活动时间从新到旧。
        self.assertIn("main", ids)
        self.assertEqual(ids.index(second_id), 0)
        self.assertLess(ids.index(second_id), ids.index(first_id))
        self.assertNotIn("current_level", listed)
        self.assertNotIn("level_summary", listed)

    def test_distill_archives_prefix_without_levels(self):
        store = self.friend.conversation_store
        self.friend.memory.append_message("user", "更早的历史")
        old_archive_id = store.archive_session("main")["id"]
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
        self.assertNotIn("level", result)
        self.assertNotIn("history_level", result)
        self.assertTrue(result["archived_session_id"])
        self.assertEqual(result["session"]["session_id"], "main")
        self.assertEqual(result["session"]["id"], main_memory_id)
        # 旧归档不受影响，仍是 archive；新归档也是 archive。
        self.assertEqual(store.get_session_row(old_archive_id)["kind"], "archive")
        self.assertEqual(
            store.get_session_row(result["archived_session_id"])["kind"], "archive"
        )
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")], ["main"]
        )
        self.assertEqual(
            [entry["content"] for entry in self.friend.memory.get_recent_history(0)],
            ["压缩总结", "当前B"],
        )
        summary_entry = self.friend.memory.get_recent_history(0)[0]
        self.assertEqual(summary_entry["kind"], "distill_summary")
        self.assertEqual(summary_entry["distill"]["source_ids"], [source_id])
        self.assertEqual(
            summary_entry["distill"]["archived_session_id"],
            result["archived_session_id"],
        )
        # 被压缩的前缀成为可搜索的历史会话。
        archived = self.friend.archive_store.read(result["archived_session_id"])
        self.assertEqual(
            [item["content"] for item in archived["messages"]], ["当前A"]
        )
        self.assertEqual(archived["kind"], "archive")

        # 提炼记录不再有层级字段。
        latest = self._execute("read_distill", {})
        self.assertTrue(latest["ok"])
        self.assertNotIn("level", latest)

        # 历史搜索工具不再有 level 参数，也不再返回层级。
        found = self._execute(
            "search_conversation_history", {"query": "更早的历史"}
        )
        self.assertTrue(found["ok"])
        self.assertNotIn("current_level", found)
        self.assertTrue(found["matches"])
        self.assertTrue(
            all("level" not in match for match in found["matches"])
        )

        # search_memory 的对话命中同样不带 level。
        memory_hits = self._execute("search_memory", {"query": "更早的历史"})
        chat_hits = [
            item for item in memory_hits["results"]
            if str(item.get("source", "")).startswith("chat:")
        ]
        self.assertTrue(chat_hits)
        self.assertTrue(all("level" not in item for item in chat_hits))

    def test_conversation_edit_returns_counts_without_levels(self):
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
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["count"], 2)
        self.assertNotIn("level", result)
        self.assertNotIn("history_level", result)
        self.assertNotIn("shifted_sessions", result)
        # 编辑主线消息不影响已归档的历史。
        self.assertEqual(store.get_session_row(archive_id)["kind"], "archive")

        # 没有实际修改时同样只返回计数。
        unchanged = self.friend.update_conversation([], [])
        self.assertEqual(unchanged["updated"], 0)
        self.assertEqual(unchanged["deleted"], 0)
        self.assertNotIn("level", unchanged)

    def test_legacy_level_argument_is_ignored_not_rejected(self):
        # level 参数已废弃：传入也不会报错，只是被忽略。
        result = self._execute("list_history_sessions", {"level": 2})
        self.assertTrue(result["ok"])
        found = self._execute(
            "search_conversation_history", {"query": "不存在的内容xyz", "level": 3}
        )
        self.assertTrue(found["ok"])
        self.assertEqual(found["total"], 0)


if __name__ == "__main__":
    unittest.main()