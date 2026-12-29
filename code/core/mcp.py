"""
MCP（Model Context Protocol）客户端

让 AI 朋友连接外部 MCP 服务器，把服务器提供的工具注册给模型：

    - 配置：``config/mcp.json``（默认与朋友资料同目录）
    - 传输：本地子进程 stdio（换行分隔的 JSON-RPC）与 Streamable HTTP
    - 工具：把 MCP 工具暴露为 ``mcp__<server>__<tool>``，主线和分叉都可调用

只用 Python 标准库实现，不依赖官方 mcp SDK。
"""

from __future__ import annotations

import atexit
import hashlib
import http.client
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from .logging_utils import get_logger, preview
from .storage import read_json, write_json

logger = get_logger("mcp")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "mcp.json"

CLIENT_NAME = "ai-friend"
CLIENT_VERSION = "1.0"
PROTOCOL_VERSION = "2025-06-18"
DEFAULT_TIMEOUT = 60.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 600.0
MAX_TOOL_NAME_LENGTH = 64
MAX_TOOL_PAGES = 100
MAX_RESULT_CHARS = 30000

SERVER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
ENV_KEY_RE = re.compile(r"^[^=\x00\r\n]+$")
HEADER_NAME_RE = re.compile(r"^[^:\x00\r\n]+$")


class MCPError(RuntimeError):
    """MCP 协议或工具返回的错误。"""


class MCPTransportError(MCPError):
    """连接、进程退出、超时等传输层错误（服务器状态需要标成异常）。"""


@dataclass
class _Runtime:
    server_id: str
    config: Dict[str, Any]
    client: Optional[Any] = None
    status: str = "idle"
    error: str = ""
    tools: List[Dict[str, Any]] = field(default_factory=list)
    bindings: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    server_info: Dict[str, Any] = field(default_factory=dict)
    protocol_version: str = ""
    connected_at: str = ""
    generation: int = 0


# ---------------------------------------------------------------------------
# 配置校验与工具命名
# ---------------------------------------------------------------------------


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        return default
    if value is None:
        return default
    return bool(value)


def _normalize_timeout(value: Any) -> Any:
    if value is None or value == "":
        return DEFAULT_TIMEOUT
    if isinstance(value, bool):
        raise ValueError("超时时间必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("超时时间必须是数字")
    if not MIN_TIMEOUT <= number <= MAX_TIMEOUT:
        raise ValueError(
            f"超时时间必须在 {int(MIN_TIMEOUT)}-{int(MAX_TIMEOUT)} 秒之间"
        )
    return int(number) if number.is_integer() else number


def _normalize_mapping(value: Any, label: str) -> Dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是键值对象")
    result: Dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key).strip()
        if not key:
            continue
        if label == "请求头" and not HEADER_NAME_RE.match(key):
            raise ValueError(f"请求头名称不合法：{key}")
        if label == "环境变量" and not ENV_KEY_RE.match(key):
            raise ValueError(f"环境变量名称不合法：{key}")
        if raw_value is None:
            text = ""
        elif isinstance(raw_value, (dict, list)):
            raise ValueError(f"{label} 的值必须是字符串")
        else:
            text = str(raw_value)
        if "\x00" in text or ("\r" in text or "\n" in text):
            raise ValueError(f"{label}「{key}」的值不能包含换行或空字符")
        result[key] = text
    return result


def _slug(value: str, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip())
    text = re.sub(r"_+", "_", text).strip("_-")
    return text or fallback


def _generate_server_id(name: str, existing_ids: Set[str]) -> str:
    base = _slug(name, "server").lower()[:36].strip("_-") or "server"
    candidate = base
    counter = 2
    while candidate in existing_ids:
        suffix = f"_{counter}"
        candidate = base[: 40 - len(suffix)].rstrip("_-") + suffix
        counter += 1
    return candidate


def normalize_server_config(
    raw: Dict[str, Any],
    *,
    existing_ids: Set[str],
    existing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """校验并补全一个 MCP 服务器配置；编辑时省略的字段沿用 existing。"""
    if not isinstance(raw, dict):
        raise ValueError("服务器配置必须是 JSON 对象")
    merged: Dict[str, Any] = dict(existing or {})
    for key, value in raw.items():
        if value is None:
            # 密钥类字段留空表示保持原值；其余字段也按“未填写”处理
            continue
        merged[key] = value

    name = str(merged.get("name") or "").strip()
    if not name:
        raise ValueError("名称不能为空")
    if len(name) > 80:
        raise ValueError("名称不能超过 80 个字符")

    transport = str(merged.get("transport") or merged.get("type") or "").strip().lower()
    if transport == "sse":
        raise ValueError("暂不支持旧版 SSE 传输，请使用 Streamable HTTP（transport=http）")
    if transport not in ("stdio", "http"):
        if merged.get("command"):
            transport = "stdio"
        elif merged.get("url"):
            transport = "http"
        else:
            transport = "stdio"

    server_id = str(merged.get("id") or "").strip()
    if server_id:
        if not SERVER_ID_RE.match(server_id):
            raise ValueError("ID 只能包含字母、数字、下划线和连字符，最长 40 个字符")
        if server_id in existing_ids:
            raise ValueError(f"服务器 ID 已存在：{server_id}")
    else:
        server_id = _generate_server_id(name, existing_ids)

    result: Dict[str, Any] = {
        "id": server_id,
        "name": name,
        "enabled": _coerce_bool(merged.get("enabled"), True),
        "transport": transport,
        "timeout": _normalize_timeout(merged.get("timeout")),
    }

    if transport == "stdio":
        command = str(merged.get("command") or "").strip()
        if not command:
            raise ValueError("stdio 服务器需要填写启动命令")
        args_raw = merged.get("args")
        if args_raw is None:
            args: List[str] = []
        elif isinstance(args_raw, list):
            args = [
                str(item)
                for item in args_raw
                if item is not None and str(item).strip() != ""
            ]
        elif isinstance(args_raw, str):
            args = [line.strip() for line in args_raw.splitlines() if line.strip()]
        else:
            raise ValueError("args 必须是字符串数组")
        cwd = str(merged.get("cwd") or "").strip()
        env = _normalize_mapping(merged.get("env"), "环境变量")
        result.update(
            {
                "command": command,
                "args": args,
                "cwd": cwd,
                "env": env,
            }
        )
    else:
        url = str(merged.get("url") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "HTTP 服务器地址必须以 http:// 或 https:// 开头并包含主机"
            )
        headers = _normalize_mapping(merged.get("headers"), "请求头")
        result.update({"url": url, "headers": headers})

    return result


def _exposed_tool_name(server_id: str, tool_name: str, used: Set[str]) -> str:
    """生成 OpenAI 兼容的 MCP 工具名（最多 64 个字符，只含字母数字 _ -）。"""
    server_part = _slug(server_id, "server")[:20]
    prefix = f"mcp__{server_part}__"
    tool_part = _slug(tool_name, "tool")
    max_part = MAX_TOOL_NAME_LENGTH - len(prefix)
    candidate = prefix + tool_part[:max_part]
    if candidate in used:
        digest = hashlib.sha1(
            f"{server_id}\x00{tool_name}".encode("utf-8")
        ).hexdigest()[:6]
        counter = 1
        while candidate in used:
            suffix = f"_{digest}" if counter == 1 else f"_{digest}{counter}"
            candidate = prefix + tool_part[: max_part - len(suffix)] + suffix
            counter += 1
    return candidate


def _tool_definition(
    exposed_name: str,
    server_name: str,
    tool: Dict[str, Any],
    original_name: str,
) -> Dict[str, Any]:
    description = str(
        tool.get("description") or tool.get("title") or original_name or ""
    ).strip()
    description = f"[MCP:{server_name}] {description}".strip()
    schema = tool.get("inputSchema")
    if isinstance(schema, dict):
        try:
            schema = json.loads(json.dumps(schema, ensure_ascii=False))
        except (TypeError, ValueError):
            schema = None
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    if not schema.get("type"):
        schema["type"] = "object"
    if schema.get("type") == "object" and not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    return {
        "type": "function",
        "function": {
            "name": exposed_name,
            "description": description,
            "parameters": schema,
        },
    }


def _truncate(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（MCP 工具结果过长，已截断，共 {len(text)} 字）"


def format_tool_result(result: Any) -> Dict[str, Any]:
    """把 MCP tools/call 的 result 转成工具循环使用的 {ok, content, ...}。"""
    if not isinstance(result, dict):
        return {"ok": True, "content": _truncate(str(result))}

    is_error = bool(result.get("isError"))
    content = result.get("content")
    parts: List[str] = []
    if isinstance(content, str):
        if content:
            parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                if block is not None:
                    parts.append(str(block))
                continue
            block_type = str(block.get("type") or "")
            if block_type == "text":
                text = block.get("text")
                if text is not None:
                    parts.append(str(text))
            elif block_type == "image":
                mime = str(block.get("mimeType") or "image/*")
                parts.append(f"[图片内容：{mime}，未内嵌到工具结果中]")
            elif block_type == "audio":
                mime = str(block.get("mimeType") or "audio/*")
                parts.append(f"[音频内容：{mime}，未内嵌到工具结果中]")
            elif block_type == "resource":
                resource = block.get("resource")
                if isinstance(resource, dict):
                    uri = str(resource.get("uri") or "")
                    if resource.get("text") is not None:
                        parts.append(
                            f"[资源 {uri}]\n{resource.get('text')}"
                        )
                    else:
                        mime = str(resource.get("mimeType") or "application/octet-stream")
                        parts.append(f"[二进制资源：{uri}（{mime}），未内嵌]")
                else:
                    parts.append(str(resource or ""))
            elif block_type == "resource_link":
                name = str(block.get("name") or block.get("title") or "资源")
                uri = str(block.get("uri") or "")
                description = str(block.get("description") or "").strip()
                line = f"[资源链接：{name} {uri}]".strip()
                if description:
                    line += f" {description}"
                parts.append(line)
            elif block.get("text") is not None:
                parts.append(str(block.get("text")))
            else:
                parts.append(f"[MCP 内容块：{block_type or '未知类型'}]")
    elif content is not None:
        parts.append(str(content))

    structured = result.get("structuredContent")
    if not parts and structured is not None:
        try:
            parts.append(json.dumps(structured, ensure_ascii=False))
        except (TypeError, ValueError):
            parts.append(str(structured))

    text = _truncate("\n".join(parts).strip())
    payload: Dict[str, Any] = {"ok": not is_error, "content": text}
    if is_error:
        payload["error"] = text or "MCP 工具返回错误"
    if structured is not None:
        try:
            encoded = json.dumps(structured, ensure_ascii=False)
        except (TypeError, ValueError):
            encoded = ""
        if encoded and len(encoded) <= MAX_RESULT_CHARS:
            payload["structured_content"] = structured
    return payload


# ---------------------------------------------------------------------------
# 客户端公共握手
# ---------------------------------------------------------------------------


def _initialize_client(client: Any) -> None:
    result = client._request(
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        },
    )
    if not isinstance(result, dict):
        raise MCPError("MCP initialize 返回格式不正确")
    protocol = str(result.get("protocolVersion") or "").strip()
    if not protocol:
        raise MCPError("MCP initialize 响应缺少 protocolVersion")
    client.protocol_version = protocol
    server_info = result.get("serverInfo")
    client.server_info = server_info if isinstance(server_info, dict) else {}
    capabilities = result.get("capabilities")
    client.capabilities = capabilities if isinstance(capabilities, dict) else {}
    client.instructions = str(result.get("instructions") or "")
    client._notify("notifications/initialized")


def _list_client_tools(client: Any) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    seen_cursors: Set[str] = set()
    for _ in range(MAX_TOOL_PAGES):
        params: Dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        result = client._request("tools/list", params)
        if not isinstance(result, dict):
            raise MCPError("MCP tools/list 返回格式不正确")
        page = result.get("tools")
        if not isinstance(page, list):
            raise MCPError("MCP tools/list 缺少 tools 数组")
        for tool in page:
            if not isinstance(tool, dict):
                continue
            name = str(tool.get("name") or "").strip()
            if name:
                tools.append(tool)
        next_cursor = result.get("nextCursor")
        if not next_cursor:
            return tools
        cursor = str(next_cursor)
        if cursor in seen_cursors:
            raise MCPError("MCP tools/list 的 nextCursor 出现循环")
        seen_cursors.add(cursor)
    raise MCPError("MCP tools/list 分页次数过多")


def _jsonrpc_error_text(message: Dict[str, Any]) -> str:
    error = message.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        text = str(error.get("message") or "").strip()
        data = error.get("data")
        detail = f"{text}" if text else "未知错误"
        if code is not None:
            detail = f"{detail}（code {code}）"
        if data is not None:
            try:
                serialized = json.dumps(data, ensure_ascii=False)
            except (TypeError, ValueError):
                serialized = str(data)
            detail += f"：{serialized[:500]}"
        return detail
    return str(error)


def _resolve_rpc_message(message: Dict[str, Any]) -> Any:
    if "error" in message:
        raise MCPError(f"MCP 服务器返回错误：{_jsonrpc_error_text(message)}")
    return message.get("result")


# ---------------------------------------------------------------------------
# stdio 客户端
# ---------------------------------------------------------------------------


class _StdioMCPClient:
    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = dict(config)
        self.timeout = float(config.get("timeout") or DEFAULT_TIMEOUT)
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._messages: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._stderr: Deque[str] = deque(maxlen=50)
        self._next_id = 0
        self._closed = False
        self._eof_error: Optional[MCPTransportError] = None
        self.protocol_version = ""
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}
        self.instructions = ""
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

    # ---------------- 进程与日志 ----------------
    def _stderr_tail(self) -> str:
        if not self._stderr:
            return ""
        return " / ".join(self._stderr)[-600:]

    def _transport_error(self, prefix: str) -> MCPTransportError:
        details = prefix
        proc = self._proc
        if proc is not None:
            code = proc.poll()
            if code is not None:
                details += f"（退出码 {code}）"
        tail = self._stderr_tail()
        if tail:
            details += f"：{tail}"
        return MCPTransportError(details)

    def _drain_stdout(self, proc: subprocess.Popen, messages: "queue.Queue[Dict[str, Any]]") -> None:
        source = proc.stdout
        try:
            if source is not None:
                for raw_line in source:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError:
                        logger.debug("忽略 MCP 服务器 stdout 非 JSON 行：%s", preview(line, 160))
                        continue
                    if isinstance(message, list):
                        for item in message:
                            if isinstance(item, dict):
                                messages.put(item)
                    elif isinstance(message, dict):
                        messages.put(message)
        except Exception as exc:  # 管道关闭等
            logger.debug("读取 MCP stdout 结束：%s", exc)
        finally:
            messages.put({"_mcp_eof": True})

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        source = proc.stderr
        try:
            if source is not None:
                for raw_line in source:
                    line = raw_line.rstrip()
                    if not line:
                        continue
                    self._stderr.append(line[:800])
                    logger.debug("MCP stderr [%s]：%s", self.config.get("id"), preview(line, 300))
        except Exception as exc:
            logger.debug("读取 MCP stderr 结束：%s", exc)

    def _start_process(self) -> None:
        if self._closed:
            raise MCPTransportError("MCP 客户端已关闭")
        command = str(self.config.get("command") or "")
        args = [str(item) for item in (self.config.get("args") or [])]
        cwd = str(self.config.get("cwd") or "").strip() or None
        if cwd and not os.path.isabs(cwd):
            cwd = str((PROJECT_ROOT / cwd).resolve())
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in (self.config.get("env") or {}).items()})
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": cwd,
            "env": env,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "creationflags": creationflags,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True
        self._messages = queue.Queue()
        self._stderr.clear()
        self._eof_error = None
        try:
            proc = subprocess.Popen([command, *args], **kwargs)
        except FileNotFoundError as exc:
            raise MCPTransportError(f"找不到启动命令：{command}") from exc
        except OSError as exc:
            raise MCPTransportError(f"无法启动 MCP 服务器：{exc}") from exc
        self._proc = proc
        self._stdout_thread = threading.Thread(
            target=self._drain_stdout,
            args=(proc, self._messages),
            name=f"mcp-{self.config.get('id', 'server')}-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            args=(proc,),
            name=f"mcp-{self.config.get('id', 'server')}-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    # ---------------- JSON-RPC ----------------
    def _send_message(self, payload: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise self._transport_error("MCP 服务器进程未启动")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise self._transport_error(f"向 MCP 服务器发送消息失败：{exc}") from exc

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            self._send_message(payload)

    def _answer_server_request(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        if method == "ping":
            self._send_message({"jsonrpc": "2.0", "id": request_id, "result": {}})
            return
        self._send_message(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"客户端不支持该请求：{method}",
                },
            }
        )

    def _request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        wait_seconds = self.timeout if timeout is None else float(timeout)
        with self._lock:
            if self._closed or self._proc is None:
                raise MCPTransportError("MCP 客户端未连接")
            if self._eof_error is not None:
                raise self._eof_error
            if self._proc.poll() is not None and self._eof_error is None:
                # 给读取线程一点时间收集 stderr；然后按进程退出处理
                time.sleep(0.02)
                if self._eof_error is not None:
                    raise self._eof_error
                raise self._transport_error("MCP 服务器进程已退出")

            self._next_id += 1
            request_id = self._next_id
            payload: Dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params
            self._send_message(payload)

            deadline = time.monotonic() + wait_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MCPTransportError(
                        f"等待 MCP 服务器响应超时（{wait_seconds:g} 秒，方法：{method}）"
                    )
                try:
                    message = self._messages.get(timeout=remaining)
                except queue.Empty:
                    raise MCPTransportError(
                        f"等待 MCP 服务器响应超时（{wait_seconds:g} 秒，方法：{method}）"
                    )
                if message.get("_mcp_eof"):
                    self._eof_error = self._transport_error(
                        "MCP 服务器进程已退出"
                    )
                    raise self._eof_error
                if (
                    "method" in message
                    and "id" in message
                    and "result" not in message
                    and "error" not in message
                ):
                    # 服务器发来的请求（如 ping），先回复再继续等待自己的响应
                    try:
                        self._answer_server_request(message)
                    except MCPTransportError:
                        raise
                    continue
                if message.get("id") == request_id and (
                    "result" in message or "error" in message
                ):
                    return _resolve_rpc_message(message)
                # 服务器通知、过期的响应或其他请求的响应：忽略

    # ---------------- 对外操作 ----------------
    def connect(self) -> None:
        with self._lock:
            self._closed = False
            self._start_process()
        _initialize_client(self)

    def list_tools(self) -> List[Dict[str, Any]]:
        return _list_client_tools(self)

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        return self._request("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self) -> None:
        with self._lock:
            if self._closed and self._proc is None:
                return
            self._closed = True
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        exited = False
        try:
            proc.wait(timeout=0.8)
            exited = True
        except subprocess.TimeoutExpired:
            pass
        if not exited:
            _terminate_process_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=flags,
                check=False,
            )
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Streamable HTTP 客户端
# ---------------------------------------------------------------------------


class _HttpMCPClient:
    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = dict(config)
        self.url = str(config.get("url") or "")
        self.headers = {
            str(k): str(v) for k, v in (config.get("headers") or {}).items()
        }
        self.timeout = float(config.get("timeout") or DEFAULT_TIMEOUT)
        self._lock = threading.RLock()
        self._next_id = 0
        self.session_id = ""
        self.protocol_version = ""
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}
        self.instructions = ""

    @staticmethod
    def _set_header(headers: Dict[str, str], name: str, value: str) -> None:
        for key in list(headers):
            if key.lower() == name.lower():
                del headers[key]
        headers[name] = value

    def _post(
        self, payload: Dict[str, Any], *, timeout: Optional[float] = None
    ) -> Any:
        wait_seconds = self.timeout if timeout is None else float(timeout)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        for key, value in self.headers.items():
            self._set_header(headers, key, value)
        if self.session_id:
            self._set_header(headers, "Mcp-Session-Id", self.session_id)
        if self.protocol_version:
            self._set_header(headers, "MCP-Protocol-Version", self.protocol_version)
        request = urllib.request.Request(
            self.url, data=body, headers=headers, method="POST"
        )
        try:
            response = urllib.request.urlopen(request, timeout=wait_seconds)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(1200).decode("utf-8", "replace").strip()
            except Exception:
                pass
            message = f"MCP HTTP 请求失败：HTTP {exc.code}"
            if detail:
                message += f"：{detail[:500]}"
            raise MCPTransportError(message) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise MCPTransportError(f"无法连接 MCP 服务器 {self.url}：{reason}") from exc

        request_id = payload.get("id")
        with response:
            session_header = response.headers.get("Mcp-Session-Id")
            if session_header:
                self.session_id = session_header.strip()
            if request_id is None:
                try:
                    response.read(2048)
                except Exception:
                    pass
                return None
            if response.status == 204:
                return None
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in content_type:
                return self._read_sse(response, request_id)
            try:
                raw = response.read().decode("utf-8", "replace")
            except (OSError, http.client.HTTPException) as exc:
                raise MCPTransportError(f"读取 MCP 响应失败：{exc}") from exc
            if not raw.strip():
                raise MCPTransportError("MCP 服务器返回了空响应")
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise MCPError(f"MCP 服务器返回的不是合法 JSON：{preview(raw, 200)}") from exc
            return self._pick_response(data, request_id)

    def _pick_response(self, data: Any, request_id: Any) -> Any:
        messages = data if isinstance(data, list) else [data]
        candidates = [item for item in messages if isinstance(item, dict)]
        for message in candidates:
            if message.get("id") == request_id and (
                "result" in message or "error" in message
            ):
                return _resolve_rpc_message(message)
        # 没带 id 的 error 也比较常见，尽量给出明确错误
        for message in candidates:
            if "error" in message and message.get("id") in (None, request_id):
                raise MCPError(
                    f"MCP 服务器返回错误：{_jsonrpc_error_text(message)}"
                )
        raise MCPError("MCP 响应中没有找到与请求匹配的 id")

    def _read_sse(self, response: Any, request_id: Any) -> Any:
        data_lines: List[str] = []
        event_name = ""
        try:
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if data_lines:
                        payload_text = "\n".join(data_lines)
                        event = event_name
                        data_lines = []
                        event_name = ""
                        if event and event != "message":
                            continue
                        try:
                            message = json.loads(payload_text)
                        except ValueError:
                            continue
                        items = message if isinstance(message, list) else [message]
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            if item.get("id") == request_id and (
                                "result" in item or "error" in item
                            ):
                                return _resolve_rpc_message(item)
                    else:
                        event_name = ""
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
        except (OSError, http.client.HTTPException) as exc:
            raise MCPTransportError(f"读取 MCP SSE 响应失败：{exc}") from exc
        raise MCPTransportError("MCP SSE 流在返回响应前结束")

    def _request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        with self._lock:
            self._next_id += 1
            payload: Dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params
            result = self._post(payload, timeout=timeout)
            if result is None:
                raise MCPTransportError(f"MCP 服务器没有返回 {method} 的结果")
            return result

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            self._post(payload)

    def connect(self) -> None:
        self.session_id = ""
        self.protocol_version = ""
        _initialize_client(self)

    def list_tools(self) -> List[Dict[str, Any]]:
        return _list_client_tools(self)

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        return self._request("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self) -> None:
        session_id = self.session_id
        self.session_id = ""
        if not session_id:
            return
        headers: Dict[str, str] = {}
        for key, value in self.headers.items():
            self._set_header(headers, key, value)
        self._set_header(headers, "Mcp-Session-Id", session_id)
        if self.protocol_version:
            self._set_header(headers, "MCP-Protocol-Version", self.protocol_version)
        try:
            request = urllib.request.Request(self.url, headers=headers, method="DELETE")
            with urllib.request.urlopen(request, timeout=min(self.timeout, 2.0)):
                pass
        except Exception:
            pass


def _build_client(config: Dict[str, Any]) -> Any:
    if config.get("transport") == "http":
        return _HttpMCPClient(config)
    return _StdioMCPClient(config)


def _safe_close(client: Any) -> None:
    try:
        client.close()
    except Exception:
        logger.debug("关闭 MCP 客户端失败", exc_info=True)


# ---------------------------------------------------------------------------
# 管理器：配置持久化、连接生命周期、工具绑定
# ---------------------------------------------------------------------------


class MCPManager:
    """管理 MCP 服务器配置、连接、工具列表，并给工具注册表提供绑定。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._servers: List[Dict[str, Any]] = []
        self._runtimes: Dict[str, _Runtime] = {}
        self._used_names: Set[str] = set()
        self._threads: Dict[str, threading.Thread] = {}
        self._active_connects = 0
        self._started = False
        self._change_callback: Optional[Callable[[], None]] = None
        self._atexit_registered = False
        self._load()

    # ---------------- 配置读写 ----------------
    def _load(self) -> None:
        raw: Any = None
        if self.config_path.exists():
            raw = read_json(self.config_path)
        entries: List[Any] = []
        if isinstance(raw, dict):
            if isinstance(raw.get("servers"), list):
                entries = raw["servers"]
            elif isinstance(raw.get("mcpServers"), dict):
                # 兼容 Claude Desktop 风格的 { "mcpServers": { "name": {...} } }
                for name, spec in raw["mcpServers"].items():
                    if not isinstance(spec, dict):
                        continue
                    converted = dict(spec)
                    converted.setdefault("name", str(name))
                    converted.setdefault("id", str(name))
                    if converted.get("command"):
                        converted["transport"] = "stdio"
                    elif converted.get("url"):
                        converted["transport"] = "http"
                    entries.append(converted)
        elif isinstance(raw, list):
            entries = raw
        self._servers = []
        self._runtimes = {}
        self._used_names = set()
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                logger.warning("忽略 config/mcp.json 中无效的服务器配置（第 %d 项）", index + 1)
                continue
            try:
                config = normalize_server_config(
                    entry, existing_ids=set(self._runtimes)
                )
            except ValueError as exc:
                logger.warning("忽略 config/mcp.json 中的 MCP 服务器：%s", exc)
                continue
            self._servers.append(config)
            enabled = bool(config.get("enabled"))
            self._runtimes[config["id"]] = _Runtime(
                server_id=config["id"],
                config=config,
                status="idle" if enabled else "disabled",
            )

    def _persist(self, servers: List[Dict[str, Any]]) -> None:
        write_json(self.config_path, {"servers": servers}, mode=0o600)

    def set_change_callback(self, callback: Optional[Callable[[], None]]) -> None:
        with self._lock:
            self._change_callback = callback

    def _notify_change(self) -> None:
        with self._lock:
            callback = self._change_callback
        if not callable(callback):
            return
        try:
            callback()
        except Exception:
            logger.exception("MCP 工具列表变更回调失败")

    # ---------------- 生命周期 ----------------
    def _register_atexit(self) -> None:
        if self._atexit_registered:
            return
        self._atexit_registered = True
        manager_ref = weakref.ref(self)

        def _cleanup() -> None:
            manager = manager_ref()
            if manager is not None:
                manager.stop()

        atexit.register(_cleanup)

    def start(self) -> None:
        """在后台连接所有已启用但尚未连接的服务器。"""
        with self._lock:
            if self._started:
                return
            self._started = True
            targets = [
                rt.server_id
                for rt in self._runtimes.values()
                if rt.config.get("enabled") and rt.status == "idle"
            ]
            for server_id in targets:
                thread = threading.Thread(
                    target=self._background_reconnect,
                    args=(server_id,),
                    name=f"mcp-connect-{server_id}",
                    daemon=True,
                )
                self._threads[server_id] = thread
        self._register_atexit()
        for server_id in targets:
            thread = self._threads.get(server_id)
            if thread is not None:
                thread.start()

    def _background_reconnect(self, server_id: str) -> None:
        try:
            self.reconnect(server_id)
        except Exception:
            logger.exception("后台连接 MCP 服务器失败：%s", server_id)

    def wait_until_idle(self, timeout: float = 15.0) -> bool:
        """等待所有后台连接/重连结束，返回是否在超时前全部结束。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                threads = [
                    thread
                    for thread in self._threads.values()
                    if thread is not threading.current_thread()
                ]
            for thread in threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                thread.join(remaining)
            with self._idle:
                alive = any(
                    thread.is_alive()
                    for thread in self._threads.values()
                    if thread is not threading.current_thread()
                )
                if self._active_connects <= 0 and not alive:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(min(remaining, 0.1))

    def stop(self) -> None:
        """关闭全部 MCP 客户端与子进程（可重复调用）。"""
        with self._lock:
            self._started = False
            clients: List[Any] = []
            changed = bool(self._runtimes)
            for rt in self._runtimes.values():
                rt.generation += 1
                if rt.client is not None:
                    clients.append(rt.client)
                    rt.client = None
                self._release_bindings(rt)
                rt.tools = []
                rt.error = ""
                rt.connected_at = ""
                rt.server_info = {}
                rt.protocol_version = ""
                rt.status = "idle" if rt.config.get("enabled") else "disabled"
            self._idle.notify_all()
        for client in clients:
            _safe_close(client)
        if changed:
            self._notify_change()

    # ---------------- 运行时快照与工具绑定 ----------------
    def _release_bindings(self, rt: _Runtime) -> None:
        for name in rt.bindings:
            self._used_names.discard(name)
        rt.bindings = {}

    def _build_bindings(self, rt: _Runtime) -> Dict[str, Dict[str, Any]]:
        bindings: Dict[str, Dict[str, Any]] = {}
        server_name = str(rt.config.get("name") or rt.server_id)
        for tool in rt.tools:
            original = str(tool.get("name") or "").strip()
            if not original:
                continue
            exposed = _exposed_tool_name(rt.server_id, original, self._used_names)
            self._used_names.add(exposed)
            definition = _tool_definition(exposed, server_name, tool, original)
            bindings[exposed] = {
                "exposed_name": exposed,
                "server_id": rt.server_id,
                "server_name": server_name,
                "tool_name": original,
                "title": str(tool.get("title") or ""),
                "description": str(
                    (definition.get("function") or {}).get("description") or ""
                ),
                "definition": definition,
            }
        return bindings

    def _public_server_locked(self, rt: _Runtime) -> Dict[str, Any]:
        config = rt.config
        data: Dict[str, Any] = {
            "id": rt.server_id,
            "name": config.get("name", ""),
            "enabled": bool(config.get("enabled")),
            "transport": config.get("transport", "stdio"),
            "timeout": config.get("timeout", DEFAULT_TIMEOUT),
            "status": rt.status,
            "error": rt.error,
            "tool_count": len(rt.bindings) if rt.status == "ready" else 0,
            "tools": [],
            "server_info": dict(rt.server_info),
            "protocol_version": rt.protocol_version,
            "connected_at": rt.connected_at,
        }
        if rt.status == "ready":
            data["tools"] = [
                {
                    "name": binding["tool_name"],
                    "exposed_name": exposed,
                    "title": binding["title"],
                }
                for exposed, binding in rt.bindings.items()
            ]
        if config.get("transport") == "http":
            headers = config.get("headers") or {}
            data.update(
                {
                    "url": config.get("url", ""),
                    "headers_keys": sorted(headers.keys()),
                    "has_headers": bool(headers),
                }
            )
        else:
            env = config.get("env") or {}
            data.update(
                {
                    "command": config.get("command", ""),
                    "args": list(config.get("args") or []),
                    "cwd": config.get("cwd", ""),
                    "env_keys": sorted(env.keys()),
                    "has_env": bool(env),
                }
            )
        return data

    def public_server(self, server_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rt = self._runtimes.get(str(server_id or ""))
            return self._public_server_locked(rt) if rt is not None else None

    def public_state(self) -> Dict[str, Any]:
        with self._lock:
            servers = [
                self._public_server_locked(self._runtimes[config["id"]])
                for config in self._servers
                if config.get("id") in self._runtimes
            ]
        enabled = sum(1 for item in servers if item.get("enabled"))
        ready = sum(1 for item in servers if item.get("status") == "ready")
        errors = sum(1 for item in servers if item.get("status") == "error")
        tool_count = sum(int(item.get("tool_count") or 0) for item in servers)
        return {
            "servers": servers,
            "summary": {
                "total": len(servers),
                "enabled": enabled,
                "ready": ready,
                "errors": errors,
                "tool_count": tool_count,
            },
        }

    def tool_bindings(self) -> Dict[str, Dict[str, Any]]:
        """当前可用的 MCP 工具：exposed_name -> 绑定信息。"""
        with self._lock:
            result: Dict[str, Dict[str, Any]] = {}
            for rt in self._runtimes.values():
                if rt.status != "ready" or rt.client is None:
                    continue
                result.update(rt.bindings)
            return result

    def call_tool(self, exposed_name: str, arguments: Any) -> Dict[str, Any]:
        with self._lock:
            runtime: Optional[_Runtime] = None
            binding: Optional[Dict[str, Any]] = None
            for rt in self._runtimes.values():
                candidate = rt.bindings.get(exposed_name)
                if candidate is not None:
                    runtime = rt
                    binding = candidate
                    break
        if runtime is None or binding is None:
            return {"ok": False, "error": f"未知的 MCP 工具：{exposed_name}"}
        server_name = str(runtime.config.get("name") or runtime.server_id)
        client = runtime.client
        if client is None or runtime.status != "ready":
            reason = runtime.error or "尚未连接"
            return {
                "ok": False,
                "error": f"MCP 服务器「{server_name}」不可用：{reason}",
            }
        call_arguments = arguments if isinstance(arguments, dict) else {}
        try:
            result = client.call_tool(binding["tool_name"], call_arguments)
        except MCPTransportError as exc:
            logger.warning(
                "调用 MCP 工具传输失败 -> %s/%s：%s",
                server_name,
                binding["tool_name"],
                exc,
            )
            with self._lock:
                if runtime.client is client:
                    runtime.status = "error"
                    runtime.error = str(exc)
            self._notify_change()
            return {
                "ok": False,
                "error": f"调用 MCP 工具失败（{server_name}）：{exc}",
            }
        except MCPError as exc:
            logger.warning(
                "MCP 工具返回错误 -> %s/%s：%s",
                server_name,
                binding["tool_name"],
                exc,
            )
            return {
                "ok": False,
                "error": f"调用 MCP 工具失败（{server_name}）：{exc}",
            }
        payload = format_tool_result(result)
        payload["server"] = server_name
        payload["tool"] = binding["tool_name"]
        return payload

    # ---------------- 配置操作 ----------------
    def upsert_server(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """新增或编辑一个服务器配置（不连接）；返回公开的服务器信息。"""
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        old_client: Optional[Any] = None
        with self._lock:
            raw_id = str(payload.get("id") or "").strip()
            existing = self._runtimes.get(raw_id) if raw_id else None
            existing_ids = set(self._runtimes) - ({raw_id} if existing else set())
            prepared = dict(payload)
            for key in ("env", "headers"):
                if prepared.get(f"clear_{key}"):
                    prepared[key] = {}
                prepared.pop(f"clear_{key}", None)
            config = normalize_server_config(
                prepared,
                existing_ids=existing_ids,
                existing=existing.config if existing is not None else None,
            )
            server_id = config["id"]
            new_servers: List[Dict[str, Any]] = []
            replaced = False
            for server in self._servers:
                if server.get("id") == server_id:
                    new_servers.append(config)
                    replaced = True
                else:
                    new_servers.append(dict(server))
            if not replaced:
                new_servers.append(config)
            self._persist(new_servers)
            self._servers = new_servers
            if existing is None:
                rt = _Runtime(
                    server_id=server_id,
                    config=config,
                    status="idle" if config.get("enabled") else "disabled",
                )
                self._runtimes[server_id] = rt
            else:
                rt = existing
                rt.generation += 1
                old_client = rt.client
                rt.client = None
                self._release_bindings(rt)
                rt.tools = []
                rt.error = ""
                rt.connected_at = ""
                rt.server_info = {}
                rt.protocol_version = ""
                rt.config = config
                rt.status = "idle" if config.get("enabled") else "disabled"
            result = self._public_server_locked(rt)
        if old_client is not None:
            _safe_close(old_client)
        self._notify_change()
        logger.info(
            "保存 MCP 服务器 -> id=%s name=%s transport=%s enabled=%s",
            server_id,
            config.get("name"),
            config.get("transport"),
            config.get("enabled"),
        )
        return result

    def delete_server(self, server_id: str) -> None:
        server_id = str(server_id or "").strip()
        old_client: Optional[Any] = None
        with self._lock:
            rt = self._runtimes.get(server_id)
            if rt is None:
                raise ValueError(f"MCP 服务器不存在：{server_id or '（空）'}")
            new_servers = [
                dict(server)
                for server in self._servers
                if server.get("id") != server_id
            ]
            self._persist(new_servers)
            self._servers = new_servers
            rt.generation += 1
            old_client = rt.client
            rt.client = None
            self._release_bindings(rt)
            rt.tools = []
            self._runtimes.pop(server_id, None)
            self._threads.pop(server_id, None)
        if old_client is not None:
            _safe_close(old_client)
        self._notify_change()
        logger.info("删除 MCP 服务器 -> id=%s", server_id)

    def reconnect(self, server_id: str) -> Dict[str, Any]:
        """同步重连一个服务器（连接 + initialize + tools/list）。"""
        server_id = str(server_id or "").strip()
        old_client: Optional[Any] = None
        with self._lock:
            rt = self._runtimes.get(server_id)
            if rt is None:
                raise ValueError(f"MCP 服务器不存在：{server_id or '（空）'}")
            rt.generation += 1
            generation = rt.generation
            old_client = rt.client
            rt.client = None
            self._release_bindings(rt)
            rt.tools = []
            rt.error = ""
            rt.connected_at = ""
            rt.server_info = {}
            rt.protocol_version = ""
            config = dict(rt.config)
            if not config.get("enabled"):
                rt.status = "disabled"
                self._idle.notify_all()
                disabled = True
            else:
                rt.status = "connecting"
                self._active_connects += 1
                self._idle.notify_all()
                disabled = False
        if old_client is not None:
            _safe_close(old_client)
        self._notify_change()
        if disabled:
            with self._lock:
                return self._public_server_locked(rt)

        logger.info(
            "连接 MCP 服务器 -> id=%s name=%s transport=%s",
            server_id,
            config.get("name"),
            config.get("transport"),
        )
        client: Optional[Any] = None
        try:
            client = _build_client(config)
            client.connect()
            tools = client.list_tools()
        except Exception as exc:
            if client is not None:
                _safe_close(client)
            logger.warning(
                "连接 MCP 服务器失败 -> id=%s：%s", server_id, exc
            )
            with self._lock:
                self._active_connects = max(0, self._active_connects - 1)
                current = self._runtimes.get(server_id)
                if current is rt and rt.generation == generation:
                    rt.status = "error"
                    rt.error = str(exc) or exc.__class__.__name__
                    rt.client = None
                    snapshot = self._public_server_locked(rt)
                elif current is not None:
                    snapshot = self._public_server_locked(current)
                else:
                    snapshot = None
                self._idle.notify_all()
            self._notify_change()
            return snapshot if snapshot is not None else {"id": server_id, "status": "removed"}

        stale = False
        snapshot: Dict[str, Any]
        with self._lock:
            self._active_connects = max(0, self._active_connects - 1)
            current = self._runtimes.get(server_id)
            if current is rt and rt.generation == generation:
                rt.client = client
                rt.tools = list(tools)
                rt.status = "ready"
                rt.error = ""
                rt.connected_at = datetime.now().isoformat(timespec="seconds")
                rt.server_info = dict(getattr(client, "server_info", {}) or {})
                rt.protocol_version = str(
                    getattr(client, "protocol_version", "") or ""
                )
                rt.bindings = self._build_bindings(rt)
                snapshot = self._public_server_locked(rt)
            else:
                stale = True
                snapshot = (
                    self._public_server_locked(current)
                    if current is not None
                    else {"id": server_id, "status": "removed"}
                )
            self._idle.notify_all()
        if stale:
            _safe_close(client)
        else:
            logger.info(
                "MCP 服务器已连接 -> id=%s tools=%d server=%s",
                server_id,
                len(tools),
                preview(getattr(client, "server_info", {}), 160),
            )
        self._notify_change()
        return snapshot
