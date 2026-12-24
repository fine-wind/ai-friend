"""Web API 集成测试（使用随机空闲端口，不依赖外部服务）。"""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.llm_settings import LLMSettingsStore
from code.core.friend_profile import FriendProfile
from code.models.llm_adapter import LLMAdapter
from code.web import web_interface


class StaticAdapter(LLMAdapter):
    """测试用固定回复适配器。"""

    kind = "static"

    def __init__(self):
        super().__init__("static")

    def can_use(self):
        return True

    def get_context_window(self, force=False):
        return 16000

    def generate(self, prompt, history=None):
        return f"回复：{prompt}"


class FailingAdapter(LLMAdapter):
    """测试用失败适配器。"""

    def __init__(self):
        super().__init__("failing")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        raise RuntimeError("模型服务不可用")


class StreamingAdapter(LLMAdapter):
    """测试用 SSE 流式适配器。"""

    kind = "streaming"

    def __init__(self):
        super().__init__("streaming")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return "流式回复"

    def stream_chat(self, messages, tools=None):
        yield {"type": "text", "text": "流式"}
        yield {"type": "text", "text": "回复"}


class SlowAdapter(StreamingAdapter):
    """测试用可阻塞的流式适配器。"""

    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def stream_chat(self, messages, tools=None):
        self.started.set()
        self.release.wait(timeout=10)
        yield {"type": "text", "text": "慢回复"}


class WebAPITestCase(unittest.TestCase):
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
        web_interface._friend.llm_adapter = StaticAdapter()
        web_interface._settings = LLMSettingsStore(
            str(tmp / "llm.json")
        )

    def tearDown(self):
        with web_interface._turn_lock:
            web_interface._current_turn = None
        if web_interface._scheduler is not None:
            web_interface._scheduler.stop()
            web_interface._scheduler = None
        if web_interface._friend is not None:
            web_interface._friend.close()
        web_interface._friend = None
        web_interface._settings = None
        self._test_tmp.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return response.status, response.headers.get_content_type(), response.read()

    def _get_json(self, path):
        status, _, body = self._get(path)
        return status, json.loads(body.decode("utf-8"))

    def _post(self, path, payload):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def test_index_page(self):
        status, content_type, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        text = body.decode("utf-8")
        self.assertIn("AI 朋友", text)
        self.assertIn("上下文情况", text)
        self.assertIn('id="contextModal"', text)
        self.assertIn('href="/planner"', text)
        self.assertIn('id="queuePanel"', text)
        self.assertIn('id="queueInput"', text)
        self.assertIn('id="queueSendBtn"', text)
        self.assertIn('id="attachBtn"', text)
        self.assertIn('id="fileInput"', text)
        self.assertIn('id="attachmentBar"', text)
        self.assertIn('id="sendBtn"', text)
        self.assertIn('id="stopBtn"', text)
        self.assertIn('data-mode="send"', text)
        self.assertIn("stopActiveTurn", text)
        self.assertIn("interjectQueuedMessage", text)
        self.assertIn("queueSendBtn.disabled = false", text)
        self.assertIn("retryLastMessage", text)
        self.assertIn("context_usage", text)
        self.assertIn('id="newConversationBtn"', text)
        self.assertNotIn("data.auto_turn_id", text)
        self.assertNotIn("autoTurnId", text)
        self.assertIn('点击开启新会话', text)
        self.assertIn('id="historySidebar"', text)
        self.assertIn('class="app-body"', text)
        self.assertIn('id="sidebarToggle"', text)
        self.assertIn('id="historyList"', text)
        self.assertIn('id="currentSessionBtn"', text)
        self.assertIn('id="historyBanner"', text)
        self.assertIn('id="backToCurrentBtn"', text)
        self.assertIn('history-delete-btn', text)
        self.assertIn('sidebar-collapsed', text)
        self.assertIn('/api/history/sessions/delete', text)
        self.assertNotIn("wrapup_done", text)

    def test_settings_page(self):
        status, content_type, body = self._get("/settings")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        text = body.decode("utf-8")
        self.assertIn("LLM 后端", text)
        self.assertIn("朋友设定", text)
        self.assertIn("系统设定", text)
        self.assertIn("发送消息快捷键", text)
        self.assertIn("是否动态更新会话标题", text)
        self.assertIn('id="dynamicSessionTitle"', text)
        self.assertIn('id="saveSystemBtn"', text)
        self.assertIn('aria-controls="systemBody"', text)
        self.assertIn("小黑板内容长度", text)
        self.assertIn("小黑板内容最大长度", text)
        self.assertNotIn("记忆块预览占上下文窗口的百分比", text)
        self.assertNotIn("人格", text)
        self.assertNotIn("会话压缩阈值", text)
        self.assertIn("Embedding / RAG", text)
        self.assertIn("MCP 工具", text)
        self.assertIn('aria-controls="mcpBody"', text)
        self.assertIn('class="card-header"', text)
        self.assertIn('href="/planner"', text)
        # 朋友设定应位于 LLM 后端之上，且各块都可折叠
        self.assertLess(
            text.index('aria-controls="friendBody"'),
            text.index('aria-controls="llmBody"'),
        )
        # 发送快捷键已经从「朋友设定」移到「系统设定」卡片里
        self.assertLess(
            text.index('aria-controls="systemBody"'),
            text.index('id="sendKey"'),
        )
        self.assertLess(
            text.index('id="sendKey"'),
            text.index('aria-controls="memoryBody"'),
        )
        friend_body = text[text.index('id="friendBody"'):text.index('aria-controls="systemBody"')]
        self.assertNotIn('id="sendKey"', friend_body)

    def test_health(self):
        status, data = self._get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertIn("friend_name", data)
        self.assertIn("memory", data)
        self.assertNotIn("trigger_tokens", data["memory"])
        self.assertIn("workspace", data)
        self.assertIn("root", data["workspace"])
        self.assertTrue(data["has_llm"])

    def test_llm_config_initial(self):
        status, data = self._get_json("/api/llm/config")
        self.assertEqual(status, 200)
        self.assertEqual(data["config"]["backend"], "")
        self.assertFalse(data["config"]["api_key_set"])
        self.assertIsNotNone(data["current"])

    def test_llm_models(self):
        with patch.object(web_interface, "list_models", return_value=["m1", "m2"]):
            status, data = self._post(
                "/api/llm/models",
                {"backend": "openai", "base_url": "http://127.0.0.1:9999"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["models"], ["m1", "m2"])

    def test_llm_models_invalid_backend(self):
        status, data = self._post("/api/llm/models", {"backend": "bogus"})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_save_llm_config_does_not_expose_key(self):
        adapter = StaticAdapter()
        with patch.object(web_interface._friend, "configure_llm", return_value=adapter):
            status, data = self._post(
                "/api/llm/config",
                {
                    "backend": "openai",
                    "base_url": "http://127.0.0.1:9999",
                    "model": "m1",
                    "api_key": "secret-key",
                },
            )

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["config"]["api_key_set"])
        self.assertNotIn("secret-key", json.dumps(data, ensure_ascii=False))
        self.assertEqual(web_interface._settings.get_api_key(), "secret-key")

        status, config = self._get_json("/api/llm/config")
        self.assertEqual(status, 200)
        self.assertNotIn("secret-key", json.dumps(config, ensure_ascii=False))

    def test_save_llm_config_requires_model_for_openai(self):
        status, data = self._post(
            "/api/llm/config",
            {"backend": "openai", "base_url": "http://127.0.0.1:9999", "model": ""},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_save_llm_config_persists_thinking_settings(self):
        adapter = StaticAdapter()
        with patch.object(
            web_interface._friend, "configure_llm", return_value=adapter
        ) as configure:
            status, data = self._post(
                "/api/llm/config",
                {
                    "backend": "openai",
                    "base_url": "http://127.0.0.1:9999",
                    "model": "m1",
                    "thinking_enabled": False,
                    "thinking_level": "xhigh",
                },
            )

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        kwargs = configure.call_args.kwargs
        self.assertFalse(kwargs["thinking_enabled"])
        self.assertEqual(kwargs["thinking_level"], "xhigh")
        self.assertFalse(data["config"]["thinking_enabled"])
        self.assertEqual(data["config"]["thinking_level"], "xhigh")

    def test_save_llm_config_rejects_invalid_thinking_level(self):
        status, data = self._post(
            "/api/llm/config",
            {
                "backend": "openai",
                "base_url": "http://127.0.0.1:9999",
                "model": "m1",
                "thinking_level": "medium",
            },
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_clear_llm_config(self):
        web_interface._settings.save("openai", "http://127.0.0.1:9999", "m1", "k")
        config_path = web_interface._settings.config_path

        status, data = self._post("/api/llm/clear", {})

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(web_interface._settings.data, {})
        self.assertIsNone(web_interface._friend.llm_adapter)
        self.assertFalse(config_path.exists())

    def test_chat_without_llm_returns_setup_error(self):
        web_interface._friend.llm_adapter = None

        status, data = self._post("/api/chat", {"message": "你好"})

        self.assertEqual(status, 503)
        self.assertFalse(data["success"])
        self.assertTrue(data["needs_setup"])

    def test_chat_and_history(self):
        status, data = self._post("/api/chat", {"message": "你好"})
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["response"])

        status, history = self._get_json("/api/history?limit=10")
        self.assertEqual(status, 200)
        self.assertEqual([entry["role"] for entry in history["history"]][-2:], ["user", "ai"])

    def test_slash_new_is_a_normal_message_not_a_new_session(self):
        web_interface._friend.memory.append_message("user", "旧消息")
        before = web_interface._friend.memory.get_session()["id"]

        status, data = self._post("/api/chat", {"message": "/new"})

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(web_interface._friend.memory.get_session()["id"], before)
        contents = [
            entry["content"]
            for entry in web_interface._friend.memory.get_recent_history(0)
        ]
        self.assertIn("旧消息", contents)
        self.assertIn("/new", contents)

    def test_new_conversation_endpoint_backs_up_and_waits_for_operator(self):
        web_interface._friend.memory.append_message("user", "旧消息")
        before = web_interface._friend.memory.get_session()["id"]

        status, data = self._post("/api/chat/new", {})

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertNotIn("summary_pending", data)
        self.assertNotIn("summary_error", data)
        self.assertIn("已备份旧对话", data["message"])
        self.assertNotIn("后台总结", data["message"])
        self.assertTrue(Path(data["backup"]).is_file())
        self.assertNotEqual(web_interface._friend.memory.get_session()["id"], before)
        for key in ("auto_started", "auto_prompt", "auto_turn_id", "auto_error"):
            self.assertNotIn(key, data)

        # 即使配置了 LLM，新会话也不会自动写入消息或启动回复。
        time.sleep(0.1)
        history = web_interface._friend.memory.get_recent_history(0)
        self.assertEqual(history, [])
        with web_interface._turn_lock:
            self.assertIsNone(web_interface._current_turn)
        status, chat_status = self._get_json("/api/chat/status")
        self.assertEqual(status, 200)
        self.assertFalse(chat_status["active"])

        # 操作者自己发送消息后，才按正常聊天流程落盘并回复。
        manual_prompt = "查一下最近事项，看看哪些值得关注、需要准备、需要进行的事情。"
        status, reply = self._post("/api/chat", {"message": manual_prompt})
        self.assertEqual(status, 200)
        self.assertTrue(reply["success"])
        history = web_interface._friend.memory.get_recent_history(0)
        self.assertEqual([entry["role"] for entry in history], ["user", "ai"])
        self.assertEqual(history[0]["content"], manual_prompt)
        self.assertEqual(history[-1]["content"], f"回复：{manual_prompt}")
        self.assertTrue(web_interface._friend.wait_for_branches(5))
        # 不再自动总结：没有 distill 记录生成。
        distill_dir = Path(self._test_tmp.name) / "distill"
        self.assertEqual(
            list(distill_dir.glob("*.json")) if distill_dir.exists() else [],
            [],
        )

        # 旧对话已经归档，左侧列表可以从归档文件直接读取它。
        status, listing = self._get_json("/api/history/sessions")
        self.assertEqual(status, 200)
        self.assertTrue(listing["success"])
        self.assertEqual(listing["total"], 1)
        archived = listing["sessions"][0]
        self.assertEqual(archived["title"], "旧消息")
        self.assertEqual(archived["message_count"], 1)
        status, detail = self._get_json(
            f"/api/history/sessions/{archived['id']}?include_hidden=1"
        )
        self.assertEqual(status, 200)
        self.assertTrue(detail["success"])
        self.assertEqual(
            [item["content"] for item in detail["session"]["messages"]],
            ["旧消息"],
        )

    def test_new_conversation_without_llm_still_starts_empty(self):
        original = web_interface._friend.llm_adapter
        web_interface._friend.llm_adapter = None
        try:
            status, data = self._post("/api/chat/new", {})
        finally:
            web_interface._friend.llm_adapter = original

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        for key in ("auto_started", "auto_prompt", "auto_turn_id", "auto_error"):
            self.assertNotIn(key, data)
        self.assertEqual(web_interface._friend.memory.get_recent_history(0), [])

    def test_history_sessions_api_reads_archive_files(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "第一段历史")
        friend.memory.append_message("ai", "第一段回答")
        first = friend.new_conversation()
        time.sleep(0.01)
        friend.memory.append_message("user", "第二段历史")
        friend.memory.append_message("ai", "第二段回答")
        second = friend.new_conversation()
        self.assertTrue(first["backup"] and Path(first["backup"]).is_file())
        self.assertTrue(second["backup"] and Path(second["backup"]).is_file())

        status, listing = self._get_json("/api/history/sessions")
        self.assertEqual(status, 200)
        self.assertTrue(listing["success"])
        self.assertEqual(listing["total"], 2)
        self.assertEqual(
            [item["title"] for item in listing["sessions"]],
            ["第二段历史", "第一段历史"],
        )
        self.assertEqual(listing["sessions"][0]["message_count"], 2)

        first_id = listing["sessions"][1]["id"]
        status, detail = self._get_json(f"/api/history/sessions/{first_id}")
        self.assertEqual(status, 200)
        self.assertTrue(detail["success"])
        self.assertEqual(detail["session"]["title"], "第一段历史")
        self.assertEqual(
            [item["content"] for item in detail["session"]["messages"]],
            ["第一段历史", "第一段回答"],
        )
        # 当前会话不受读取归档的影响。
        self.assertEqual(friend.memory.get_recent_history(0), [])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/history/sessions/main-not-exist")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_history_session_delete_api_removes_only_archive_file(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "要删除的历史")
        friend.memory.append_message("ai", "要删除的回答")
        created = friend.new_conversation()
        archive_path = Path(created["backup"])
        self.assertTrue(archive_path.is_file())
        friend.memory.append_message("user", "当前会话继续保留")

        status, listing = self._get_json("/api/history/sessions")
        session_id = listing["sessions"][0]["id"]
        status, data = self._post(
            "/api/history/sessions/delete",
            {"id": session_id},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted"]["id"], session_id)
        self.assertEqual(data["total"], 0)
        self.assertFalse(archive_path.exists())

        status, listing = self._get_json("/api/history/sessions")
        self.assertEqual(listing["total"], 0)
        self.assertEqual(listing["sessions"], [])
        # 只删除归档，当前会话不受影响。
        self.assertEqual(
            [item["content"] for item in friend.memory.get_recent_history(0)],
            ["当前会话继续保留"],
        )

        status, data = self._post(
            "/api/history/sessions/delete",
            {"id": session_id},
        )
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])
        status, data = self._post("/api/history/sessions/delete", {})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_chat_rejects_empty_message(self):
        status, data = self._post("/api/chat", {"message": "   "})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_history_session_continue_api_restores_and_chats_on(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "旧话题")
        friend.memory.append_message("ai", "旧回答")
        old = friend.new_conversation()
        friend.memory.append_message("user", "当前话题")
        status, listing = self._get_json("/api/history/sessions")
        session_id = listing["sessions"][0]["id"]

        status, data = self._post(
            "/api/history/sessions/continue",
            {"id": session_id},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["restored_messages"], 2)
        self.assertEqual(data["archived_messages"], 1)
        self.assertEqual(data["source_id"], session_id)
        self.assertFalse(Path(old["backup"]).exists())

        status, history = self._get_json("/api/history?limit=50")
        self.assertEqual(
            [item["content"] for item in history["history"]],
            ["旧话题", "旧回答"],
        )
        status, listing = self._get_json("/api/history/sessions")
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["sessions"][0]["title"], "当前话题")

        # 恢复后的历史会话就是当前主线，可以正常发送并沿用旧上下文。
        status, answer = self._post("/api/chat", {"message": "继续聊"})
        self.assertEqual(status, 200)
        self.assertTrue(answer["success"])
        status, history = self._get_json("/api/history?limit=50")
        self.assertEqual(
            [item["content"] for item in history["history"]],
            ["旧话题", "旧回答", "继续聊", "回复：继续聊"],
        )

        status, data = self._post(
            "/api/history/sessions/continue",
            {"id": "main-not-exist"},
        )
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])
        status, data = self._post("/api/history/sessions/continue", {})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_chat_returns_502_when_llm_fails(self):
        original = web_interface._friend.llm_adapter
        web_interface._friend.llm_adapter = FailingAdapter()
        try:
            status, data = self._post("/api/chat", {"message": "你好"})
        finally:
            web_interface._friend.llm_adapter = original

        self.assertEqual(status, 502)
        self.assertFalse(data["success"])
        self.assertIn("模型服务不可用", data["error"])

    def test_chat_stream_sse(self):
        original = web_interface._friend.llm_adapter
        web_interface._friend.llm_adapter = StreamingAdapter()
        try:
            request = urllib.request.Request(
                self.base + "/api/chat/stream",
                data=json.dumps({"message": "你好"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                body = response.read().decode("utf-8")
        finally:
            web_interface._friend.llm_adapter = original

        events = []
        for line in body.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))

        types = [event["type"] for event in events]
        self.assertIn("delta", types)
        self.assertIn("done", types)

        text = "".join(
            event["text"] for event in events if event["type"] == "delta"
        )
        self.assertEqual(text, "流式回复")

        done = next(event for event in events if event["type"] == "done")
        self.assertEqual(done["response"], "流式回复")

    def test_stream_busy_and_resume(self):
        adapter = SlowAdapter()
        web_interface._friend.llm_adapter = adapter
        first_result = {}
        second_result = {}

        def consume_first():
            request = urllib.request.Request(
                self.base + "/api/chat/stream",
                data=json.dumps({"message": "第一句"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                first_result["body"] = response.read().decode("utf-8")

        first_thread = threading.Thread(target=consume_first)
        first_thread.start()
        self.assertTrue(adapter.started.wait(5))

        status, data = self._get_json("/api/chat/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["active"])
        first_turn_id = data["turn_id"]
        self.assertTrue(first_turn_id)

        resume_result = {}

        def consume_resume():
            with urllib.request.urlopen(
                self.base + "/api/chat/resume", timeout=10
            ) as response:
                resume_result["body"] = response.read().decode("utf-8")

        resume_thread = threading.Thread(target=consume_resume)
        resume_thread.start()

        def consume_second():
            request = urllib.request.Request(
                self.base + "/api/chat/stream",
                data=json.dumps({"message": "第二句"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                second_result["status"] = response.status
                second_result["body"] = response.read().decode("utf-8")

        second_thread = threading.Thread(target=consume_second)
        second_thread.start()

        # 回复中直接发送会取消旧轮次并开启新轮次（插话），不再返回 409
        deadline = time.time() + 5
        second_turn_id = None
        while time.time() < deadline:
            status, data = self._get_json("/api/chat/status")
            if data.get("active") and data.get("turn_id") != first_turn_id:
                second_turn_id = data.get("turn_id")
                break
            time.sleep(0.05)
        self.assertTrue(second_turn_id)

        adapter.release.set()
        first_thread.join(timeout=10)
        resume_thread.join(timeout=10)
        second_thread.join(timeout=10)

        self.assertIn("cancelled", first_result["body"])
        self.assertIn("cancelled", resume_result["body"])
        self.assertEqual(second_result.get("status"), 200)
        self.assertIn("慢回复", second_result["body"])
        self.assertIn("done", second_result["body"])
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        self.assertIn("第一句", contents)
        self.assertIn("第二句", contents)

        status, data = self._get_json("/api/chat/status")
        self.assertFalse(data["active"])

    def test_chat_stream_without_llm_returns_503(self):
        original = web_interface._friend.llm_adapter
        web_interface._friend.llm_adapter = None
        try:
            status, data = self._post("/api/chat/stream", {"message": "你好"})
        finally:
            web_interface._friend.llm_adapter = original

        self.assertEqual(status, 503)
        self.assertTrue(data["needs_setup"])

    def test_rag_status_and_config(self):
        status, data = self._get_json("/api/rag/status")
        self.assertEqual(status, 200)
        self.assertFalse(data["status"]["rag_enabled"])

        web_interface._settings.save(
            "openai", "http://127.0.0.1:9999", "m1", "k"
        )
        status, data = self._post(
            "/api/rag/config",
            {"embedding_model": "embed-model", "rag_enabled": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["status"]["embedding_model"], "embed-model")
        self.assertTrue(data["status"]["rag_enabled"])
        self.assertEqual(
            web_interface._settings.public()["embedding_model"], "embed-model"
        )

    def test_rag_add_and_rebuild_routes(self):
        with patch.object(
            web_interface._friend,
            "add_knowledge",
            return_value={"documents": 1, "chunks": 1, "last_error": ""},
        ):
            status, data = self._post(
                "/api/rag/add",
                {"title": "测试", "content": "这是一条知识"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])

        with patch.object(
            web_interface._friend,
            "rebuild_rag",
            return_value={"documents": 1, "chunks": 1, "last_error": ""},
        ):
            status, data = self._post("/api/rag/rebuild", {})
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])

    def test_get_friend_profile(self):
        status, data = self._get_json("/api/friend")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["name"])
        self.assertEqual(data["user_name"], "用户")
        self.assertIn("朋友", data["system_prompt"])

    def test_save_friend_profile(self):
        status, data = self._post(
            "/api/friend",
            {
                "name": "小虾",
                "user_name": "老大",
                "system_prompt": "你是小虾，一个直率、爱开玩笑的朋友。",
                "send_key": "enter",
            },
        )

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["name"], "小虾")
        self.assertEqual(data["user_name"], "老大")
        self.assertEqual(data["send_key"], "enter")
        self.assertEqual(
            set(data), {"success", "name", "user_name", "system_prompt", "send_key"}
        )
        self.assertEqual(web_interface._friend.friend_name, "小虾")
        self.assertEqual(web_interface._friend.user_name, "老大")
        self.assertEqual(web_interface._friend.send_key, "enter")
        self.assertEqual(
            web_interface._friend.system_prompt,
            "你是小虾，一个直率、爱开玩笑的朋友。",
        )

        path = web_interface._friend.profile.profile_path
        reloaded = FriendProfile(str(path))
        self.assertEqual(reloaded.name, "小虾")
        self.assertEqual(reloaded.user_name, "老大")
        self.assertEqual(reloaded.system_prompt, "你是小虾，一个直率、爱开玩笑的朋友。")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["send_key"], "enter")
        self.assertEqual(saved["user_name"], "老大")
        self.assertEqual(
            set(saved), {"name", "user_name", "system_prompt", "send_key"}
        )

    def test_friend_save_validates_fields(self):
        status, data = self._post(
            "/api/friend",
            {"name": "空提示词", "system_prompt": "   "},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/friend",
            {"name": "x" * 81, "system_prompt": "有效提示词"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/friend",
            {"name": "长提示词", "system_prompt": "y" * 20001},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/friend",
            {
                "name": "快捷键",
                "system_prompt": "有效提示词",
                "send_key": "bogus",
            },
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/friend",
            {
                "name": "用户名称过长",
                "user_name": "u" * 81,
                "system_prompt": "有效提示词",
            },
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_system_settings_get_and_save(self):
        status, data = self._get_json("/api/system/settings")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["send_key"], "ctrl+enter")
        self.assertTrue(data["dynamic_session_title"])

        status, data = self._post(
            "/api/system/settings",
            {"send_key": "enter", "dynamic_session_title": False},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["send_key"], "enter")
        self.assertFalse(data["dynamic_session_title"])
        self.assertEqual(web_interface._friend.send_key, "enter")
        self.assertFalse(web_interface._friend.dynamic_session_title)
        # 兼容旧朋友资料接口
        self.assertEqual(web_interface._friend.get_profile()["send_key"], "enter")

        saved_path = web_interface._friend.system_settings.config_path
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["send_key"], "enter")
        self.assertFalse(saved["dynamic_session_title"])

        status, data = self._get_json("/api/system/settings")
        self.assertEqual(data["send_key"], "enter")
        self.assertFalse(data["dynamic_session_title"])

        # 只改一个字段时另一个字段保持不变
        status, data = self._post(
            "/api/system/settings",
            {"dynamic_session_title": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["send_key"], "enter")
        self.assertTrue(data["dynamic_session_title"])

    def test_system_settings_validate_fields(self):
        status, data = self._post(
            "/api/system/settings", {"send_key": "bogus"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])
        status, data = self._post(
            "/api/system/settings", {"dynamic_session_title": "maybe"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])
        status, data = self._post("/api/system/settings", {})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_dynamic_session_title_switch_controls_session_payload(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "关于动态标题的测试")
        friend.memory.append_message("ai", "好的")

        status, data = self._get_json("/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(data["session"]["title"], "关于动态标题的测试")

        status, data = self._post(
            "/api/system/settings", {"dynamic_session_title": False}
        )
        self.assertEqual(status, 200)
        self.assertFalse(data["dynamic_session_title"])
        status, data = self._get_json("/api/history")
        self.assertEqual(status, 200)
        self.assertNotIn("title", data["session"])

        status, _ = self._post(
            "/api/system/settings", {"dynamic_session_title": True}
        )
        self.assertEqual(status, 200)
        status, data = self._get_json("/api/history")
        self.assertEqual(data["session"]["title"], "关于动态标题的测试")

    def test_context_usage(self):
        status, data = self._get_json("/api/context/usage")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        context = data["context"]
        self.assertGreater(context["window_tokens"], 0)
        self.assertIn("used_percent", context)
        self.assertIn("remaining_tokens", context)
        self.assertIn("items", context)
        keys = [item["key"] for item in context["items"]]
        self.assertEqual(
            keys,
            ["system", "tools", "memory", "conversation", "rag"],
        )
        memory_item = next(item for item in context["items"] if item["key"] == "memory")
        self.assertEqual(memory_item["tokens"], 0)

    def test_blackboard_api_and_planner_page(self):
        status, _, body = self._get("/planner")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn('id="blackboardTab"', text)
        self.assertIn('id="blackboardContent"', text)
        self.assertIn("纯文本", text)
        self.assertIn("自动备份", text)

        status, data = self._get_json("/api/blackboard")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard"]["content"], "")

        status, data = self._post(
            "/api/blackboard",
            {"content": "用户手动写入的内容"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard"]["content"], "用户手动写入的内容")
        self.assertEqual(data["blackboard"]["updated_by"], "user")
        friend = web_interface._friend
        self.assertEqual(friend.blackboard.path.suffix, ".txt")
        self.assertEqual(
            friend.blackboard.path.read_text(encoding="utf-8"),
            "用户手动写入的内容",
        )
        first_backup = Path(data["backup"])
        self.assertTrue(first_backup.is_file())
        self.assertEqual(first_backup.suffix, ".txt")
        self.assertEqual(first_backup.read_text(encoding="utf-8"), "")

        status, data = self._get_json("/api/blackboard")
        self.assertEqual(
            data["blackboard"]["content"],
            "用户手动写入的内容",
        )

        status, data = self._post("/api/blackboard", {"content": ""})
        self.assertEqual(status, 200)
        self.assertEqual(data["blackboard"]["content"], "")
        second_backup = Path(data["backup"])
        self.assertNotEqual(second_backup, first_backup)
        self.assertEqual(
            second_backup.read_text(encoding="utf-8"),
            "用户手动写入的内容",
        )

        status, data = self._post("/api/blackboard", {"content": 123})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_context_detail_all_keys(self):
        for key in (
            "system",
            "memory",
            "tools",
            "conversation",
            "rag",
        ):
            status, data = self._get_json(f"/api/context/detail?key={key}")
            self.assertEqual(status, 200)
            self.assertTrue(data["success"])
            self.assertEqual(data["key"], key)
            self.assertIsInstance(data["detail"], dict)

        try:
            self._get("/api/context/detail?key=bogus")
        except urllib.error.HTTPError as e:
            try:
                self.assertEqual(e.code, 400)
            finally:
                e.close()
        else:
            self.fail("未知的上下文条目应返回 400")

    def test_removed_context_persona_route(self):
        status, data = self._post(
            "/api/context/persona",
            {"system_prompt": "x", "adjustments": []},
        )
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

    def test_context_conversation_save(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "旧问题")
        friend.memory.append_message("ai", "旧回答")

        status, detail = self._get_json("/api/context/detail?key=conversation")
        self.assertEqual(status, 200)
        messages = detail["detail"]["messages"]
        self.assertEqual([item["role"] for item in messages], ["user", "ai"])

        status, data = self._post(
            "/api/context/conversation",
            {
                "updates": [
                    {"id": messages[0]["id"], "content": "改过的问题"}
                ],
                "deletes": [messages[1]["id"]],
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["result"]["updated"], 1)
        self.assertEqual(data["result"]["deleted"], 1)
        history = friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "改过的问题")

        saved = json.loads(
            (friend.memory.main_path).read_text(encoding="utf-8")
        )
        self.assertEqual(
            [item["content"] for item in saved["messages"]],
            ["改过的问题"],
        )

    def test_context_conversation_validation(self):
        status, data = self._post(
            "/api/context/conversation",
            {"updates": [], "deletes": []},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/context/conversation",
            {"updates": [{"id": "missing", "content": "内容"}]},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/context/conversation",
            {"updates": "not-a-list"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_context_conversation_blocked_while_busy(self):
        with web_interface._turn_lock:
            web_interface._current_turn = web_interface.ChatTurn("busy-turn")
        try:
            status, data = self._post(
                "/api/context/conversation",
                {"deletes": ["x"]},
            )
        finally:
            with web_interface._turn_lock:
                web_interface._current_turn = None

        self.assertEqual(status, 409)
        self.assertTrue(data["busy"])

    def test_planner_page(self):
        status, content_type, body = self._get("/planner")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        text = body.decode("utf-8")
        self.assertIn("日历", text)
        self.assertIn("这个 agent 自己的日历", text)
        self.assertIn("Agent 自己的事项", text)
        self.assertIn("定时任务", text)
        self.assertIn('id="calendarGrid"', text)
        self.assertIn("默认选中今天", text)
        self.assertIn("day-cell.selected", text)
        self.assertIn('value="memory"', text)
        self.assertIn('id="eventTypeOther"', text)
        self.assertIn('id="dayModal"', text)
        self.assertIn('id="addEventFromDayBtn"', text)
        self.assertIn('id="taskModal"', text)

    def test_calendar_api_crud(self):
        status, data = self._post(
            "/api/calendar/events",
            {
                "title": "和家人吃饭",
                "date": "2026-12-20",
                "time": "19:00",
                "notes": "带上礼物",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["event"]["type"], "user")
        event_id = data["event"]["id"]

        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["title"], "和家人吃饭")

        status, data = self._post(
            "/api/calendar/events/update",
            {"id": event_id, "time": "20:00"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["event"]["time"], "20:00")

        status, data = self._post(
            "/api/calendar/events/delete",
            {"id": event_id},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])

        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(data["events"], [])

    def test_auto_turn_streams_and_publishes_event(self):
        import queue as queue_module

        friend = web_interface._friend
        trigger = "（后台事件）测试自动轮次"
        friend.memory.append_message(
            "user",
            trigger,
            kind="auto_trigger",
            hidden=True,
        )
        subscriber = web_interface._event_bus.subscribe()
        try:
            web_interface._auto_turn(friend, trigger)
            event = subscriber.get(timeout=5)
        finally:
            web_interface._event_bus.unsubscribe(subscriber)

        self.assertEqual(event["type"], "turn_started")
        self.assertTrue(event["auto"])

        deadline = time.time() + 10
        while time.time() < deadline:
            with web_interface._turn_lock:
                turn = web_interface._current_turn
            if turn is None or turn.done:
                break
            time.sleep(0.02)

        history = friend.get_recent_history(10)
        self.assertEqual(history[0]["kind"], "auto_trigger")
        self.assertEqual(history[-1]["role"], "ai")
        self.assertTrue(history[-1]["content"])

    def test_auto_continuation_without_trigger_message(self):
        import queue as queue_module

        friend = web_interface._friend
        friend.memory.append_message(
            "user",
            "[定时任务完成] 后台结果",
            kind="scheduled_task",
            hidden=True,
        )
        subscriber = web_interface._event_bus.subscribe()
        try:
            web_interface._auto_turn(friend, "")
            event = subscriber.get(timeout=5)
        finally:
            web_interface._event_bus.unsubscribe(subscriber)

        self.assertEqual(event["type"], "turn_started")
        self.assertTrue(event["auto"])

        deadline = time.time() + 10
        while time.time() < deadline:
            with web_interface._turn_lock:
                turn = web_interface._current_turn
            if turn is None or turn.done:
                break
            time.sleep(0.02)

        history = friend.get_recent_history(10)
        self.assertEqual([entry["role"] for entry in history], ["user", "ai"])
        self.assertEqual(history[0]["kind"], "scheduled_task")
        self.assertTrue(history[0]["hidden"])
        self.assertFalse(any(
            entry.get("kind") == "auto_trigger" for entry in history
        ))

    def test_history_can_include_hidden_events(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "你好")
        friend.memory.append_message("ai", "回复")
        friend.memory.append_message(
            "user",
            "[分叉任务完成] 结果",
            kind="branch_result",
            hidden=True,
        )
        friend.memory.append_message(
            "user",
            "（后台事件）分叉任务已完成",
            kind="auto_trigger",
            hidden=True,
        )

        _, data = self._get_json("/api/history?limit=50")
        self.assertEqual(
            [entry["role"] for entry in data["history"]],
            ["user", "ai"],
        )

        _, data = self._get_json("/api/history?limit=50&include_hidden=1")
        self.assertEqual(len(data["history"]), 4)
        self.assertEqual(data["history"][2]["kind"], "branch_result")
        self.assertTrue(data["history"][2]["hidden"])
        self.assertEqual(data["history"][3]["kind"], "auto_trigger")
        self.assertTrue(data["history"][3]["hidden"])

    def test_calendar_reminder_ack_and_history_flags(self):
        friend = web_interface._friend
        event = friend.calendar.add_event(
            "项目上线",
            "2026-12-20",
            "09:30",
            remind_minutes=15,
        )

        # 推送提醒：可见的后台提醒 + 隐藏的分支结果
        friend.notify_calendar_reminder(event)
        friend.memory.append_message(
            "user",
            "[分叉任务完成] 结果",
            kind="branch_result",
            hidden=True,
        )

        _, data = self._get_json("/api/history?limit=50")
        history = data["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[0]["kind"], "calendar_reminder")
        self.assertTrue(history[0]["ackable"])
        self.assertEqual(history[0]["event_id"], event["id"])
        self.assertIn("session", data)

        status, data = self._post(
            "/api/calendar/reminder/ack",
            {"id": event["id"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["event"]["acknowledged_at"])

        _, data = self._get_json("/api/history?limit=50")
        self.assertFalse(data["history"][0]["ackable"])

    def test_calendar_api_validation(self):
        status, data = self._post(
            "/api/calendar/events",
            {"title": "坏日期", "date": "2026/12/20"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/calendar/events/update",
            {"id": "missing", "title": "新标题"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_calendar_event_type_api(self):
        status, data = self._post(
            "/api/calendar/events",
            {"title": "用户事项", "date": "2026-12-20"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["event"]["type"], "user")

        status, data = self._post(
            "/api/calendar/events",
            {"title": "朋友事项", "date": "2026-12-20", "type": "friend"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["event"]["type"], "friend")
        friend_id = data["event"]["id"]

        _, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(len(data["events"]), 2)
        _, data = self._get_json("/api/calendar/events?month=2026-12&type=friend")
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["id"], friend_id)

        _, data = self._post(
            "/api/calendar/events/update",
            {"id": friend_id, "type": "user"},
        )
        self.assertEqual(data["event"]["type"], "user")
        _, data = self._get_json("/api/calendar/events?month=2026-12&type=friend")
        self.assertEqual(data["events"], [])

        status, data = self._post(
            "/api/calendar/events",
            {"title": "工作事项", "date": "2026-12-20", "type": "工作"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["event"]["type"], "工作")
        _, data = self._get_json("/api/calendar/events?month=2026-12&type=%E5%B7%A5%E4%BD%9C")
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["title"], "工作事项")

        status, data = self._post(
            "/api/calendar/events",
            {"title": "超长分类", "date": "2026-12-20", "type": "类" * 41},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_calendar_memory_api_and_delete_only_in_calendar(self):
        friend = web_interface._friend
        friend.memory.add_memory("日历上的记忆", date="2026-12-16")

        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["memories"]), 1)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["type"], "memory")
        memory = data["memories"][0]
        self.assertEqual(memory["date"], "2026-12-16")
        self.assertEqual(memory["content"], "日历上的记忆")
        self.assertTrue(memory["id"])
        self.assertFalse(friend.memory.memory_path.exists())

        # 其他接口不提供删除记忆
        status, data = self._post("/api/memory/delete", {"id": memory["id"]})
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/calendar/memories/delete",
            {"id": memory["id"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(friend.memory.get_memories(), [])

        status, data = self._post(
            "/api/calendar/memories/delete",
            {"id": memory["id"]},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_tasks_api_crud(self):
        status, data = self._post(
            "/api/tasks",
            {
                "name": "早上查天气",
                "prompt": "查一下今天的天气",
                "schedule": "daily",
                "time": "08:00",
                "notify_chat": False,
                "enabled": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        task_id = data["task"]["id"]
        self.assertEqual(data["task"]["schedule_text"], "每天 08:00")

        status, data = self._get_json("/api/tasks")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(len(data["tasks"]), 1)
        self.assertIn("scheduler", data)

        status, data = self._get_json(f"/api/tasks/detail?id={task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(data["task"]["id"], task_id)

        status, data = self._post(
            "/api/tasks/update",
            {"id": task_id, "time": "09:00", "enabled": False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["task"]["time"], "09:00")
        self.assertFalse(data["task"]["enabled"])
        self.assertEqual(data["task"]["next_run_at"], "")

        status, data = self._post("/api/tasks/delete", {"id": task_id})
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["tasks"], [])

    def test_tasks_api_validation(self):
        status, data = self._post(
            "/api/tasks",
            {"name": "", "prompt": "内容", "schedule": "daily", "time": "08:00"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/tasks/update",
            {"id": "missing", "name": "新名字"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/tasks/run",
            {"id": "missing"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_task_run_now(self):
        original = web_interface._friend.llm_adapter
        web_interface._friend.llm_adapter = StreamingAdapter()
        try:
            status, data = self._post(
                "/api/tasks",
                {
                    "name": "立即执行",
                    "prompt": "说一句话",
                    "schedule": "daily",
                    "time": "08:00",
                    "notify_chat": False,
                },
            )
            self.assertEqual(status, 200)
            task_id = data["task"]["id"]

            status, data = self._post("/api/tasks/run", {"id": task_id})
            self.assertEqual(status, 200)
            self.assertTrue(data["started"])

            deadline = time.time() + 5
            task = None
            while time.time() < deadline:
                status, data = self._get_json("/api/tasks")
                task = next(
                    (item for item in data["tasks"] if item["id"] == task_id),
                    None,
                )
                if task and task.get("last_run_at"):
                    break
                time.sleep(0.05)

            self.assertIsNotNone(task)
            self.assertEqual(task["last_status"], "success")
            self.assertEqual(task["last_result"], "流式回复")
            self.assertEqual(web_interface._friend.get_recent_history(10), [])
        finally:
            web_interface._friend.llm_adapter = original

    def test_memory_settings_get_and_save(self):
        status, data = self._get_json("/api/memory/settings")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard_max_chars"], 4000)
        self.assertNotIn("memory_percent", data)
        self.assertNotIn("persona_percent", data)
        self.assertNotIn("compress_percent", data)
        self.assertNotIn("trigger_tokens", data)
        self.assertIn("status", data)

        status, data = self._post(
            "/api/memory/settings",
            {
                "blackboard_max_chars": 6000,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard_max_chars"], 6000)
        self.assertEqual(
            web_interface._friend.memory_settings.data["blackboard_max_chars"],
            6000,
        )
        self.assertEqual(web_interface._friend.blackboard.max_chars, 6000)
        _, board_data = self._get_json("/api/blackboard")
        self.assertEqual(board_data["blackboard"]["max_chars"], 6000)

        # 上限不能小于小黑板当前已有内容的长度
        web_interface._friend.blackboard.save("x" * 500)
        status, data = self._post(
            "/api/memory/settings",
            {"blackboard_max_chars": 100},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])
        self.assertEqual(web_interface._friend.blackboard.max_chars, 6000)

    def test_memory_settings_validate_ranges(self):
        status, data = self._post(
            "/api/memory/settings", {"blackboard_max_chars": 99}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/memory/settings", {"blackboard_max_chars": 20001}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/memory/settings", {"memory_percent": 30}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        status, data = self._post("/api/memory/settings", {})
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_removed_memory_compress_route(self):
        status, data = self._post("/api/memory/compress", {})
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

    def test_removed_context_hint_route(self):
        status, data = self._post("/api/context/hint", {"text": "x"})
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

    def test_old_prompt_routes_removed(self):
        status, data = self._post("/api/prompts/save", {"id": "x", "content": "y"})
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

        try:
            self._get("/api/prompts")
        except urllib.error.HTTPError as e:
            try:
                self.assertEqual(e.code, 404)
            finally:
                e.close()
        else:
            self.fail("旧模式接口应返回 404")

    def test_unknown_route(self):
        try:
            self._get("/api/nope")
        except urllib.error.HTTPError as e:
            try:
                self.assertEqual(e.code, 404)
            finally:
                e.close()
        else:
            self.fail("未知接口应返回 404")

    def test_mcp_config_initial_and_settings_page(self):
        status, data = self._get_json("/api/mcp/config")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["servers"], [])
        self.assertEqual(
            data["summary"],
            {"total": 0, "enabled": 0, "ready": 0, "errors": 0, "tool_count": 0},
        )

    def test_mcp_server_save_reconnect_toggle_and_delete(self):
        fixture = ROOT / "code" / "tests" / "fixtures" / "fake_mcp_server.py"
        payload = {
            "name": "Fake Server",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-u", str(fixture)],
            "env": {"FAKE_MCP_SECRET": "top-secret"},
            "timeout": 10,
        }
        status, data = self._post("/api/mcp/servers", payload)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertEqual(data["server_id"], "fake_server")
        self.assertTrue(data["connected"])
        server = data["server"]
        self.assertEqual(server["status"], "ready", server.get("error"))
        self.assertEqual(server["tool_count"], 5)
        self.assertEqual(server["env_keys"], ["FAKE_MCP_SECRET"])
        self.assertNotIn("top-secret", json.dumps(data, ensure_ascii=False))
        self.assertEqual(data["summary"]["ready"], 1)
        self.assertEqual(data["summary"]["tool_count"], 5)

        # 工具已经进入主线/分叉快照，可直接通过工具注册表调用
        names = [
            tool["function"]["name"]
            for tool in web_interface._friend._tool_definitions
        ]
        self.assertIn("mcp__fake_server__echo", names)
        result = json.loads(
            web_interface._friend.tools.execute(
                "mcp__fake_server__echo", {"text": "from web"}
            )
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "from web")

        # 只改名字：原环境变量和连接能力保留
        status, data = self._post(
            "/api/mcp/servers", {"id": "fake_server", "name": "改名后"}
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["connected"])
        self.assertEqual(data["server"]["name"], "改名后")
        self.assertEqual(data["server"]["env_keys"], ["FAKE_MCP_SECRET"])
        self.assertEqual(data["server"]["tool_count"], 5)

        status, data = self._post("/api/mcp/reconnect", {"id": "fake_server"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["connected"])
        self.assertEqual(data["server"]["status"], "ready")

        # 停用会关闭连接并移除工具
        status, data = self._post(
            "/api/mcp/servers", {"id": "fake_server", "enabled": False}
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["server"]["status"], "disabled")
        self.assertFalse(data["connected"])
        names = [
            tool["function"]["name"]
            for tool in web_interface._friend._tool_definitions
        ]
        self.assertNotIn("mcp__fake_server__echo", names)

        # 配置校验失败返回 400，且不会覆盖已有配置
        status, data = self._post(
            "/api/mcp/servers",
            {"name": "Bad", "transport": "http", "url": "not-a-url"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])
        self.assertIn("http", data["error"])

        status, data = self._post("/api/mcp/reconnect", {"id": "not-exist"})
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

        status, data = self._post(
            "/api/mcp/servers/delete", {"id": "fake_server"}
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertEqual(data["servers"], [])
        self.assertEqual(data["summary"]["total"], 0)
        names = [
            tool["function"]["name"]
            for tool in web_interface._friend._tool_definitions
        ]
        self.assertNotIn("mcp__fake_server__echo", names)

        status, data = self._post(
            "/api/mcp/servers/delete", {"id": "fake_server"}
        )
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

    def test_mcp_save_disabled_server_does_not_connect(self):
        status, data = self._post(
            "/api/mcp/servers",
            {
                "name": "Off Server",
                "transport": "stdio",
                "command": "no-such-command-ai-friend-test",
                "enabled": False,
            },
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertFalse(data["connected"])
        self.assertEqual(data["server"]["status"], "disabled")
        self.assertEqual(data["server"]["tool_count"], 0)
        saved = json.loads(
            (Path(self._test_tmp.name) / "mcp.json").read_text(encoding="utf-8")
        )
        self.assertFalse(saved["servers"][0]["enabled"])


if __name__ == "__main__":
    unittest.main()
