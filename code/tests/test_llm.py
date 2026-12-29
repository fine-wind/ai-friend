"""LLM 适配器测试（使用本地桩服务，不访问外部网络）。"""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.models.llm_adapter import (
    LMStudioAdapter,
    OllamaAdapter,
    OpenAICompatibleAdapter,
    find_available_local_model,
    list_models,
    load_env_file,
)


class StubHandler(BaseHTTPRequestHandler):
    captured = {}

    def do_GET(self):
        if self.path == "/api/tags":
            self._json({"models": [{"name": "qwen2.5:7b"}]})
        elif self.path == "/v1/models":
            self._json({
                "data": [{
                    "id": "stub-model",
                    "context_length": 1048576,
                    "meta": {"n_ctx": 128000},
                    "status": {"args": ["--ctx-size", "128000"]},
                }]
            })
        else:
            self._json({"error": "not found"}, status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8"))
        StubHandler.captured = {
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "body": payload,
        }
        if self.path == "/api/show":
            self._json({
                "model_info": {"llama.context_length": 8192},
                "parameters": "num_ctx 4096",
            })
        elif self.path == "/api/chat":
            self._json({"message": {"content": "来自 Ollama"}})
        elif self.path == "/v1/embeddings":
            inputs = payload.get("input") or []
            if isinstance(inputs, str):
                inputs = [inputs]
            self._json({
                "data": [
                    {"index": index, "embedding": [float(index + 1), 1.0, 0.0]}
                    for index in range(len(inputs))
                ]
            })
        elif self.path == "/v1/chat/completions":
            if payload.get("stream"):
                self._stream_completion(payload)
            else:
                self._json({"choices": [{"message": {"content": "来自 OpenAI"}}]})
        else:
            self._json({"error": "not found"}, status=404)

    def _stream_completion(self, payload):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        if payload.get("model") == "tool-model":
            self._sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_current_time", "arguments": ""},
            }]}}]})
            self._sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "function": {"arguments": "{}"},
            }]}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
        elif payload.get("model") == "dsml-model":
            for piece in (
                "\n\n<｜｜DS",
                "ML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"run_command\">\n",
                "<｜｜DSML｜｜ parameter name=\"command\" string=\"true\">"
                "echo hi</｜｜DSML｜｜ parameter>\n",
                "</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>",
            ):
                self._sse({"choices": [{"delta": {"content": piece}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        elif payload.get("model") == "thinking-cut-model":
            # 思考把输出预算吃光：只有 reasoning，没有正文
            self._sse({"choices": [{"delta": {"reasoning_content": "想了很久"}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "length"}]})
        elif payload.get("model") == "reasoning-model":
            self._sse({"choices": [{"delta": {"reasoning_content": "先想"}}]})
            self._sse({"choices": [{"delta": {"reasoning": "一下"}}]})
            self._sse({"choices": [{"delta": {"content": [
                {"type": "thinking", "text": "再想"},
                {"type": "text", "text": "答案"},
            ]}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        else:
            self._sse({"choices": [{"delta": {"content": "你"}}]})
            self._sse({"choices": [{"delta": {"content": "好"}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _sse(self, payload):
        body = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(body)
        self.wfile.flush()

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class LLMAdapterTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        StubHandler.captured = {}
        # 避免开发者本机的 .env 影响测试结果
        self._env_loader = patch("code.models.llm_adapter.load_env_file")
        self._env_loader.start()
        self.addCleanup(self._env_loader.stop)

    def test_ollama_auto_selects_installed_model(self):
        adapter = OllamaAdapter(url=self.base)

        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.model_path, "qwen2.5:7b")

        result = adapter.generate("你好", history=[{"role": "ai", "content": "嗨"}])
        self.assertEqual(result, "来自 Ollama")

        captured = StubHandler.captured
        self.assertEqual(captured["path"], "/api/chat")
        self.assertEqual(captured["body"]["model"], "qwen2.5:7b")
        self.assertEqual(captured["body"]["messages"][0], {"role": "assistant", "content": "嗨"})
        self.assertEqual(captured["body"]["messages"][-1], {"role": "user", "content": "你好"})

    def test_lmstudio_auto_selects_loaded_model(self):
        adapter = LMStudioAdapter(url=self.base)

        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.model_path, "stub-model")

        result = adapter.generate("你好")
        self.assertEqual(result, "来自 OpenAI")
        self.assertEqual(StubHandler.captured["path"], "/v1/chat/completions")
        self.assertEqual(StubHandler.captured["body"]["model"], "stub-model")

    def test_openai_compatible_sends_auth_and_model(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "secret-key")

        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.generate("你好"), "来自 OpenAI")

        captured = StubHandler.captured
        self.assertEqual(captured["path"], "/v1/chat/completions")
        self.assertEqual(captured["auth"], "Bearer secret-key")
        self.assertEqual(captured["body"]["model"], "stub-model")
        self.assertNotIn("secret-key", json.dumps(adapter.get_model_info()))

    def test_openai_compatible_allows_local_server_without_key(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "")

        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.generate("你好"), "来自 OpenAI")
        self.assertIsNone(StubHandler.captured["auth"])

    def test_openai_compatible_streaming_text(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")

        events = list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
        text = "".join(event["text"] for event in events if event["type"] == "text")

        self.assertEqual(text, "你好")
        self.assertTrue(StubHandler.captured["body"]["stream"])

    def test_openai_compatible_streaming_reasoning(self):
        adapter = OpenAICompatibleAdapter("reasoning-model", self.base, "k")

        events = list(adapter.stream_chat([{"role": "user", "content": "想一下"}]))
        reasoning = "".join(
            event["text"] for event in events if event["type"] == "reasoning"
        )
        text = "".join(
            event["text"] for event in events if event["type"] == "text"
        )

        self.assertEqual(reasoning, "先想一下再想")
        self.assertEqual(text, "答案")

    def test_stream_emits_finish_reason_when_budget_exhausted(self):
        adapter = OpenAICompatibleAdapter("thinking-cut-model", self.base, "k")

        events = list(adapter.stream_chat([{"role": "user", "content": "想一下"}]))
        finish = [event for event in events if event["type"] == "finish"]

        self.assertEqual(len(finish), 1)
        self.assertEqual(finish[0]["finish_reason"], "length")
        self.assertEqual(finish[0]["max_tokens"], adapter.max_tokens)
        self.assertFalse([event for event in events if event["type"] == "text"])

    def test_max_tokens_default_and_env_override(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
        self.assertEqual(adapter.max_tokens, 8192)

        with patch.dict(os.environ, {"AIFRIEND_MAX_TOKENS": "16384"}):
            adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
            self.assertEqual(adapter.max_tokens, 16384)

        with patch.dict(os.environ, {"AIFRIEND_MAX_TOKENS": "16384"}):
            adapter = OpenAICompatibleAdapter(
                "stub-model", self.base, "k", max_tokens=4096
            )
            self.assertEqual(adapter.max_tokens, 4096)

    def test_generate_timeout_default_and_env_override(self):
        from code.models import llm_adapter as llm

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIFRIEND_GENERATE_TIMEOUT", None)
            self.assertEqual(llm.get_generate_timeout(), llm.GENERATE_TIMEOUT)
            self.assertEqual(llm.GENERATE_TIMEOUT, 300.0)
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "600"}):
            self.assertEqual(llm.get_generate_timeout(), 600.0)
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "oops"}):
            self.assertEqual(llm.get_generate_timeout(), llm.GENERATE_TIMEOUT)
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "-5"}):
            self.assertEqual(llm.get_generate_timeout(), llm.GENERATE_TIMEOUT)

    def test_stream_chat_uses_generate_timeout_env(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "600"}):
            with patch(
                "code.models.llm_adapter._iter_sse_data",
                return_value=iter(()),
            ) as iterator:
                list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
        self.assertEqual(iterator.call_args.args[3], 600.0)

    def test_saved_generate_timeout_overrides_env_for_streaming(self):
        adapter = OpenAICompatibleAdapter(
            "stub-model", self.base, "k", generate_timeout=1800
        )
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "30"}):
            with patch(
                "code.models.llm_adapter._iter_sse_data",
                return_value=iter(()),
            ) as iterator:
                list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
        self.assertEqual(iterator.call_args.args[3], 1800.0)
        self.assertEqual(adapter.get_model_info()["generate_timeout"], 1800.0)

    def test_saved_generate_timeout_is_used_for_non_streaming(self):
        adapter = OpenAICompatibleAdapter(
            "stub-model", self.base, "k", generate_timeout=900
        )
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "30"}):
            with patch(
                "code.models.llm_adapter._http_json",
                return_value={"choices": [{"message": {"content": "好"}}]},
            ) as http_json:
                self.assertEqual(adapter.generate("你好"), "好")
        self.assertEqual(http_json.call_args.kwargs["timeout"], 900.0)

    def test_factory_forwards_generate_timeout(self):
        adapter = find_available_local_model(
            backend="openai",
            model="stub-model",
            base_url=self.base,
            allow_env=False,
            generate_timeout=1200,
        )
        self.assertIsNotNone(adapter)
        self.assertEqual(adapter.generate_timeout, 1200.0)
        with patch.dict(os.environ, {"AIFRIEND_GENERATE_TIMEOUT": "30"}):
            with patch(
                "code.models.llm_adapter._iter_sse_data",
                return_value=iter(()),
            ) as iterator:
                list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
        self.assertEqual(iterator.call_args.args[3], 1200.0)

    def test_openai_compatible_sends_thinking_level(self):
        adapter = OpenAICompatibleAdapter(
            "stub-model",
            self.base,
            "k",
            thinking_enabled=True,
            thinking_level="high",
        )

        list(adapter.stream_chat([{"role": "user", "content": "你好"}]))

        self.assertEqual(StubHandler.captured["body"]["reasoning_effort"], "high")
        info = adapter.get_model_info()
        self.assertTrue(info["thinking_enabled"])
        self.assertEqual(info["thinking_level"], "high")
        self.assertEqual(info["reasoning_effort"], "high")

    def test_openai_compatible_disables_thinking(self):
        adapter = OpenAICompatibleAdapter(
            "stub-model",
            self.base,
            "k",
            thinking_enabled=False,
            thinking_level="high",
        )

        list(adapter.stream_chat([{"role": "user", "content": "你好"}]))

        self.assertEqual(StubHandler.captured["body"]["reasoning_effort"], "none")
        self.assertEqual(adapter.get_model_info()["reasoning_effort"], "none")

    def test_openai_compatible_default_thinking_omits_parameter(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")

        list(adapter.stream_chat([{"role": "user", "content": "你好"}]))

        self.assertNotIn("reasoning_effort", StubHandler.captured["body"])

    def test_lmstudio_and_ollama_stream_send_thinking_level(self):
        for adapter in (
            LMStudioAdapter(url=self.base, thinking_level="low"),
            OllamaAdapter(url=self.base, thinking_level="low"),
        ):
            with self.subTest(adapter=adapter.kind):
                list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
                self.assertEqual(
                    StubHandler.captured["body"]["reasoning_effort"], "low"
                )

    def test_openai_compatible_streaming_tool_call(self):
        adapter = OpenAICompatibleAdapter("tool-model", self.base, "k")

        events = list(adapter.stream_chat(
            [{"role": "user", "content": "现在几点"}],
            tools=[{"type": "function", "function": {"name": "get_current_time"}}],
        ))
        tool_events = [event for event in events if event["type"] == "tool_calls"]

        self.assertEqual(len(tool_events), 1)
        call = tool_events[0]["tool_calls"][0]
        self.assertEqual(call["id"], "call_1")
        self.assertEqual(call["name"], "get_current_time")
        self.assertEqual(call["arguments"], {})

    def test_openai_compatible_recovers_leaked_dsml_tool_call(self):
        adapter = OpenAICompatibleAdapter("dsml-model", self.base, "k")

        events = list(adapter.stream_chat(
            [{"role": "user", "content": "执行一条命令"}],
            tools=[{"type": "function", "function": {"name": "run_command"}}],
        ))
        text = "".join(event["text"] for event in events if event["type"] == "text")
        tool_events = [event for event in events if event["type"] == "tool_calls"]

        self.assertEqual(text, "")
        self.assertEqual(len(tool_events), 1)
        call = tool_events[0]["tool_calls"][0]
        self.assertEqual(call["name"], "run_command")
        self.assertEqual(call["arguments"], {"command": "echo hi"})

    def test_tool_history_is_sanitized_when_tools_omitted(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
        messages = [
            {"role": "user", "content": "执行 echo first"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "run_command",
                        "arguments": json.dumps({"command": "echo first"}),
                    },
                }],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "first"},
            {"role": "user", "content": "继续"},
        ]

        list(adapter.stream_chat(messages, tools=None))

        sent = StubHandler.captured["body"]["messages"]
        self.assertNotIn("tools", StubHandler.captured["body"])
        self.assertFalse(any(message.get("role") == "tool" for message in sent))
        self.assertFalse(any(message.get("tool_calls") for message in sent))
        self.assertTrue(any("run_command" in message.get("content", "") for message in sent))
        self.assertTrue(any("[工具结果]" in message.get("content", "") for message in sent))

    def test_context_window_from_openai_models(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
        self.assertEqual(adapter.get_context_window(force=True), 128000)
        self.assertEqual(adapter.get_model_info()["context_window"], 128000)

    def test_context_window_from_ollama_show(self):
        adapter = OllamaAdapter(url=self.base)
        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.get_context_window(force=True), 4096)

    def test_context_window_from_lmstudio_models(self):
        adapter = LMStudioAdapter(url=self.base)
        self.assertTrue(adapter.can_use())
        self.assertEqual(adapter.get_context_window(force=True), 128000)

    def test_ollama_streaming_uses_openai_endpoint(self):
        adapter = OllamaAdapter(url=self.base)
        self.assertTrue(adapter.can_use())

        events = list(adapter.stream_chat([{"role": "user", "content": "你好"}]))
        text = "".join(event["text"] for event in events if event["type"] == "text")

        self.assertEqual(text, "你好")
        self.assertEqual(StubHandler.captured["path"], "/v1/chat/completions")
        self.assertEqual(StubHandler.captured["body"]["model"], "qwen2.5:7b")

    def test_embeddings(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")

        vectors = adapter.embed(["a", "b"], "embed-model")

        self.assertEqual(len(vectors), 2)
        self.assertEqual(len(vectors[0]), 3)
        self.assertEqual(StubHandler.captured["path"], "/v1/embeddings")
        self.assertEqual(StubHandler.captured["body"]["model"], "embed-model")
        self.assertEqual(StubHandler.captured["body"]["input"], ["a", "b"])

    def test_embeddings_require_model(self):
        adapter = OpenAICompatibleAdapter("stub-model", self.base, "k")
        with self.assertRaises(RuntimeError):
            adapter.embed(["a"], "")

    def test_list_models_ollama(self):
        self.assertEqual(list_models("ollama", self.base), ["qwen2.5:7b"])

    def test_list_models_openai_compatible(self):
        self.assertEqual(list_models("openai", self.base), ["stub-model"])

    def test_list_models_requires_base_url_for_openai(self):
        with self.assertRaises(RuntimeError):
            list_models("openai")

    def test_list_models_rejects_unknown_backend(self):
        with self.assertRaises(RuntimeError):
            list_models("bogus", self.base)

    def test_factory_backend_selection(self):
        adapter = find_available_local_model(
            backend="openai",
            model="stub-model",
            base_url=self.base,
            api_key="k",
            thinking_enabled=False,
            thinking_level="xhigh",
        )
        self.assertIsInstance(adapter, OpenAICompatibleAdapter)
        self.assertFalse(adapter.thinking_enabled)
        self.assertEqual(adapter.thinking_level, "xhigh")
        self.assertEqual(adapter.reasoning_effort(), "none")

        no_key_adapter = find_available_local_model(
            backend="openai",
            model="stub-model",
            base_url=self.base,
        )
        self.assertIsInstance(no_key_adapter, OpenAICompatibleAdapter)

    def test_removed_rule_backend_returns_none(self):
        self.assertIsNone(find_available_local_model(backend="rule"))

    def test_auto_returns_none_without_any_backend(self):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AIFRIEND_")}
        with patch.dict(os.environ, clean_env, clear=True):
            with patch("code.models.llm_adapter.OllamaAdapter.can_use", return_value=False):
                with patch("code.models.llm_adapter.LMStudioAdapter.can_use", return_value=False):
                    self.assertIsNone(find_available_local_model(backend="auto"))

    def test_openai_compatible_requires_complete_config(self):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AIFRIEND_")}
        with patch.dict(os.environ, clean_env, clear=True):
            with patch("code.models.llm_adapter.load_env_file"):
                self.assertIsNone(find_available_local_model(backend="openai", model="m"))
        adapter = OpenAICompatibleAdapter("", self.base, "")
        self.assertFalse(adapter.can_use())

    def test_load_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "# 注释\n"
                "AIFRIEND_MODEL=from-dotenv\n"
                "export AIFRIEND_API_KEY='secret-key'\n"
                "OTHER=ignored\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(str(env_path))
                self.assertEqual(os.environ.get("AIFRIEND_MODEL"), "from-dotenv")
                self.assertEqual(os.environ.get("AIFRIEND_API_KEY"), "secret-key")
                self.assertNotIn("OTHER", os.environ)

    def test_load_env_file_does_not_override_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("AIFRIEND_MODEL=from-dotenv\n", encoding="utf-8")
            with patch.dict(os.environ, {"AIFRIEND_MODEL": "existing"}, clear=True):
                load_env_file(str(env_path))
                self.assertEqual(os.environ.get("AIFRIEND_MODEL"), "existing")

    def test_load_env_file_fills_empty_env_var(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("AIFRIEND_MODEL=from-dotenv\n", encoding="utf-8")
            with patch.dict(os.environ, {"AIFRIEND_MODEL": "  "}, clear=True):
                load_env_file(str(env_path))
                self.assertEqual(os.environ.get("AIFRIEND_MODEL"), "from-dotenv")

    def test_load_env_file_missing_is_ignored(self):
        missing = Path(tempfile.gettempdir()) / "ai-friend-definitely-missing.env"
        load_env_file(str(missing))


if __name__ == "__main__":
    unittest.main()
