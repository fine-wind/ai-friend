"""聊天页新交互：实时上下文、停止/重试、插话与多模态附件。"""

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

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.cancellation import CancelToken
from code.core.llm_settings import LLMSettingsStore
from code.core.rag_settings import RAGSettingsStore
from code.models.llm_adapter import LLMAdapter
from code.web import web_interface


class CapturingAdapter(LLMAdapter):
    def __init__(self, text="收到"):
        super().__init__("capture")
        self.text = text
        self.requests = []

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None, cancel_event=None):
        self.requests.append(messages)
        yield {"type": "reasoning", "text": "先想一下", "field": "reasoning_content"}
        yield {"type": "text", "text": self.text}


class FailingAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("failing")

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        raise RuntimeError("模型服务不可用")


class SlowCancelAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("slow")
        self.started = threading.Event()

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None, cancel_event=None):
        self.started.set()
        while True:
            if cancel_event is not None and cancel_event.wait(0.05):
                return
            time.sleep(0.05)


class PartialSlowAdapter(LLMAdapter):
    def __init__(self):
        super().__init__("partial")
        self.started = threading.Event()

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None, cancel_event=None):
        self.started.set()
        yield {"type": "reasoning", "text": "先想一想", "field": "reasoning_content"}
        while True:
            if cancel_event is not None and cancel_event.wait(0.05):
                return
            time.sleep(0.05)


class ChatFeatureCoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.friend = AIFriend(
            memory_path=str(tmp / "memory.md"),
            profile_path=str(tmp / "friend.json"),
            branch_dir=str(tmp / "branches"),
            workspace_dir=str(tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_context_usage_events_arrive_before_done(self):
        adapter = CapturingAdapter()
        self.friend.llm_adapter = adapter
        events = list(self.friend.stream_message("你好", turn_id="turn-1"))
        types = [event["type"] for event in events]
        self.assertIn("context_usage", types)
        self.assertLess(types.index("context_usage"), types.index("done"))
        self.assertNotEqual(types[0], "context_usage")
        live = next(
            event for event in events if event["type"] == "context_usage"
        )
        self.assertGreater(live["context_usage"]["used_tokens"], 0)

    def test_attachment_content_parts_for_image_audio_video(self):
        image = self.friend.attachments.save("cat.png", "image/png", b"png")
        audio = self.friend.attachments.save("voice.mp3", "audio/mpeg", b"mp3")
        video = self.friend.attachments.save("clip.mp4", "video/mp4", b"mp4")
        adapter = CapturingAdapter()
        self.friend.llm_adapter = adapter

        events = list(self.friend.stream_message(
            "看看这些",
            turn_id="turn-media",
            attachments=[image, audio, video],
        ))
        self.assertEqual(events[-1]["type"], "done")
        user_message = [
            message for message in adapter.requests[-1]
            if message.get("role") == "user"
        ][-1]
        parts = user_message["content"]
        self.assertEqual(
            [part["type"] for part in parts],
            ["text", "image_url", "input_audio", "video_url"],
        )
        self.assertEqual(parts[1]["image_url"]["url"][:5], "data:")
        self.assertEqual(parts[2]["input_audio"]["format"], "mp3")
        self.assertTrue(parts[3]["video_url"]["url"].startswith("data:video/mp4"))
        saved = self.friend.memory.get_visible_history(0)[-2]
        self.assertEqual(len(saved["attachments"]), 3)

    def test_stop_saves_partial_thinking(self):
        adapter = PartialSlowAdapter()
        self.friend.llm_adapter = adapter
        token = CancelToken()
        result = {}

        def worker():
            result["events"] = list(self.friend.stream_message(
                "停一下",
                turn_id="turn-stop",
                cancel_event=token,
            ))

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(adapter.started.wait(3))
        time.sleep(0.2)
        token.cancel()
        thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        types = [event["type"] for event in result["events"]]
        self.assertIn("cancelled", types)
        cancelled = next(
            event for event in result["events"] if event["type"] == "cancelled"
        )
        self.assertTrue(cancelled["saved"])
        history = self.friend.memory.get_visible_history(0)
        self.assertEqual(history[-1]["role"], "ai")
        self.assertTrue(history[-1]["interrupted"])
        self.assertEqual(history[-1]["steps"][0]["type"], "thinking")

    def test_view_image_tool_sends_picture_to_model(self):
        image_path = self.friend.workspace.ensure() / "shot.png"
        image_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        friend = self.friend

        class ViewImageAdapter(LLMAdapter):
            def __init__(self):
                super().__init__("view-image")
                self.calls = 0
                self.requests = []
                self.tools = None

            def can_use(self):
                return True

            def generate(self, prompt, history=None):
                return ""

            def stream_chat(self, messages, tools=None, cancel_event=None):
                self.calls += 1
                self.requests.append(messages)
                if self.calls == 1:
                    self.tools = tools
                    yield {
                        "type": "tool_calls",
                        "tool_calls": [{
                            "id": "view_1",
                            "name": "view_image",
                            "arguments": {"path": "shot.png"},
                        }],
                    }
                else:
                    yield {"type": "text", "text": "看到图片了"}

        adapter = ViewImageAdapter()
        friend.llm_adapter = adapter
        events = list(friend.stream_message("看一下 shot.png"))
        self.assertEqual(events[-1]["type"], "done")
        names = [
            item["function"]["name"]
            for item in (adapter.tools or [])
        ]
        self.assertIn("view_image", names)

        sent = adapter.requests[-1]
        tool_index = next(
            index for index, message in enumerate(sent)
            if message.get("role") == "tool"
        )
        image_index = next(
            index for index, message in enumerate(sent)
            if message.get("role") == "user"
            and isinstance(message.get("content"), list)
            and any(
                part.get("type") == "image_url"
                for part in message["content"]
                if isinstance(part, dict)
            )
        )
        self.assertLess(tool_index, image_index)


class ChatFeatureWebTestCase(unittest.TestCase):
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
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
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
        web_interface._settings = LLMSettingsStore(str(tmp / "llm.json"))
        web_interface._rag_settings = RAGSettingsStore(str(tmp / "rag.json"))

    def tearDown(self):
        with web_interface._turn_lock:
            web_interface._current_turn = None
        if web_interface._scheduler is not None:
            web_interface._scheduler.stop()
            web_interface._scheduler = None
        web_interface._friend = None
        web_interface._settings = None
        web_interface._rag_settings = None
        self._tmp.cleanup()

    def _post(self, path, payload=None, raw=None, headers=None, timeout=10):
        data = raw if raw is not None else json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            headers=headers or {"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8")

    @staticmethod
    def _events(body):
        return [
            json.loads(line[5:].strip())
            for line in body.splitlines()
            if line.startswith("data:")
        ]

    def _start_sse(self, path, payload, result):
        def worker():
            result["response"] = self._post(path, payload)

        thread = threading.Thread(target=worker)
        thread.start()
        return thread

    def test_stop_endpoint_cancels_active_turn(self):
        adapter = SlowCancelAdapter()
        web_interface._friend.llm_adapter = adapter
        result = {}
        thread = self._start_sse("/api/chat/stream", {"message": "慢慢想"}, result)
        self.assertTrue(adapter.started.wait(3))

        status, body = self._post("/api/chat/stop", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["stopped"])
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        types = [event["type"] for event in self._events(result["response"][1])]
        self.assertIn("cancelled", types)

    def test_retry_endpoint_reuses_user_message(self):
        web_interface._friend.llm_adapter = FailingAdapter()
        status, body = self._post("/api/chat/stream", {"message": "请回答"})
        self.assertEqual(status, 200)
        error_event = next(
            event for event in self._events(body) if event["type"] == "error"
        )
        self.assertTrue(error_event["retryable"])
        message_id = error_event["user_message_id"]
        self.assertTrue(message_id)

        web_interface._friend.llm_adapter = CapturingAdapter()
        status, body = self._post(
            "/api/chat/retry",
            {"message_id": message_id},
        )
        self.assertEqual(status, 200)
        types = [event["type"] for event in self._events(body)]
        self.assertIn("done", types)
        history = web_interface._friend.memory.get_visible_history(0)
        self.assertEqual(
            [entry["role"] for entry in history].count("user"),
            1,
        )
        self.assertEqual(history[-1]["role"], "ai")

    def test_upload_attachment_and_send_with_id(self):
        data = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        status, body = self._post(
            "/api/attachments?name=cat.png",
            raw=data,
            headers={"Content-Type": "image/png"},
        )
        self.assertEqual(status, 200)
        attachment = json.loads(body)["attachment"]
        self.assertEqual(attachment["kind"], "image")

        with urllib.request.urlopen(self.base + attachment["url"], timeout=5) as response:
            self.assertEqual(response.read(), data)

        adapter = CapturingAdapter()
        web_interface._friend.llm_adapter = adapter
        status, body = self._post(
            "/api/chat/stream",
            {"message": "看图", "attachments": [attachment["id"]]},
        )
        self.assertEqual(status, 200)
        self.assertIn("done", [event["type"] for event in self._events(body)])
        user_message = [
            message for message in adapter.requests[-1]
            if message.get("role") == "user"
        ][-1]
        self.assertEqual(
            [part["type"] for part in user_message["content"]],
            ["text", "image_url"],
        )


if __name__ == "__main__":
    unittest.main()
