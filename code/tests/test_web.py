"""Web API 集成测试（使用随机空闲端口，不依赖外部服务）。"""

import json
import sqlite3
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
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.llm_settings import LLMSettingsStore
from code.core.rag_settings import RAGSettingsStore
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


class ConcurrentSlowAdapter(StreamingAdapter):
    """可验证多个会话同时进入模型请求的阻塞适配器。"""

    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self._count_lock = threading.Lock()
        self.started_count = 0

    def stream_chat(self, messages, tools=None):
        with self._count_lock:
            self.started_count += 1
            self.started.set()
        self.release.wait(timeout=15)
        yield {"type": "text", "text": "并发回复"}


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
            knowledge_dir=str(tmp / "knowledge"),
            rag_index_path=str(tmp / "rag_index.json"),
            knowledge_catalog_path=str(tmp / "knowledge_catalog.json"),
            llm_backend="none",
            llm_use_env=False,
        )
        web_interface._friend.llm_adapter = StaticAdapter()
        web_interface._settings = LLMSettingsStore(
            str(tmp / "llm.json")
        )
        web_interface._rag_settings = RAGSettingsStore(str(tmp / "rag.json"))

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
        web_interface._rag_settings = None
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

    def _assert_site_nav(self, text, active_href):
        """每个页面顶部都使用同一组主导航，当前页高亮，且没有重复入口。"""
        self.assertEqual(text.count('<nav class="site-nav"'), 1)
        nav_start = text.index('<nav class="site-nav"')
        nav_end = text.index('</nav>', nav_start) + len('</nav>')
        nav = text[nav_start:nav_end]
        for href in ("/", "/planner", "/tasks", "/knowledge", "/settings"):
            self.assertEqual(nav.count(f'href="{href}"'), 1, href)
        self.assertEqual(nav.count("data-auth-logout"), 1)
        self.assertIn("退出登录", nav)
        self.assertEqual(nav.count('aria-current="page"'), 1)
        current = nav.split('aria-current="page"', 1)[0].rsplit("<a ", 1)[1]
        self.assertIn(f'href="{active_href}"', current)
        for redundant in (
            'href="/settings#ragBody"',
            "返回聊天",
        ):
            self.assertNotIn(redundant, nav)
        return nav

    def _archive_main(self):
        """把主会话当前消息归档成只读历史，并清空主会话（测试历史功能用）。"""
        friend = web_interface._friend
        summary = friend.conversation_store.archive_session("main")
        friend.memory.replace_history([])
        return summary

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
        self.assertIn('id="commandHints"', text)
        self.assertIn("CHAT_COMMANDS", text)
        self.assertIn("moveCommandHint", text)
        self.assertIn("sendCommandHint", text)
        self.assertIn('id="sendBtn"', text)
        self.assertIn('id="stopBtn"', text)
        self.assertIn('data-mode="send"', text)
        self.assertIn("stopActiveTurn", text)
        self.assertIn("sendQueuedAll", text)
        self.assertIn("startEditingQueuedItem", text)
        self.assertIn("queue/update", text)
        self.assertIn("refreshQueuePanel", text)
        self.assertIn("recoverAfterPageRestore", text)
        self.assertIn("queueSendBtn.disabled = false", text)
        self.assertIn("retryLastMessage", text)
        self.assertIn("context_usage", text)
        self.assertNotIn("data.auto_turn_id", text)
        self.assertNotIn("autoTurnId", text)
        # 左侧会话列表、新建会话入口全部移除。
        for removed in (
            'id="historySidebar"', 'id="sidebarToggle"', 'id="historyList"',
            'id="currentSessionBtn"', 'id="newSessionBtn"',
            'id="newConversationBtn"', 'id="historyBanner"',
            'id="backToCurrentBtn"', 'class="sidebar"', 'history-delete-btn',
            'sidebar-collapsed', '/api/sessions/delete', "fetch('/api/sessions'",
            '/api/chat/new', '点击开启新会话', '会话列表',
        ):
            self.assertNotIn(removed, text)
        # 主导航统一放在顶部，聊天页的当前项高亮，旧的右下角快捷入口已移除。
        nav_start = text.index('<nav class="site-nav"')
        self._assert_site_nav(text, "/")
        self.assertLess(nav_start, text.index('class="chat-container"'))
        self.assertNotIn("corner-nav", text)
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
        self.assertIn("响应等待时间（秒）", text)
        self.assertIn('id="generateTimeout"', text)
        self.assertIn("看板内容长度", text)
        self.assertIn("看板内容最大长度", text)
        self.assertNotIn("记忆块预览占上下文窗口的百分比", text)
        self.assertNotIn("人格", text)
        self.assertNotIn("会话压缩阈值", text)
        self.assertIn("Embedding / RAG", text)
        self.assertIn("MCP 工具", text)
        self.assertIn('aria-controls="mcpBody"', text)
        self.assertNotIn("已删除会话", text)
        self.assertNotIn("deletedSessionsBody", text)
        self.assertNotIn("/api/sessions/deleted", text)
        self.assertNotIn("/api/sessions/purge", text)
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

    def test_shared_primary_navigation(self):
        pages = {
            "/": "/",
            "/planner": "/planner",
            "/knowledge": "/knowledge",
            "/settings": "/settings",
        }
        shared_nav = []
        for path, active_href in pages.items():
            status, content_type, body = self._get(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(content_type, "text/html", path)
            text = body.decode("utf-8")
            nav = self._assert_site_nav(text, active_href)
            shared_nav.append(nav.replace(' aria-current="page"', ""))
            for removed_class in (
                "corner-nav",
                "header-links",
                "pill-link",
                "back-link",
            ):
                self.assertNotIn(removed_class, text, path)
        # 各页面实际渲染的是同一份导航（只差当前页的 aria-current 标记）。
        self.assertEqual(len(set(shared_nav)), 1)

        status, content_type, body = self._get("/site-nav.css")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/css")
        self.assertIn(".site-nav", body.decode("utf-8"))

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
        self.assertEqual(data["config"]["generate_timeout"], 300)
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

    def test_save_llm_config_persists_generate_timeout(self):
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
                    "generate_timeout": 1800,
                },
            )

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(configure.call_args.kwargs["generate_timeout"], 1800)
        self.assertEqual(data["config"]["generate_timeout"], 1800)
        self.assertEqual(web_interface._settings.data["generate_timeout"], 1800)

        status, config = self._get_json("/api/llm/config")
        self.assertEqual(status, 200)
        self.assertEqual(config["config"]["generate_timeout"], 1800)

    def test_save_llm_config_rejects_invalid_generate_timeout(self):
        for value in (0, 3601, 3.5, "abc", True):
            with self.subTest(value=value):
                with patch.object(
                    web_interface._friend, "configure_llm"
                ) as configure:
                    status, data = self._post(
                        "/api/llm/config",
                        {
                            "backend": "openai",
                            "base_url": "http://127.0.0.1:9999",
                            "model": "m1",
                            "generate_timeout": value,
                        },
                    )
                self.assertEqual(status, 400)
                self.assertFalse(data["success"])
                self.assertIn("响应等待时间", data["error"])
                configure.assert_not_called()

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

    def test_slash_new_command_creates_new_conversation_and_shifts_history(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "旧消息")
        before = friend.memory.get_session()["id"]

        status, data = self._post("/api/chat", {"message": "/new"})

        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["new_conversation"])
        self.assertTrue(data["history_changed"])
        self.assertEqual(data["session_id"], "main")
        self.assertEqual(data["archived_messages"], 1)
        self.assertTrue(data["archived_session_id"])
        self.assertNotEqual(friend.memory.get_session()["id"], before)
        self.assertEqual(friend.memory.get_recent_history(0), [])
        archived = friend.archive_store.read(data["archived_session_id"])
        self.assertEqual(archived["kind"], "archive")
        self.assertTrue(archived["archived"])
        self.assertEqual(
            [item["content"] for item in archived["messages"]], ["旧消息"]
        )
        self.assertEqual(friend.conversation_store.get_session_row("main")["kind"], "live")

        # 第二次 /new：两条归档都是 kind=archive，主会话仍是唯一的 live。
        friend.memory.append_message("user", "第二段")
        status, second = self._post("/api/chat", {"message": "/new"})
        self.assertEqual(status, 200)
        self.assertEqual(second["archived_messages"], 1)
        self.assertEqual(
            friend.conversation_store.get_session_row(data["archived_session_id"])["kind"],
            "archive",
        )
        self.assertEqual(
            friend.conversation_store.get_session_row(second["archived_session_id"])["kind"],
            "archive",
        )
        self.assertEqual(
            [item["id"] for item in friend.conversation_store.list_sessions(kind="live")],
            ["main"],
        )

        # 即使没有配置 LLM，/new 也应当可用。
        friend.memory.append_message("user", "无 LLM 时也能开新会话")
        original = friend.llm_adapter
        friend.llm_adapter = None
        try:
            status, third = self._post("/api/chat", {"message": "/new"})
        finally:
            friend.llm_adapter = original
        self.assertEqual(status, 200)
        self.assertTrue(third["success"])
        self.assertEqual(friend.memory.get_recent_history(0), [])

    def test_chat_new_endpoint_works_and_stream_command_returns_done(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "端点旧消息")
        status, data = self._post("/api/chat/new", {})
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["session_id"], "main")
        self.assertEqual(friend.memory.get_recent_history(0), [])
        self.assertEqual(
            friend.archive_store.read(data["archived_session_id"])["kind"], "archive"
        )

        friend.memory.append_message("user", "流式旧消息")
        request = urllib.request.Request(
            self.base + "/api/chat/stream",
            data=json.dumps({"message": "/new"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "text/event-stream")
            body = response.read().decode("utf-8")
        self.assertIn('"new_conversation": true', body)
        self.assertIn('"history_changed": true', body)
        self.assertEqual(friend.memory.get_recent_history(0), [])

    def test_history_sessions_api_reads_archive_files(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "第一段历史")
        friend.memory.append_message("ai", "第一段回答")
        first = self._archive_main()
        time.sleep(0.01)
        friend.memory.append_message("user", "第二段历史")
        friend.memory.append_message("ai", "第二段回答")
        second = self._archive_main()
        self.assertTrue(first["id"])
        self.assertTrue(second["id"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["kind"], "archive")
        self.assertEqual(second["kind"], "archive")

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

    def test_chat_rejects_empty_message(self):
        status, data = self._post("/api/chat", {"message": "   "})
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
        second_thread.join(timeout=10)

        # 回复中直接发送：进入后端待发送队列，返回 queued JSON，不取消旧轮次
        self.assertEqual(second_result.get("status"), 200)
        second_data = json.loads(second_result["body"])
        self.assertTrue(second_data["queued"])
        self.assertTrue(second_data["queue_id"])

        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["message"], "第二句")

        # 旧轮次仍在进行，没有被取消
        status, data = self._get_json("/api/chat/status")
        self.assertTrue(data["active"])
        self.assertEqual(data["turn_id"], first_turn_id)

        adapter.release.set()
        first_thread.join(timeout=10)
        resume_thread.join(timeout=10)

        # 第一轮结束后自动排空队列：第二轮开始并完成
        deadline = time.time() + 10
        while time.time() < deadline:
            status, data = self._get_json("/api/chat/status")
            if not data["active"]:
                break
            time.sleep(0.05)
        self.assertFalse(data["active"])

        self.assertIn("done", first_result["body"])
        self.assertIn("done", resume_result["body"])
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        self.assertIn("第一句", contents)
        self.assertIn("第二句", contents)

        # 队列已排空
        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(data["items"], [])

        # interrupt=true 才插话：取消旧轮次立即开新轮次
        adapter2 = SlowAdapter()
        web_interface._friend.llm_adapter = adapter2
        third_result = {}

        def consume_third():
            request = urllib.request.Request(
                self.base + "/api/chat/stream",
                data=json.dumps({"message": "第三句", "interrupt": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                third_result["status"] = response.status
                third_result["body"] = response.read().decode("utf-8")

        third_thread = threading.Thread(target=consume_third)
        third_thread.start()
        self.assertTrue(adapter2.started.wait(5))
        status, data = self._get_json("/api/chat/status")
        self.assertTrue(data["active"])
        adapter2.release.set()
        third_thread.join(timeout=10)
        self.assertEqual(third_result.get("status"), 200)
        self.assertIn("慢回复", third_result["body"])
        self.assertIn("done", third_result["body"])
        web_interface._friend.llm_adapter = None

    def test_queue_hold_pauses_auto_send(self):
        adapter = SlowAdapter()
        web_interface._friend.llm_adapter = adapter
        first_result = {}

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

        # 回复进行中排队两条消息
        for message in ("甲消息", "乙消息"):
            status, data = self._post("/api/chat/stream", {"message": message})
            self.assertEqual(status, 200)
            self.assertTrue(data["queued"])

        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(len(data["items"]), 2)
        first_item_id = data["items"][0]["id"]
        self.assertFalse(data["items"][0]["held"])

        # 缺少 queue_id 直接报错
        status, data = self._post("/api/chat/queue/hold", {"held": True})
        self.assertEqual(status, 400)

        # 队首进入编辑保留
        status, data = self._post(
            "/api/chat/queue/hold", {"queue_id": first_item_id, "held": True}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["items"][0]["held"])

        adapter.release.set()
        first_thread.join(timeout=10)

        # 第一轮结束后队列因 held 暂停：不开新轮次、消息不丢
        time.sleep(0.5)
        status, data = self._get_json("/api/chat/status")
        self.assertFalse(data["active"])
        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(len(data["items"]), 2)
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        self.assertNotIn("甲消息", contents)

        # 取消保留：后端空闲时立刻恢复排空，两条消息合并为一轮发出
        status, data = self._post(
            "/api/chat/queue/hold", {"queue_id": first_item_id, "held": False}
        )
        self.assertEqual(status, 200)

        deadline = time.time() + 10
        while time.time() < deadline:
            status, data = self._get_json("/api/chat/status")
            _, queue_data = self._get_json("/api/chat/queue")
            if not data["active"] and not queue_data["items"]:
                break
            time.sleep(0.05)
        self.assertFalse(data["active"])
        self.assertEqual(queue_data["items"], [])
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        merged = [c for c in contents if "甲消息" in c and "乙消息" in c]
        self.assertEqual(len(merged), 1)
        web_interface._friend.llm_adapter = None

    def test_queue_send_sends_whole_queue_at_once(self):
        adapter = SlowAdapter()
        web_interface._friend.llm_adapter = adapter
        first_result = {}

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

        # 回复进行中排队两条消息，并保留队首让自动排空暂停
        for message in ("甲消息", "乙消息"):
            status, data = self._post("/api/chat/stream", {"message": message})
            self.assertEqual(status, 200)
            self.assertTrue(data["queued"])

        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(len(data["items"]), 2)
        first_item_id = data["items"][0]["id"]
        self._post("/api/chat/queue/hold", {"queue_id": first_item_id, "held": True})

        adapter.release.set()
        first_thread.join(timeout=10)

        # 第一轮结束后队列因 held 暂停，消息仍在队列里
        time.sleep(0.3)
        status, data = self._get_json("/api/chat/status")
        self.assertFalse(data["active"])
        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(len(data["items"]), 2)

        # 一次性发送整个队列：两条消息合并成一轮
        request = urllib.request.Request(
            self.base + "/api/chat/queue/send",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode("utf-8")
        self.assertIn("done", body)

        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(data["items"], [])
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        merged = [c for c in contents if "甲消息" in c and "乙消息" in c]
        self.assertEqual(len(merged), 1)
        web_interface._friend.llm_adapter = None

    def test_queue_update_edits_in_place(self):
        adapter = SlowAdapter()
        web_interface._friend.llm_adapter = adapter
        first_result = {}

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

        # 排队两条消息
        for message in ("甲消息", "乙消息"):
            status, data = self._post("/api/chat/stream", {"message": message})
            self.assertEqual(status, 200)
            self.assertTrue(data["queued"])

        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(len(data["items"]), 2)
        first_item_id = data["items"][0]["id"]

        # 原位更新队首消息的内容，保持队列位置并解除保留
        status, data = self._post(
            "/api/chat/queue/update",
            {"queue_id": first_item_id, "message": "甲改", "attachments": []},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        items = data["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["id"], first_item_id)
        self.assertEqual(items[0]["message"], "甲改")
        self.assertFalse(items[0]["held"])
        self.assertEqual(items[1]["message"], "乙消息")

        # 缺少 queue_id 报错
        status, data = self._post("/api/chat/queue/update", {"message": "x"})
        self.assertEqual(status, 400)

        adapter.release.set()
        first_thread.join(timeout=10)
        web_interface._friend.llm_adapter = None

    def test_queue_send_interrupt_stops_current_turn_and_sends_all(self):
        class FirstBlockingAdapter(StreamingAdapter):
            """第一轮阻塞、之后的轮次立即返回的流式适配器。"""

            def __init__(self):
                super().__init__()
                self.started = threading.Event()
                self.release = threading.Event()
                self.calls = 0

            def stream_chat(self, messages, tools=None):
                self.calls += 1
                if self.calls == 1:
                    self.started.set()
                    self.release.wait(timeout=10)
                yield {"type": "text", "text": "慢回复"}

        adapter = FirstBlockingAdapter()
        web_interface._friend.llm_adapter = adapter
        first_result = {}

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

        # 回复进行中排队两条消息
        for message in ("甲消息", "乙消息"):
            status, data = self._post("/api/chat/stream", {"message": message})
            self.assertEqual(status, 200)
            self.assertTrue(data["queued"])

        # 回复进行中一次性发送整个队列：不该返回 409，而是停下旧轮次、两条合并成新一轮
        request = urllib.request.Request(
            self.base + "/api/chat/queue/send",
            data=json.dumps({"interrupt": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode("utf-8")
        self.assertIn("done", body)

        first_thread.join(timeout=10)
        adapter.release.set()
        self.assertEqual(adapter.calls, 2)

        # 队列已被取空，两条消息合并成一条进了历史
        status, data = self._get_json("/api/chat/queue")
        self.assertEqual(data["items"], [])
        contents = [
            entry.get("content")
            for entry in web_interface._friend.memory.get_visible_history(0)
        ]
        merged = [c for c in contents if "甲消息" in c and "乙消息" in c]
        self.assertEqual(len(merged), 1)
        self.assertIn("第一句", contents)
        web_interface._friend.llm_adapter = None

    def test_main_session_persists_across_runtime_reset(self):
        status, answer = self._post(
            "/api/chat",
            {"message": "主会话消息"},
        )
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["session_id"], "main")
        old_friend = web_interface._friend
        self.assertEqual(
            [
                item["content"]
                for item in old_friend.conversation_store.load_messages("main")
            ],
            ["主会话消息", "回复：主会话消息"],
        )
        old_session_id = old_friend.memory.get_session()["id"]
        old_friend.close()

        # 模拟服务重启：重新打开同一个数据目录，仍然只有同一条 main。
        tmp = Path(self._test_tmp.name)
        web_interface._friend = AIFriend(
            memory_path=str(tmp / "memory.md"),
            profile_path=str(tmp / "friend.json"),
            branch_dir=str(tmp / "branches"),
            workspace_dir=str(tmp / "work"),
            knowledge_dir=str(tmp / "knowledge"),
            rag_index_path=str(tmp / "rag_index.json"),
            knowledge_catalog_path=str(tmp / "knowledge_catalog.json"),
            llm_backend="none",
            llm_use_env=False,
        )
        web_interface._friend.llm_adapter = StaticAdapter()

        status, history = self._get_json("/api/history?limit=50")
        self.assertEqual(status, 200)
        self.assertEqual(history["session_id"], "main")
        self.assertEqual(
            [item["content"] for item in history["history"]],
            ["主会话消息", "回复：主会话消息"],
        )
        self.assertEqual(history["session"]["session_id"], "main")
        self.assertEqual(web_interface._friend.memory.get_session()["id"], old_session_id)

    def test_removed_conversation_management_routes(self):
        for path in (
            "/api/sessions",
            "/api/sessions/all",
            "/api/chat/sessions",
            "/api/sessions/deleted",
        ):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get(path)
            self.assertEqual(ctx.exception.code, 404, path)
            ctx.exception.close()
        for path in (
            "/api/chat/sessions/new",
            "/api/sessions/new",
            "/api/sessions/delete",
            "/api/sessions/purge",
            "/api/history/sessions/delete",
            "/api/history/sessions/purge",
            "/api/history/sessions/continue",
        ):
            status, data = self._post(path, {})
            self.assertEqual(status, 404, path)
            self.assertFalse(data["success"], path)

    def test_opening_chat_page_creates_main_only_when_missing(self):
        friend = web_interface._friend
        friend.memory.append_message("user", "旧主会话内容")
        old_memory_id = friend.memory.get_session()["id"]
        # 模拟数据库里完全没有主会话（首次打开）。
        conn = sqlite3.connect(str(friend.db_path))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("DELETE FROM sessions WHERE id = 'main'")
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(friend.conversation_store.get_session_row("main"))

        status, _, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("AI 朋友", body.decode("utf-8"))
        row = friend.conversation_store.get_session_row("main")
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "live")
        self.assertNotEqual(friend.memory.get_session()["id"], old_memory_id)
        self.assertEqual(friend.memory.get_recent_history(0), [])
        created_id = friend.memory.get_session()["id"]

        # 再次打开复用同一条主会话，不会重新创建。
        status, _, _ = self._get("/")
        self.assertEqual(status, 200)
        self.assertEqual(friend.memory.get_session()["id"], created_id)
        self.assertEqual(
            [item["id"] for item in friend.conversation_store.list_sessions(kind="live")],
            ["main"],
        )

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
        self.assertEqual(data["config"]["base_url"], "")
        self.assertFalse(data["config"]["api_key_set"])

        status, data = self._post(
            "/api/rag/config",
            {
                "base_url": "http://127.0.0.1:9998/v1",
                "embedding_model": "embed-model",
                "rag_enabled": True,
                "api_key": "embed-secret",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["status"]["embedding_model"], "embed-model")
        self.assertEqual(
            data["status"]["embedding_base_url"],
            "http://127.0.0.1:9998/v1",
        )
        self.assertTrue(data["status"]["rag_enabled"])
        self.assertEqual(
            web_interface._rag_settings.public()["embedding_model"], "embed-model"
        )
        self.assertTrue(web_interface._rag_settings.public()["api_key_set"])
        self.assertEqual(
            web_interface._rag_settings.public()["base_url"],
            "http://127.0.0.1:9998/v1",
        )
        self.assertEqual(web_interface._settings.data, {})
        self.assertNotIn("embed-secret", json.dumps(data, ensure_ascii=False))

    def test_rag_config_requires_own_url_and_survives_llm_clear(self):
        status, data = self._post(
            "/api/rag/config",
            {"embedding_model": "embed-model", "rag_enabled": True},
        )
        self.assertEqual(status, 400)
        self.assertIn("独立的 Embedding 接口地址", data["error"])
        self.assertFalse(web_interface._rag_settings.data)

        # LLM 可以指向完全不同的服务；知识库地址与密钥仍必须单独提供。
        web_interface._settings.save(
            "openai", "http://llm-only.invalid/v1", "m1", "llm-secret"
        )
        status, data = self._post(
            "/api/rag/config",
            {
                "base_url": "http://embed-only.invalid:9000/v1",
                "embedding_model": "embed-model",
                "rag_enabled": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertNotEqual(
            web_interface._settings.public()["base_url"],
            web_interface._rag_settings.public()["base_url"],
        )
        self.assertEqual(web_interface._rag_settings.get_api_key(), "")

        # 再次保存同一地址但省略密钥时保留知识库自己的密钥。
        status, data = self._post(
            "/api/rag/config",
            {
                "base_url": "http://embed-only.invalid:9000/v1",
                "embedding_model": "embed-model",
                "rag_enabled": True,
                "api_key": "rag-only-secret",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(web_interface._rag_settings.get_api_key(), "rag-only-secret")
        status, data = self._post(
            "/api/rag/config",
            {
                "base_url": "http://embed-only.invalid:9000/v1",
                "embedding_model": "embed-model",
                "rag_enabled": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(web_interface._rag_settings.get_api_key(), "rag-only-secret")
        self.assertNotIn("rag-only-secret", json.dumps(data, ensure_ascii=False))

        status, data = self._post("/api/llm/clear", {})
        self.assertEqual(status, 200)
        self.assertTrue(web_interface._friend.rag_enabled)
        self.assertTrue(web_interface._rag_settings.public()["rag_enabled"])
        self.assertEqual(
            web_interface._friend.embedding_base_url,
            "http://embed-only.invalid:9000/v1",
        )
        self.assertEqual(web_interface._friend.embedding_api_key, "rag-only-secret")

        # 显式清除知识库密钥只影响知识库配置。
        status, data = self._post(
            "/api/rag/config",
            {
                "base_url": "http://embed-only.invalid:9000/v1",
                "embedding_model": "embed-model",
                "rag_enabled": True,
                "clear_api_key": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(web_interface._rag_settings.get_api_key(), "")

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

    def test_knowledge_page_and_navigation(self):
        status, content_type, body = self._get("/knowledge")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        text = body.decode("utf-8")
        self.assertIn("知识库", text)
        self.assertIn('id="knowledgeList"', text)
        self.assertIn('id="detailView"', text)
        self.assertIn('id="editorModal"', text)
        self.assertIn("/api/rag/delete", text)
        self.assertIn("逻辑删除", text)
        self.assertIn("回收站", text)

        _, _, chat_body = self._get("/")
        settings_body = self._get("/settings")[2]
        self.assertIn('href="/knowledge"', chat_body.decode("utf-8"))
        settings_text = settings_body.decode("utf-8")
        self.assertIn('href="/knowledge"', settings_text)
        self.assertIn('id="embeddingBaseUrl"', settings_text)
        self.assertIn('id="embeddingApiKey"', settings_text)
        self.assertNotIn("使用当前 LLM 后端的", settings_text)

    def test_knowledge_documents_crud_and_logical_delete(self):
        tmp = Path(self._test_tmp.name)
        status, data = self._post(
            "/api/rag/add",
            {"title": "部署说明", "content": "第一版：先备份，再发布。"},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        document = data["document"]
        doc_id = document["id"]
        self.assertEqual(document["title"], "部署说明")
        path = tmp / "knowledge" / document["source"]
        self.assertTrue(path.exists())
        original_source = document["source"]

        status, data = self._get_json("/api/rag/documents")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["documents"][0]["id"], doc_id)
        self.assertNotIn("content", data["documents"][0])

        status, data = self._get_json(f"/api/rag/document?id={quote(doc_id)}")
        self.assertEqual(status, 200)
        self.assertIn("第一版", data["document"]["content"])

        status, data = self._post(
            "/api/rag/update",
            {"id": doc_id, "title": "发布流程", "content": "第二版：先备份，再灰度发布。"},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertEqual(data["document"]["title"], "发布流程")
        self.assertEqual(data["document"]["source"], original_source)
        self.assertIn("灰度发布", path.read_text(encoding="utf-8"))

        status, data = self._post("/api/rag/delete", {"id": doc_id})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertTrue(data["logical_delete"])
        self.assertTrue(data["document"]["deleted"])
        self.assertTrue(data["document"]["deleted_at"])
        self.assertTrue(path.exists())
        self.assertIn("灰度发布", path.read_text(encoding="utf-8"))
        catalog = json.loads((tmp / "knowledge_catalog.json").read_text(encoding="utf-8"))
        self.assertTrue(catalog["documents"][doc_id]["deleted_at"])

        status, data = self._get_json("/api/rag/documents")
        self.assertEqual(data["total"], 0)
        status, data = self._get_json("/api/rag/documents?status=deleted")
        self.assertEqual(data["total"], 1)
        self.assertTrue(data["documents"][0]["deleted"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get_json(f"/api/rag/document?id={quote(doc_id)}")
        self.assertEqual(ctx.exception.code, 404)
        status, data = self._get_json(
            f"/api/rag/document?id={quote(doc_id)}&include_deleted=1"
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["document"]["deleted"])
        self.assertIn("灰度发布", data["document"]["content"])

        status, data = self._post("/api/rag/restore", {"id": doc_id})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["success"])
        self.assertFalse(data["document"]["deleted"])
        self.assertTrue(path.exists())
        status, data = self._get_json("/api/rag/documents")
        self.assertEqual(data["total"], 1)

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
        self.assertIn('id="blackboardItems"', text)
        self.assertIn("添加事项", text)
        self.assertIn("自动备份", text)

        status, data = self._get_json("/api/blackboard")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard"]["content"], "")
        self.assertEqual(data["blackboard"]["items"], [])

        status, data = self._post(
            "/api/blackboard",
            {"content": "用户手动写入的内容"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["blackboard"]["content"], "用户手动写入的内容")
        self.assertEqual(len(data["blackboard"]["items"]), 1)
        self.assertEqual(data["blackboard"]["updated_by"], "user")
        friend = web_interface._friend
        self.assertEqual(friend.blackboard.path.suffix, ".json")
        payload = json.loads(
            friend.blackboard.path.read_text(encoding="utf-8")
        )
        self.assertEqual(len(payload["items"]), 1)
        first_backup = Path(data["backup"])
        self.assertTrue(first_backup.is_file())
        self.assertEqual(first_backup.suffix, ".txt")
        self.assertEqual(first_backup.read_text(encoding="utf-8"), "")

        # 看板操作：新增第二条事项，两条独立存在。
        status, data = self._post(
            "/api/blackboard", {"action": "add", "content": "第二条事项"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(data["blackboard"]["items"]), 2)
        self.assertEqual(
            data["blackboard"]["content"],
            "用户手动写入的内容\n第二条事项",
        )
        first_id = data["blackboard"]["items"][0]["id"]
        second_id = data["blackboard"]["items"][1]["id"]

        # 单独修改第一条。
        status, data = self._post(
            "/api/blackboard",
            {"action": "update", "item_id": first_id, "content": "改过了"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            data["blackboard"]["content"], "改过了\n第二条事项"
        )

        # 单独删除第二条。
        status, data = self._post(
            "/api/blackboard", {"action": "delete", "item_id": second_id}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["blackboard"]["content"], "改过了")
        self.assertEqual(len(data["blackboard"]["items"]), 1)

        # 找不到事项时报 400。
        status, data = self._post(
            "/api/blackboard", {"action": "delete", "item_id": "nope"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

        # 清空看板，并产生一份备份。
        status, data = self._post("/api/blackboard", {"action": "clear"})
        self.assertEqual(status, 200)
        self.assertEqual(data["blackboard"]["content"], "")
        self.assertEqual(data["blackboard"]["items"], [])
        clear_backup = Path(data["backup"])
        self.assertNotEqual(clear_backup, first_backup)
        self.assertEqual(clear_backup.read_text(encoding="utf-8"), "改过了")

        # 兼容旧接口：只传 content 覆盖整个看板；空字符串即清空。
        status, data = self._post(
            "/api/blackboard", {"content": "覆盖后的内容"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["blackboard"]["content"], "覆盖后的内容")
        self.assertEqual(len(data["blackboard"]["items"]), 1)

        status, data = self._post("/api/blackboard", {"content": ""})
        self.assertEqual(status, 200)
        self.assertEqual(data["blackboard"]["content"], "")
        self.assertEqual(data["blackboard"]["items"], [])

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
        status, history_payload = self._get_json("/api/history?limit=50")
        self.assertEqual(history_payload["session"]["session_id"], "main")
        archived = friend.conversation_store.archive_session("main")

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
        self.assertEqual(data["result"]["count"], 1)
        history = friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["content"], "改过的问题")

        saved = {"messages": friend.conversation_store.load_messages("main")}
        self.assertEqual(
            [item["content"] for item in saved["messages"]],
            ["改过的问题"],
        )
        status, history_payload = self._get_json("/api/history?limit=50")
        self.assertEqual(history_payload["session"]["session_id"], "main")
        self.assertEqual(
            friend.conversation_store.get_session_row(archived["id"])["kind"], "archive"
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
        self.assertIn('id="recycleTab"', text)
        self.assertIn('id="recyclePanel"', text)
        self.assertIn('id="deletedEventList"', text)
        self.assertIn('id="deletedTaskList"', text)
        self.assertIn("/api/calendar/events/purge", text)
        self.assertIn("/api/tasks/purge", text)
        self.assertNotIn("update_calendar_event", text)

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
        self.assertEqual(
            [item["id"] for item in data["deleted_events"]], [event_id]
        )
        self.assertEqual(data["deleted_count"], 1)

        # 已逻辑删除的事项可以在回收站里手动彻底删除。
        status, data = self._post(
            "/api/calendar/events/purge", {"id": event_id}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["purged"])
        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(data["deleted_events"], [])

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

        # 上限不能小于看板当前已有内容的长度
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

    def test_distill_summary_history_and_expandable_source_api(self):
        friend = web_interface._friend
        ids = []
        for index in range(1, 7):
            entry = friend.memory.append_message(
                "user" if index % 2 else "ai",
                f"第 {index} 条原消息",
            )
            ids.append(entry["id"])

        result = json.loads(friend.tools.execute(
            "distill",
            {
                "keep_latest": 2,
                "instruction": "前四条对话的压缩摘要",
                "content_count": 4,
            },
        ))
        self.assertTrue(result["ok"])
        self.assertTrue(result["summary_recorded"])

        # 主会话历史变成「压缩摘要 + 保留下来的尾部消息」，摘要带来源信息。
        status, data = self._get_json("/api/history?limit=50")
        self.assertEqual(status, 200)
        history = data["history"]
        self.assertEqual(
            [entry["content"] for entry in history],
            [
                "前四条对话的压缩摘要",
                "第 5 条原消息",
                "第 6 条原消息",
            ],
        )
        summary = history[0]
        self.assertEqual(summary["kind"], "distill_summary")
        self.assertEqual(summary["role"], "ai")
        self.assertEqual(summary["distill"]["time"], result["time"])
        self.assertEqual(summary["distill"]["source_count"], 4)
        self.assertEqual(summary["distill"]["source_ids"], ids[:4])
        self.assertEqual(
            summary["distill"]["archived_session_id"],
            result["archived_session_id"],
        )

        # 页面展开压缩摘要时，按 time 读取记录和原对话（不返回服务器文件路径）。
        status, detail = self._get_json(f"/api/distill/{result['time']}")
        self.assertEqual(status, 200)
        self.assertTrue(detail["success"])
        record = detail["record"]
        self.assertNotIn("file", record)
        self.assertEqual(record["提炼"], "前四条对话的压缩摘要")
        self.assertEqual(record["summary_message_id"], summary["id"])
        self.assertEqual(record["source_message_ids"], ids[:4])
        self.assertEqual(record["source_count"], 4)
        self.assertEqual(
            record["archived_session_id"], result["archived_session_id"]
        )
        self.assertEqual(
            [item["content"] for item in record["原内容"]],
            [f"第 {index} 条原消息" for index in range(1, 5)],
        )

        # 不存在的压缩记录返回 404；非法引用不会读取目录外文件。
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/distill/20990101-000000")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/distill/..%2F..%2Fsecret")
        self.assertIn(ctx.exception.code, (400, 404))
        ctx.exception.close()

        # 聊天页包含可展开的压缩摘要卡片、懒加载接口和折叠块底部「收起」。
        status, _, body = self._get("/")
        text = body.decode("utf-8")
        for marker in (
            "distill-card",
            "createDistillCard",
            "被压缩的原对话",
            "/api/distill/",
            "appendBottomCollapseControl",
            "collapse-bottom-btn",
        ):
            self.assertIn(marker, text)

    def test_calendar_and_tasks_logical_delete_with_recycle_bin(self):
        # 日历：删除是逻辑删除，回收站可见并可彻底删除。
        status, data = self._post(
            "/api/calendar/events",
            {"title": "回收站里的日历", "date": "2026-12-20"},
        )
        self.assertEqual(status, 200, data)
        event_id = data["event"]["id"]
        status, data = self._post(
            "/api/calendar/events/delete", {"id": event_id}
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["logical_delete"])
        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(data["events"], [])
        self.assertEqual(
            [item["id"] for item in data["deleted_events"]], [event_id]
        )
        self.assertEqual(data["deleted_count"], 1)

        # 未逻辑删除的事项不允许彻底删除。
        status, active = self._post(
            "/api/calendar/events",
            {"title": "还在正常列表里", "date": "2026-12-21"},
        )
        status, data = self._post(
            "/api/calendar/events/purge", {"id": active["event"]["id"]}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])
        status, data = self._post(
            "/api/calendar/events/purge", {"id": event_id}
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["purged"])
        status, data = self._get_json("/api/calendar/events?month=2026-12")
        self.assertEqual(data["deleted_events"], [])
        self.assertEqual(data["deleted_count"], 0)
        self.assertEqual(len(data["events"]), 1)

        # 定时任务：同样逻辑删除 → 回收站列表 → 手动彻底删除。
        status, data = self._post(
            "/api/tasks",
            {
                "name": "回收站里的任务",
                "prompt": "检查一下",
                "schedule": "daily",
                "time": "08:00",
            },
        )
        self.assertEqual(status, 200, data)
        task_id = data["task"]["id"]
        self.assertEqual(len(data["tasks"]), 1)
        self.assertEqual(data["deleted_tasks"], [])
        status, data = self._post("/api/tasks/delete", {"id": task_id})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["tasks"], [])
        self.assertEqual(
            [item["id"] for item in data["deleted_tasks"]], [task_id]
        )
        self.assertEqual(data["status"]["deleted"], 1)

        status, active_task = self._post(
            "/api/tasks",
            {
                "name": "还启用的任务",
                "prompt": "继续执行",
                "schedule": "daily",
                "time": "09:00",
            },
        )
        status, data = self._post(
            "/api/tasks/purge", {"id": active_task["task"]["id"]}
        )
        self.assertEqual(status, 400)
        status, data = self._post("/api/tasks/purge", {"id": task_id})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["purged"])
        self.assertEqual(data["deleted_tasks"], [])
        self.assertEqual(len(data["tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
