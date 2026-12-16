"""内置工具注册表测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.deep_memory import DeepMemoryArchive
from code.core.calendar import CalendarStore
from code.core.memory import MemoryManager
from code.core.scheduled_tasks import ScheduledTaskStore
from code.core.tools import DISTILL_TOOL_NAME, ToolRegistry
from code.core.workspace import Workspace


class StubRag:
    def search(self, query, top_k=3):
        return [{"source": "doc.md", "text": f"关于 {query} 的资料", "score": 0.9}][:top_k]


class ToolRegistryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.memory = MemoryManager(str(Path(self._tmp.name) / "memory.md"))
        self.registry = ToolRegistry(self.memory)

    def tearDown(self):
        self._tmp.cleanup()

    def _execute(self, name, arguments):
        return json.loads(self.registry.execute(name, arguments))

    def test_definitions(self):
        names = [tool["function"]["name"] for tool in self.registry.definitions()]
        self.assertIn("get_current_time", names)
        self.assertIn("search_memory", names)
        self.assertIn("save_memory", names)
        self.assertIn("get_user_profile", names)
        self.assertNotIn("search_knowledge_base", names)
        self.assertNotIn("search_deep_memory", names)
        self.assertNotIn("list_files", names)
        self.assertNotIn("run_command", names)

    def test_tools_are_grouped_by_type(self):
        groups = {group.name: group for group in self.registry.groups()}
        for name in (
            "time",
            "memory",
            "knowledge",
            "workspace",
            "calendar",
            "tasks",
            "conversation",
            "mainline",
        ):
            self.assertIn(name, groups)
        time_group = groups["time"]
        self.assertEqual(
            [tool["function"]["name"] for tool in time_group.definitions],
            ["get_current_time", "wait"],
        )
        self.assertIn("get_current_time", time_group.handlers)
        self.assertIn("wait", time_group.handlers)
        memory_group = groups["memory"]
        self.assertEqual(
            [tool["function"]["name"] for tool in memory_group.definitions],
            ["search_memory", "save_memory", "get_user_profile"],
        )

    def test_mainline_definitions_include_all_tools(self):
        mainline = [
            tool["function"]["name"]
            for tool in self.registry.definitions(mainline=True)
        ]
        branch = [
            tool["function"]["name"]
            for tool in self.registry.definitions()
        ]
        for name in (
            "get_current_time",
            "search_memory",
            "save_memory",
            "get_user_profile",
            DISTILL_TOOL_NAME,
            "delegate_task",
            "ask_user",
        ):
            self.assertIn(name, mainline)
        for name in (DISTILL_TOOL_NAME, "delegate_task", "ask_user"):
            self.assertNotIn(name, branch)
        distill = next(
            tool for tool in self.registry.definitions(mainline=True)
            if tool["function"]["name"] == DISTILL_TOOL_NAME
        )
        properties = distill["function"]["parameters"]["properties"]
        self.assertIn("keep_latest", properties)
        self.assertIn("instruction", properties)
        self.assertIn("content_count", properties)
        self.assertNotIn("keep_earliest", properties)
        self.assertNotIn("message_ids", properties)
        self.assertIn("instruction", distill["function"]["parameters"]["required"])
        self.assertIn("content_count", distill["function"]["parameters"]["required"])

    def test_distill_merges_instruction_without_llm(self):
        self.memory.append_message("user", "消息A")
        self.memory.append_message("user", "消息B")
        self.memory.append_message("ai", "消息C")
        self.memory.append_message("user", "消息D")
        self.memory.append_message("ai", "消息E")

        result = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 1,
                "instruction": "提炼后的总结",
                "content_count": 4,
            },
        ))
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "提炼后的总结")
        self.assertEqual(result["source_count"], 4)
        self.assertEqual(result["content_count"], 4)
        self.assertNotIn("source_ids", result)
        self.assertNotIn("short_id", result)

        history = self.memory.get_recent_history(0)
        self.assertEqual(
            [entry["content"] for entry in history],
            ["提炼后的总结", "消息E"],
        )
        distilled = history[0]
        self.assertEqual(distilled["kind"], "distill")
        self.assertEqual(
            [entry["content"] for entry in distilled["sourceMsg"]],
            ["消息A", "消息B", "消息C", "消息D"],
        )
        self.assertEqual(
            [step["type"] for step in distilled["steps"]],
            ["message"],
        )
        self.assertEqual(distilled["steps"][0]["text"], "提炼后的总结")
        self.assertEqual(distilled["instruction"], "提炼后的总结")
        self.assertEqual(distilled["content_count"], 4)
        self.assertNotIn("reasoning", distilled)

        # 再次提炼：f + e 合成新的总结，原消息树多层嵌套。
        second = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 0,
                "instruction": "第二层总结",
                "content_count": 2,
            },
        ))
        self.assertTrue(second["ok"])
        history = self.memory.get_recent_history(0)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "第二层总结")
        nested = history[0]["sourceMsg"]
        self.assertEqual(
            [entry["content"] for entry in nested],
            ["提炼后的总结", "消息E"],
        )
        self.assertEqual(
            [entry["content"] for entry in nested[0]["sourceMsg"]],
            ["消息A", "消息B", "消息C", "消息D"],
        )

        reloaded = MemoryManager(str(Path(self._tmp.name) / "memory.md"))
        reloaded_history = reloaded.get_recent_history(0)
        self.assertEqual(
            [entry["content"] for entry in reloaded_history[0]["sourceMsg"][0]["sourceMsg"]],
            ["消息A", "消息B", "消息C", "消息D"],
        )

    def test_distill_rejects_keep_range_with_no_messages(self):
        self.memory.append_message("user", "第一条")
        self.memory.append_message("ai", "第二条")

        result = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 2,
                "instruction": "总结",
                "content_count": 0,
            },
        ))
        self.assertFalse(result["ok"])
        self.assertIn("没有可提炼", result["error"])
        self.assertEqual(len(self.memory.get_recent_history(0)), 2)

        negative = json.loads(self.registry.execute(
            "distill",
            {"keep_latest": -1, "instruction": "总结", "content_count": 0},
        ))
        self.assertFalse(negative["ok"])
        self.assertIn("负数", negative["error"])

        missing_instruction = json.loads(self.registry.execute(
            "distill",
            {"keep_latest": 0},
        ))
        self.assertFalse(missing_instruction["ok"])
        self.assertIn("instruction", missing_instruction["error"])

        bad_count = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 0,
                "instruction": "总结",
                "content_count": "abc",
            },
        ))
        self.assertFalse(bad_count["ok"])
        self.assertIn("content_count", bad_count["error"])

    def test_distill_defaults_count_and_is_mainline_only(self):
        for index in range(6):
            self.memory.append_message("user", f"消息{index}")
        result = self._execute(
            "distill",
            {"instruction": "总结", "keep_latest": 4},
        )
        self.assertTrue(result["ok"])
        # 共 6 条，默认最后保留 4 条，前面的 2 条被合并。
        self.assertEqual(result["source_count"], 2)
        self.assertEqual(result["content_count"], 2)
        self.assertEqual(
            [entry["content"] for entry in self.memory.get_recent_history(0)],
            ["总结", "消息2", "消息3", "消息4", "消息5"],
        )

        branch_result = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 2,
                "instruction": "分支总结",
                "content_count": 1,
            },
            mainline=False,
        ))
        self.assertFalse(branch_result["ok"])
        self.assertIn("主线", branch_result["error"])

    def test_definitions_include_deep_memory_when_available(self):
        archive = DeepMemoryArchive(str(Path(self._tmp.name) / "deep_memory"))
        registry = ToolRegistry(self.memory, None, archive)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        self.assertIn("search_deep_memory", names)

    def test_search_deep_memory(self):
        archive = DeepMemoryArchive(str(Path(self._tmp.name) / "deep_memory"))
        archive.add_record(
            brief="用户喜欢喝咖啡",
            overview="用户提到自己喜欢喝咖啡，通常在早上喝。",
            detail="- 用户喜欢咖啡\n- 通常在早上喝",
            raw=[{"role": "user", "content": "我喜欢早上喝咖啡"}],
            topic="咖啡偏好",
        )
        registry = ToolRegistry(self.memory, None, archive)
        result = json.loads(registry.execute(
            "search_deep_memory", {"query": "咖啡", "level": "overview"}
        ))
        self.assertTrue(result["ok"])
        self.assertEqual(result["level"], "overview")
        self.assertEqual(result["results"][0]["topic"], "咖啡偏好")
        self.assertIn("咖啡", result["results"][0]["content"])

    def test_workspace_tools(self):
        workspace = Workspace(str(Path(self._tmp.name) / "work"))
        registry = ToolRegistry(self.memory, None, None, workspace)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        for name in ("list_files", "read_file", "write_file", "edit_file", "run_command"):
            self.assertIn(name, names)

        written = json.loads(registry.execute(
            "write_file", {"path": "hello.txt", "content": "hello"}
        ))
        self.assertTrue(written["ok"])

        read = json.loads(registry.execute(
            "read_file", {"path": "hello.txt"}
        ))
        self.assertEqual(read["content"], "hello")

        edited = json.loads(registry.execute(
            "edit_file",
            {"path": "hello.txt", "old_string": "hello", "new_string": "hi"},
        ))
        self.assertTrue(edited["ok"])

        listing = json.loads(registry.execute("list_files", {"path": "."}))
        self.assertTrue(listing["ok"])
        self.assertEqual(listing["entries"][0]["path"], "hello.txt")

    def test_definitions_include_rag_when_available(self):
        registry = ToolRegistry(self.memory, StubRag())
        names = [tool["function"]["name"] for tool in registry.definitions()]
        self.assertIn("search_knowledge_base", names)

    def test_get_current_time(self):
        result = self._execute("get_current_time", {})
        self.assertTrue(result["ok"])
        self.assertIn("datetime", result)
        self.assertIn("timezone", result)

    def test_wait_tool(self):
        names = [tool["function"]["name"] for tool in self.registry.definitions()]
        self.assertIn("wait", names)

        with patch("code.core.tools.time.sleep") as sleep:
            result = self._execute("wait", {"milliseconds": 1500})
        sleep.assert_called_once_with(1.5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["waited_ms"], 1500)
        self.assertEqual(result["waited_seconds"], 1.5)

        with patch("code.core.tools.time.sleep"):
            alias = self._execute("wait", {"ms": 20})
        self.assertEqual(alias["waited_ms"], 20)

        negative = self._execute("wait", {"milliseconds": -1})
        self.assertFalse(negative["ok"])
        too_long = self._execute("wait", {"milliseconds": 120001})
        self.assertFalse(too_long["ok"])
        missing = self._execute("wait", {})
        self.assertFalse(missing["ok"])
        invalid = self._execute("wait", {"milliseconds": "abc"})
        self.assertFalse(invalid["ok"])

    def test_calendar_tools(self):
        calendar = CalendarStore(str(Path(self._tmp.name) / "calendar.json"))
        registry = ToolRegistry(self.memory, calendar=calendar)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        for name in (
            "add_calendar_event",
            "list_calendar_events",
            "update_calendar_event",
            "delete_calendar_event",
        ):
            self.assertIn(name, names)

        added = json.loads(registry.execute(
            "add_calendar_event",
            {"title": "和家人吃饭", "date": "2026-12-20", "time": "19:00"},
        ))
        self.assertTrue(added["ok"])
        event_id = added["event"]["id"]

        listed = json.loads(registry.execute(
            "list_calendar_events",
            {"start": "2026-12-01", "end": "2026-12-31"},
        ))
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["events"][0]["title"], "和家人吃饭")

        updated = json.loads(registry.execute(
            "update_calendar_event",
            {"id": event_id, "time": "20:00"},
        ))
        self.assertEqual(updated["event"]["time"], "20:00")

        deleted = json.loads(registry.execute(
            "delete_calendar_event",
            {"id": event_id},
        ))
        self.assertTrue(deleted["ok"])

    def test_scheduled_task_tools(self):
        tasks = ScheduledTaskStore(str(Path(self._tmp.name) / "tasks.json"))
        registry = ToolRegistry(self.memory, tasks=tasks)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        for name in (
            "add_scheduled_task",
            "list_scheduled_tasks",
            "update_scheduled_task",
            "delete_scheduled_task",
        ):
            self.assertIn(name, names)

        added = json.loads(registry.execute(
            "add_scheduled_task",
            {
                "name": "早上查天气",
                "prompt": "查一下今天的天气",
                "schedule": "daily",
                "time": "08:00",
            },
        ))
        self.assertTrue(added["ok"])
        task_id = added["task"]["id"]
        self.assertEqual(added["task"]["schedule"], "daily")

        listed = json.loads(registry.execute("list_scheduled_tasks", {}))
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["tasks"][0]["name"], "早上查天气")

        updated = json.loads(registry.execute(
            "update_scheduled_task",
            {"id": task_id, "time": "09:00", "enabled": False},
        ))
        self.assertEqual(updated["task"]["time"], "09:00")
        self.assertFalse(updated["task"]["enabled"])

        deleted = json.loads(registry.execute(
            "delete_scheduled_task",
            {"id": task_id},
        ))
        self.assertTrue(deleted["ok"])

    def test_save_and_search_memory(self):
        saved = self._execute("save_memory", {"content": "用户喜欢喝咖啡"})
        self.assertTrue(saved["ok"])
        self.assertIn("用户喜欢喝咖啡", self.memory.get_memories())

        result = self._execute("search_memory", {"query": "咖啡"})
        self.assertTrue(result["ok"])
        self.assertTrue(any("咖啡" in item["content"] for item in result["results"]))

    def test_search_memory_finds_chat_history(self):
        self.memory.append_chat("我昨天去了动物园", "听起来不错")
        result = self._execute("search_memory", {"query": "动物园"})
        self.assertTrue(result["ok"])
        self.assertTrue(any("动物园" in item["content"] for item in result["results"]))

    def test_get_user_profile(self):
        self.memory.update_context(mood="happy")
        result = self._execute("get_user_profile", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["mood"], "happy")
        self.assertIn("user_id", result)
        self.assertNotIn("topic", result)

    def test_search_knowledge_base(self):
        registry = ToolRegistry(self.memory, StubRag())
        result = json.loads(registry.execute("search_knowledge_base", {"query": "苹果"}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["source"], "doc.md")

    def test_unknown_tool_returns_error(self):
        result = self._execute("does_not_exist", {})
        self.assertFalse(result["ok"])
        self.assertIn("未知工具", result["error"])

    def test_empty_memory_content_returns_error(self):
        result = self._execute("save_memory", {"content": "   "})
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
