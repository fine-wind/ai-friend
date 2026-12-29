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

from code.core.calendar import CalendarStore
from code.core.blackboard import BlackboardStore
from code.core.memory import MemoryManager
from code.core.rag import RAGIndex
from code.core.scheduled_tasks import ScheduledTaskStore
from code.core.tools import (
    DISTILL_TOOL_NAME,
    READ_DISTILL_TOOL_NAME,
    ToolRegistry,
)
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
        self.assertNotIn("get_user_profile", names)
        self.assertNotIn("search_knowledge_base", names)
        self.assertNotIn("search_deep_memory", names)
        self.assertNotIn("list_files", names)
        self.assertNotIn("run_command", names)

    def test_tools_are_grouped_by_type(self):
        groups = {group.name: group for group in self.registry.groups()}
        for name in (
            "time",
            "memory",
            "blackboard",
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
            ["search_memory", "save_memory", "delete_memory"],
        )

    def test_blackboard_tools(self):
        board = BlackboardStore(str(Path(self._tmp.name) / "blackboard.txt"))
        registry = ToolRegistry(self.memory, blackboard=board)
        names = [
            tool["function"]["name"]
            for tool in registry.definitions()
        ]
        self.assertIn("read_blackboard", names)
        self.assertIn("write_blackboard", names)

        empty = json.loads(registry.execute("read_blackboard", {}))
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["content"], "")

        written = json.loads(registry.execute(
            "write_blackboard", {"content": "第一条记录"}
        ))
        self.assertTrue(written["ok"])
        self.assertEqual(written["mode"], "append")
        self.assertEqual(written["updated_by"], "model")
        self.assertEqual(written["content"], "第一条记录")

        json.loads(registry.execute(
            "write_blackboard", {"content": "第二条记录"}
        ))
        appended = json.loads(registry.execute("read_blackboard", {}))
        self.assertEqual(appended["content"], "第一条记录\n第二条记录")

        replaced = json.loads(registry.execute(
            "write_blackboard", {"content": "覆盖内容", "mode": "replace"}
        ))
        self.assertEqual(replaced["content"], "覆盖内容")

        cleared = json.loads(registry.execute(
            "write_blackboard", {"mode": "clear"}
        ))
        self.assertEqual(cleared["content"], "")

        invalid = json.loads(registry.execute(
            "write_blackboard", {"content": "x", "mode": "bogus"}
        ))
        self.assertFalse(invalid["ok"])
        self.assertIn("mode", invalid["error"])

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
            DISTILL_TOOL_NAME,
            READ_DISTILL_TOOL_NAME,
            "delegate_task",
            "ask_user",
        ):
            self.assertIn(name, mainline)
        for name in (
            DISTILL_TOOL_NAME,
            READ_DISTILL_TOOL_NAME,
            "delegate_task",
            "ask_user",
        ):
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

        read_distill = next(
            tool for tool in self.registry.definitions(mainline=True)
            if tool["function"]["name"] == READ_DISTILL_TOOL_NAME
        )
        read_properties = read_distill["function"]["parameters"]["properties"]
        self.assertIn("time", read_properties)
        self.assertIn("raw", read_properties)

    def test_distill_saves_old_messages_and_reads_them_back(self):
        self.memory.append_message("user", "消息A")
        self.memory.append_message("user", "消息B")
        self.memory.append_message("ai", "消息C")
        self.memory.append_message("user", "消息D")
        self.memory.append_message("ai", "消息E")
        old_session_id = self.memory.get_session()["id"]
        source_ids = [
            entry["id"] for entry in self.memory.get_recent_history(0)[:4]
        ]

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
        self.assertTrue(result["time"])
        self.assertEqual(result["source_count"], 4)
        self.assertEqual(result["content_count"], 4)
        self.assertEqual(result["remaining_messages"], 1)
        # 压缩不新建会话：主会话仍是层级 1，被压缩的前缀成为历史第 2 层。
        self.assertEqual(result["session"]["id"], old_session_id)
        self.assertEqual(result["session"]["session_id"], "main")
        self.assertEqual(result["level"], 1)
        self.assertEqual(result["history_level"], 2)
        self.assertEqual(result["session"]["level"], 1)
        self.assertTrue(result["archived_session_id"])
        self.assertEqual(
            self.memory.conversation_store.get_session_row(
                result["archived_session_id"]
            )["level"],
            2,
        )
        self.assertNotIn("source_ids", result)
        self.assertNotIn("short_id", result)

        history = self.memory.get_recent_history(0)
        # 压缩摘要写回主会话，代替被压缩的原消息；最后 1 条原消息保留。
        self.assertEqual(
            [entry["content"] for entry in history],
            ["提炼后的总结", "消息E"],
        )
        summary_entry = history[0]
        self.assertEqual(summary_entry["kind"], "distill_summary")
        self.assertEqual(summary_entry["role"], "ai")
        self.assertEqual(
            summary_entry["distill"]["time"], result["time"]
        )
        self.assertEqual(summary_entry["distill"]["source_count"], 4)
        self.assertEqual(summary_entry["distill"]["source_ids"], source_ids)
        self.assertEqual(
            summary_entry["distill"]["archived_session_id"],
            result["archived_session_id"],
        )
        # 摘要已写回主会话，模型也能在下一轮直接看到（标明是摘要）。
        self.assertTrue(result["summary_recorded"])
        self.assertEqual(result["history_messages"], 2)
        self.assertEqual(self.memory.get_session()["id"], result["session"]["id"])
        self.assertEqual(self.memory.get_session()["id"], old_session_id)
        self.assertEqual(self.memory.get_session()["level"], 1)

        record_path = Path(self._tmp.name) / "distill" / f"{result['time']}.json"
        self.assertTrue(record_path.is_file())
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertTrue({"提炼", "原内容", "level", "session_id"} <= set(record))
        self.assertEqual(record["level"], 2)
        self.assertEqual(record["session_id"], "main")
        self.assertEqual(record["提炼"], "提炼后的总结")
        self.assertEqual(
            [entry["content"] for entry in record["原内容"]],
            ["消息A", "消息B", "消息C", "消息D"],
        )
        # 提炼记录里记录了「哪条摘要来自哪些原消息」。
        self.assertEqual(record["summary_message_id"], summary_entry["id"])
        self.assertEqual(record["source_message_ids"], source_ids)
        self.assertEqual(record["source_count"], 4)
        self.assertEqual(record["source_start"], 0)
        self.assertEqual(record["source_end"], 3)
        self.assertEqual(
            record["archived_session_id"], result["archived_session_id"]
        )

        latest = self._execute("read_distill", {})
        self.assertTrue(latest["ok"])
        self.assertEqual(latest["time"], result["time"])
        self.assertEqual(latest["content"], "提炼后的总结")
        self.assertTrue(latest["is_latest"])
        self.assertEqual(latest["message_count"], 4)
        self.assertEqual(latest["level"], 2)

        exact = self._execute("read_distill", {"time": result["time"]})
        self.assertEqual(exact["content"], "提炼后的总结")
        self.assertTrue(exact["is_latest"])
        self.assertNotIn("raw", exact)

        raw = self._execute("read_distill", {"raw": True})
        self.assertTrue(raw["ok"])
        self.assertEqual(
            [entry["content"] for entry in raw["raw"]],
            ["消息A", "消息B", "消息C", "消息D"],
        )

        # 再次提炼：保存第二份记录；旧历史层级 +1，新归档仍是层级 2。
        second = json.loads(self.registry.execute(
            "distill",
            {
                "keep_latest": 0,
                "instruction": "第二层总结",
                "content_count": 2,
            },
        ))
        self.assertTrue(second["ok"])
        self.assertEqual(second["source_count"], 2)
        self.assertEqual(second["level"], 1)
        self.assertEqual(second["history_level"], 2)
        self.assertEqual(
            self.memory.conversation_store.get_session_row(
                result["archived_session_id"]
            )["level"],
            3,
        )
        second_history = self.memory.get_recent_history(0)
        self.assertEqual(len(second_history), 1)
        self.assertEqual(second_history[0]["content"], "第二层总结")
        self.assertEqual(second_history[0]["kind"], "distill_summary")
        # 第二次压缩把第一条摘要和保留下来的消息E一起作为来源，来源可嵌套追溯。
        self.assertEqual(
            second_history[0]["distill"]["source_ids"],
            [summary_entry["id"], history[1]["id"]],
        )
        self.assertEqual(second_history[0]["distill"]["source_count"], 2)
        self.assertEqual(
            len(list((Path(self._tmp.name) / "distill").glob("*.json"))),
            2,
        )
        self.assertNotEqual(second["time"], result["time"])

        # 指定读取第一次，默认读取最近一次。
        first_read = self._execute(
            "read_distill", {"time": result["time"]}
        )
        self.assertEqual(first_read["content"], "提炼后的总结")
        self.assertFalse(first_read["is_latest"])
        latest_second = self._execute("read_distill", {})
        self.assertEqual(latest_second["content"], "第二层总结")
        self.assertTrue(latest_second["is_latest"])
        raw_second = self._execute("read_distill", {"raw": True})
        self.assertEqual(
            [entry["content"] for entry in raw_second["raw"]],
            ["提炼后的总结", "消息E"],
        )
        self.assertEqual(
            raw_second["raw"][0]["distill"]["time"], result["time"]
        )

        reloaded = MemoryManager(str(Path(self._tmp.name) / "memory.md"))
        self.assertEqual(
            [entry["content"] for entry in reloaded.get_recent_history(0)],
            ["第二层总结"],
        )
        self.assertEqual(
            reloaded.get_session()["id"],
            second["session"]["id"],
        )
        self.assertEqual(reloaded.get_session()["level"], 1)
        self.assertEqual(reloaded.get_session()["session_id"], "main")

    def test_read_distill_errors_and_aliases(self):
        missing = self._execute("read_distill", {})
        self.assertFalse(missing["ok"])
        self.assertIn("还没有提炼记录", missing["error"])

        self.memory.append_message("user", "消息A")
        self.memory.append_message("ai", "消息B")
        saved = self._execute(
            "distill",
            {"instruction": "总结", "keep_latest": 0, "content_count": 2},
        )
        self.assertTrue(saved["ok"])
        # file 参数和 .json 后缀也能定位同一条记录
        by_file = self._execute(
            "read_distill", {"file": saved["file"]}
        )
        self.assertEqual(by_file["content"], "总结")
        by_name = self._execute(
            "read_distill", {"time": f"{saved['time']}.json"}
        )
        self.assertEqual(by_name["content"], "总结")

        not_found = self._execute(
            "read_distill", {"time": "20990101-000000"}
        )
        self.assertFalse(not_found["ok"])
        self.assertIn("找不到", not_found["error"])

        raw_mode = self._execute(
            "read_distill", {"mode": "raw", "time": saved["time"]}
        )
        self.assertEqual(
            [entry["content"] for entry in raw_mode["raw"]],
            ["消息A", "消息B"],
        )
        specific_without_time = self._execute(
            "read_distill", {"mode": "specific"}
        )
        self.assertFalse(specific_without_time["ok"])
        self.assertIn("time", specific_without_time["error"])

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
        history = self.memory.get_recent_history(0)
        self.assertEqual(history[0]["kind"], "distill_summary")
        self.assertEqual(
            [entry["content"] for entry in history],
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

    def test_workspace_tools(self):
        workspace = Workspace(str(Path(self._tmp.name) / "work"))
        registry = ToolRegistry(self.memory, workspace=workspace)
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
            "delete_calendar_event",
        ):
            self.assertIn(name, names)
        # 工具只有新增 / 查询 / 删除，不再提供修改。
        self.assertNotIn("update_calendar_event", names)
        calendar_defs = {
            tool["function"]["name"]: tool["function"]
            for tool in registry.definitions()
        }
        add_desc = calendar_defs["add_calendar_event"]["description"]
        self.assertIn("在日历里记录一个日期事项", add_desc)
        self.assertIn("周遭的信息", add_desc)
        self.assertIn("agent 自己的事项", add_desc)
        self.assertIn("title（标题）必填", add_desc)
        self.assertIn("notes（备注）", add_desc)
        add_props = calendar_defs["add_calendar_event"]["parameters"]["properties"]
        self.assertIn("标题", add_props["title"]["description"])
        self.assertIn("备注", add_props["notes"]["description"])
        self.assertIn(
            "查看日历里的事项",
            calendar_defs["list_calendar_events"]["description"],
        )
        self.assertIn(
            "逻辑删除",
            calendar_defs["delete_calendar_event"]["description"],
        )
        self.assertIn(
            "delete_memory",
            calendar_defs["delete_calendar_event"]["description"],
        )

        added = json.loads(registry.execute(
            "add_calendar_event",
            {
                "title": "和家人吃饭",
                "date": "2026-12-20",
                "time": "19:00",
                "notes": "带礼物",
            },
        ))
        self.assertTrue(added["ok"])
        self.assertEqual(added["event"]["type"], "user")
        self.assertEqual(added["event"]["title"], "和家人吃饭")
        self.assertEqual(added["event"]["notes"], "带礼物")
        event_id = added["event"]["id"]

        listed = json.loads(registry.execute(
            "list_calendar_events",
            {"start": "2026-12-01", "end": "2026-12-31"},
        ))
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["events"][0]["title"], "和家人吃饭")

        # 修改工具已移除，调用会被当成未知工具。
        updated = json.loads(registry.execute(
            "update_calendar_event",
            {"id": event_id, "time": "20:00", "type": "friend"},
        ))
        self.assertFalse(updated["ok"])
        self.assertIn("未知工具", updated["error"])

        # 页面 API / 存储层仍然可以修改（工具不暴露）。
        updated_event = calendar.update_event(event_id, time="20:00", event_type="friend")
        self.assertEqual(updated_event["time"], "20:00")
        self.assertEqual(updated_event["type"], "friend")

        friend_only = json.loads(registry.execute(
            "list_calendar_events",
            {"type": "friend"},
        ))
        self.assertEqual(friend_only["count"], 1)
        user_only = json.loads(registry.execute(
            "list_calendar_events",
            {"type": "user"},
        ))
        self.assertEqual(user_only["count"], 0)

        custom = json.loads(registry.execute(
            "add_calendar_event",
            {"title": "学习计划", "date": "2026-12-21", "type": "学习"},
        ))
        self.assertTrue(custom["ok"])
        self.assertEqual(custom["event"]["type"], "学习")
        custom_only = json.loads(registry.execute(
            "list_calendar_events",
            {"type": "学习"},
        ))
        self.assertEqual(custom_only["count"], 1)
        self.assertEqual(custom_only["events"][0]["title"], "学习计划")

        deleted = json.loads(registry.execute(
            "delete_calendar_event",
            {"id": event_id},
        ))
        self.assertTrue(deleted["ok"])
        self.assertTrue(deleted["logical_delete"])
        # 逻辑删除：普通列表看不到，但回收站里还能看到。
        active_ids = [e["id"] for e in calendar.list_events()]
        self.assertNotIn(event_id, active_ids)
        self.assertIn(event_id, [e["id"] for e in calendar.deleted_events()])
        # 模型工具不能彻底删除（只有页面上的用户操作可以）。
        self.assertNotIn("purge_calendar_event", names)

    def test_scheduled_task_tools(self):
        tasks = ScheduledTaskStore(str(Path(self._tmp.name) / "tasks.json"))
        registry = ToolRegistry(self.memory, tasks=tasks)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        for name in (
            "add_scheduled_task",
            "list_scheduled_tasks",
            "delete_scheduled_task",
        ):
            self.assertIn(name, names)
        self.assertNotIn("update_scheduled_task", names)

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
        self.assertFalse(updated["ok"])
        self.assertIn("未知工具", updated["error"])

        deleted = json.loads(registry.execute(
            "delete_scheduled_task",
            {"id": task_id},
        ))
        self.assertTrue(deleted["ok"])
        self.assertTrue(deleted["logical_delete"])
        self.assertEqual(tasks.list_tasks(), [])
        self.assertIn(task_id, [t["id"] for t in tasks.list_deleted_tasks()])

    def test_save_and_search_memory(self):
        saved = self._execute(
            "save_memory",
            {"content": "用户喜欢喝咖啡", "date": "2026-12-15"},
        )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["date"], "2026-12-15")
        self.assertIn("用户喜欢喝咖啡", self.memory.get_memories())

        result = self._execute("search_memory", {"query": "咖啡"})
        self.assertTrue(result["ok"])
        self.assertTrue(any("咖啡" in item["content"] for item in result["results"]))
        self.assertTrue(
            any(item.get("date") == "2026-12-15" for item in result["results"])
        )
        self.assertFalse(result["results"][0]["truncated"])

    def test_delete_memory_tool_uses_calendar_storage(self):
        definitions = {
            tool["function"]["name"]: tool["function"]
            for tool in self.registry.definitions()
        }
        self.assertIn("delete_memory", definitions)
        self.assertIn("日历", definitions["delete_memory"]["description"])
        self.assertIn("type=memory 的日历事项", definitions["delete_memory"]["description"])
        self.assertIn("周遭的信息", definitions["delete_memory"]["description"])
        self.assertIn("save_memory", definitions["delete_memory"]["description"])
        self.assertIn("id", definitions["delete_memory"]["parameters"]["required"])

        saved = self._execute(
            "save_memory",
            {"content": "要删除的记忆：用户不吃香菜", "date": "2026-12-15"},
        )
        self.assertTrue(saved["ok"])
        records = self.memory.get_memory_records()
        self.assertEqual(len(records), 1)
        memory_id = records[0]["id"]

        deleted = self._execute("delete_memory", {"id": memory_id})
        self.assertTrue(deleted["ok"])
        self.assertEqual(deleted["id"], memory_id)
        self.assertEqual(deleted["memory"]["content"], "要删除的记忆：用户不吃香菜")
        self.assertEqual(self.memory.get_memory_records(), [])
        self.assertIn("日历", deleted["note"])

        missing = self._execute("delete_memory", {"id": memory_id})
        self.assertFalse(missing["ok"])
        self.assertIn("找不到记忆", missing["error"])
        empty = self._execute("delete_memory", {})
        self.assertFalse(empty["ok"])
        self.assertIn("id", empty["error"])

        # 普通日历删除工具仍不能删除记忆事项；删除记忆统一走 delete_memory。
        self.memory.add_memory("保留下来的记忆", date="2026-12-16")
        kept = self.memory.get_memory_records()[0]
        calendar_registry = ToolRegistry(
            self.memory,
            calendar=self.memory.calendar,
        )
        blocked = json.loads(
            calendar_registry.execute("delete_calendar_event", {"id": kept["id"]})
        )
        self.assertFalse(blocked["ok"])
        self.assertIn("delete_memory", blocked["error"])
        self.assertEqual(len(self.memory.get_memory_records()), 1)

    def test_search_memory_finds_chat_history(self):
        self.memory.append_chat("我昨天去了动物园", "听起来不错")
        result = self._execute("search_memory", {"query": "动物园"})
        self.assertTrue(result["ok"])
        self.assertTrue(any("动物园" in item["content"] for item in result["results"]))

    def test_search_memory_splits_multiple_terms(self):
        self.memory.add_memory("用户喜欢喝咖啡", date="2026-12-15")
        self.memory.add_memory("用户早上习惯喝茶", date="2026-12-15")
        self.memory.add_memory("User likes COFFEE", date="2026-12-15")

        result = self._execute("search_memory", {"query": "用户,咖啡"})
        self.assertEqual(result["terms"], ["用户", "咖啡"])
        self.assertEqual(len(result["results"]), 1)
        self.assertIn("咖啡", result["results"][0]["content"])

        english = self._execute("search_memory", {"query": "coffee USER"})
        self.assertEqual(english["terms"], ["coffee", "user"])
        self.assertEqual(len(english["results"]), 1)
        self.assertIn("COFFEE", english["results"][0]["content"])

    def test_search_memory_marks_truncated_content(self):
        long_content = "咖啡" + "很长的内容" * 500
        self.memory.add_memory(long_content, date="2026-12-15")
        result = self._execute("search_memory", {"query": "咖啡"})
        item = result["results"][0]
        self.assertTrue(item["truncated"])
        self.assertTrue(item["content"].endswith("…（已截断）"))
        self.assertLess(len(item["content"]), len(long_content))

    def test_search_memory_marks_has_more(self):
        for index in range(3):
            self.memory.add_memory(f"测试记忆{index}", date="2026-12-15")
        limited = self._execute(
            "search_memory",
            {"query": "测试记忆", "limit": 2},
        )
        self.assertEqual(len(limited["results"]), 2)
        self.assertTrue(limited["has_more"])

        complete = self._execute(
            "search_memory",
            {"query": "测试记忆", "limit": 5},
        )
        self.assertEqual(len(complete["results"]), 3)
        self.assertFalse(complete["has_more"])

    def test_search_knowledge_base(self):
        registry = ToolRegistry(self.memory, StubRag())
        result = json.loads(registry.execute("search_knowledge_base", {"query": "苹果"}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["source"], "doc.md")

    def test_knowledge_crud_tools_use_logical_delete(self):
        knowledge_dir = Path(self._tmp.name) / "knowledge"
        rag = RAGIndex(
            str(knowledge_dir),
            str(Path(self._tmp.name) / "rag_index.json"),
        )

        def embed(texts):
            return [
                [1.0 if "苹果" in text else 0.0, 0.1]
                for text in texts
            ]

        rag.configure(embed, "fake-embed", "http://embed.local:9000/v1")
        registry = ToolRegistry(self.memory, rag)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        for name in (
            "search_knowledge_base",
            "list_knowledge_documents",
            "read_knowledge_document",
            "add_knowledge_document",
            "update_knowledge_document",
            "delete_knowledge_document",
        ):
            self.assertIn(name, names)

        added = json.loads(registry.execute(
            "add_knowledge_document",
            {"title": "水果资料", "content": "苹果是一种温带水果。"},
        ))
        self.assertTrue(added["ok"])
        doc_id = added["document"]["id"]
        source_path = knowledge_dir / added["document"]["source"]
        self.assertTrue(source_path.exists())

        listed = json.loads(registry.execute(
            "list_knowledge_documents", {"query": "水果"},
        ))
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["documents"][0]["id"], doc_id)
        self.assertNotIn("content", listed["documents"][0])

        read = json.loads(registry.execute(
            "read_knowledge_document", {"id": doc_id},
        ))
        self.assertTrue(read["ok"])
        self.assertIn("温带水果", read["document"]["content"])
        self.assertFalse(read["document"]["truncated"])

        updated = json.loads(registry.execute(
            "update_knowledge_document",
            {
                "id": doc_id,
                "title": "苹果资料",
                "content": "苹果可以做成苹果派。",
            },
        ))
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["document"]["title"], "苹果资料")
        self.assertIn("苹果派", source_path.read_text(encoding="utf-8"))

        searched = json.loads(registry.execute(
            "search_knowledge_base", {"query": "苹果"},
        ))
        self.assertTrue(searched["ok"])
        self.assertEqual(searched["results"][0]["id"], doc_id)
        self.assertEqual(searched["results"][0]["title"], "苹果资料")
        self.assertIn("苹果派", searched["results"][0]["text"])

        deleted = json.loads(registry.execute(
            "delete_knowledge_document", {"id": doc_id},
        ))
        self.assertTrue(deleted["ok"])
        self.assertTrue(deleted["deleted"])
        self.assertTrue(deleted["logical_delete"])
        self.assertTrue(deleted["document"]["deleted_at"])
        self.assertTrue(source_path.exists(), "伙伴删除文档时不能物理删除文件")
        self.assertIn("苹果派", source_path.read_text(encoding="utf-8"))

        listed_after = json.loads(registry.execute(
            "list_knowledge_documents", {},
        ))
        self.assertTrue(listed_after["ok"])
        self.assertEqual(listed_after["total"], 0)
        searched_after = json.loads(registry.execute(
            "search_knowledge_base", {"query": "苹果"},
        ))
        self.assertTrue(searched_after["ok"])
        self.assertEqual(searched_after["results"], [])
        read_deleted = json.loads(registry.execute(
            "read_knowledge_document", {"id": doc_id},
        ))
        self.assertFalse(read_deleted["ok"])
        self.assertIn("逻辑删除", read_deleted["error"])

    def test_knowledge_crud_tools_available_without_embedding(self):
        knowledge_dir = Path(self._tmp.name) / "knowledge"
        rag = RAGIndex(str(knowledge_dir), str(Path(self._tmp.name) / "rag_index.json"))
        registry = ToolRegistry(self.memory, rag)
        names = [tool["function"]["name"] for tool in registry.definitions()]
        self.assertIn("add_knowledge_document", names)
        self.assertIn("delete_knowledge_document", names)
        result = json.loads(registry.execute(
            "add_knowledge_document",
            {"title": "离线资料", "content": "即使没有向量服务，也能先维护知识内容。"},
        ))
        self.assertTrue(result["ok"])
        self.assertEqual(result["documents"], 1)
        self.assertEqual(result["chunks"], 0)

        semantic = json.loads(registry.execute(
            "search_knowledge_base", {"query": "向量服务"},
        ))
        self.assertFalse(semantic["ok"])
        self.assertIn("向量检索未启用", semantic["error"])

    def test_unknown_tool_returns_error(self):
        result = self._execute("does_not_exist", {})
        self.assertFalse(result["ok"])
        self.assertIn("未知工具", result["error"])

    def test_empty_memory_content_returns_error(self):
        result = self._execute("save_memory", {"content": "   "})
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
