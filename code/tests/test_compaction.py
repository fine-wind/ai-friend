"""对话压缩触发测试：/compact 命令、上下文阈值、空闲超时。"""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.models.llm_adapter import LLMAdapter
from code.web import web_interface


class SummaryAdapter(LLMAdapter):
    """只返回固定摘要的适配器：用来验证压缩本身，不参与主线对话。"""

    kind = "static"

    def __init__(self, window=100000):
        super().__init__("static")
        self.window = window
        self.calls = []

    def can_use(self):
        return True

    def get_context_window(self, force=False):
        return self.window

    def generate(self, prompt, history=None):
        return "压缩摘要"

    def stream_chat(self, messages, tools=None):
        self.calls.append(messages)
        yield {"type": "text", "text": "压缩后的摘要"}


class CompactionTestCase(unittest.TestCase):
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
        self.adapter = SummaryAdapter()
        self.friend.llm_adapter = self.adapter

    def tearDown(self):
        self._tmp.cleanup()

    def _fill(self, count=8):
        for index in range(count):
            role = "user" if index % 2 == 0 else "ai"
            self.friend.memory.append_message(role, f"消息{index + 1}")

    # ---------- 手动压缩 ----------
    def test_compact_conversation_compresses_history(self):
        self._fill(8)

        result = self.friend.compact_conversation(reason="manual")

        self.assertTrue(result["ok"])
        self.assertEqual(result["source_count"], 4)
        self.assertEqual(result["summary"], "压缩后的摘要")
        self.assertEqual(result["reason"], "manual")
        history = self.friend.memory.get_recent_history(0)
        self.assertEqual(len(history), 5)
        self.assertEqual(history[0]["kind"], "distill_summary")
        self.assertEqual(history[0]["content"], "压缩后的摘要")
        self.assertEqual(
            [entry["content"] for entry in history[1:]],
            ["消息5", "消息6", "消息7", "消息8"],
        )
        # 摘要提示词里带上了要压缩的原对话
        prompt = self.adapter.calls[-1][-1]["content"]
        self.assertIn("消息1", prompt)
        self.assertNotIn("消息8", prompt)

    def test_compact_without_enough_messages_fails(self):
        self._fill(4)
        result = self.friend.compact_conversation(reason="manual")
        self.assertFalse(result["ok"])
        self.assertIn("没有可压缩", result["error"])
        # 原历史保持不变
        self.assertEqual(len(self.friend.memory.get_recent_history(0)), 4)

    def test_compact_without_llm_fails(self):
        self._fill(8)
        self.friend.llm_adapter = None
        result = self.friend.compact_conversation(reason="manual")
        self.assertFalse(result["ok"])
        self.assertIn("LLM", result["error"])

    # ---------- 阈值触发 ----------
    def test_threshold_trigger(self):
        self._fill(8)
        # 默认阈值 50%，这里把阈值调到 1% 保证触发
        self.friend.auto_compact_percent = 1

        result = self.friend.maybe_auto_compact()

        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "threshold")
        self.assertEqual(
            self.friend.memory.get_recent_history(0)[0]["kind"],
            "distill_summary",
        )
        # 刚压缩过、没继续增长时不会立刻再触发一次
        self.assertIsNone(self.friend.maybe_auto_compact())

    def test_threshold_not_reached(self):
        self._fill(8)
        self.friend.auto_compact_percent = 100
        self.assertIsNone(self.friend.maybe_auto_compact())
        self.assertEqual(len(self.friend.memory.get_recent_history(0)), 8)

    def test_threshold_zero_disables(self):
        self._fill(8)
        self.friend.auto_compact_percent = 0
        self.assertIsNone(self.friend.maybe_auto_compact())
        self.assertEqual(len(self.friend.memory.get_recent_history(0)), 8)

    # ---------- 空闲触发 ----------
    def test_idle_trigger(self):
        self._fill(8)
        now = datetime.now()

        # 才空闲 30 分钟（默认 60 分钟）：不触发
        self.assertIsNone(
            self.friend.maybe_idle_compact(now=now + timedelta(minutes=30))
        )

        result = self.friend.maybe_idle_compact(
            now=now + timedelta(minutes=61)
        )
        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "idle")
        self.assertEqual(
            self.friend.memory.get_recent_history(0)[0]["kind"],
            "distill_summary",
        )
        # 同一时刻再检查一次不会重复压缩
        self.assertIsNone(
            self.friend.maybe_idle_compact(now=now + timedelta(minutes=61))
        )

    def test_idle_zero_disables(self):
        self._fill(8)
        self.friend.idle_compact_minutes = 0
        self.assertIsNone(
            self.friend.maybe_idle_compact(
                now=datetime.now() + timedelta(hours=5)
            )
        )

    def test_idle_respects_custom_minutes(self):
        self._fill(8)
        self.friend.idle_compact_minutes = 10
        now = datetime.now()
        self.assertIsNotNone(
            self.friend.maybe_idle_compact(now=now + timedelta(minutes=11))
        )

    def test_idle_skips_when_nothing_to_compact(self):
        self._fill(2)
        now = datetime.now()
        self.assertIsNone(
            self.friend.maybe_idle_compact(now=now + timedelta(hours=2))
        )


class CompactionWebTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            web_interface.ChatHTTPRequestHandler,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self._test_tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._test_tmp.name)
        with web_interface._turn_lock:
            web_interface._current_turn = None
        web_interface._friend = AIFriend(
            memory_path=str(tmp / "memory.md"),
            profile_path=str(tmp / "friend.json"),
            branch_dir=str(tmp / "branches"),
            workspace_dir=str(tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        web_interface._friend.llm_adapter = SummaryAdapter()

    def tearDown(self):
        with web_interface._turn_lock:
            web_interface._current_turn = None
        if web_interface._friend is not None:
            web_interface._friend.close()
        web_interface._friend = None
        self._test_tmp.cleanup()

    def _get_json(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def _post(self, path, payload):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def _post_sse(self, path, payload):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.headers.get_content_type(), response.read().decode("utf-8")

    def _fill(self, count=8):
        for index in range(count):
            role = "user" if index % 2 == 0 else "ai"
            web_interface._friend.memory.append_message(
                role, f"消息{index + 1}"
            )

    def test_system_settings_include_compaction_fields(self):
        status, data = self._get_json("/api/system/settings")
        self.assertEqual(status, 200)
        self.assertEqual(data["auto_compact_percent"], 50)
        self.assertEqual(data["idle_compact_minutes"], 60)

        status, data = self._post(
            "/api/system/settings",
            {"auto_compact_percent": 70, "idle_compact_minutes": 15},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["auto_compact_percent"], 70)
        self.assertEqual(data["idle_compact_minutes"], 15)
        friend = web_interface._friend
        self.assertEqual(friend.auto_compact_percent, 70)
        self.assertEqual(friend.idle_compact_minutes, 15)

        # 0 表示关闭，允许保存
        status, data = self._post(
            "/api/system/settings",
            {"auto_compact_percent": 0, "idle_compact_minutes": 0},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["auto_compact_percent"], 0)
        self.assertEqual(data["idle_compact_minutes"], 0)

    def test_system_settings_reject_bad_compaction_values(self):
        status, _ = self._post(
            "/api/system/settings", {"auto_compact_percent": 101}
        )
        self.assertEqual(status, 400)
        status, _ = self._post(
            "/api/system/settings", {"idle_compact_minutes": -1}
        )
        self.assertEqual(status, 400)

    def test_slash_compact_command(self):
        self._fill(8)
        status, data = self._post("/api/chat", {"message": "/compact"})

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["history_changed"])
        self.assertEqual(data["source_count"], 4)
        self.assertIn("压缩", data["response"])
        history = web_interface._friend.memory.get_recent_history(0)
        self.assertEqual(history[0]["kind"], "distill_summary")
        self.assertEqual(len(history), 5)

    def test_chat_compact_endpoint(self):
        self._fill(8)
        status, data = self._post("/api/chat/compact", {})
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["history_changed"])
        self.assertEqual(
            web_interface._friend.memory.get_recent_history(0)[0]["kind"],
            "distill_summary",
        )

        self._fill(1)
        status, data = self._post("/api/chat/compact", {})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_slash_compact_stream(self):
        self._fill(8)
        content_type, body = self._post_sse(
            "/api/chat/stream", {"message": "/compact"}
        )
        self.assertEqual(content_type, "text/event-stream")
        self.assertIn('"history_changed": true', body)
        self.assertIn('"type": "done"', body)
        history = web_interface._friend.memory.get_recent_history(0)
        self.assertEqual(history[0]["kind"], "distill_summary")

    def test_slash_compact_without_enough_messages_returns_error(self):
        self._fill(2)
        content_type, body = self._post_sse(
            "/api/chat/stream", {"message": "/compact"}
        )
        self.assertEqual(content_type, "text/event-stream")
        self.assertIn('"type": "error"', body)
        self.assertEqual(len(web_interface._friend.memory.get_recent_history(0)), 2)


if __name__ == "__main__":
    unittest.main()
