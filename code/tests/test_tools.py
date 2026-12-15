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
from code.core.tools import ToolRegistry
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
