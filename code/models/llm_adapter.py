"""
LLM 适配器 - 支持 Ollama、LM Studio 以及任意 OpenAI 兼容接口（DeepSeek / OpenAI 等）

默认 auto：Ollama -> LM Studio -> 已配置的 OpenAI 兼容接口。
如果都没有可用后端，则返回 None，由调用方提示用户配置，不会用规则回复冒充模型。

全部使用 Python 标准库，无需安装 requests。

可用环境变量：
    AIFRIEND_LLM=auto|ollama|lmstudio|openai
    AIFRIEND_MODEL=模型名（如 qwen2.5:7b、deepseek-chat）
    AIFRIEND_BASE_URL=接口地址（Ollama/LM Studio/OpenAI 兼容服务）
    AIFRIEND_API_KEY=API Key（可选，本地无鉴权服务可省略）
    AIFRIEND_OLLAMA_URL=Ollama 地址，默认 http://localhost:11434
    AIFRIEND_LMSTUDIO_URL=LM Studio 地址，默认 http://127.0.0.1:1234
    AIFRIEND_THINKING_ENABLED=on|off（不设置时允许思考；off 会发送 reasoning_effort=none）
    AIFRIEND_THINKING_LEVEL=default|low|high|xhigh（默认 default，不指定等级）
    AIFRIEND_MAX_TOKENS=单次回复的输出上限（默认 8192；思考内容与正文共用这份预算）
    AIFRIEND_GENERATE_TIMEOUT=生成回复的等待超时秒数（默认 300；流式请求中两次收到数据的最大间隔）

也可以把上述配置写在项目根目录的 .env 文件中，系统环境变量优先。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..core.cancellation import GenerationCancelled
from ..core.llm_settings import (
    DEFAULT_GENERATE_TIMEOUT,
    DEFAULT_THINKING_LEVEL,
    THINKING_EFFORT_LEVELS,
    coerce_bool,
    normalize_thinking_level,
)
from ..core.logging_utils import elapsed_ms, get_logger, preview

CONNECT_TIMEOUT = 2.0      # 探测本地服务超时（秒）
GENERATE_TIMEOUT = float(DEFAULT_GENERATE_TIMEOUT)  # 未配置时的默认等待超时（秒）
LIST_TIMEOUT = 10.0        # 设置页获取模型列表超时（秒）
EMBED_TIMEOUT = 60.0       # Embedding 请求超时（秒）
CONTEXT_WINDOW_TTL = 30.0  # 上下文窗口缓存时间（秒）

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_LMSTUDIO_URL = "http://127.0.0.1:1234"
# 单次回复的输出上限。思考模型的 reasoning 与正文共用这份预算，
# 4096 会被长思考吃光、正文变成空回复，所以默认给到 8192。
DEFAULT_MAX_TOKENS = 8192

logger = get_logger("llm")


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip()


_AUTH_SECRET_ENV_KEYS = ("AIFRIEND_PASSWORD", "AIFRIEND_PASSWORD_HASH")


def load_env_file(path: Optional[str] = None, *, include_auth: bool = False) -> None:
    """从项目根目录的 .env 读取 AIFRIEND_* 配置。

    - 只读取 AIFRIEND_ 开头的键
    - 已存在的系统环境变量优先，不会被 .env 覆盖
    - 默认跳过登录口令/哈希，避免运行中重新读取 .env 时把它们带进子进程环境；
      启动时的认证加载会显式传 include_auth=True，随后再由服务清理这两个变量。
    """
    env_path = Path(path) if path else Path(__file__).resolve().parents[2] / ".env"
    try:
        content = env_path.read_text(encoding="utf-8-sig")
    except OSError:
        return

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        if key in _AUTH_SECRET_ENV_KEYS and not include_auth:
            continue

        if key.startswith("AIFRIEND_"):
            current = os.environ.get(key)
            if current is None or not current.strip():
                os.environ[key] = value


def _is_local_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


def _safe_url(url: str) -> str:
    """日志里隐去查询参数，避免把可能的密钥打出来。"""
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, "", "")
        )
    except ValueError:
        return url


def _payload_summary(payload: Optional[Dict[str, Any]]) -> str:
    """只摘要请求体，不打印消息内容。"""
    if not isinstance(payload, dict):
        return ""
    parts: List[str] = []
    for key in ("model", "stream", "max_tokens", "temperature", "reasoning_effort"):
        if key in payload:
            parts.append(f"{key}={payload[key]}")
    for key in ("messages", "tools", "input"):
        value = payload.get(key)
        if isinstance(value, list):
            parts.append(f"{key}={len(value)}")
    return " ".join(parts)


def _positive_int(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _resolve_max_tokens(value: Any = None) -> int:
    """解析输出 token 上限：显式传入 > 环境变量 AIFRIEND_MAX_TOKENS > 默认值。"""
    number = _positive_int(value)
    if number:
        return number
    number = _positive_int(_env("AIFRIEND_MAX_TOKENS"))
    if number:
        return number
    return DEFAULT_MAX_TOKENS


def _positive_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0 or number == float("inf"):
        return None
    return number


def get_generate_timeout() -> float:
    """环境变量 / 默认的生成等待超时；设置页保存的值由适配器显式传入并优先。"""
    number = _positive_float(_env("AIFRIEND_GENERATE_TIMEOUT"))
    return number if number is not None else GENERATE_TIMEOUT


def _extract_context_window(model: Dict[str, Any]) -> Optional[int]:
    """从后端返回的模型元数据里提取上下文窗口。

    不同后端的字段不一样，按“实际运行窗口优先”的顺序尝试：

    1. ``meta.n_ctx``（llama.cpp 实际加载的上下文）
    2. ``status.args`` 里的 ``--ctx-size`` / ``-c``
    3. ``preset`` 里的 ``ctx-size = N``
    4. ``max_context_length`` / ``context_length`` / ``context_window`` 等字段
    5. ``meta.n_ctx_train``（训练上限，只能作为最后兜底）
    """
    if not isinstance(model, dict):
        return None

    meta = model.get("meta")
    if isinstance(meta, dict):
        for key in ("n_ctx", "n_ctx_train"):
            value = _positive_int(meta.get(key))
            if value:
                return value

    status = model.get("status")
    if isinstance(status, dict):
        args = status.get("args")
        if isinstance(args, list):
            for index, arg in enumerate(args):
                if arg in ("--ctx-size", "-c", "--context-size"):
                    if index + 1 < len(args):
                        value = _positive_int(args[index + 1])
                        if value:
                            return value

    preset = model.get("preset")
    if isinstance(preset, str):
        match = re.search(r"(?m)^\s*ctx-size\s*=\s*(\d+)\s*$", preset)
        if match:
            value = _positive_int(match.group(1))
            if value:
                return value

    for key in (
        "max_context_length",
        "context_length",
        "context_window",
        "max_model_len",
        "max_context",
        "n_ctx",
    ):
        value = _positive_int(model.get(key))
        if value:
            return value

    return None


def _extract_ollama_context_window(data: Dict[str, Any]) -> Optional[int]:
    """从 Ollama ``/api/show`` 的响应里提取上下文窗口。"""
    if not isinstance(data, dict):
        return None
    # parameters 里的 num_ctx 是实际运行配置，优先于模型训练上限
    parameters = data.get("parameters")
    if isinstance(parameters, str):
        for line in parameters.splitlines():
            match = re.match(r"^\s*num_ctx\s+(\d+)\s*$", line)
            if match:
                number = _positive_int(match.group(1))
                if number:
                    return number
    model_info = data.get("model_info")
    if isinstance(model_info, dict):
        for key, value in model_info.items():
            if str(key).endswith(".context_length") or str(key).endswith(".context_window"):
                number = _positive_int(value)
                if number:
                    return number
    return _extract_context_window(data)


def _context_window_from_models(data: Any, model_id: str) -> Optional[int]:
    """从 ``/v1/models`` 风格的响应里找到指定模型并提取上下文窗口。"""
    if not isinstance(data, dict):
        return None
    raw = data.get("data")
    if not isinstance(raw, list):
        raw = data.get("models")
    if not isinstance(raw, list):
        return None

    fallback: Optional[int] = None
    for item in raw:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id") or item.get("name") or item.get("model")
        candidate = _extract_context_window(item)
        if candidate and fallback is None:
            fallback = candidate
        if candidate and str(item_id) == str(model_id):
            return candidate
    return fallback


def _open_request(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = CONNECT_TIMEOUT,
):
    """构造并发送请求，返回未读取的响应对象（调用方负责 close）"""
    data = None
    request_headers: Dict[str, str] = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)

    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)

    # 本地地址不走系统代理，避免 Windows 代理设置导致 localhost 连接失败
    if _is_local_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()

    logger.info("LLM 请求 -> %s %s", method, _safe_url(url))
    if payload is not None:
        logger.debug("LLM 请求体摘要：%s", _payload_summary(payload))

    started = time.monotonic()
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        logger.warning(
            "LLM 响应错误 <- %s %s HTTP %s（%dms）：%s",
            method,
            _safe_url(url),
            e.code,
            elapsed_ms(started),
            preview(detail, 300),
        )
        raise RuntimeError(f"HTTP {e.code}：{detail or e.reason}") from e
    except urllib.error.URLError as e:
        logger.warning(
            "LLM 请求失败 <- %s %s（%dms）：%s",
            method,
            _safe_url(url),
            elapsed_ms(started),
            e.reason,
        )
        raise RuntimeError(f"无法连接 {url}：{e.reason}") from e

    logger.info(
        "LLM 响应 <- %s %s status=%s（%dms）",
        method,
        _safe_url(url),
        getattr(response, "status", "?"),
        elapsed_ms(started),
    )
    return response


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = CONNECT_TIMEOUT,
) -> Any:
    """发送 HTTP 请求并解析 JSON 响应（仅用标准库）"""
    with _open_request(
        url,
        method=method,
        payload=payload,
        headers=headers,
        timeout=timeout,
    ) as response:
        body = response.read()

    logger.info(
        "LLM 返回结果 <- %s %s body=%s",
        method,
        _safe_url(url),
        preview(body.decode("utf-8", errors="replace"), 1000),
    )

    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning("LLM 返回非 JSON：%s", preview(body, 300))
        raise RuntimeError(f"接口返回的不是 JSON：{body[:200]!r}") from e
    logger.debug("LLM JSON 响应：%d bytes", len(body))
    return data


def _endpoint(base_url: str, path: str) -> str:
    """拼接 OpenAI 风格接口地址，兼容 base_url 已带 /v1 的情况"""
    base = base_url.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        return base + path[3:]
    return base + path


def _iter_sse_data(
    url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]],
    timeout: float,
    cancel_event: Optional[Any] = None,
) -> Iterator[str]:
    """逐行读取 SSE 响应中的 data 内容"""
    if cancel_event is not None and cancel_event.is_set():
        raise GenerationCancelled()
    response = _open_request(
        url,
        method="POST",
        payload=payload,
        headers=headers,
        timeout=timeout,
    )
    close_response = response.close
    if cancel_event is not None and cancel_event.is_set():
        response.close()
        raise GenerationCancelled()
    if cancel_event is not None and hasattr(cancel_event, "add_callback"):
        cancel_event.add_callback(close_response)
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise GenerationCancelled()
            try:
                raw = response.readline()
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise GenerationCancelled() from exc
                raise
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data:
                yield data
    except GenerationCancelled:
        raise
    except Exception as exc:
        # 用户取消时会直接关闭连接，读取报错应视为正常停止
        if cancel_event is not None and cancel_event.is_set():
            raise GenerationCancelled() from exc
        raise
    finally:
        if cancel_event is not None and hasattr(cancel_event, "remove_callback"):
            cancel_event.remove_callback(close_response)
        response.close()


_DSML_MARKERS = (
    "<｜DSML｜",
    "<｜｜DSML｜｜",
    "<|DSML|",
    "<||DSML||",
)
_DSML_TAG_RE = re.compile(r"</?[｜|]{1,2}DSML[｜|]{1,2}[^>]*>")
_DSML_ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)\s*=\s*"([^"]*)"')
_DSML_INVOKE_RE = re.compile(
    r"<(?P<bar>[｜|]{1,2})DSML(?P=bar)\s*invoke\b(?P<attrs>[^>]*)>(?P<body>.*?)"
    r"</(?P=bar)DSML(?P=bar)\s*invoke\s*>",
    re.DOTALL,
)
_DSML_PARAMETER_RE = re.compile(
    r"<(?P<bar>[｜|]{1,2})DSML(?P=bar)\s*parameter\b(?P<attrs>[^>]*)>(?P<value>.*?)"
    r"</(?P=bar)DSML(?P=bar)\s*parameter\s*>",
    re.DOTALL,
)


def _find_dsml_marker(text: str) -> Optional[int]:
    """返回泄漏的 DSML 标记最早出现的位置。"""
    positions = [
        index
        for marker in _DSML_MARKERS
        if (index := text.find(marker)) >= 0
    ]
    return min(positions) if positions else None


def _partial_dsml_suffix_len(text: str) -> int:
    """末尾可能是一个尚未收全的 DSML 标记时，返回需要暂存的字符数。"""
    best = 0
    for marker in _DSML_MARKERS:
        for size in range(min(len(marker) - 1, len(text)), 0, -1):
            if text.endswith(marker[:size]):
                best = max(best, size)
                break
    return best


def _parse_dsml_attrs(raw: str) -> Dict[str, str]:
    return {key.lower(): value for key, value in _DSML_ATTR_RE.findall(raw or "")}


def _parse_dsml_block(body: str) -> Dict[str, Any]:
    """把 invoke 内部的 parameter 标签解析成工具参数字典。"""
    arguments: Dict[str, Any] = {}
    for match in _DSML_PARAMETER_RE.finditer(body or ""):
        attrs = _parse_dsml_attrs(match.group("attrs"))
        name = str(attrs.get("name") or "").strip()
        if not name:
            continue
        raw_value = match.group("value")
        if str(attrs.get("string", "true")).strip().lower() == "false":
            try:
                arguments[name] = json.loads(raw_value.strip())
                continue
            except json.JSONDecodeError:
                pass
        arguments[name] = raw_value
    return arguments


def _extract_dsml_calls(text: str) -> Tuple[List[Dict[str, Any]], str]:
    """从泄漏到 content 的 DSML 文本里恢复工具调用，并返回去掉标记的剩余文本。"""
    calls: List[Dict[str, Any]] = []
    for index, match in enumerate(_DSML_INVOKE_RE.finditer(text or "")):
        attrs = _parse_dsml_attrs(match.group("attrs"))
        name = str(attrs.get("name") or "").strip()
        if not name:
            continue
        calls.append({
            "id": f"call_dsml_{uuid.uuid4().hex[:12]}_{index}",
            "name": name,
            "arguments": _parse_dsml_block(match.group("body")),
        })

    cleaned = _DSML_INVOKE_RE.sub("", text or "")
    cleaned = _DSML_TAG_RE.sub("", cleaned)
    marker_at = _find_dsml_marker(cleaned)
    if marker_at is not None:
        # 残留不完整的 DSML 标记不再展示给用户
        cleaned = cleaned[:marker_at]
    return calls, cleaned


class _DSMLContentFilter:
    """过滤流式 content 里泄漏的 DSML 工具调用标记，避免标记被当作正文展示。"""

    def __init__(self) -> None:
        self._pending = ""
        self._capturing = False
        self._emitted = False
        self.calls: List[Dict[str, Any]] = []

    def feed(self, chunk: str) -> List[str]:
        if not chunk:
            return []
        self._pending += chunk
        if self._capturing:
            return []

        marker_at = _find_dsml_marker(self._pending)
        if marker_at is not None:
            prefix = self._pending[:marker_at]
            self._pending = self._pending[marker_at:]
            self._capturing = True
            return [prefix] if prefix.strip() else []

        hold = _partial_dsml_suffix_len(self._pending)
        cut = len(self._pending) - hold
        if cut <= 0:
            return []
        released = self._pending[:cut]
        if not self._emitted and not released.strip():
            # 还没输出过正文时不急着放行空白，避免 DSML 前的换行漏给前端
            return []
        self._emitted = True
        self._pending = self._pending[cut:]
        return [released]

    def finish(self) -> List[str]:
        if not self._pending:
            return []
        if not self._capturing:
            released = self._pending
            self._pending = ""
            return [released]

        calls, cleaned = _extract_dsml_calls(self._pending)
        self._pending = ""
        self.calls = calls
        return [cleaned] if cleaned.strip() else []


def _messages_have_tool_protocol(messages: List[Dict[str, Any]]) -> bool:
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            return True
        if message.get("tool_calls"):
            return True
    return False


def _strip_tool_protocol(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """不发送 tools 时，把历史里的工具协议消息转成普通文本。

    DeepSeek 在请求不带 tools、但历史里仍有 assistant.tool_calls / tool 消息时，
    会把工具调用以 DSML 标记泄漏到 content。这里把这类消息降级为普通文本，
    既保留上下文，又避免触发泄漏。
    """
    sanitized: List[Dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            content = str(message.get("content") or "").strip()
            calls: List[str] = []
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "").strip()
                if not name:
                    continue
                arguments = str(function.get("arguments") or "").strip()
                calls.append(f"{name}({arguments})" if arguments else name)
            if calls:
                note = "（此前调用过工具：" + "；".join(calls) + "）"
                content = f"{content}\n{note}".strip() if content else note
            if content:
                sanitized.append({"role": "assistant", "content": content})
        elif role == "tool":
            content = str(message.get("content") or "").strip()
            sanitized.append({
                "role": "user",
                "content": f"[工具结果]\n{content}",
            })
        else:
            sanitized.append(dict(message))
    return sanitized


def _stream_openai_chat(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    temperature: float = 0.7,
    max_tokens: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    generate_timeout: Optional[float] = None,
    cancel_event: Optional[Any] = None,
) -> Iterator[Dict[str, Any]]:
    """调用 OpenAI 兼容的流式对话接口，产出 reasoning / text / tool_calls 事件

    不同后端的思考字段不一样：DeepSeek 用 ``reasoning_content``，部分
    LM Studio / Ollama 兼容接口用 ``reasoning``；``content`` 也可能以
    ``type=thinking`` 的分片数组返回。这里统一识别成 ``reasoning`` 事件，
    并在 ``field`` 里带上原始字段名，供工具调用时原样回传。

    另外兼容个别后端把工具调用以 DSML 标记泄漏进 ``content`` 的情况：
    会从正文里滤掉标记并恢复成 ``tool_calls`` 事件。
    """
    if not tools and _messages_have_tool_protocol(messages):
        logger.info("请求未携带 tools，已把历史里的工具调用消息降级为普通文本")
        messages = _strip_tool_protocol(messages)

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    tool_acc: Dict[int, Dict[str, str]] = {}
    finish_reason = ""
    started = time.monotonic()
    text_chars = 0
    reasoning_chars = 0
    text_parts_all: List[str] = []
    reasoning_parts_all: List[str] = []
    content_filter = _DSMLContentFilter()
    logger.info(
        "模型流式请求 -> model=%s messages=%d tools=%d reasoning_effort=%s",
        model,
        len(messages),
        len(tools or []),
        reasoning_effort or "默认",
    )

    for data in _iter_sse_data(
        _endpoint(base_url, "/v1/chat/completions"),
        payload,
        _auth_headers(api_key),
        (
            generate_timeout
            if generate_timeout is not None
            else get_generate_timeout()
        ),
        cancel_event=cancel_event,
    ):
        if cancel_event is not None and cancel_event.is_set():
            raise GenerationCancelled()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue

        if chunk.get("error"):
            error = chunk["error"]
            if isinstance(error, dict):
                error = error.get("message") or json.dumps(error, ensure_ascii=False)
            raise RuntimeError(f"模型返回错误：{error}")

        choices = chunk.get("choices") or []
        if not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}

        if choice.get("finish_reason"):
            finish_reason = str(choice.get("finish_reason") or "")

        delta = choice.get("delta")
        if not isinstance(delta, dict):
            delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}

        content = delta.get("content")
        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                part_type = str(part.get("type") or "").lower()
                part_text = ""
                if isinstance(part.get("text"), str):
                    part_text = part["text"]
                elif isinstance(part.get("thinking"), str):
                    part_text = part["thinking"]
                if not part_text:
                    continue
                if part_type in ("thinking", "reasoning", "reasoning_content"):
                    reasoning_parts.append(part_text)
                else:
                    text_parts.append(part_text)
        elif content:
            text_parts.append(str(content))

        reasoning = ""
        reasoning_field = ""
        for key in ("reasoning_content", "reasoning", "thinking"):
            value = delta.get(key)
            if isinstance(value, list):
                value = "".join(
                    str(part.get("text") or part.get("thinking") or "")
                    for part in value
                    if isinstance(part, dict)
                )
            elif value not in (None, "", False):
                value = str(value)
            else:
                value = ""
            if value:
                reasoning = value
                reasoning_field = key
                break
        if not reasoning and reasoning_parts:
            reasoning = "".join(reasoning_parts)
            # 内容分片没有显式字段名时按 DeepSeek 的约定回传
            reasoning_field = "reasoning_content"
        if reasoning:
            reasoning_chars += len(reasoning)
            reasoning_parts_all.append(reasoning)
            if cancel_event is not None and cancel_event.is_set():
                raise GenerationCancelled()
            yield {
                "type": "reasoning",
                "text": reasoning,
                "field": reasoning_field or "reasoning_content",
            }

        text = "".join(text_parts)
        if text:
            for piece in content_filter.feed(text):
                if not piece:
                    continue
                if cancel_event is not None and cancel_event.is_set():
                    raise GenerationCancelled()
                text_chars += len(piece)
                text_parts_all.append(piece)
                yield {"type": "text", "text": piece}

        for tool_call in delta.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            try:
                index = int(tool_call.get("index", 0))
            except (TypeError, ValueError):
                index = 0
            acc = tool_acc.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if tool_call.get("id"):
                acc["id"] = str(tool_call["id"])

            function = tool_call.get("function") or {}
            if not isinstance(function, dict):
                continue
            if function.get("name"):
                acc["name"] = str(function["name"])
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                acc["arguments"] += arguments
            elif isinstance(arguments, dict):
                acc["arguments"] = json.dumps(arguments, ensure_ascii=False)

    for piece in content_filter.finish():
        if not piece:
            continue
        if cancel_event is not None and cancel_event.is_set():
            raise GenerationCancelled()
        text_chars += len(piece)
        text_parts_all.append(piece)
        yield {"type": "text", "text": piece}
    dsml_calls = content_filter.calls
    if dsml_calls:
        logger.warning(
            "检测到模型把工具调用泄漏为 DSML 文本，已恢复 %d 个工具调用",
            len(dsml_calls),
        )

    logger.info(
        "模型流式响应 <- model=%s reasoning=%d chars text=%d chars tool_calls=%d finish_reason=%s（%dms）",
        model,
        reasoning_chars,
        text_chars,
        len(tool_acc) + len(dsml_calls),
        finish_reason or "-",
        elapsed_ms(started),
    )
    if reasoning_parts_all:
        logger.info(
            "模型流式返回结果 <- reasoning=%s",
            preview("".join(reasoning_parts_all), 2000),
        )
    if text_parts_all:
        logger.info(
            "模型流式返回结果 <- text=%s",
            preview("".join(text_parts_all), 2000),
        )
    calls: List[Dict[str, Any]] = []
    for index in sorted(tool_acc):
        acc = tool_acc[index]
        name = acc["name"].strip()
        if not name:
            continue
        raw_arguments = acc["arguments"].strip()
        try:
            arguments = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError:
            arguments = {"_raw": raw_arguments}
        if not isinstance(arguments, dict):
            arguments = {"_value": arguments}
        calls.append({
            "id": acc["id"] or f"call_{index}",
            "name": name,
            "arguments": arguments,
        })

    calls.extend(dsml_calls)
    if calls:
        logger.info(
            "模型流式返回结果 <- tool_calls=%s",
            preview(json.dumps(calls, ensure_ascii=False), 2000),
        )
        yield {"type": "tool_calls", "tool_calls": calls}

    # 结束原因：length 表示撞到 max_tokens 上限（思考吃掉的也算在内），
    # 上层据此判断“空回复”“半截话”“残缺工具调用”这些情况。
    yield {
        "type": "finish",
        "finish_reason": finish_reason,
        "max_tokens": max_tokens,
    }


def _http_embeddings(
    base_url: str,
    api_key: str,
    model: str,
    texts: List[str],
) -> List[List[float]]:
    """调用 OpenAI 兼容 Embeddings 接口"""
    if not texts:
        return []
    if not model:
        raise RuntimeError("未配置 Embedding 模型")

    started = time.monotonic()
    logger.info("Embedding 请求 -> model=%s texts=%d", model, len(texts))
    data = _http_json(
        _endpoint(base_url, "/v1/embeddings"),
        method="POST",
        payload={"model": model, "input": texts},
        headers=_auth_headers(api_key),
        timeout=EMBED_TIMEOUT,
    )

    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != len(texts):
        raise RuntimeError(f"Embedding 接口返回格式异常：{str(data)[:200]}")

    vectors: List[List[float]] = []
    for item in sorted(items, key=lambda x: x.get("index", 0) if isinstance(x, dict) else 0):
        vector = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(vector, list):
            raise RuntimeError(f"Embedding 接口返回格式异常：{str(item)[:200]}")
        vectors.append([float(x) for x in vector])
    logger.info(
        "Embedding 响应 <- vectors=%d（%dms）",
        len(vectors),
        elapsed_ms(started),
    )
    return vectors


def request_embeddings(
    base_url: str,
    api_key: str,
    model: str,
    texts: List[str],
) -> List[List[float]]:
    """调用独立 Embedding 服务的 OpenAI 兼容接口。

    这是给知识库使用的公开入口；它与 LLM 适配器实例无关，地址、密钥和模型
    全部由调用方传入（通常来自 ``config/rag.json``）。
    """
    return _http_embeddings(base_url, api_key, model, texts)


def _history_to_messages(history: Optional[List[Dict[str, Any]]]) -> List[Dict[str, str]]:
    """把内部历史记录转换为 OpenAI 风格的消息列表"""
    role_map = {"ai": "assistant", "assistant": "assistant", "user": "user", "system": "system"}
    messages: List[Dict[str, str]] = []
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        role = role_map.get(str(entry.get("role", "user")), "user")
        content = str(entry.get("content", "")).strip()
        if content:
            messages.append({"role": role, "content": content})
    return messages


def _auth_headers(api_key: Optional[str]) -> Dict[str, str]:
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    return {}


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _extract_openai_models(data: Any) -> List[str]:
    raw = None
    if isinstance(data, dict):
        raw = data.get("data")
        if not isinstance(raw, list):
            raw = data.get("models")
    models: List[str] = []
    for item in raw or []:
        if isinstance(item, str):
            models.append(item)
        elif isinstance(item, dict):
            model_id = item.get("id") or item.get("name")
            if model_id:
                models.append(str(model_id))
    return _dedupe(models)


def _extract_ollama_models(data: Any) -> List[str]:
    raw = data.get("models") if isinstance(data, dict) else None
    models: List[str] = []
    for item in raw or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model")
            if name:
                models.append(str(name))
    return _dedupe(models)


def list_models(
    backend: str,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> List[str]:
    """获取指定后端当前可用的模型列表（供设置页使用）"""
    backend = (backend or "").strip().lower().replace("-", "").replace("_", "")

    if backend == "ollama":
        url = (base_url or _env("AIFRIEND_OLLAMA_URL", DEFAULT_OLLAMA_URL) or DEFAULT_OLLAMA_URL).rstrip("/")
        data = _http_json(f"{url}/api/tags", timeout=LIST_TIMEOUT)
        return _extract_ollama_models(data)

    if backend in ("lmstudio", "openai"):
        if not base_url:
            raise RuntimeError("请填写接口地址")
        data = _http_json(
            _endpoint(base_url, "/v1/models"),
            headers=_auth_headers(api_key),
            timeout=LIST_TIMEOUT,
        )
        return _extract_openai_models(data)

    raise RuntimeError(f"不支持的后端类型：{backend}")


class LLMAdapter(ABC):
    """LLM 适配器基类"""

    kind = "base"

    def __init__(
        self,
        model_path: str,
        max_tokens: Optional[int] = None,
        temperature: float = 0.7,
        *,
        thinking_enabled: Any = True,
        thinking_level: Any = DEFAULT_THINKING_LEVEL,
        generate_timeout: Optional[float] = None,
    ):
        self.model_path = model_path
        self.max_tokens = _resolve_max_tokens(max_tokens)
        self.temperature = temperature
        self.thinking_enabled = coerce_bool(thinking_enabled, True)
        self.thinking_level = normalize_thinking_level(thinking_level)
        # 设置页保存的值优先；None 表示沿用环境变量 / 默认值。
        self.generate_timeout = _positive_float(generate_timeout)
        self._context_window: Optional[int] = None
        self._context_window_at = 0.0
        self._context_window_error_logged = False

    def reasoning_effort(self) -> Optional[str]:
        """转换为请求里的 reasoning_effort；默认不传，交给模型自行决定。"""
        if not self.thinking_enabled:
            return "none"
        if self.thinking_level in THINKING_EFFORT_LEVELS:
            return self.thinking_level
        return None

    def resolve_generate_timeout(self) -> float:
        """本次生成请求实际使用的响应等待秒数。"""
        if self.generate_timeout is not None:
            return self.generate_timeout
        return get_generate_timeout()

    @abstractmethod
    def generate(self, prompt: str, history: Optional[List[Dict]] = None) -> str:
        """生成回复"""
        raise NotImplementedError

    @abstractmethod
    def can_use(self) -> bool:
        """检查模型是否可以正常使用"""
        raise NotImplementedError

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        """兼容只实现 generate 的旧适配器：退化为一次性文本输出"""
        if cancel_event is not None and cancel_event.is_set():
            raise GenerationCancelled()
        prompt = ""
        history: List[Dict[str, Any]] = []
        if messages and messages[-1].get("role") == "user":
            prompt = str(messages[-1].get("content", ""))
            history = list(messages[:-1])
        else:
            history = list(messages)

        content = self.generate(prompt, history)
        if cancel_event is not None and cancel_event.is_set():
            raise GenerationCancelled()
        if content:
            yield {"type": "text", "text": str(content)}

    def embed(self, texts: List[str], model: Optional[str] = None) -> List[List[float]]:
        """生成文本 Embedding；不支持的后端会抛错"""
        raise RuntimeError(f"{self.kind} 适配器不支持 Embedding")

    def get_context_window(self, force: bool = False) -> Optional[int]:
        """从后端查询模型上下文窗口（tokens）；后端不提供时返回 None。"""
        now = time.monotonic()
        if (
            not force
            and self._context_window_at > 0
            and now - self._context_window_at < CONTEXT_WINDOW_TTL
        ):
            return self._context_window

        self._context_window_at = now
        try:
            self._context_window = self._fetch_context_window()
        except Exception as e:
            self._context_window = None
            if not self._context_window_error_logged:
                logger.warning("获取上下文窗口失败：%s", e)
                self._context_window_error_logged = True
            return None

        if self._context_window:
            logger.info("模型上下文窗口：%s tokens", self._context_window)
        return self._context_window

    def _fetch_context_window(self) -> Optional[int]:
        """由具体适配器实现；默认后端不提供。"""
        return None

    def get_cached_context_window(self) -> Optional[int]:
        """返回缓存中的上下文窗口，不触发网络请求。"""
        return self._context_window

    def get_model_info(self) -> Dict:
        """获取模型信息（不含密钥等敏感信息）"""
        return {
            "type": self.kind,
            "model_path": self.model_path,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "context_window": self._context_window,
            "thinking_enabled": self.thinking_enabled,
            "thinking_level": self.thinking_level,
            "reasoning_effort": self.reasoning_effort(),
            "generate_timeout": self.resolve_generate_timeout(),
        }


class OllamaAdapter(LLMAdapter):
    """Ollama 适配器（自动选择已安装的第一个模型）"""

    kind = "ollama"

    def __init__(
        self,
        model_path: str = "",
        url: Optional[str] = None,
        *,
        max_tokens: Optional[int] = None,
        thinking_enabled: Any = True,
        thinking_level: Any = DEFAULT_THINKING_LEVEL,
        generate_timeout: Optional[float] = None,
    ):
        super().__init__(
            model_path or "",
            max_tokens=max_tokens,
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )
        self.url = (url or _env("AIFRIEND_OLLAMA_URL", DEFAULT_OLLAMA_URL) or "").rstrip("/")
        self._explicit_model = bool(model_path)
        self._models: Optional[List[str]] = None

    def list_models(self) -> List[str]:
        """列出 Ollama 中已安装的模型"""
        if self._models is None:
            data = _http_json(f"{self.url}/api/tags")
            raw = data.get("models") if isinstance(data, dict) else None
            models: List[str] = []
            for item in raw or []:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("model")
                    if name:
                        models.append(str(name))
            self._models = models
        return self._models

    def can_use(self) -> bool:
        try:
            models = self.list_models()
        except Exception:
            return False
        if not models:
            return False
        if not self._explicit_model:
            self.model_path = models[0]
        return True

    def _resolve_model(self) -> str:
        if self.model_path:
            return self.model_path
        models = self.list_models()
        if not models:
            raise RuntimeError("Ollama 中没有可用模型，请先执行 ollama pull")
        self.model_path = models[0]
        return self.model_path

    def _fetch_context_window(self) -> Optional[int]:
        model = self._resolve_model()
        try:
            data = _http_json(
                f"{self.url}/api/show",
                method="POST",
                payload={"model": model},
                timeout=LIST_TIMEOUT,
            )
            context_window = _extract_ollama_context_window(data)
            if context_window:
                return context_window
        except Exception:
            pass
        data = _http_json(_endpoint(self.url, "/v1/models"), timeout=LIST_TIMEOUT)
        return _context_window_from_models(data, model)

    def generate(self, prompt: str, history: Optional[List[Dict]] = None) -> str:
        model = self._resolve_model()
        messages = _history_to_messages(history)
        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": self.temperature},
        }
        if not self.thinking_enabled:
            payload["think"] = False
        elif self.thinking_level in THINKING_EFFORT_LEVELS:
            # Ollama 的原生 /api/chat 只识别 low / medium / high（或布尔值）
            payload["think"] = (
                "high" if self.thinking_level == "xhigh" else self.thinking_level
            )

        data = _http_json(
            f"{self.url}/api/chat",
            method="POST",
            payload=payload,
            timeout=self.resolve_generate_timeout(),
        )
        content = data.get("message", {}).get("content", "") if isinstance(data, dict) else ""
        if not content:
            raise RuntimeError("Ollama 返回了空回复")
        return content

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        # 流式与工具调用走 Ollama 的 OpenAI 兼容端点（/v1/chat/completions）
        model = self._resolve_model()
        yield from _stream_openai_chat(
            self.url,
            "",
            model,
            messages,
            tools,
            temperature=self.temperature,
            reasoning_effort=self.reasoning_effort(),
            generate_timeout=self.resolve_generate_timeout(),
            cancel_event=cancel_event,
        )

    def embed(self, texts: List[str], model: Optional[str] = None) -> List[List[float]]:
        return _http_embeddings(self.url, "", model or "", texts)


class LMStudioAdapter(LLMAdapter):
    """LM Studio 适配器（自动选择已加载的第一个模型）"""

    kind = "lmstudio"

    def __init__(
        self,
        model_path: str = "",
        url: Optional[str] = None,
        *,
        max_tokens: Optional[int] = None,
        thinking_enabled: Any = True,
        thinking_level: Any = DEFAULT_THINKING_LEVEL,
        generate_timeout: Optional[float] = None,
    ):
        super().__init__(
            model_path or "",
            max_tokens=max_tokens,
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )
        self.url = (url or _env("AIFRIEND_LMSTUDIO_URL", DEFAULT_LMSTUDIO_URL) or "").rstrip("/")
        self._explicit_model = bool(model_path)
        self._models: Optional[List[str]] = None

    def list_models(self) -> List[str]:
        """列出 LM Studio 中可用的模型"""
        if self._models is None:
            data = _http_json(f"{self.url}/v1/models")
            raw = data.get("data") if isinstance(data, dict) else None
            if not raw and isinstance(data, dict):
                raw = data.get("models")
            models: List[str] = []
            for item in raw or []:
                if isinstance(item, dict):
                    model_id = item.get("id") or item.get("name")
                    if model_id:
                        models.append(str(model_id))
            self._models = models
        return self._models

    def can_use(self) -> bool:
        try:
            models = self.list_models()
        except Exception:
            return False
        if not models:
            return False
        if not self._explicit_model:
            self.model_path = models[0]
        return True

    def _resolve_model(self) -> str:
        if self.model_path:
            return self.model_path
        models = self.list_models()
        if not models:
            raise RuntimeError("LM Studio 中没有可用模型，请先加载模型")
        self.model_path = models[0]
        return self.model_path

    def _fetch_context_window(self) -> Optional[int]:
        model = self._resolve_model()
        try:
            data = _http_json(f"{self.url}/api/v0/models", timeout=LIST_TIMEOUT)
            context_window = _context_window_from_models(data, model)
            if context_window:
                return context_window
        except Exception:
            pass
        data = _http_json(_endpoint(self.url, "/v1/models"), timeout=LIST_TIMEOUT)
        return _context_window_from_models(data, model)

    def generate(self, prompt: str, history: Optional[List[Dict]] = None) -> str:
        model = self._resolve_model()
        messages = _history_to_messages(history)
        messages.append({"role": "user", "content": prompt})

        data = _http_json(
            _endpoint(self.url, "/v1/chat/completions"),
            method="POST",
            payload={
                "model": model,
                "messages": messages,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "stream": False,
                **(
                    {"reasoning_effort": self.reasoning_effort()}
                    if self.reasoning_effort()
                    else {}
                ),
            },
            timeout=self.resolve_generate_timeout(),
        )
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"LM Studio 返回格式异常：{str(data)[:200]}") from e

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        model = self._resolve_model()
        yield from _stream_openai_chat(
            self.url,
            "",
            model,
            messages,
            tools,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort(),
            generate_timeout=self.resolve_generate_timeout(),
            cancel_event=cancel_event,
        )

    def embed(self, texts: List[str], model: Optional[str] = None) -> List[List[float]]:
        return _http_embeddings(self.url, "", model or "", texts)


class OpenAICompatibleAdapter(LLMAdapter):
    """任意 OpenAI 兼容接口（DeepSeek / OpenAI / vLLM / llama.cpp / LocalAI 等）

    API Key 可选：本地无鉴权服务可以不设置。
    """

    kind = "openai"

    def __init__(
        self,
        model_path: str,
        base_url: str,
        api_key: str,
        *,
        max_tokens: Optional[int] = None,
        thinking_enabled: Any = True,
        thinking_level: Any = DEFAULT_THINKING_LEVEL,
        generate_timeout: Optional[float] = None,
    ):
        super().__init__(
            model_path,
            max_tokens=max_tokens,
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def can_use(self) -> bool:
        # API Key 可选：本地 vLLM / llama.cpp / LocalAI 等通常不需要鉴权
        return bool(self.model_path and self.base_url)

    def _fetch_context_window(self) -> Optional[int]:
        data = _http_json(
            _endpoint(self.base_url, "/v1/models"),
            headers=_auth_headers(self.api_key),
            timeout=LIST_TIMEOUT,
        )
        return _context_window_from_models(data, self.model_path)

    def _headers(self) -> Dict[str, str]:
        return _auth_headers(self.api_key)

    def get_model_info(self) -> Dict:
        info = super().get_model_info()
        info["base_url"] = self.base_url
        return info

    def generate(self, prompt: str, history: Optional[List[Dict]] = None) -> str:
        if not self.can_use():
            raise RuntimeError(
                "OpenAI 兼容接口配置不完整，需要 AIFRIEND_BASE_URL 和 AIFRIEND_MODEL"
                "（本地无鉴权服务可省略 API Key）"
            )

        messages = _history_to_messages(history)
        messages.append({"role": "user", "content": prompt})

        data = _http_json(
            _endpoint(self.base_url, "/v1/chat/completions"),
            method="POST",
            payload={
                "model": self.model_path,
                "messages": messages,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "stream": False,
                **(
                    {"reasoning_effort": self.reasoning_effort()}
                    if self.reasoning_effort()
                    else {}
                ),
            },
            headers=self._headers(),
            timeout=self.resolve_generate_timeout(),
        )
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"OpenAI 兼容接口返回格式异常：{str(data)[:200]}") from e

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        if not self.can_use():
            raise RuntimeError(
                "OpenAI 兼容接口配置不完整，需要 AIFRIEND_BASE_URL 和 AIFRIEND_MODEL"
            )
        yield from _stream_openai_chat(
            self.base_url,
            self.api_key,
            self.model_path,
            messages,
            tools,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort(),
            generate_timeout=self.resolve_generate_timeout(),
            cancel_event=cancel_event,
        )

    def embed(self, texts: List[str], model: Optional[str] = None) -> List[List[float]]:
        if not self.base_url:
            raise RuntimeError("未配置接口地址")
        return _http_embeddings(self.base_url, self.api_key, model or "", texts)


def find_available_local_model(
    backend: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    allow_env: bool = True,
    thinking_enabled: Optional[bool] = None,
    thinking_level: Optional[str] = None,
    generate_timeout: Optional[float] = None,
) -> Optional[LLMAdapter]:
    """按配置和可用性选择 LLM 适配器。

    参数优先级：显式传入 > 环境变量 / .env > 自动探测。
    allow_env=False 时完全忽略环境变量（设置页保存的配置使用这种模式）。
    """
    if allow_env:
        load_env_file()
        backend = backend or _env("AIFRIEND_LLM", "auto")
        model = model or _env("AIFRIEND_MODEL")
        base_url = base_url or _env("AIFRIEND_BASE_URL")
        api_key = api_key or _env("AIFRIEND_API_KEY")
        if thinking_enabled is None and _env("AIFRIEND_THINKING_ENABLED") is not None:
            thinking_enabled = coerce_bool(_env("AIFRIEND_THINKING_ENABLED"), True)
        if thinking_level is None:
            thinking_level = _env("AIFRIEND_THINKING_LEVEL")
    else:
        backend = backend or "auto"
        model = model or ""
        base_url = base_url or ""
        api_key = api_key or ""

    backend = backend.strip().lower().replace("-", "").replace("_", "")
    thinking_enabled = coerce_bool(thinking_enabled, True)
    thinking_level = normalize_thinking_level(thinking_level)

    if backend in ("rule", "rules", "offline", "builtin", "none"):
        print("内置规则引擎已移除，请配置 Ollama、LM Studio 或 OpenAI 兼容接口")
        return None

    if backend == "ollama":
        adapter = OllamaAdapter(
            model_path=model or "",
            url=base_url,
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )
        if adapter.can_use():
            return adapter
        print("未连接到 Ollama：请确认 Ollama 已启动且至少安装了一个模型")
        return None

    if backend == "lmstudio":
        adapter = LMStudioAdapter(
            model_path=model or "",
            url=base_url,
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )
        if adapter.can_use():
            return adapter
        print("未连接到 LM Studio：请确认本地服务器已开启并加载了模型")
        return None

    if backend in ("openai", "api", "cloud", "deepseek"):
        if not (base_url and model):
            print("OpenAI 兼容接口配置不完整：需要 AIFRIEND_BASE_URL 和 AIFRIEND_MODEL"
                  "（本地无鉴权服务可省略 API Key）")
            return None
        return OpenAICompatibleAdapter(
            model,
            base_url,
            api_key or "",
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )

    if backend != "auto":
        print(f"未知的 LLM 后端：{backend}，将使用自动探测")

    # auto: 本地 Ollama -> 本地 LM Studio -> 已配置的 OpenAI 兼容接口
    # 自动探测时只使用各自的专用地址变量，避免把 OpenAI 的 base_url 误当成 Ollama 地址
    ollama = OllamaAdapter(
        model_path=model or "",
        thinking_enabled=thinking_enabled,
        thinking_level=thinking_level,
        generate_timeout=generate_timeout,
    )
    if ollama.can_use():
        return ollama

    lmstudio = LMStudioAdapter(
        model_path=model or "",
        thinking_enabled=thinking_enabled,
        thinking_level=thinking_level,
        generate_timeout=generate_timeout,
    )
    if lmstudio.can_use():
        return lmstudio

    if base_url and model:
        return OpenAICompatibleAdapter(
            model,
            base_url,
            api_key or "",
            thinking_enabled=thinking_enabled,
            thinking_level=thinking_level,
            generate_timeout=generate_timeout,
        )

    return None


def get_available_models() -> List[Dict]:
    """获取当前可用的模型信息"""
    load_env_file()
    available: List[Dict] = []
    for adapter in (OllamaAdapter(), LMStudioAdapter()):
        try:
            if adapter.can_use():
                available.append(adapter.get_model_info())
        except Exception:
            continue
    return available
