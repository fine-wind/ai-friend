# -*- coding: utf-8 -*-
"""唯一主会话：第一次打开才创建 main；之后始终复用。"""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.conversation_store import ConversationStore
from code.core.sqlite_store import ensure_schema


class MainSessionTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.friend = self._make_friend()

    def tearDown(self):
        self.friend.wait_for_branches(5)
        self.friend.close()
        self._tmp.cleanup()

    def _make_friend(self):
        return AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )

    def test_first_open_creates_main(self):
        store = self.friend.conversation_store
        row = store.get_session_row("main")
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "live")
        # 只有一条 live 会话，不会预先生成并行会话。
        live = store.list_sessions(kind="live")
        self.assertEqual([item["id"] for item in live], ["main"])
        session = self.friend.memory.get_session()
        self.assertEqual(session["session_id"], "main")

    def test_reopening_reuses_the_same_main_conversation(self):
        self.friend.memory.append_message("user", "我喜欢蓝色")
        self.friend.memory.append_message("ai", "记下了")
        memory_session_id = self.friend.memory.get_session()["id"]
        self.friend.close()

        reopened = self._make_friend()
        try:
            self.assertEqual(reopened.memory.get_session()["id"], memory_session_id)
            self.assertEqual(reopened.memory.get_session()["session_id"], "main")
            self.assertEqual(
                [entry["content"] for entry in reopened.memory.get_recent_history(0)],
                ["我喜欢蓝色", "记下了"],
            )
            self.assertEqual(len(reopened.conversation_store.list_sessions()), 1)
        finally:
            reopened.close()

    def test_only_new_conversation_command_remains(self):
        # /new 主动开启新会话重新可用；旧的自动新建 / 并行会话机制仍然不存在。
        self.assertTrue(callable(getattr(self.friend, "new_conversation", None)))
        self.assertFalse(hasattr(self.friend, "continue_history_session"))
        self.assertFalse(hasattr(self.friend, "clone_for_session"))
        self.assertFalse(hasattr(self.friend.memory, "start_new_session"))
        self.assertFalse(hasattr(self.friend.memory, "archive_main_history"))

    def test_non_main_live_sessions_migrate_to_archive(self):
        self.friend.memory.append_message("user", "主会话内容")
        store = self.friend.conversation_store
        # 模拟旧版本：库里还有一条可继续的并行会话 s-old。
        store.ensure_live_session("s-old")
        old_messages = [{"id": "m1", "role": "user", "content": "并行会话遗留"}]
        store.replace_messages("s-old", old_messages)
        conn = sqlite3.connect(str(store.db_path))
        try:
            conn.execute("DELETE FROM meta WHERE key = 'single_main_migrated'")
            conn.commit()
        finally:
            conn.close()

        ensure_schema(store.db_path)
        row = store.get_session_row("s-old")
        self.assertEqual(row["kind"], "archive")
        self.assertTrue(row["archived_at"])
        self.assertEqual(
            [m["content"] for m in store.load_messages("s-old")],
            ["并行会话遗留"],
        )
        self.assertEqual(
            [item["id"] for item in store.list_sessions(kind="live")],
            ["main"],
        )

    def test_old_database_with_level_column_is_migrated(self):
        # 模拟旧库：手动补回已废弃的 level 列，重新 ensure_schema 后应被移除。
        conn = sqlite3.connect(str(self.friend.db_path))
        try:
            conn.execute("ALTER TABLE sessions ADD COLUMN level INTEGER DEFAULT 1")
            conn.execute("DELETE FROM meta WHERE key = 'schema_version'")
            conn.commit()
        finally:
            conn.close()
        ensure_schema(self.friend.db_path)
        conn = sqlite3.connect(str(self.friend.db_path))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        finally:
            conn.close()
        self.assertNotIn("level", columns)
        row = self.friend.conversation_store.get_session_row("main")
        self.assertEqual(row["kind"], "live")

    def test_deleted_main_is_recreated_only_when_opened_again(self):
        self.friend.memory.append_message("user", "旧主会话内容")
        self.friend.close()
        store = ConversationStore(
            str(self.tmp / "friend.db"), legacy_dir=str(self.tmp)
        )
        old_memory_id = store.get_session_row("main")["memory_session_id"]
        store.soft_delete_session("main")

        # 删除后库里暂时没有可用的 main；再次打开页面时会新建一条空白 main。
        self.assertIsNone(store.get_session_row("main"))
        reopened = self._make_friend()
        try:
            row = reopened.conversation_store.get_session_row("main")
            self.assertIsNotNone(row)
            self.assertEqual(row["kind"], "live")
            self.assertNotEqual(row["memory_session_id"], old_memory_id)
            self.assertEqual(reopened.memory.get_recent_history(0), [])
            deleted = reopened.conversation_store.list_sessions(deleted=True)
            self.assertEqual(len(deleted), 1)
            self.assertTrue(deleted[0]["id"].startswith("deleted-main-"))
            self.assertEqual(
                [m["content"] for m in reopened.conversation_store.load_messages(
                    deleted[0]["id"]
                )],
                ["旧主会话内容"],
            )
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
