"""SSE 流式对话、主线分叉与 RAG 上下文注入测试。"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import (
    AIFriend,
    BRANCH_HINT,
    _can_retry_without_tools,
    _is_tools_unsupported_error,
)
from code.core.rag import RAGIndex
from code.core.tools import ToolRegistry
from code.models.llm_adapter import LLMAdapter


def fake_embed(texts):
    vectors = []
    for text in texts:
        vectors.append([
            1.0 if "苹果" in text else 0.0,
            1.0 if "香蕉" in text else 0.0,
            0.1,
        ])
    return vectors


class DelegatingAdapter(LLMAdapter):
    """主线第一次调用分叉，分叉直接返回结果，主线再给最终回复。"""

    def __init__(self):
        super().__init__("fake")
        self.mainline_calls = 0
        self.branch_calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        system = str(messages[0].get("content", ""))
        if BRANCH_HINT in system:
            self.branch_calls += 1
            yield {"type": "text", "text": "现在时间已经查到了。"}
            return

        self.mainline_calls += 1
        if self.mainline_calls == 1:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "delegate_task",
                        "arguments": {"task": "查一下现在几点"},
                    }
                ],
            }
        else:
            yield {"type": "text", "text": "现在时间已经查到了。"}


class UnsupportedToolsAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("fake")
        self.calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        if tools:
            raise RuntimeError("tools unsupported")
        yield {"type": "text", "text": "普通回复"}


class RecordingAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("fake")
        self.messages: Optional[List[Dict[str, Any]]] = None

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.messages = messages
        yield {"type": "text", "text": "好的"}


class TimeoutAdapter(LLMAdapter):
    """请求等待超时：模型本身支持工具，不能误报成“不支持工具调用”。"""

    def __init__(self):
        super().__init__("fake")
        self.calls = 0
        self.tool_args = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        self.tool_args.append(tools)
        raise TimeoutError("timed out")


class CapturingAdapter(LLMAdapter):
    """记录最后一次 model 请求的适配器。"""

    def __init__(self, text="好的"):
        super().__init__("fake")
        self.text = text
        self.messages: Optional[List[Dict[str, Any]]] = None

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.messages = messages
        yield {"type": "text", "text": self.text}


class AskingAdapter(LLMAdapter):
    """主线通过 ask_user 向用户提问。"""

    def __init__(self):
        super().__init__("fake")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        yield {
            "type": "tool_calls",
            "tool_calls": [
                {
                    "id": "ask_1",
                    "name": "ask_user",
                    "arguments": {
                        "question": "你更喜欢哪个？",
                        "options": ["咖啡", "茶"],
                    },
                }
            ],
        }


class TraceAdapter(LLMAdapter):
    """主线带思考、回复、工具调用和工具结果的事件流。"""

    def __init__(self):
        super().__init__("fake")
        self.mainline_calls = 0
        self.requests = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.requests.append([dict(message) for message in messages])
        system = str(messages[0].get("content", "")) if messages else ""
        if BRANCH_HINT in system:
            yield {"type": "text", "text": "分支查到的结果"}
            return
        self.mainline_calls += 1
        if self.mainline_calls == 1:
            yield {"type": "reasoning", "text": "先想", "field": "reasoning_content"}
            yield {"type": "text", "text": "我先看看"}
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "trace_call",
                        "name": "delegate_task",
                        "arguments": {"task": "查一下现在几点"},
                    }
                ],
            }
        else:
            yield {"type": "reasoning", "text": "已经受理", "field": "reasoning_content"}
            yield {"type": "text", "text": "已经在处理了"}


class TraceAskAdapter(LLMAdapter):
    """主线先思考、说话，再调用 ask_user。"""

    def __init__(self):
        super().__init__("fake")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        yield {"type": "reasoning", "text": "要确认一下"}
        yield {"type": "text", "text": "需要你选一个"}
        yield {
            "type": "tool_calls",
            "tool_calls": [
                {
                    "id": "trace_ask",
                    "name": "ask_user",
                    "arguments": {
                        "question": "你更喜欢哪个？",
                        "options": ["咖啡", "茶"],
                    },
                }
            ],
            }


class DirectToolAdapter(LLMAdapter):
    """主线直接调用内置工具，不经过分叉。"""

    def __init__(self):
        super().__init__("fake")
        self.calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "save_1",
                        "name": "save_memory",
                        "arguments": {"content": "用户喜欢绿茶"},
                    }
                ],
            }
        else:
            yield {"type": "text", "text": "记住了"}


class ManyToolCallsAdapter(LLMAdapter):
    """主线连续调用多次工具后给出最终回复。"""

    def __init__(self, tool_rounds=5):
        super().__init__("fake")
        self.tool_rounds = tool_rounds
        self.calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self.tool_rounds:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": f"time_{self.calls}",
                        "name": "get_current_time",
                        "arguments": {},
                    }
                ],
            }
        else:
            yield {"type": "text", "text": "查完了"}


class MainlineDistillAdapter(LLMAdapter):
    """主线自己生成提炼结果，调用 distill 存盘，再读取最近一次提炼结果。"""

    def __init__(self, arguments=None):
        super().__init__("fake")
        self.arguments = {
            "keep_latest": 1,
            "instruction": "提炼后的总结",
            "content_count": 4,
        }
        self.arguments.update(arguments or {})
        self.mainline_calls = 0
        self.mainline_requests = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.mainline_calls += 1
        self.mainline_requests.append([dict(item) for item in messages])
        if self.mainline_calls == 1:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "distill_1",
                        "name": "distill",
                        "arguments": self.arguments,
                    }
                ],
            }
        elif self.mainline_calls == 2:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "read_distill_1",
                        "name": "read_distill",
                        "arguments": {},
                    }
                ],
            }
        else:
            yield {"type": "text", "text": "已经整理好了"}


class StopDialogueAdapter(LLMAdapter):
    """主线调用 stop 工具：不执行、不回传结果，本轮对话直接结束。"""

    def __init__(self):
        super().__init__("fake")
        self.mainline_calls = 0

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        self.mainline_calls += 1
        yield {"type": "text", "text": "先聊到这里，拜拜。"}
        yield {
            "type": "tool_calls",
            "tool_calls": [
                {"id": "stop_1", "name": "stop", "arguments": {}}
            ],
        }


class EchoMarkerAdapter(LLMAdapter):
    """模拟思考模型把消息编号标记复读进回复。"""

    def __init__(self):
        super().__init__("fake")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None):
        yield {"type": "text", "text": "[消息ID：deadbeef]\n模型回复"}


class StreamAndBranchTestCase(unittest.TestCase):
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
        wait = getattr(self.friend, "wait_for_branches", None)
        if callable(wait):
            wait(10)
        self._tmp.cleanup()

    def test_stop_tool_ends_dialogue_without_result(self):
        adapter = StopDialogueAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("晚安"))
        types = [event["type"] for event in events]

        self.assertIn("tool_start", types)
        self.assertNotIn("tool_result", types)
        self.assertIn("done", types)
        self.assertNotIn("error", types)
        self.assertEqual(adapter.mainline_calls, 1)

        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "先聊到这里，拜拜。")
        self.assertEqual(done["tool_calls"], [])

        history = self.friend.get_recent_history(10)
        self.assertEqual(history[-1]["role"], "ai")
        self.assertEqual(history[-1]["content"], "先聊到这里，拜拜。")
        steps = history[-1].get("steps") or []
        self.assertTrue(any(step.get("name") == "stop" for step in steps))

    def test_mainline_delegates_to_branch(self):
        adapter = DelegatingAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("现在几点了？"))
        types = [event["type"] for event in events]

        self.assertIn("tool_start", types)
        # 分叉工具的“已受理”不是真正的工具结果；结果等分支完成后作为
        # role=tool 的消息写回历史，所以这一步不发 tool_result 事件。
        self.assertNotIn("tool_result", types)
        self.assertIn("delta", types)
        self.assertIn("done", types)

        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "现在时间已经查到了。")
        self.assertEqual(done["tool_calls"][0]["name"], "delegate_task")
        # 分叉是异步的：主线只调用一轮工具，不等分支结果
        self.assertEqual(adapter.mainline_calls, 2)

        # 等后台分叉结束，结果会作为隐藏消息回到主线
        self.assertTrue(self.friend.wait_for_branches(10))
        self.assertEqual(adapter.branch_calls, 1)

        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history[:2]], ["user", "ai"])
        self.assertEqual(history[1]["content"], "现在时间已经查到了。")
        self.assertEqual(len(history), 3)
        self.assertEqual(history[2]["role"], "tool")
        self.assertEqual(history[2]["kind"], "branch_result")
        self.assertTrue(history[2]["hidden"])
        self.assertEqual(history[2]["tool_call_id"], "call_1")
        # 轮询模式：回写主线的只是完成通知，完整结果存在任务存储里
        entries = self.friend.branch_tasks.list()
        self.assertEqual(len(entries), 1)
        task_id = entries[0]["task_id"]
        self.assertEqual(entries[0]["status"], "done")
        self.assertEqual(entries[0]["result"], "现在时间已经查到了。")
        self.assertIn(task_id, history[2]["content"])
        self.assertIn("check_task", history[2]["content"])
        self.assertNotIn("现在时间已经查到了", history[2]["content"])

        checked = self.friend._check_task({"task_id": task_id})
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["status"], "done")
        self.assertEqual(checked["result"], "现在时间已经查到了。")
        missing = self.friend._check_task({"task_id": "no_such_id"})
        self.assertFalse(missing["ok"])

        built = self.friend._build_messages([])
        tool_messages = [
            item for item in built
            if item["role"] == "tool"
            and item["tool_call_id"] == "call_1"
        ]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn(task_id, tool_messages[0]["content"])
        self.assertIn("check_task", tool_messages[0]["content"])
        tool_index = built.index(tool_messages[0])
        tool_call = built[tool_index - 1]
        self.assertEqual(tool_call["role"], "assistant")
        self.assertEqual(tool_call["tool_calls"][0]["function"]["name"], "delegate_task")
        self.assertEqual(tool_call["tool_calls"][0]["id"], "call_1")
        self.assertIn("查一下现在几点", tool_call["tool_calls"][0]["function"]["arguments"])
        self.assertFalse(any(
            "现在时间已经查到了" in item["content"]
            for item in built
            if item["role"] == "system"
        ))

        visible = self.friend.memory.get_visible_history(10)
        self.assertEqual([entry["role"] for entry in visible], ["user", "ai"])

        records = list((self.tmp / "branches").glob("*.md"))
        self.assertEqual(len(records), 1)
        text = records[0].read_text(encoding="utf-8")
        self.assertIn("查一下现在几点", text)
        self.assertNotIn("深度", text)

    def test_branch_result_triggers_auto_turn(self):
        adapter = DelegatingAdapter()
        self.friend.llm_adapter = adapter
        triggers = []
        trigger_ids = []

        def capture(text, trigger_id=None):
            triggers.append(text)
            trigger_ids.append(trigger_id)

        self.friend.turn_trigger = capture

        list(self.friend.stream_message("现在几点了？"))
        self.assertTrue(self.friend.wait_for_branches(10))

        deadline = time.time() + 5
        while not triggers and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(triggers)
        self.assertEqual(triggers[0], "")
        self.assertTrue(trigger_ids[0])

    def test_branch_result_goes_to_queue(self):
        """注入入队回调后，分叉完成不再写隐藏后台消息，而是通知入队。"""
        adapter = DelegatingAdapter()
        self.friend.llm_adapter = adapter
        queued = []

        def capture(content, task_id):
            queued.append((content, task_id))

        self.friend.branch_result_enqueue = capture

        list(self.friend.stream_message("现在几点了？"))
        self.assertTrue(self.friend.wait_for_branches(10))

        deadline = time.time() + 5
        while not queued and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(queued)
        content, task_id = queued[0]
        self.assertIn(task_id, content)
        self.assertIn("check_task", content)
        self.assertNotIn("现在时间已经查到了", content)

        # 队列模式：主线历史里不再出现隐藏的 branch_result 消息
        history = self.friend.get_recent_history(10)
        self.assertFalse(
            any(entry.get("kind") == "branch_result" for entry in history)
        )

        # 完整结果仍存任务存储，check_task 可取
        entries = self.friend.branch_tasks.list()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "done")
        checked = self.friend._check_task({"task_id": task_id})
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["result"], "现在时间已经查到了。")

    def test_continuation_uses_tool_result_without_fake_user(self):
        adapter = CapturingAdapter()
        self.friend.llm_adapter = adapter
        self.friend.memory.append_message(
            "tool",
            "分支的真正输出",
            kind="branch_result",
            hidden=True,
            task_id="branch_1",
            tool_call_id="call_1",
            tool_name="delegate_task",
            tool_arguments={"task": "查一下"},
        )

        events = list(self.friend.stream_message(
            "",
            continuation=True,
            background_turn=True,
        ))
        self.assertTrue(any(event["type"] == "done" for event in events))

        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["tool", "ai"])
        self.assertEqual(history[0]["content"], "分支的真正输出")
        self.assertFalse(any(
            entry.get("kind") == "auto_trigger" for entry in history
        ))
        self.assertEqual(adapter.messages[-1]["role"], "tool")
        self.assertEqual(adapter.messages[-1]["content"], "分支的真正输出")
        self.assertEqual(adapter.messages[-2]["role"], "assistant")
        self.assertEqual(
            adapter.messages[-2]["tool_calls"][0]["id"], "call_1"
        )

    def test_continuation_moves_trigger_to_end(self):
        adapter = CapturingAdapter()
        self.friend.llm_adapter = adapter
        background = self.friend.memory.append_message(
            "user",
            "[定时任务完成] 后台结果",
            kind="scheduled_task",
            hidden=True,
        )
        self.friend.memory.append_message("ai", "中间回复")
        list(self.friend.stream_message(
            "",
            continuation=True,
            background_turn=True,
            trigger_id=background["id"],
        ))
        self.assertEqual(adapter.messages[-1]["role"], "user")
        self.assertIn(
            '<background_event kind="scheduled_task">',
            adapter.messages[-1]["content"],
        )

    def test_tools_unsupported_falls_back(self):
        adapter = UnsupportedToolsAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("你好"))
        types = [event["type"] for event in events]

        self.assertIn("warning", types)
        self.assertIn("done", types)
        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "普通回复")
        self.assertEqual(adapter.calls, 2)

    def test_timeout_is_not_reported_as_tools_unsupported(self):
        adapter = TimeoutAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("你好"))
        types = [event["type"] for event in events]

        self.assertNotIn("warning", types)
        self.assertEqual(adapter.calls, 1)
        self.assertTrue(adapter.tool_args[0])
        error = next(event for event in events if event["type"] == "error")
        self.assertIn("超时", error["error"])
        self.assertNotIn("不支持工具调用", error["error"])
        self.assertTrue(error["retryable"])
        self.assertFalse(any(
            "模型不支持工具调用" in json.dumps(event, ensure_ascii=False)
            for event in events
        ))

    def test_only_real_tools_rejection_falls_back(self):
        empty = {"text": [], "tool_calls": [], "thinking": []}
        self.assertTrue(_is_tools_unsupported_error(
            RuntimeError("tools unsupported")
        ))
        self.assertTrue(_is_tools_unsupported_error(
            RuntimeError("HTTP 400：model does not support tools")
        ))
        self.assertFalse(_is_tools_unsupported_error(TimeoutError("timed out")))
        self.assertFalse(_is_tools_unsupported_error(
            RuntimeError("HTTP 500：tool backend crashed")
        ))
        self.assertFalse(_is_tools_unsupported_error(
            RuntimeError("HTTP 401：invalid api key for tools")
        ))
        self.assertFalse(_is_tools_unsupported_error(
            RuntimeError("HTTP 400：request timed out while loading tools")
        ))
        self.assertFalse(_is_tools_unsupported_error(
            RuntimeError("connection reset")
        ))
        self.assertTrue(_can_retry_without_tools(
            True, empty, RuntimeError("HTTP 400：model does not support tools")
        ))
        self.assertFalse(_can_retry_without_tools(
            True, {"thinking": ["先想"]}, RuntimeError("tools unsupported")
        ))
        self.assertFalse(_can_retry_without_tools(
            False, empty, RuntimeError("tools unsupported")
        ))

    def test_user_message_is_stored_before_reply(self):
        self.friend.llm_adapter = RecordingAdapter()

        generator = self.friend.stream_message("先存我")
        first = next(generator)
        self.assertIn(first["type"], ("delta", "done"))

        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["user"])
        self.assertEqual(history[0]["content"], "先存我")
        stored = self.friend.conversation_store.load_messages("main")
        self.assertEqual(stored[0]["content"], "先存我")
        generator.close()

    def test_mainline_asks_with_options(self):
        self.friend.llm_adapter = AskingAdapter()

        events = list(self.friend.stream_message("帮我选一个"))
        types = [event["type"] for event in events]
        self.assertIn("ask", types)
        self.assertIn("done", types)

        ask = next(event for event in events if event["type"] == "ask")
        self.assertEqual(ask["question"], "你更喜欢哪个？")
        self.assertEqual(ask["options"], ["咖啡", "茶"])

        done = next(event for event in events if event["type"] == "done")
        self.assertTrue(done["awaiting_answer"])

        history = self.friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["user", "ai"])
        self.assertEqual(history[1]["content"], "你更喜欢哪个？")
        self.assertEqual(history[1]["options"], ["咖啡", "茶"])
        self.assertFalse(history[1]["answered"])

        stored = self.friend.conversation_store.load_messages("main")
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[1]["options"], ["咖啡", "茶"])
        self.assertFalse((self.tmp / "memory.md").exists())

        # 刷新后重新加载：未回答的提问仍带选项
        reloaded = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        reloaded_history = reloaded.get_recent_history(10)
        self.assertEqual(reloaded_history[1]["options"], ["咖啡", "茶"])
        self.assertFalse(reloaded_history[1]["answered"])

        # 用户选择后作为普通消息并入主线，并标记提问已答
        reloaded.llm_adapter = RecordingAdapter()
        list(reloaded.stream_message("咖啡"))

        history = reloaded.get_recent_history(10)
        self.assertEqual(
            [entry["role"] for entry in history],
            ["user", "ai", "user", "ai"],
        )
        self.assertEqual(history[2]["content"], "咖啡")
        self.assertTrue(history[1]["answered"])

    def test_mainline_tool_trace_is_serialized(self):
        adapter = TraceAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("现在几点了？"))
        thinking = "".join(
            event["text"] for event in events if event["type"] == "thinking"
        )
        self.assertEqual(thinking, "先想已经受理")
        self.assertTrue(
            any(event["type"] == "tool_start" for event in events)
        )
        self.assertFalse(
            any(event["type"] == "tool_result" for event in events)
        )

        history = self.friend.get_recent_history(0)
        ai = next(
            entry for entry in history
            if entry["role"] == "ai" and entry.get("steps")
        )
        self.assertEqual(ai["content"], "我先看看已经在处理了")
        self.assertEqual(
            [step["type"] for step in ai["steps"]],
            [
                "thinking",
                "message",
                "tool_call",
                "thinking",
                "message",
            ],
        )
        self.assertEqual(ai["steps"][0]["text"], "先想")
        self.assertEqual(ai["steps"][1]["text"], "我先看看")
        self.assertEqual(ai["steps"][2]["name"], "delegate_task")
        self.assertEqual(ai["steps"][3]["text"], "已经受理")
        self.assertEqual(ai["steps"][4]["text"], "已经在处理了")

        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["steps"], ai["steps"])

        # 带 tools 的请求要把思考内容回传，否则 DeepSeek 等会报 400
        mainline_requests = [
            request for request in adapter.requests
            if BRANCH_HINT not in str(request[0].get("content", ""))
        ]
        assistant_call = next(
            message for message in mainline_requests[1]
            if message.get("tool_calls")
        )
        self.assertEqual(assistant_call["reasoning_content"], "先想")

        # 步骤只用于页面展示，重新加载后仍保留；发给模型的历史只含正文
        reloaded = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        reloaded_ai = next(
            entry for entry in reloaded.get_recent_history(0)
            if entry["role"] == "ai" and entry.get("steps")
        )
        self.assertEqual(reloaded_ai["steps"], ai["steps"])
        session_text = "\n".join(
            str(message.get("content") or "")
            for message in reloaded._session_messages()
        )
        self.assertIn("我先看看已经在处理了", session_text)
        self.assertNotIn("先想", session_text)

        built = reloaded._build_messages([])
        built_ai = next(
            message for message in built
            if message["role"] == "assistant"
            and message["content"].endswith("我先看看已经在处理了")
        )
        self.assertEqual(built_ai["content"], "我先看看已经在处理了")
        self.assertNotIn("[消息ID：", built_ai["content"])
        self.assertEqual(
            built_ai["reasoning_content"],
            "先想\n\n已经受理",
        )

    def test_ask_trace_and_persistence(self):
        self.friend.llm_adapter = TraceAskAdapter()

        events = list(self.friend.stream_message("帮我选一个"))
        ask = next(event for event in events if event["type"] == "ask")
        self.assertEqual(
            [step["type"] for step in ask["steps"]],
            ["thinking", "message", "tool_call"],
        )

        history = self.friend.get_recent_history(10)
        ask_entry = history[1]
        self.assertEqual(ask_entry["steps"], ask["steps"])
        self.assertEqual(ask_entry["options"], ["咖啡", "茶"])
        self.assertFalse(ask_entry["answered"])

        reloaded = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        self.assertEqual(
            reloaded.get_recent_history(10)[1]["steps"],
            ask["steps"],
        )

    def test_plain_reply_has_no_steps(self):
        self.friend.llm_adapter = RecordingAdapter()
        list(self.friend.stream_message("你好"))
        history = self.friend.get_recent_history(10)
        self.assertNotIn("steps", history[-1])

    def test_echoed_message_id_is_not_stored(self):
        self.friend.llm_adapter = EchoMarkerAdapter()
        events = list(self.friend.stream_message("你好"))
        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "模型回复")

        history = self.friend.get_recent_history(10)
        self.assertEqual(history[-1]["content"], "模型回复")
        for step in history[-1].get("steps", []):
            if step.get("type") == "message":
                self.assertEqual(step["text"], "模型回复")

    def test_leaked_message_id_is_cleaned_when_loading_history(self):
        self.friend.memory.replace_history([
            {
                "id": "legacy-ai",
                "timestamp": "",
                "role": "ai",
                "content": "[消息ID：deadbeef]\n旧回复",
                "steps": [
                    {
                        "type": "message",
                        "text": "[消息ID：deadbeef]\n旧回复",
                    }
                ],
            }
        ])
        reloaded = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        history = reloaded.get_recent_history(10)
        self.assertEqual(history[0]["content"], "旧回复")
        self.assertEqual(history[0]["steps"][0]["text"], "旧回复")

    def test_mainline_has_all_tools(self):
        tools = [
            tool["function"]["name"]
            for tool in self.friend._mainline_tools()
        ]
        for name in (
            "delegate_task",
            "ask_user",
            "distill",
            "get_current_time",
            "search_memory",
            "save_memory",
            "list_files",
            "run_command",
            "add_calendar_event",
            "add_scheduled_task",
        ):
            self.assertIn(name, tools)

    def test_branch_does_not_get_mainline_only_tools(self):
        names = [
            tool["function"]["name"]
            for tool in self.friend._branch_tools()
        ]
        for name in ("delegate_task", "ask_user", "distill"):
            self.assertNotIn(name, names)
        self.assertIn("search_memory", names)

    def test_branch_cannot_delegate(self):
        names = [
            tool["function"]["name"]
            for tool in self.friend._branch_tools()
        ]
        self.assertNotIn("delegate_task", names)
        self.assertNotIn("search_deep_memory", names)
        self.assertIn("list_files", names)
        self.assertIn("run_command", names)

        result = json.loads(self.friend._delegate({"task": ""}, []))
        self.assertFalse(result["ok"])

    def test_mainline_uses_builtin_tool_directly(self):
        adapter = DirectToolAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("记住我喜欢绿茶"))
        types = [event["type"] for event in events]
        self.assertIn("tool_start", types)
        self.assertIn("tool_result", types)

        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "记住了")
        self.assertEqual(done["tool_calls"][0]["name"], "save_memory")
        self.assertIn("用户喜欢绿茶", self.friend.memory.get_memories())
        self.assertEqual(adapter.calls, 2)

    def test_mainline_can_exceed_four_tool_rounds(self):
        adapter = ManyToolCallsAdapter(tool_rounds=5)
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message("多查几次时间"))
        done = next(event for event in events if event["type"] == "done")

        self.assertEqual(done["response"], "查完了")
        self.assertEqual(adapter.calls, 6)
        self.assertEqual(len(done["tool_calls"]), 5)

    def test_mainline_distill_saves_record_and_reads_latest(self):
        entries = [
            self.friend.memory.append_message("user", "消息B"),
            self.friend.memory.append_message("ai", "消息C"),
            self.friend.memory.append_message("user", "消息D"),
            self.friend.memory.append_message("ai", "消息E"),
        ]
        adapter = MainlineDistillAdapter({"keep_latest": 1})
        self.friend.llm_adapter = adapter
        old_session_id = self.friend.memory.get_session()["id"]

        events = list(self.friend.stream_message("消息A"))
        done = next(event for event in events if event["type"] == "done")
        self.assertTrue(done["history_changed"])
        self.assertEqual(adapter.mainline_calls, 3)
        self.assertEqual(done["response"], "已经整理好了")
        self.assertEqual(
            self.friend.memory.get_session()["id"],
            old_session_id,
        )
        self.assertEqual(self.friend.memory.get_session()["session_id"], "main")

        # 提炼压缩主会话：压缩摘要写回主会话并代替被压缩的原消息，
        # 最后一条保留在摘要后面；被压缩的前缀归档为历史会话。
        history = self.friend.get_recent_history(0)
        self.assertEqual(
            [entry["content"] for entry in history],
            ["提炼后的总结", "消息A", "已经整理好了"],
        )
        summary_entry = history[0]
        self.assertEqual(summary_entry["kind"], "distill_summary")
        self.assertEqual(summary_entry["role"], "ai")
        self.assertEqual(
            summary_entry["distill"]["source_ids"],
            [entry["id"] for entry in entries],
        )
        self.assertEqual(summary_entry["distill"]["source_count"], 4)
        archived_session_id = summary_entry["distill"]["archived_session_id"]
        self.assertTrue(archived_session_id)
        record_files = list(self.friend.distill_dir.glob("*.json"))
        self.assertEqual(len(record_files), 1)
        record = json.loads(record_files[0].read_text(encoding="utf-8"))
        self.assertEqual(record["提炼"], "提炼后的总结")
        self.assertEqual(
            [item["content"] for item in record["原内容"]],
            ["消息B", "消息C", "消息D", "消息E"],
        )
        self.assertEqual(record["summary_message_id"], summary_entry["id"])
        self.assertEqual(
            record["source_message_ids"], [entry["id"] for entry in entries]
        )
        self.assertEqual(record["source_count"], 4)
        self.assertEqual(
            record["archived_session_id"], archived_session_id
        )
        archived = self.friend.archive_store.read(archived_session_id)
        self.assertEqual(
            [item["content"] for item in archived["messages"]],
            ["消息B", "消息C", "消息D", "消息E"],
        )

        # 第二轮模型请求里既有 distill 保存提示，也有 read_distill 返回的总结。
        latest = "\n".join(
            str(item.get("content") or "")
            for item in adapter.mainline_requests[1]
        )
        self.assertIn("read_distill", latest)
        self.assertIn("已归档为历史会话", latest)

        # 第三轮请求才拿到 read_distill 的结果。
        read_result_text = "\n".join(
            str(item.get("content") or "")
            for item in adapter.mainline_requests[2]
        )
        self.assertIn("提炼后的总结", read_result_text)
        self.assertNotIn("[消息ID：", read_result_text)
        tool_messages = [
            item for item in adapter.mainline_requests[1]
            if item.get("role") == "tool"
        ]
        tool_data = json.loads(tool_messages[-1]["content"])
        self.assertTrue(tool_data["ok"])
        self.assertEqual(tool_data["time"], record_files[0].stem)
        self.assertNotIn("raw", tool_data)
        self.assertNotIn("source_ids", tool_data)
        self.assertNotIn("short_id", tool_data)

        # 下一轮（同一条主会话）不再携带被提炼的 b/c/d/e；需要时仍可用工具读取。
        recorder = RecordingAdapter()
        self.friend.llm_adapter = recorder
        list(self.friend.stream_message("继续"))
        next_text = "\n".join(
            str(item.get("content") or "")
            for item in recorder.messages
        )
        self.assertNotIn("消息B", next_text)
        self.assertIn("消息A", next_text)
        # 下一轮请求直接带着压缩摘要（并标明来源数量），不再带被压缩的原文。
        self.assertIn("此前对话的压缩摘要", next_text)
        self.assertIn("提炼后的总结", next_text)

        reloaded = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            branch_dir=str(self.tmp / "branches"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        reloaded_history = reloaded.get_recent_history(10)
        self.assertEqual(
            [item["content"] for item in reloaded_history],
            ["提炼后的总结", "消息A", "已经整理好了", "继续", "好的"],
        )
        self.assertEqual(reloaded_history[0]["kind"], "distill_summary")
        reread = json.loads(reloaded.tools.execute("read_distill", {"raw": True}))
        self.assertTrue(reread["ok"])
        self.assertEqual(
            [item["content"] for item in reread["raw"]],
            ["消息B", "消息C", "消息D", "消息E"],
        )

    def test_no_llm_emits_setup_error(self):
        self.friend.llm_adapter = None
        events = list(self.friend.stream_message("你好"))
        self.assertEqual(events[0]["type"], "error")
        self.assertTrue(events[0]["needs_setup"])

    def test_rag_context_injected(self):
        knowledge_dir = self.tmp / "knowledge"
        knowledge_dir.mkdir()
        (knowledge_dir / "fruit.md").write_text(
            "苹果是一种红色的水果。", encoding="utf-8"
        )

        rag = RAGIndex(str(knowledge_dir), str(self.tmp / "rag_index.json"))
        rag.configure(fake_embed, "fake-embed", "")
        rag.rebuild()

        adapter = RecordingAdapter()
        self.friend.llm_adapter = adapter
        self.friend.rag = rag
        self.friend.rag_enabled = True
        self.friend.embedding_model = "fake-embed"
        self.friend.tools = ToolRegistry(self.friend.memory, rag)
        self.friend._tool_definitions = self.friend._mainline_tools()

        events = list(self.friend.stream_message("苹果是什么颜色？"))
        types = [event["type"] for event in events]
        self.assertIn("context", types)

        context = next(event for event in events if event["type"] == "context")
        self.assertEqual(context["sources"][0]["source"], "fruit.md")

        # 检索结果附在本次会话的最后一条用户消息里，不污染前面几条系统消息
        system_messages = []
        for item in adapter.messages:
            if item["role"] != "system":
                break
            system_messages.append(item)
        self.assertTrue(system_messages)
        for item in system_messages:
            self.assertNotIn("苹果是一种红色的水果", item["content"])
        last_user = [
            item for item in adapter.messages if item["role"] == "user"
        ][-1]
        self.assertIn("苹果是一种红色的水果", last_user["content"])
        self.assertIn("知识库检索结果", last_user["content"])


if __name__ == "__main__":
    unittest.main()
