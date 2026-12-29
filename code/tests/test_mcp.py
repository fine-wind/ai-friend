"""MCP 客户端、配置管理器与工具注册测试。"""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.mcp import (
    MCPManager,
    _exposed_tool_name,
    format_tool_result,
    normalize_server_config,
)
from code.core.memory import MemoryManager
from code.core.tools import ToolRegistry

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"


class MCPFormatAndNamingTestCase(unittest.TestCase):
    def test_format_text_and_structured_result(self):
        payload = format_tool_result(
            {
                "content": [{"type": "text", "text": "第一行"}, {"type": "text", "text": "第二行"}],
                "structuredContent": {"answer": 42},
            }
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["content"], "第一行\n第二行")
        self.assertEqual(payload["structured_content"], {"answer": 42})

    def test_format_error_and_non_text_blocks(self):
        error = format_tool_result(
            {"content": [{"type": "text", "text": "出错了"}], "isError": True}
        )
        self.assertFalse(error["ok"])
        self.assertIn("出错了", error["error"])

        mixed = format_tool_result(
            {
                "content": [
                    {"type": "image", "mimeType": "image/png", "data": "AAAA"},
                    {"type": "audio", "mimeType": "audio/wav", "data": "AAAA"},
                    {"type": "resource_link", "name": "文档", "uri": "file:///a.txt"},
                    {
                        "type": "resource",
                        "resource": {"uri": "file:///b.txt", "text": "资源正文"},
                    },
                ]
            }
        )
        self.assertTrue(mixed["ok"])
        text = mixed["content"]
        self.assertIn("image/png", text)
        self.assertIn("audio/wav", text)
        self.assertIn("file:///a.txt", text)
        self.assertIn("资源正文", text)
        self.assertNotIn("AAAA", text)

    def test_format_truncates_long_content(self):
        payload = format_tool_result(
            {"content": [{"type": "text", "text": "x" * 40000}]}
        )
        self.assertLess(len(payload["content"]), 40000)
        self.assertIn("已截断", payload["content"])

    def test_exposed_tool_name_is_valid_and_unique(self):
        used = set()
        first = _exposed_tool_name("fake_server", "weird.tool/name", used)
        used.add(first)
        self.assertEqual(first, "mcp__fake_server__weird_tool_name")
        second = _exposed_tool_name("fake_server", "weird_tool_name", used)
        self.assertNotEqual(first, second)
        self.assertLessEqual(len(second), 64)
        self.assertRegex(second, r"^[A-Za-z0-9_-]+$")

        long_name = _exposed_tool_name("s", "x" * 300, set())
        self.assertLessEqual(len(long_name), 64)
        self.assertTrue(long_name.startswith("mcp__s__"))
        self.assertRegex(long_name, r"^[A-Za-z0-9_-]+$")

    def test_normalize_config_validation(self):
        with self.assertRaises(ValueError):
            normalize_server_config({}, existing_ids=set())
        with self.assertRaises(ValueError):
            normalize_server_config(
                {"name": "bad", "transport": "http", "url": "ftp://example.com"},
                existing_ids=set(),
            )
        with self.assertRaises(ValueError):
            normalize_server_config(
                {
                    "name": "bad",
                    "transport": "http",
                    "url": "http://example.com/mcp",
                    "timeout": 999,
                },
                existing_ids=set(),
            )
        config = normalize_server_config(
            {
                "name": "HTTP Server",
                "transport": "http",
                "url": "http://127.0.0.1:3001/mcp",
                "headers": {"Authorization": "Bearer x"},
            },
            existing_ids=set(),
        )
        self.assertEqual(config["id"], "http_server")
        self.assertEqual(config["timeout"], 60.0)
        self.assertEqual(config["headers"]["Authorization"], "Bearer x")


class MCPManagerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._managers = []

    def tearDown(self):
        for manager in self._managers:
            manager.stop()
        self._tmp.cleanup()

    def _manager(self, filename="mcp.json"):
        manager = MCPManager(str(self.tmp / filename))
        self._managers.append(manager)
        return manager

    def _stdio_config(self, **overrides):
        config = {
            "name": "Fake Server",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-u", str(FIXTURE)],
            "timeout": 10,
        }
        config.update(overrides)
        return config

    def test_stdio_server_connect_list_and_call(self):
        manager = self._manager()
        saved = manager.upsert_server(
            self._stdio_config(
                env={"FAKE_MCP_SECRET": "top-secret"},
                cwd=str(self.tmp),
                args=["-u", str(FIXTURE), "--flag", "value with space"],
            )
        )
        server_id = saved["id"]
        self.assertEqual(server_id, "fake_server")
        self.assertEqual(saved["status"], "idle")
        self.assertEqual(saved["name"], "Fake Server")

        status = manager.reconnect(server_id)
        self.assertEqual(status["status"], "ready", status.get("error"))
        self.assertEqual(status["tool_count"], 5)
        self.assertEqual(status["protocol_version"], "2025-06-18")
        self.assertEqual(status["server_info"].get("name"), "fake-mcp")

        bindings = manager.tool_bindings()
        exposed_names = sorted(bindings)
        self.assertIn("mcp__fake_server__echo", exposed_names)
        self.assertIn("mcp__fake_server__weird_tool_name", exposed_names)
        echo_binding = bindings["mcp__fake_server__echo"]
        echo_schema = echo_binding["definition"]["function"]["parameters"]
        self.assertEqual(echo_schema["required"], ["text"])
        self.assertIs(echo_schema["additionalProperties"], False)
        self.assertIn("[MCP:Fake Server]", echo_binding["definition"]["function"]["description"])

        result = manager.call_tool(
            "mcp__fake_server__echo", {"text": "你好", "ping_client": True}
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "你好")
        self.assertEqual(result["structured_content"], {"echo": "你好"})

        added = manager.call_tool("mcp__fake_server__add", {"a": 2, "b": 5})
        self.assertTrue(added["ok"])
        self.assertEqual(added["content"], "7")

        env_info = manager.call_tool("mcp__fake_server__env_info", {})
        self.assertTrue(env_info["ok"])
        info = json.loads(env_info["content"])
        self.assertEqual(info["secret"], "top-secret")
        self.assertIn("--flag", info["argv"])
        self.assertIn("value with space", info["argv"])
        self.assertEqual(Path(info["cwd"]).resolve(), self.tmp.resolve())

        error_result = manager.call_tool("mcp__fake_server__is_error", {})
        self.assertFalse(error_result["ok"])
        self.assertIn("故意返回的错误", error_result["error"])

        weird = manager.call_tool("mcp__fake_server__weird_tool_name", {})
        self.assertTrue(weird["ok"])
        self.assertEqual(weird["content"], "weird ok")

        # 服务器仍在正常状态：isError 是工具结果，不是传输错误
        self.assertEqual(manager.public_server(server_id)["status"], "ready")
        manager.stop()
        self.assertEqual(manager.public_server(server_id)["status"], "idle")
        self.assertEqual(manager.tool_bindings(), {})

    def test_public_state_masks_secrets_and_edits_preserve_or_clear_them(self):
        manager = self._manager()
        saved = manager.upsert_server(
            self._stdio_config(env={"FAKE_MCP_SECRET": "top-secret"}, timeout=12)
        )
        server_id = saved["id"]
        state = manager.public_state()
        serialized = json.dumps(state, ensure_ascii=False)
        self.assertNotIn("top-secret", serialized)
        server = state["servers"][0]
        self.assertEqual(server["env_keys"], ["FAKE_MCP_SECRET"])
        self.assertTrue(server["has_env"])
        self.assertEqual(server["timeout"], 12)
        saved_file = json.loads((self.tmp / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(
            saved_file["servers"][0]["env"]["FAKE_MCP_SECRET"], "top-secret"
        )

        edited = manager.upsert_server(
            {"id": server_id, "name": "改名后", "timeout": 20}
        )
        self.assertEqual(edited["name"], "改名后")
        self.assertEqual(edited["env_keys"], ["FAKE_MCP_SECRET"])
        self.assertEqual(edited["timeout"], 20)
        self.assertEqual(edited["status"], "idle")

        manager.reconnect(server_id)
        self.assertEqual(manager.public_server(server_id)["status"], "ready")
        # 修改配置会让旧连接失效
        edited = manager.upsert_server({"id": server_id, "name": "再次改名"})
        self.assertEqual(edited["status"], "idle")
        self.assertEqual(manager.tool_bindings(), {})

        cleared = manager.upsert_server({"id": server_id, "clear_env": True})
        self.assertEqual(cleared["env_keys"], [])
        self.assertFalse(cleared["has_env"])
        saved_file = json.loads((self.tmp / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_file["servers"][0]["env"], {})

        manager.delete_server(server_id)
        self.assertIsNone(manager.public_server(server_id))
        self.assertEqual(manager.public_state()["servers"], [])
        saved_file = json.loads((self.tmp / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_file["servers"], [])
        with self.assertRaises(ValueError):
            manager.delete_server(server_id)

    def test_loads_claude_desktop_style_mapping_and_skips_invalid(self):
        config_path = self.tmp / "mcp.json"
        config_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "fake": {
                            "command": sys.executable,
                            "args": ["-u", str(FIXTURE)],
                            "env": {"FAKE_MCP_SECRET": "mapped"},
                        },
                        "broken": {"command": ""},
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        manager = self._manager()
        servers = manager.public_state()["servers"]
        self.assertEqual([item["id"] for item in servers], ["fake"])
        status = manager.reconnect("fake")
        self.assertEqual(status["status"], "ready", status.get("error"))
        result = manager.call_tool("mcp__fake__env_info", {})
        self.assertEqual(json.loads(result["content"])["secret"], "mapped")

    def test_missing_command_marks_server_error(self):
        manager = self._manager()
        saved = manager.upsert_server(
            {
                "name": "Missing",
                "transport": "stdio",
                "command": "definitely-not-a-real-mcp-command-ai-friend-test",
            }
        )
        status = manager.reconnect(saved["id"])
        self.assertEqual(status["status"], "error")
        self.assertIn("找不到启动命令", status["error"])
        self.assertEqual(manager.tool_bindings(), {})
        missing = manager.call_tool("mcp__missing__x", {})
        self.assertFalse(missing["ok"])
        self.assertIn("未知的 MCP 工具", missing["error"])

    def test_tool_registry_exposes_mcp_tools_for_mainline_and_branch(self):
        manager = self._manager()
        saved = manager.upsert_server(self._stdio_config())
        manager.reconnect(saved["id"])
        memory = MemoryManager(str(self.tmp / "memory.md"))
        registry = ToolRegistry(memory, mcp=manager)

        mainline_names = [
            tool["function"]["name"] for tool in registry.definitions(mainline=True)
        ]
        branch_names = [
            tool["function"]["name"] for tool in registry.definitions()
        ]
        self.assertIn("mcp__fake_server__echo", mainline_names)
        self.assertIn("mcp__fake_server__echo", branch_names)
        groups = {group.name: group for group in registry.groups()}
        self.assertIn("mcp", groups)
        self.assertEqual(
            sorted(groups["mcp"].handlers),
            sorted(manager.tool_bindings()),
        )

        result = json.loads(
            registry.execute(
                "mcp__fake_server__echo",
                {"text": "via registry"},
                mainline=False,
            )
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "via registry")

        unknown = json.loads(
            registry.execute("mcp__fake_server__missing", {}, mainline=True)
        )
        self.assertFalse(unknown["ok"])
        self.assertIn("未知", unknown["error"])

        manager.stop()
        names_after_stop = [
            tool["function"]["name"] for tool in registry.definitions()
        ]
        self.assertNotIn("mcp__fake_server__echo", names_after_stop)

    def test_ai_friend_loads_mcp_and_refreshes_tool_snapshots(self):
        mcp_file = self.tmp / "mcp.json"
        mcp_file.write_text(
            json.dumps(
                {
                    "servers": [
                        {
                            **self._stdio_config(),
                            "enabled": True,
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        friend = AIFriend(
            memory_path=str(self.tmp / "memory.md"),
            profile_path=str(self.tmp / "friend.json"),
            workspace_dir=str(self.tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
            mcp_path=str(mcp_file),
        )
        self.addCleanup(friend.close)
        self.assertTrue(friend.mcp.wait_until_idle(10))

        mainline_names = [tool["function"]["name"] for tool in friend._tool_definitions]
        branch_names = [
            tool["function"]["name"] for tool in friend._branch_tool_definitions
        ]
        self.assertIn("mcp__fake_server__echo", mainline_names)
        self.assertIn("mcp__fake_server__echo", branch_names)
        detail = friend.get_tool_detail()
        self.assertIn(
            "mcp__fake_server__echo", [tool["name"] for tool in detail["mainline"]]
        )
        self.assertIn(
            "mcp__fake_server__echo", [tool["name"] for tool in detail["branch"]]
        )

        result = json.loads(
            friend.tools.execute("mcp__fake_server__add", {"a": 20, "b": 22})
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "42")

        # 修改 RAG 配置会刷新工具快照，不能丢掉 MCP 工具
        friend.configure_rag("", False)
        mainline_names = [tool["function"]["name"] for tool in friend._tool_definitions]
        self.assertIn("mcp__fake_server__echo", mainline_names)
        result = json.loads(
            friend.tools.execute("mcp__fake_server__echo", {"text": "still here"})
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "still here")

        friend.close()
        self.assertNotIn(
            "mcp__fake_server__echo",
            [tool["function"]["name"] for tool in friend._tool_definitions],
        )


class _FakeHTTPMCPHandler(BaseHTTPRequestHandler):
    """Streamable HTTP MCP 测试服务器。"""

    session_id = "test-session-123"

    def log_message(self, format, *args):  # noqa: A002
        pass

    def _record_headers(self):
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "session": self.headers.get("Mcp-Session-Id"),
                "protocol": self.headers.get("MCP-Protocol-Version"),
                "accept": self.headers.get("Accept"),
            }
        )

    def _send_json(self, payload, *, status=200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        self._record_headers()
        length = int(self.headers.get("Content-Length") or 0)
        message = json.loads(self.rfile.read(length).decode("utf-8"))
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "fake-http", "version": "0.1"},
                    },
                },
                headers={"Mcp-Session-Id": self.session_id},
            )
            return
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "tools/list":
            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "tools": [
                            {
                                "name": "http_echo",
                                "description": "通过 Streamable HTTP 回显",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "value": {"type": "string"}
                                    },
                                },
                            }
                        ]
                    },
                }
            )
            return
        if method == "tools/call":
            params = message.get("params") or {}
            value = (params.get("arguments") or {}).get("value", "")
            if params.get("name") != "http_echo":
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "未知工具"},
                    }
                )
                return
            response_message = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": f"http:{value}"}],
                    "structuredContent": {"value": value},
                },
            }
            sse_body = (
                ": keepalive\n\n"
                "event: message\n"
                "data: "
                + json.dumps(response_message, ensure_ascii=False)
                + "\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(sse_body)))
            self.end_headers()
            self.wfile.write(sse_body)
            return
        self._send_json(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": "Method not found"},
            }
        )

    def do_DELETE(self):  # noqa: N802
        self._record_headers()
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class MCPHTTPTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHTTPMCPHandler)
        self.server.requests = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.manager = MCPManager(str(self.tmp / "mcp.json"))

    def tearDown(self):
        self.manager.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_streamable_http_handshake_headers_and_sse_call(self):
        saved = self.manager.upsert_server(
            {
                "name": "HTTP Fake",
                "transport": "http",
                "url": self.base + "/mcp",
                "headers": {"Authorization": "Bearer secret-token"},
                "timeout": 10,
            }
        )
        server_id = saved["id"]
        self.assertEqual(server_id, "http_fake")
        status = self.manager.reconnect(server_id)
        self.assertEqual(status["status"], "ready", status.get("error"))
        self.assertEqual(status["tool_count"], 1)
        self.assertEqual(status["protocol_version"], "2025-06-18")
        self.assertEqual(status["server_info"].get("name"), "fake-http")
        state_json = json.dumps(self.manager.public_state(), ensure_ascii=False)
        self.assertNotIn("secret-token", state_json)
        self.assertEqual(
            self.manager.public_server(server_id)["headers_keys"], ["Authorization"]
        )

        requests = list(self.server.requests)
        self.assertEqual(requests[0]["method"], "POST")
        self.assertTrue(all(item["authorization"] == "Bearer secret-token" for item in requests))
        methods = []
        for item in requests:
            methods.append(item["method"])
        self.assertIn("POST", methods)
        # 初始化后的每个请求都要带 session 和协议版本头
        for item in requests[1:]:
            self.assertEqual(item["session"], _FakeHTTPMCPHandler.session_id)
            self.assertEqual(item["protocol"], "2025-06-18")
        self.assertTrue(requests[0]["accept"])

        result = self.manager.call_tool(
            "mcp__http_fake__http_echo", {"value": "你好"}
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "http:你好")
        self.assertEqual(result["structured_content"], {"value": "你好"})

        self.manager.delete_server(server_id)
        deletes = [
            item for item in self.server.requests if item["method"] == "DELETE"
        ]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["session"], _FakeHTTPMCPHandler.session_id)

    def test_http_connection_error_reports_status(self):
        saved = self.manager.upsert_server(
            {
                "name": "No Listener",
                "transport": "http",
                "url": "http://127.0.0.1:9/mcp",
                "timeout": 1,
            }
        )
        status = self.manager.reconnect(saved["id"])
        self.assertEqual(status["status"], "error")
        self.assertTrue(status["error"])
        self.assertEqual(self.manager.tool_bindings(), {})


if __name__ == "__main__":
    unittest.main()
