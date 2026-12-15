"""核心逻辑冒烟测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.friend_profile import FriendProfile
from code.core.memory import MemoryManager
from code.models.llm_adapter import LLMAdapter


class RecordingAdapter(LLMAdapter):
    """记录收到的历史消息，用于验证系统提示词是否传入模型。"""

    def __init__(self):
        super().__init__("fake")
        self.history = None

    def can_use(self):
        return True

    def get_context_window(self, force=False):
        return 10000

    def generate(self, prompt, history=None):
        self.history = history
        return "好的"


class FailingAdapter(LLMAdapter):
    """模拟模型调用失败。"""

    def __init__(self):
        super().__init__("failing")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        raise RuntimeError("upstream boom")


class StreamingTextAdapter(LLMAdapter):
    """流式返回固定文本，用于定时任务测试。"""

    kind = "streaming-text"

    def __init__(self, text="今天晴。"):
        super().__init__("streaming-text")
        self.text = text

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return self.text

    def stream_chat(self, messages, tools=None):
        yield {"type": "text", "text": self.text}


class AIFriendTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.memory_path = self.tmp / "memory.md"
        self.profile_path = self.tmp / "friend.json"
        self.friend = self._new_friend()
        # 测试环境注入一个假模型，避免依赖真实 LLM 服务
        self.friend.llm_adapter = RecordingAdapter()

    def tearDown(self):
        self._tmp.cleanup()

    def _new_friend(self):
        return AIFriend(
            memory_path=str(self.memory_path),
            profile_path=str(self.profile_path),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )

    def test_default_profile_is_loaded(self):
        self.assertEqual(self.friend.friend_name, "小伴")
        self.assertIsNotNone(self.friend.system_prompt)
        self.assertIn("朋友", self.friend.system_prompt)
        self.assertEqual(self.friend.send_key, "ctrl+enter")

    def test_handle_message_records_user_and_ai_once(self):
        result = self.friend.handle_message("  你好  ")

        self.assertTrue(result["response"])
        self.assertEqual(result["user_message"], "你好")
        self.assertEqual(result["friend_name"], "小伴")

        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["user", "ai"])
        self.assertEqual(history[0]["content"], "你好")
        self.assertEqual(history[1]["content"], result["response"])

    def test_history_persisted_across_instances(self):
        self.friend.handle_message("记住我喜欢咖啡")

        reloaded = self._new_friend()
        history = reloaded.get_recent_history(10)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["content"], "记住我喜欢咖啡")

    def test_legacy_system_background_message_read_as_user(self):
        # 旧格式把分叉结果存成 system，读取时归为 user 后台数据
        self.friend.memory.append_message(
            "system",
            "[分叉任务完成] 旧结果",
            kind="branch_result",
            hidden=True,
        )

        reloaded = self._new_friend()
        entry = reloaded.get_recent_history(10)[-1]
        self.assertEqual(entry["role"], "user")
        built = reloaded._build_messages([])
        wrapped = [
            item for item in built
            if '<background_event kind="branch_result">' in item["content"]
        ]
        self.assertEqual(len(wrapped), 1)
        self.assertEqual(wrapped[0]["role"], "user")

    def test_update_profile_applies_and_persists(self):
        self.friend.update_profile("小虾", "你是小虾，一个直率的朋友。", send_key="enter")

        self.assertEqual(self.friend.friend_name, "小虾")
        self.assertEqual(self.friend.system_prompt, "你是小虾，一个直率的朋友。")
        self.assertEqual(self.friend.send_key, "enter")

        reloaded = self._new_friend()
        self.assertEqual(reloaded.friend_name, "小虾")
        self.assertEqual(reloaded.system_prompt, "你是小虾，一个直率的朋友。")
        self.assertEqual(reloaded.send_key, "enter")

    def test_profile_saved_as_json(self):
        self.friend.update_profile("小虾", "你是小虾。")

        data = json.loads(self.profile_path.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "小虾")
        self.assertEqual(data["system_prompt"], "你是小虾。")
        self.assertEqual(data["send_key"], "ctrl+enter")
        self.assertEqual(set(data), {"name", "system_prompt", "send_key"})

    def test_empty_prompt_is_rejected(self):
        with self.assertRaises(ValueError):
            self.friend.update_profile("小虾", "   ")

    def test_context_usage_breakdown(self):
        usage = self.friend.get_context_usage()
        self.assertGreater(usage["window_tokens"], 0)
        self.assertGreaterEqual(usage["used_tokens"], 0)
        self.assertEqual(
            [item["key"] for item in usage["items"]],
            ["system", "hint", "tools", "persona", "memory", "conversation", "rag"],
        )
        self.assertGreater(usage["items"][0]["tokens"], 0)
        self.assertIn("percent", usage["items"][0])
        self.assertIn("session", usage)

    def test_context_usage_unknown_window_does_not_assume(self):
        self.friend.llm_adapter = FailingAdapter()
        usage = self.friend.get_context_usage()
        self.assertFalse(usage["window_known"])
        self.assertIsNone(usage["window_tokens"])
        self.assertIsNone(usage["used_percent"])
        self.assertIsNone(usage["items"][0]["percent"])

    def test_mainline_hint_can_be_overridden_and_reset(self):
        default_text = self.friend._mainline_hint()
        detail = self.friend.update_mainline_hint("这是我自定义的主线指令")
        self.assertEqual(self.friend._mainline_hint(), "这是我自定义的主线指令")
        self.assertTrue(detail["customized"])
        self.assertEqual(detail["text"], "这是我自定义的主线指令")
        self.assertTrue(self.friend.mainline_hint.config_path.exists())

        reloaded = self._new_friend()
        self.assertEqual(reloaded._mainline_hint(), "这是我自定义的主线指令")

        detail = reloaded.reset_mainline_hint()
        self.assertFalse(detail["customized"])
        self.assertEqual(detail["text"], default_text)
        self.assertFalse(reloaded.mainline_hint.config_path.exists())

    def test_update_persona_saves_prompt_and_adjustments(self):
        detail = self.friend.update_persona(
            "你是小虾，一个直率的朋友。",
            ["回答尽量简短", "称呼我为小明"],
        )

        self.assertEqual(self.friend.system_prompt, "你是小虾，一个直率的朋友。")
        self.assertEqual(
            [item["text"] for item in detail["adjustments"]],
            ["回答尽量简短", "称呼我为小明"],
        )
        self.assertIn("回答尽量简短", detail["rendered"])
        self.assertNotIn("你是小虾", detail["rendered"])
        self.assertIn("你是小虾", self.friend.build_system_block())
        self.assertGreater(detail["tokens"], 0)

        reloaded = self._new_friend()
        self.assertEqual(reloaded.system_prompt, "你是小虾，一个直率的朋友。")
        self.assertEqual(
            [item["text"] for item in reloaded.persona.adjustments],
            ["回答尽量简短", "称呼我为小明"],
        )

    def test_update_persona_rejects_invalid_input(self):
        with self.assertRaises(ValueError):
            self.friend.update_persona("   ", [])
        with self.assertRaises(ValueError):
            self.friend.update_persona("人格", ["长" * 201])
        with self.assertRaises(ValueError):
            self.friend.update_persona("人格", [f"调整{i}" for i in range(51)])

    def test_update_conversation_updates_and_deletes(self):
        self.friend.memory.append_message("user", "旧问题")
        self.friend.memory.append_message("ai", "旧回答")

        messages = self.friend.get_conversation_detail()["messages"]
        self.assertEqual([item["role"] for item in messages], ["user", "ai"])
        result = self.friend.update_conversation(
            [{"id": messages[0]["id"], "content": "改过的问题"}],
            [messages[1]["id"]],
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["deleted"], 1)

        history = self.friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "改过的问题")

        reloaded = self._new_friend()
        history = reloaded.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "改过的问题")

    def test_update_conversation_rejects_unknown_or_empty(self):
        self.friend.memory.append_message("user", "旧问题")
        message_id = self.friend.get_conversation_detail()["messages"][0]["id"]

        with self.assertRaises(ValueError):
            self.friend.update_conversation(
                [{"id": "missing", "content": "内容"}],
                [],
            )
        with self.assertRaises(ValueError):
            self.friend.update_conversation(
                [{"id": message_id, "content": "   "}],
                [],
            )
        with self.assertRaises(ValueError):
            self.friend.update_conversation([], ["missing"])
        with self.assertRaises(ValueError):
            self.friend.update_conversation(
                [{"id": message_id, "content": "新内容"}],
                ["missing"],
            )
        # 校验失败时不能留下半截修改
        self.assertEqual(
            self.friend.get_recent_history(10)[0]["content"],
            "旧问题",
        )

    def test_tool_and_rag_detail_shapes(self):
        tools = self.friend.get_tool_detail()
        self.assertEqual(tools["mainline_count"], len(tools["mainline"]))
        self.assertGreater(tools["branch_count"], 0)

        self.friend._last_rag_query = "你好"
        self.friend._last_rag_results = [
            {"source": "a.md", "score": 0.9, "text": "片段"}
        ]
        rag = self.friend.get_rag_context_detail()
        self.assertEqual(rag["last_query"], "你好")
        self.assertEqual(rag["last_results"][0]["source"], "a.md")

    def test_branch_tools_include_calendar_and_tasks(self):
        names = [
            tool["function"]["name"]
            for tool in self.friend._branch_tools()
        ]
        self.assertIn("add_calendar_event", names)
        self.assertIn("list_calendar_events", names)
        self.assertIn("add_scheduled_task", names)
        self.assertIn("list_scheduled_tasks", names)
        self.assertIn("wait", names)

    def test_scheduled_task_run_and_notify(self):
        self.friend.llm_adapter = StreamingTextAdapter("今天晴，20 度。")
        result = self.friend.run_scheduled_task("查一下今天的天气")
        self.assertEqual(result, "今天晴，20 度。")

        message = self.friend.notify_scheduled_task(
            {"name": "早上查天气", "id": "task-1"},
            result,
        )
        self.assertEqual(message["role"], "user")
        self.assertEqual(message["kind"], "scheduled_task")
        self.assertTrue(message["hidden"])
        history = self.friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[-1]["kind"], "scheduled_task")
        self.assertIn("早上查天气", history[-1]["content"])
        self.assertIn("今天晴", history[-1]["content"])
        self.assertEqual(self.friend.memory.get_visible_history(10), [])

    def test_scheduled_task_without_llm_raises(self):
        self.friend.llm_adapter = None
        with self.assertRaises(RuntimeError):
            self.friend.run_scheduled_task("查天气")
        with self.assertRaises(ValueError):
            self.friend.run_scheduled_task("   ")

    def test_system_prompt_passed_to_llm(self):
        adapter = RecordingAdapter()
        self.friend.llm_adapter = adapter

        result = self.friend.handle_message("你好")

        self.assertEqual(result["response"], "好的")
        self.assertIsNotNone(adapter.history)
        self.assertEqual(adapter.history[0]["role"], "system")
        self.assertIn("朋友", adapter.history[0]["content"])

    def test_llm_failure_is_reported(self):
        self.friend.llm_adapter = FailingAdapter()

        with self.assertRaises(RuntimeError) as ctx:
            self.friend.handle_message("你好")

        self.assertIn("模型调用失败", str(ctx.exception))
        self.assertIn("upstream boom", str(ctx.exception))
        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["user"])
        self.assertEqual(history[0]["content"], "你好")

    def test_missing_llm_backend_raises(self):
        self.friend.llm_adapter = None

        with self.assertRaises(RuntimeError) as ctx:
            self.friend.handle_message("你好")

        self.assertIn("未配置可用的 LLM 后端", str(ctx.exception))
        self.assertEqual(self.friend.get_recent_history(10), [])

    def test_legacy_markdown_profile_is_ignored(self):
        legacy_dir = self.tmp / "legacy-md"
        legacy_dir.mkdir()
        legacy = legacy_dir / "friend.md"
        legacy.write_text(
            "# 朋友设定\n\n- 名称：老明\n\n## 系统提示词\n\n你是老明。\n",
            encoding="utf-8",
        )

        profile = FriendProfile(str(legacy_dir / "friend.json"))
        self.assertEqual(profile.name, "小伴")
        self.assertIn("朋友", profile.system_prompt)
        self.assertTrue(legacy.exists())
        self.assertFalse((legacy_dir / "friend.md.bak").exists())
        self.assertTrue((legacy_dir / "friend.json").exists())

    def test_legacy_memory_json_is_ignored(self):
        legacy_dir = self.tmp / "legacy-memory"
        legacy_dir.mkdir()
        legacy = legacy_dir / "memory.json"
        legacy.write_text(
            json.dumps(
                {
                    "user_id": "u-1",
                    "chat_history": [{"role": "user", "content": "旧消息"}],
                    "memories": ["旧记忆"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        memory = MemoryManager(str(legacy_dir / "memory.md"))
        self.assertNotEqual(memory.get_user_id(), "u-1")
        self.assertEqual(memory.get_memories(), [])
        self.assertEqual(memory.get_recent_history(5), [])
        self.assertTrue(legacy.exists())
        self.assertFalse((legacy_dir / "memory.json.bak").exists())
        main = json.loads((legacy_dir / "main.json").read_text(encoding="utf-8"))
        self.assertEqual(main["messages"], [])

    def test_memory_markdown_history_is_not_loaded(self):
        legacy_dir = self.tmp / "legacy-md-memory"
        legacy_dir.mkdir()
        memory_md = legacy_dir / "memory.md"
        memory_md.write_text(
            "# 记忆\n\n- 用户 ID：u-9\n\n## 长期记忆\n\n> 重要的事\n\n"
            "## 对话历史\n\n### 用户 · 2026-12-11T10:00:00\n> 旧对话\n",
            encoding="utf-8",
        )

        memory = MemoryManager(str(memory_md))
        self.assertEqual(memory.get_recent_history(5), [])
        self.assertEqual(memory.get_memories(), ["重要的事"])
        # 不迁移、不改写旧文件
        self.assertIn("## 对话历史", memory_md.read_text(encoding="utf-8"))
        main = json.loads((legacy_dir / "main.json").read_text(encoding="utf-8"))
        self.assertEqual(main["messages"], [])

    def test_export_and_import_data(self):
        self.friend.handle_message("你好")
        export_path = self.tmp / "export.json"

        self.assertTrue(self.friend.export_data(str(export_path)))
        data = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["chat_history"]), 2)

        self.assertTrue(self.friend.import_data(str(export_path)))
        self.assertFalse(self.friend.import_data(str(self.tmp / "missing.json")))

    def test_mood_detection(self):
        self.assertEqual(self.friend.handle_message("今天很难过")["mood"], "sad")
        self.assertEqual(self.friend.handle_message("太开心了")["mood"], "happy")
        self.assertEqual(self.friend.handle_message("今天天气不错")["mood"], "neutral")

    def test_memory_editing(self):
        self.friend.memory.add_memory("喜欢猫")
        self.assertTrue(self.friend.edit_memory("喜欢猫", "喜欢狗"))
        self.assertIn("喜欢狗", self.friend.read_memory())
        self.assertFalse(self.friend.edit_memory("不存在的字符串", "x"))


if __name__ == "__main__":
    unittest.main()
