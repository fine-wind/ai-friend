"""会话/历史归档（SQLite）：摘要、读取、转录、搜索、逻辑删除与继续对话。"""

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
from code.core.storage import write_json


class HistoryArchiveTestCase(unittest.TestCase):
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

    def _archive(self, user_text, ai_text, **extra_first):
        self.friend.memory.append_message("user", user_text, **extra_first)
        self.friend.memory.append_message("ai", ai_text)
        summary = self.friend.conversation_store.archive_session("main")
        self.friend.memory.replace_history([])
        return {"backup": summary["id"], "session": summary}

    def test_archive_is_stored_in_sqlite_and_listed_newest_first(self):
        first = self._archive("第一段历史", "第一段回答")
        self.assertTrue(first["backup"])
        self.assertTrue(first["backup"].startswith("main-"))
        self.assertTrue(self.friend.db_path.exists())
        self.assertFalse((self.tmp / "archive").exists())

        second = self._archive("第二段历史", "第二段回答")
        self.assertNotEqual(second["backup"], first["backup"])

        sessions = self.friend.archive_store.list_sessions()
        self.assertEqual(len(sessions), 2)
        self.assertEqual(
            [item["title"] for item in sessions],
            ["第二段历史", "第一段历史"],
        )
        self.assertEqual(sessions[0]["message_count"], 2)
        self.assertEqual(sessions[0]["archived"], True)

        record = self.friend.archive_store.read(sessions[1]["id"])
        self.assertEqual(
            [item["content"] for item in record["messages"]],
            ["第一段历史", "第一段回答"],
        )
        self.assertEqual(record["title"], "第一段历史")

        # include_hidden=false 过滤后台事件；read_transcript 则忽略隐藏的内部结果。
        self.friend.memory.append_message(
            "user", "第三段历史", hidden=True, kind="branch_result"
        )
        self.friend.memory.append_message("ai", "第三段回答")
        self.friend.conversation_store.archive_session("main")
        self.friend.memory.replace_history([])
        visible_only = self.friend.archive_store.list_sessions()[0]
        record = self.friend.archive_store.read(
            visible_only["id"], include_hidden=False
        )
        self.assertEqual(
            [item["content"] for item in record["messages"]],
            ["第三段回答"],
        )

        # 左侧「全部会话」不再区分 live / archive：当前空白主会话也在列表里。
        all_sessions = self.friend.archive_store.list_all_sessions()
        self.assertEqual(len(all_sessions), 4)
        self.assertTrue(any(item["id"] == "main" for item in all_sessions))
        self.assertEqual(
            sum(1 for item in all_sessions if item["archived"]), 3
        )

    def test_title_skips_new_session_auto_prompt(self):
        self.friend.memory.append_message(
            "user", "查一下最近事项，看看哪些值得关注、需要准备、需要进行的事情。"
        )
        self.friend.memory.append_message("ai", "好的，我来看看。")
        self.friend.memory.append_message("user", "帮我记住域名到期时间")
        self.friend.memory.append_message("ai", "已经记下。")
        self.friend.conversation_store.archive_session("main")
        self.friend.memory.replace_history([])

        session = self.friend.archive_store.list_sessions()[0]
        self.assertEqual(session["title"], "帮我记住域名到期时间")

    def test_read_transcript_excludes_steps_and_paginates(self):
        self.friend.memory.append_message(
            "user",
            "第一问",
            turn_id="t1",
        )
        self.friend.memory.append_message(
            "ai",
            "第一答",
            steps=[
                {"type": "thinking", "text": "内部思考"},
                {"type": "message", "text": "第一答"},
                {"type": "tool_call", "id": "c1", "name": "wait", "arguments": {}},
                {"type": "tool_result", "id": "c1", "name": "wait", "result": "{}"},
            ],
            reasoning="内部推理",
        )
        self.friend.memory.append_message("user", "第二问")
        self.friend.memory.append_message("ai", "第二答")
        self.friend.conversation_store.archive_session("main")
        self.friend.memory.replace_history([])

        session_id = self.friend.archive_store.list_sessions()[0]["id"]
        first_page = self.friend.archive_store.read_transcript(
            session_id, offset=0, limit=2
        )
        self.assertTrue(first_page["ok"])
        self.assertEqual(first_page["total"], 4)
        self.assertEqual(first_page["returned"], 2)
        self.assertTrue(first_page["has_more"])
        self.assertEqual(
            [item["content"] for item in first_page["messages"]],
            ["第一问", "第一答"],
        )
        self.assertEqual(
            [item["role"] for item in first_page["messages"]],
            ["user", "ai"],
        )
        # 转录里不包含 steps / reasoning 或工具过程。
        serialized = json.dumps(first_page, ensure_ascii=False)
        self.assertNotIn("内部思考", serialized)
        self.assertNotIn("内部推理", serialized)
        self.assertNotIn("wait", serialized)

        second_page = self.friend.archive_store.read_transcript(
            session_id, offset=2, limit=2
        )
        self.assertEqual(
            [item["content"] for item in second_page["messages"]],
            ["第二问", "第二答"],
        )
        self.assertFalse(second_page["has_more"])
        self.assertEqual(second_page["messages"][0]["index"], 3)

    def test_history_tools_are_registered_and_readable(self):
        mainline_names = [
            tool["function"]["name"]
            for tool in self.friend.tools.definitions(mainline=True)
        ]
        branch_names = [
            tool["function"]["name"]
            for tool in self.friend.tools.definitions()
        ]
        for name in (
            "list_history_sessions",
            "read_history_session",
            "search_conversation_history",
        ):
            self.assertIn(name, mainline_names)
            self.assertIn(name, branch_names)
        # 日历 / 定时任务工具不再提供修改能力。
        for removed in (
            "update_calendar_event",
            "update_scheduled_task",
        ):
            self.assertNotIn(removed, mainline_names)

        self._archive("工具里可见的历史", "工具里可见的回答")
        listed = json.loads(
            self.friend.tools.execute("list_history_sessions", {})
        )
        self.assertTrue(listed["ok"])
        # 当前空白主会话 + 一条归档会话都算会话，不再只列归档。
        self.assertEqual(listed["total"], 2)
        archived = next(item for item in listed["sessions"] if item["archived"])
        self.assertEqual(archived["title"], "工具里可见的历史")
        session_id = archived["id"]

        read = json.loads(
            self.friend.tools.execute(
                "read_history_session", {"id": session_id, "limit": 1}
            )
        )
        self.assertTrue(read["ok"])
        self.assertEqual(read["total"], 2)
        self.assertTrue(read["has_more"])
        self.assertEqual(read["messages"][0]["content"], "工具里可见的历史")

        rest = json.loads(
            self.friend.tools.execute(
                "read_history_session",
                {"id": session_id, "offset": 1, "limit": 1},
            )
        )
        self.assertEqual(rest["messages"][0]["content"], "工具里可见的回答")

        # 当前会话也能通过统一接口读取（不区分是否归档）。
        current_read = json.loads(
            self.friend.tools.execute(
                "read_history_session", {"id": "main", "limit": 10}
            )
        )
        self.assertTrue(current_read["ok"])
        self.assertEqual(current_read["total"], 0)

        missing = json.loads(
            self.friend.tools.execute("read_history_session", {"id": "main-nope"})
        )
        self.assertFalse(missing["ok"])
        self.assertIn("找不到历史会话", missing["error"])
        missing_id = json.loads(
            self.friend.tools.execute("read_history_session", {})
        )
        self.assertFalse(missing_id["ok"])
        self.assertIn("id 不能为空", missing_id["error"])
        traversal = json.loads(
            self.friend.tools.execute(
                "read_history_session", {"id": "../main"}
            )
        )
        self.assertFalse(traversal["ok"])
        self.assertIn("无效的历史会话 id", traversal["error"])

    def test_search_tools_use_sqlite_across_sessions(self):
        self._archive("苹果派的做法", "先准备苹果和面粉")
        self.friend.memory.append_message("user", "主会话也提到苹果")
        self._archive("无关的话题", "没有水果")
        self.friend.memory.append_message("user", "当前会话又提到苹果")

        # list_history_sessions(query=...) 返回命中的会话摘要。
        found = json.loads(self.friend.tools.execute(
            "list_history_sessions", {"query": "苹果"}
        ))
        self.assertTrue(found["ok"])
        self.assertEqual(found["total"], 3)
        self.assertTrue(all(item["match_count"] >= 1 for item in found["sessions"]))
        titles = {item["title"] for item in found["sessions"]}
        self.assertIn("苹果派的做法", titles)
        # 每条会话的对话记录都在 SQLite 里被搜索到（包括当前未归档的会话）。
        self.assertTrue(any(not item["archived"] for item in found["sessions"]))

        # search_conversation_history 返回逐条消息，并支持分页。
        messages = json.loads(self.friend.tools.execute(
            "search_conversation_history", {"query": "苹果", "limit": 2}
        ))
        self.assertTrue(messages["ok"])
        self.assertGreaterEqual(messages["total"], 3)
        self.assertEqual(messages["returned"], 2)
        self.assertTrue(messages["has_more"])
        self.assertTrue(all("苹果" in item["content"] for item in messages["matches"]))
        rest = json.loads(self.friend.tools.execute(
            "search_conversation_history",
            {"query": "苹果", "limit": 10, "offset": 2},
        ))
        self.assertGreaterEqual(rest["returned"], 1)

        # search_memory 同时搜索记忆和「全部会话」里的对话记录，不再只搜当前会话。
        self.friend.memory.add_memory("用户喜欢苹果", date="2026-12-15")
        result = json.loads(self.friend.tools.execute(
            "search_memory", {"query": "苹果", "limit": 10}
        ))
        self.assertTrue(result["ok"])
        self.assertTrue(any(item["source"] == "memory" for item in result["results"]))
        chat_results = [item for item in result["results"] if item["source"].startswith("chat:")]
        self.assertGreaterEqual(len(chat_results), 2)
        self.assertTrue(any(item.get("archived") for item in chat_results))

    def test_reads_legacy_archives_without_archived_at_metadata(self):
        archive_dir = self.tmp / "archive"
        archive_dir.mkdir(exist_ok=True)
        write_json(
            archive_dir / "main-20250102-030405.json",
            {
                "version": "1.0",
                "messages": [
                    {"role": "user", "content": "旧版归档的问题"},
                    {"role": "ai", "content": "旧版归档的回答", "steps": []},
                ],
            },
        )
        sessions = self.friend.archive_store.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["title"], "旧版归档的问题")
        self.assertEqual(sessions[0]["archived_at"], "2025-01-02T03:04:05")
        self.assertEqual(
            [item["content"] for item in self.friend.archive_store.read(
                sessions[0]["id"]
            )["messages"]],
            ["旧版归档的问题", "旧版归档的回答"],
        )
        # 旧文件已迁移并改名，不会重复导入。
        self.assertFalse((archive_dir / "main-20250102-030405.json").exists())
        self.assertTrue((archive_dir / "main-20250102-030405.json.migrated").exists())

    def test_delete_session_is_logical_and_can_be_purged(self):
        self._archive("待删除的历史", "待删除的回答")
        self._archive("保留的历史", "保留的回答")
        sessions = self.friend.archive_store.list_sessions()
        target = next(item for item in sessions if item["title"] == "待删除的历史")
        keep = next(item for item in sessions if item["title"] == "保留的历史")
        self.friend.memory.append_message("user", "当前会话不受影响")

        deleted = self.friend.archive_store.delete_session(target["id"])

        self.assertEqual(deleted["id"], target["id"])
        self.assertTrue(deleted["deleted_at"])
        remaining = self.friend.archive_store.list_sessions()
        self.assertEqual([item["id"] for item in remaining], [keep["id"]])
        self.assertEqual(
            [item["content"] for item in self.friend.memory.get_recent_history(0)],
            ["当前会话不受影响"],
        )
        # 逻辑删除后，默认列表 / 读取 / 模型搜索都看不到它。
        with self.assertRaises(ValueError):
            self.friend.archive_store.read(target["id"])
        self.assertEqual(
            [item["id"] for item in self.friend.archive_store.list_deleted_sessions()],
            [target["id"]],
        )
        self.assertTrue(
            any(
                item["id"] == target["id"]
                for item in self.friend.archive_store.list_deleted_sessions()
            )
        )
        found = json.loads(self.friend.tools.execute(
            "search_conversation_history", {"query": "待删除"}
        ))
        self.assertEqual(found["total"], 0)
        # 已删除会话不进左侧统一列表，但消息仍在 SQLite 里。
        self.assertNotIn(
            target["id"],
            [item["id"] for item in self.friend.archive_store.list_all_sessions()],
        )
        conn_messages = self.friend.conversation_store.load_messages(target["id"])
        self.assertEqual([m["content"] for m in conn_messages], ["待删除的历史", "待删除的回答"])
        # 设置页可以查看并手动彻底删除。
        record = self.friend.archive_store.read(
            target["id"], include_deleted=True, allow_live=True
        )
        self.assertEqual(record["title"], "待删除的历史")
        purged = self.friend.archive_store.purge_session(target["id"])
        self.assertEqual(purged["id"], target["id"])
        self.assertEqual(self.friend.archive_store.list_deleted_sessions(), [])
        self.assertEqual(self.friend.conversation_store.load_messages(target["id"]), [])
        with self.assertRaises(ValueError):
            self.friend.archive_store.purge_session(target["id"])
        with self.assertRaises(ValueError):
            self.friend.archive_store.delete_session("../main")

    def test_history_sessions_expose_archive_metadata(self):
        self._archive("带层级的历史", "带层级的回答")
        session = self.friend.archive_store.list_sessions()[0]
        self.assertTrue(session["archived"])
        self.assertNotEqual(session["id"], "main")
        record = self.friend.archive_store.read(session["id"])
        self.assertTrue(record["archived"])
        transcript = self.friend.archive_store.read_transcript(session["id"])
        self.assertTrue(transcript["session"]["archived"])


if __name__ == "__main__":
    unittest.main()
