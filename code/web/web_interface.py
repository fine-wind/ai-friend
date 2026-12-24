"""
Web 交互界面 - 提供网页聊天、SSE 流式对话与设置页面

只使用 Python 标准库实现，无需安装 Flask 等第三方依赖。
接口：
    GET  /                     聊天页面
    GET  /settings             设置页面
    GET  /planner              日历、定时任务与小黑板页面
    GET  /api/health           健康检查
    GET  /api/history          对话历史（?limit=50；?include_hidden=1 时包含后台事件）
    GET  /api/history/sessions 历史会话列表（读取 data/archive/ 的归档文件）
    GET  /api/history/sessions/<id> 某个历史会话的完整消息（只读）
    POST /api/history/sessions/delete 删除一个历史会话（只删除归档文件）
    POST /api/history/sessions/continue 把历史会话切换为当前会话并继续对话
    GET  /api/chat/status      当前是否有回复在进行
    GET  /api/chat/resume      续接正在进行的 SSE 回复（刷新页面后使用）
    GET  /api/events           全局事件推送（分叉完成、日历提醒、自动轮次）
    GET  /api/friend           当前朋友的名称与系统提示词
    GET  /api/memory/settings  记忆设置（小黑板内容长度）与状态
    GET  /api/context/usage    当前主线上下文占用估算
    GET  /api/context/detail   某个上下文条目的详情（?key=system|tools|memory|conversation|rag）
    GET  /api/calendar/events  日历事项与当月记忆（?month=YYYY-MM 或 ?start=&end=&query=）
    GET  /api/tasks            定时任务列表与调度器状态
    GET  /api/tasks/detail     单个定时任务及运行历史（?id=）
    GET  /api/blackboard       读取 planner 页面上的小黑板
    GET  /api/llm/config       当前 LLM 配置（不含密钥）
    GET  /api/rag/status       RAG 索引状态
    POST /api/chat             非流式聊天（兼容接口）
    POST /api/chat/stream      SSE 流式聊天 {"message": "..."}
    POST /api/chat/new         点击朋友名称开启新会话：备份旧会话并重开，等待操作者发送消息
    POST /api/friend           保存朋友名称与系统提示词 {"name","system_prompt"}
    POST /api/memory/settings  保存记忆设置（小黑板内容长度）
    POST /api/context/conversation  修改 / 删除主线消息 {"updates","deletes"}
    POST /api/calendar/events  新建日历事项
    POST /api/calendar/events/update  修改日历事项
    POST /api/calendar/events/delete  删除日历事项
    POST /api/calendar/memories/delete  删除日历中的一条记忆（记忆只能在这里删除）
    POST /api/calendar/reminder/ack   用户确认已看到提醒 {"id"}
    POST /api/tasks            新建定时任务
    POST /api/tasks/update     修改定时任务
    POST /api/tasks/delete     删除定时任务
    POST /api/tasks/run        立即执行定时任务
    POST /api/blackboard       保存 / 清空小黑板 {"content": "..."}
    POST /api/llm/models       获取模型列表 {"backend","base_url","api_key"}
    POST /api/llm/config       保存并应用 LLM 配置
    POST /api/llm/clear        清除 LLM 配置
    POST /api/rag/config       保存 Embedding / RAG 配置
    POST /api/rag/rebuild      重建知识库索引
    POST /api/rag/add          添加知识文档
    POST /api/rag/search       手动检索知识库
"""

from __future__ import annotations

import base64
import json
import queue
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from code.core.ai_friend import AIFriend  # noqa: E402
from code.core.attachments import (  # noqa: E402
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
)
from code.core.cancellation import CancelToken  # noqa: E402
from code.core.friend_profile import SEND_KEY_OPTIONS  # noqa: E402
from code.core.llm_settings import (  # noqa: E402
    LLMSettingsStore,
    THINKING_LEVELS,
    coerce_bool,
    normalize_thinking_level,
)
from code.core.logging_utils import (  # noqa: E402
    configure_logging,
    elapsed_ms,
    get_logger,
    preview,
)
from code.core.scheduler import TaskScheduler  # noqa: E402
from code.models.llm_adapter import (  # noqa: E402
    DEFAULT_LMSTUDIO_URL,
    DEFAULT_OLLAMA_URL,
    list_models,
)

logger = get_logger("web")

TEMPLATE_DIR = PROJECT_ROOT / "code" / "templates"
MAX_BODY_BYTES = 1024 * 1024       # 1 MB
MAX_UPLOAD_BODY_BYTES = MAX_ATTACHMENT_BYTES + 64 * 1024
MAX_MESSAGE_LENGTH = 4000
MAX_PROMPT_LENGTH = 20000
MAX_NAME_LENGTH = 80
BACKEND_DEFAULTS = {
    "ollama": DEFAULT_OLLAMA_URL,
    "lmstudio": DEFAULT_LMSTUDIO_URL,
    "openai": "",
}

_friend: Optional[AIFriend] = None
_friend_lock = threading.Lock()
_chat_lock = threading.Lock()  # 串行化对话，避免并发写坏会话和日历
_settings: Optional[LLMSettingsStore] = None
_turn_lock = threading.Lock()
_current_turn: Optional["ChatTurn"] = None
_scheduler: Optional[TaskScheduler] = None
_scheduler_lock = threading.Lock()


class ChatTurn:
    """一次正在进行的对话轮次；事件缓存起来，供 SSE 重放/续接"""

    def __init__(self, turn_id: str) -> None:
        self.id = turn_id
        self.events: list[Dict[str, Any]] = []
        self.done = False
        self.condition = threading.Condition()
        self.cancel_token = CancelToken()
        self.user_message_id: Optional[str] = None
        self.cancelled = False
        self.failed = False

    def cancel(self) -> None:
        self.cancel_token.cancel()


class EventBus:
    """极简事件总线：后台线程发布，浏览器通过 /api/events 订阅。"""

    def __init__(self, maxsize: int = 200) -> None:
        self._lock = threading.Lock()
        self._subscribers: set = set()
        self._maxsize = maxsize

    def subscribe(self) -> "queue.Queue[Dict[str, Any]]":
        target: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=self._maxsize)
        with self._lock:
            self._subscribers.add(target)
        return target

    def unsubscribe(self, target: "queue.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            self._subscribers.discard(target)

    def publish(self, event: Dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subscribers)
        for target in targets:
            try:
                target.put_nowait(dict(event))
            except queue.Full:
                logger.warning("事件推送队列已满，丢弃事件：%s", event.get("type"))

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


_event_bus = EventBus()
# 自动轮次最多等当前轮次多久（秒）
AUTO_TURN_MAX_WAIT = 300.0


def publish_event(event: Dict[str, Any]) -> None:
    """把事件推给所有订阅者（供 AIFriend 的后台回调使用）。"""
    _event_bus.publish(event)


def _auto_turn(
    friend: AIFriend,
    message: str = "",
    trigger_id: Optional[str] = None,
) -> None:
    """为后台事件 / 工具结果开一轮自动主线：等当前轮次结束后再开始。

    ``message`` 为空表示续接：后台事件或工具结果已经在主线历史里，不需要
    再伪造一条 user 消息；保留非空参数仅兼容旧调用和测试。
    """
    text = str(message or "").strip()
    continuation = not text
    deadline = time.monotonic() + AUTO_TURN_MAX_WAIT
    while time.monotonic() < deadline:
        with _turn_lock:
            current = _current_turn
        if current is not None and not current.done:
            with current.condition:
                current.condition.wait(timeout=0.5)
            continue

        turn = start_chat_turn(
            friend,
            text,
            record_user=False,
            continuation=continuation,
            background_turn=True,
            trigger_id=trigger_id,
        )
        if turn is not None:
            logger.info(
                "自动轮次已启动 -> turn=%s continuation=%s",
                turn.id,
                continuation,
            )
            publish_event({"type": "turn_started", "turn_id": turn.id, "auto": True})
            return
        # 被用户刚发出的消息抢先了，稍等再试
        time.sleep(0.3)

    logger.warning("等待当前轮次超时，跳过自动轮次；结果已留在主线历史里")


def bind_background_hooks(friend: AIFriend) -> AIFriend:
    """把事件推送与自动轮次入口接到朋友实例上。"""
    friend.event_sink = publish_event
    friend.turn_trigger = lambda text, trigger_id=None: _auto_turn(
        friend, text, trigger_id
    )
    return friend


def _run_turn(
    friend: AIFriend,
    message: str,
    turn: ChatTurn,
    continuation: bool = False,
    background_turn: bool = False,
    trigger_id: Optional[str] = None,
) -> None:
    """后台执行一轮对话；客户端断开也不会中断"""
    started = time.monotonic()
    logger.info(
        "对话轮次开始 -> turn=%s chars=%d continuation=%s",
        turn.id,
        len(message),
        continuation,
    )
    try:
        with _chat_lock:
            for event in friend.stream_message(
                message,
                turn_id=turn.id,
                record_user=False,
                continuation=continuation,
                background_turn=background_turn,
                trigger_id=trigger_id,
                cancel_event=turn.cancel_token,
            ):
                current = dict(event)
                event_type = str(current.get("type") or "")
                if event_type in ("error", "cancelled", "done"):
                    if turn.user_message_id:
                        current.setdefault("user_message_id", turn.user_message_id)
                if event_type == "error":
                    turn.failed = True
                elif event_type == "cancelled":
                    turn.cancelled = True
                with turn.condition:
                    turn.events.append(current)
                    turn.condition.notify_all()
    except Exception as e:  # 保证订阅者一定能收到结束信号
        logger.exception("对话轮次异常 -> turn=%s", turn.id)
        traceback.print_exc()
        with turn.condition:
            turn.events.append({
                "type": "error",
                "error": f"生成回复失败：{e}",
                "needs_setup": False,
                "turn_id": turn.id,
                "retryable": True,
                **(
                    {"user_message_id": turn.user_message_id}
                    if turn.user_message_id
                    else {}
                ),
            })
    finally:
        with turn.condition:
            turn.done = True
            turn.condition.notify_all()
        logger.info(
            "对话轮次结束 -> turn=%s events=%d（%dms）",
            turn.id,
            len(turn.events),
            elapsed_ms(started),
        )


def start_chat_turn(
    friend: AIFriend,
    message: str,
    record_user: bool = True,
    continuation: bool = False,
    background_turn: bool = False,
    trigger_id: Optional[str] = None,
    attachments: Optional[list[Dict[str, Any]]] = None,
    user_message_id: Optional[str] = None,
) -> Optional[ChatTurn]:
    """启动一轮对话；已有回复在进行时返回 None

    ``record_user=False`` 用于后台事件 / 工具结果触发的自动轮次；
    ``continuation=True`` 表示不追加任何 user 消息，直接让主线续接历史里的
    后台事件或工具结果。
    """
    global _current_turn
    with _turn_lock:
        if _current_turn is not None and not _current_turn.done:
            return None
        turn = ChatTurn(uuid.uuid4().hex)
        turn.user_message_id = user_message_id
        _current_turn = turn
        logger.info("创建对话轮次 -> turn=%s chars=%d", turn.id, len(message))

    # 先把用户消息同步落盘，保证刷新后一定能在历史里看到
    if record_user and not continuation:
        try:
            with _chat_lock:
                entry = friend.memory.append_message(
                    "user",
                    message,
                    turn_id=turn.id,
                    attachments=list(attachments or []) or None,
                )
                turn.user_message_id = str(entry.get("id") or "") or None
        except Exception as e:
            traceback.print_exc()

    try:
        threading.Thread(
            target=_run_turn,
            args=(
                friend,
                message,
                turn,
                continuation,
                background_turn,
                trigger_id,
            ),
            daemon=True,
        ).start()
    except Exception as e:
        traceback.print_exc()
        with turn.condition:
            turn.events.append({
                "type": "error",
                "error": f"无法启动回复：{e}",
                "needs_setup": False,
                "turn_id": turn.id,
                "retryable": True,
                **(
                    {"user_message_id": turn.user_message_id}
                    if turn.user_message_id
                    else {}
                ),
            })
            turn.done = True
            turn.condition.notify_all()
    return turn


def _current_turn_is_active() -> bool:
    with _turn_lock:
        return _current_turn is not None and not _current_turn.done


def cancel_current_turn(wait_timeout: float = 5.0) -> Optional[ChatTurn]:
    """请求取消当前轮次，并等待它释放对话锁。"""
    with _turn_lock:
        turn = _current_turn
    if turn is None:
        return None
    if not turn.done:
        turn.cancel()
        with turn.condition:
            if wait_timeout > 0:
                turn.condition.wait_for(lambda: turn.done, timeout=wait_timeout)
    return turn


def get_settings() -> LLMSettingsStore:
    """获取 LLM 配置存储实例"""
    global _settings
    if _settings is None:
        _settings = LLMSettingsStore()
    return _settings


def get_friend(
    llm_options: Optional[Dict[str, Any]] = None,
) -> AIFriend:
    """获取或创建 AI 朋友实例（线程安全）"""
    global _friend
    with _friend_lock:
        if _friend is None:
            _friend = bind_background_hooks(AIFriend(**(llm_options or {})))
    return _friend


def get_scheduler(friend: Optional[AIFriend] = None) -> TaskScheduler:
    """获取定时任务调度器；朋友实例变化时重建。"""
    global _scheduler
    target = friend or get_friend()
    with _scheduler_lock:
        if _scheduler is None or _scheduler.friend is not target:
            if _scheduler is not None:
                _scheduler.stop()
            _scheduler = TaskScheduler(
                target,
                target.scheduled_tasks,
                run_lock=_chat_lock,
            )
        return _scheduler


class ChatHTTPRequestHandler(BaseHTTPRequestHandler):
    """处理聊天页面的 HTTP 请求"""

    server_version = "AIFriend/1.1"
    sys_version = ""

    # ------------------------- 响应辅助方法 -------------------------
    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def _read_json(self, max_bytes: Optional[int] = None) -> Dict[str, Any]:
        """读取并校验 JSON 请求体"""
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except (TypeError, ValueError):
            raise ValueError("Content-Length 无效")

        if length <= 0:
            return {}
        limit = MAX_BODY_BYTES if max_bytes is None else max_bytes
        if length > limit:
            raise ValueError("请求体过大")

        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("请求体不是合法的 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _read_raw_body(self, max_bytes: int) -> bytes:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except (TypeError, ValueError):
            raise ValueError("Content-Length 无效")
        if length <= 0:
            raise ValueError("请求体为空")
        if length > max_bytes:
            raise ValueError(
                f"附件过大（最多 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB）"
            )
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("附件上传不完整")
        return raw

    def _serve_template(self, filename: str) -> None:
        template_path = TEMPLATE_DIR / filename
        try:
            body = template_path.read_bytes()
        except OSError as e:
            self._send_bytes(
                f"无法读取页面模板 {template_path}：{e}".encode("utf-8"),
                "text/plain; charset=utf-8",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_bytes(body, "text/html; charset=utf-8")

    # ------------------------- LLM 设置 -------------------------
    def _parse_backend(self, data: Dict[str, Any]) -> tuple[str, str]:
        backend = str(data.get("backend") or "").strip().lower()
        if backend not in BACKEND_DEFAULTS:
            raise ValueError("后端类型必须是 ollama、lmstudio 或 openai")
        base_url = str(data.get("base_url") or "").strip() or BACKEND_DEFAULTS[backend]
        return backend, base_url.rstrip("/")

    def _handle_llm_models(self, data: Dict[str, Any]) -> None:
        try:
            backend, base_url = self._parse_backend(data)
            if backend == "openai" and not base_url:
                raise ValueError("OpenAI 兼容接口需要填写接口地址")
        except ValueError as e:
            self._send_json({"success": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return

        settings = get_settings()
        api_key = str(data.get("api_key") or "").strip()
        stored = settings.data
        if (
            not api_key
            and stored.get("backend") == backend
            and (stored.get("base_url") or "").rstrip("/") == base_url
        ):
            api_key = settings.get_api_key()

        try:
            models = list_models(backend, base_url, api_key)
        except Exception as e:
            self._send_json(
                {"success": False, "error": f"获取模型列表失败：{e}"},
                HTTPStatus.BAD_GATEWAY,
            )
            return

        self._send_json({"success": True, "models": models})

    def _handle_llm_config(self, data: Dict[str, Any]) -> None:
        try:
            backend, base_url = self._parse_backend(data)
        except ValueError as e:
            self._send_json({"success": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return

        model = str(data.get("model") or "").strip()
        if backend == "openai":
            if not base_url:
                self._send_json(
                    {"success": False, "error": "请填写 OpenAI 兼容接口地址"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            if not model:
                self._send_json(
                    {"success": False, "error": "请选择或填写模型 ID"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

        settings = get_settings()
        stored = settings.data
        same_target = (
            stored.get("backend") == backend
            and (stored.get("base_url") or "").rstrip("/") == base_url
        )
        if data.get("clear_api_key"):
            api_key = ""
        elif str(data.get("api_key") or "").strip():
            api_key = str(data.get("api_key")).strip()
        elif same_target:
            api_key = settings.get_api_key()
        else:
            api_key = ""

        if "thinking_enabled" in data:
            thinking_enabled = coerce_bool(
                data.get("thinking_enabled"), stored.get("thinking_enabled", True)
            )
        else:
            thinking_enabled = bool(stored.get("thinking_enabled", True))
        if "thinking_level" in data:
            thinking_level = str(data.get("thinking_level") or "").strip().lower()
            if thinking_level not in THINKING_LEVELS:
                self._send_json(
                    {
                        "success": False,
                        "error": "思考等级必须是 " + "、".join(THINKING_LEVELS),
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return
        else:
            thinking_level = normalize_thinking_level(stored.get("thinking_level"))

        friend = get_friend()
        logger.info(
            "保存 LLM 配置 -> backend=%s model=%s base_url=%s thinking=%s/%s",
            backend,
            model or "auto",
            base_url,
            "on" if thinking_enabled else "off",
            thinking_level,
        )
        with _chat_lock:
            adapter = friend.configure_llm(
                backend=backend,
                model=model,
                base_url=base_url,
                api_key=api_key,
                use_env=False,
                thinking_enabled=thinking_enabled,
                thinking_level=thinking_level,
            )

        if adapter is None:
            self._send_json(
                {
                    "success": False,
                    "error": "无法使用该配置连接模型，请检查服务地址、模型和密钥后重试",
                },
                HTTPStatus.BAD_REQUEST,
            )
            return

        resolved_model = adapter.model_path or model
        try:
            settings.save(
                backend,
                base_url,
                resolved_model,
                api_key,
                thinking_enabled=thinking_enabled,
                thinking_level=thinking_level,
            )
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"配置已生效，但写入配置文件失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        self._send_json({
            "success": True,
            "config": settings.public(),
            "current": adapter.get_model_info(),
        })

    def _handle_llm_clear(self) -> None:
        get_settings().clear()
        friend = get_friend()
        with _chat_lock:
            friend.clear_llm()
        self._send_json({"success": True})

    # ------------------------- 附件上传与读取 -------------------------
    def _handle_attachment_upload(self, parsed: Any) -> None:
        friend = get_friend()
        query = parse_qs(parsed.query)
        header_name = self.headers.get("X-File-Name", "")
        name = query.get("name", [""])[0] or header_name or "附件"
        content_type = self.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()

        try:
            if media_type == "application/json":
                payload = self._read_json(
                    max_bytes=int(MAX_ATTACHMENT_BYTES * 4 / 3) + 2 * 1024 * 1024
                )
                name = payload.get("name") or name
                mime = payload.get("mime") or payload.get("type") or ""
                inline = payload.get("data")
                if inline is None:
                    inline = payload.get("content")
                if not isinstance(inline, str) or not inline.strip():
                    raise ValueError("缺少附件内容")
                meta = friend.attachments.resolve([
                    {"name": name, "mime": mime, "data": inline}
                ])[0]
            else:
                if not media_type or media_type == "application/octet-stream":
                    mime = ""
                else:
                    mime = media_type
                body = self._read_raw_body(MAX_UPLOAD_BODY_BYTES)
                saved = friend.attachments.save(name, mime, body)
                meta = friend.attachments.public(saved)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        except OSError as e:
            traceback.print_exc()
            self._send_json(
                {"success": False, "error": f"保存附件失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        self._send_json({"success": True, "attachment": meta})

    def _handle_attachment_get(self, attachment_id: str) -> None:
        friend = get_friend()
        meta = friend.attachments.get(attachment_id)
        data = friend.attachments.read(attachment_id) if meta else None
        if meta is None or data is None:
            self._send_json(
                {"success": False, "error": "附件不存在或已失效"},
                HTTPStatus.NOT_FOUND,
            )
            return
        file_name = quote(str(meta.get("name") or "attachment"))
        self._send_bytes(
            data,
            str(meta.get("mime") or "application/octet-stream"),
            extra_headers={
                "Content-Disposition": f"inline; filename*=UTF-8''{file_name}",
            },
        )

    # ------------------------- SSE 聊天 -------------------------
    def _write_sse(self, event: Dict[str, Any]) -> None:
        payload = json.dumps(event, ensure_ascii=False)
        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _send_sse_headers(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.close_connection = True

    def _stream_turn(self, turn: ChatTurn) -> None:
        """把轮次事件按顺序写给客户端；客户端断开后轮次继续在后台执行"""
        index = 0
        while True:
            with turn.condition:
                while index >= len(turn.events) and not turn.done:
                    turn.condition.wait(timeout=1.0)
                pending = turn.events[index:]
                index = len(turn.events)
                finished = turn.done
            for event in pending:
                self._write_sse(event)
            if finished:
                break

    @staticmethod
    def _new_conversation_summary(result: Dict[str, Any]) -> str:
        """生成开启新会话的确认文案"""
        lines: list[str] = []
        if result.get("backup"):
            lines.append(
                f"🔄 已备份旧对话（{result.get('archived_messages', 0)} 条消息），"
                "可在左侧「历史会话」中查看。"
            )
        else:
            lines.append("🔄 没有过往对话需要备份。")
        lines.append("新对话已开始。")
        return "\n".join(lines)

    def _handle_history_sessions_list(self, parsed) -> None:
        """读取归档文件，返回历史会话摘要列表（从新到旧）。"""
        query = parse_qs(parsed.query)
        try:
            limit = int(query.get("limit", ["200"])[0])
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 500))
        sessions = get_friend().archive_store.list_sessions()
        self._send_json({
            "success": True,
            "sessions": sessions[:limit],
            "total": len(sessions),
        })

    def _handle_history_session_detail(self, raw_id: str, parsed) -> None:
        """读取单个归档会话；仅供聊天页只读查看。"""
        query = parse_qs(parsed.query)
        include_hidden = str(
            query.get("include_hidden", [""])[0]
        ).strip().lower() in ("1", "true", "yes", "on")
        try:
            session = get_friend().archive_store.read(
                unquote(raw_id),
                include_hidden=include_hidden,
            )
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        self._send_json({"success": True, "session": session})

    def _handle_history_session_delete(self, data: Dict[str, Any]) -> None:
        """删除单个归档会话；不会删除当前会话或提炼记录。"""
        session_id = str(
            data.get("id") or data.get("session_id") or ""
        ).strip()
        if not session_id:
            self._send_json(
                {"success": False, "error": "缺少要删除的历史会话 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            deleted = friend.archive_store.delete_session(session_id)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"删除历史会话失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json({
            "success": True,
            "deleted": deleted,
            "total": len(friend.archive_store.list_sessions()),
        })

    def _handle_history_session_continue(self, data: Dict[str, Any]) -> None:
        """把归档历史会话载入当前会话，之后走正常的聊天接口继续对话。"""
        session_id = str(
            data.get("id") or data.get("session_id") or ""
        ).strip()
        if not session_id:
            self._send_json(
                {"success": False, "error": "缺少要继续的历史会话 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        with _turn_lock:
            busy = _current_turn is not None and not _current_turn.done
        if busy:
            self._send_json(
                {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                HTTPStatus.CONFLICT,
            )
            return
        friend = get_friend()
        with _chat_lock:
            try:
                result = friend.continue_history_session(session_id)
            except ValueError as e:
                self._send_json(
                    {"success": False, "error": str(e)},
                    HTTPStatus.NOT_FOUND,
                )
                return
            except Exception as e:
                traceback.print_exc()
                self._send_json(
                    {"success": False, "error": f"继续历史会话失败：{e}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
        self._send_json(result)

    def _handle_chat_new(self) -> None:
        """开启新会话：备份旧会话后立即重开，不主动发送消息或启动回复。"""
        with _turn_lock:
            busy = _current_turn is not None and not _current_turn.done
        if busy:
            self._send_json(
                {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                HTTPStatus.CONFLICT,
            )
            return

        friend = get_friend()
        with _chat_lock:
            try:
                result = friend.new_conversation()
            except Exception as e:
                traceback.print_exc()
                self._send_json(
                    {"success": False, "error": f"开启新对话失败：{e}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return

        self._send_json({
            "success": True,
            **result,
            "message": self._new_conversation_summary(result),
        })

    def _handle_chat_stream(self, data: Dict[str, Any]) -> None:
        message = str(data.get("message") or "").strip()
        raw_attachments = data.get("attachments")
        if raw_attachments is None:
            raw_attachments = data.get("attachment_ids")
        if raw_attachments is not None and not isinstance(raw_attachments, list):
            self._send_json(
                {"success": False, "error": "attachments 必须是列表"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            attachments = friend.resolve_attachments(raw_attachments or [])
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if not message and not attachments:
            self._send_json(
                {"success": False, "error": "消息不能为空"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if len(message) > MAX_MESSAGE_LENGTH:
            self._send_json(
                {"success": False, "error": f"消息过长（最多 {MAX_MESSAGE_LENGTH} 个字符）"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        logger.info(
            "收到聊天请求 -> chars=%d attachments=%d",
            len(message),
            len(attachments),
        )
        logger.debug("聊天请求预览：%s", preview(message, 200))

        if friend.llm_adapter is None:
            self._send_json(
                {
                    "success": False,
                    "error": "尚未配置 LLM 后端，请先在设置页配置",
                    "needs_setup": True,
                },
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return

        # 用户在上一条回复进行中直接发送：先停止旧回复，再开始新的一轮（插话）。
        if _current_turn_is_active():
            cancel_current_turn(wait_timeout=5.0)
        if _current_turn_is_active():
            self._send_json(
                {
                    "success": False,
                    "busy": True,
                    "error": "上一轮回复仍在停止中，请稍后再试",
                },
                HTTPStatus.CONFLICT,
            )
            return

        turn = start_chat_turn(friend, message, attachments=attachments)
        if turn is None:
            self._send_json(
                {
                    "success": False,
                    "busy": True,
                    "error": "正在回复中，请稍候",
                },
                HTTPStatus.CONFLICT,
            )
            return

        self._send_sse_headers()
        try:
            self._stream_turn(turn)
        except ConnectionError:
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._write_sse({
                    "type": "error",
                    "error": f"服务器内部错误：{e}",
                    "retryable": True,
                    "user_message_id": turn.user_message_id,
                })
            except ConnectionError:
                pass

    def _handle_chat_retry(self, data: Dict[str, Any]) -> None:
        """LLM 没有回应时重试最后一条用户消息（不会重复写入用户消息）。"""
        friend = get_friend()
        if friend.llm_adapter is None:
            self._send_json(
                {
                    "success": False,
                    "error": "尚未配置 LLM 后端，请先在设置页配置",
                    "needs_setup": True,
                },
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        if _current_turn_is_active():
            self._send_json(
                {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                HTTPStatus.CONFLICT,
            )
            return

        history = friend.memory.get_visible_history(0)
        last = history[-1] if history else None
        if (
            not last
            or str(last.get("role") or "") != "user"
            or bool(last.get("kind"))
        ):
            self._send_json(
                {"success": False, "error": "没有需要重试的用户消息"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        message_id = str(data.get("message_id") or "").strip()
        last_id = str(last.get("id") or "")
        if message_id and message_id != last_id:
            self._send_json(
                {"success": False, "error": "这条消息已经不需要重试"},
                HTTPStatus.CONFLICT,
            )
            return
        message = str(last.get("content") or "").strip()
        attachments = last.get("attachments") or []
        if not message and not attachments:
            self._send_json(
                {"success": False, "error": "最后一条消息没有内容"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        logger.info(
            "重试最后一条用户消息 -> id=%s chars=%d attachments=%d",
            last_id,
            len(message),
            len(attachments),
        )
        turn = start_chat_turn(
            friend,
            message,
            record_user=False,
            continuation=True,
            user_message_id=last_id,
        )
        if turn is None:
            self._send_json(
                {
                    "success": False,
                    "busy": True,
                    "error": "正在回复中，请稍候",
                },
                HTTPStatus.CONFLICT,
            )
            return

        self._send_sse_headers()
        try:
            self._stream_turn(turn)
        except ConnectionError:
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._write_sse({
                    "type": "error",
                    "error": f"服务器内部错误：{e}",
                    "retryable": True,
                    "user_message_id": last_id,
                })
            except ConnectionError:
                pass

    def _handle_chat_stop(self) -> None:
        """停止当前正在生成的回复。"""
        turn = cancel_current_turn(wait_timeout=5.0)
        if turn is None:
            self._send_json({
                "success": True,
                "stopped": False,
                "active": False,
            })
            return
        self._send_json({
            "success": True,
            "stopped": bool(turn.cancelled),
            "turn_id": turn.id,
            "active": not turn.done,
            "cancelled": bool(turn.cancelled),
        })

    def _handle_chat_resume(self) -> None:
        with _turn_lock:
            turn = _current_turn
        if turn is None:
            self._send_json(
                {"success": False, "error": "没有正在进行的回复"},
                HTTPStatus.NOT_FOUND,
            )
            return

        self._send_sse_headers()
        try:
            self._stream_turn(turn)
        except ConnectionError:
            pass

    def _handle_chat_status(self) -> None:
        with _turn_lock:
            turn = _current_turn
        active = bool(turn and not turn.done)
        retryable = False
        last_user_message_id = None
        if not active:
            try:
                history = get_friend().memory.get_visible_history(0)
                last = history[-1] if history else None
                if (
                    last
                    and str(last.get("role") or "") == "user"
                    and not last.get("kind")
                ):
                    retryable = True
                    last_user_message_id = str(last.get("id") or "") or None
            except Exception:
                traceback.print_exc()
        self._send_json({
            "success": True,
            "active": active,
            "turn_id": turn.id if turn else None,
            "done": bool(turn and turn.done),
            "cancelled": bool(turn and turn.cancelled),
            "failed": bool(turn and turn.failed),
            "retryable": retryable,
            "last_user_message_id": last_user_message_id,
        })

    def _handle_events(self) -> None:
        """全局事件推送：自动轮次开始、分叉完成、日历提醒、历史变更。"""
        subscriber = _event_bus.subscribe()
        self._send_sse_headers()
        try:
            self._write_sse({
                "type": "hello",
                "at": datetime.now().isoformat(),
            })
            while True:
                try:
                    event = subscriber.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self._write_sse(event)
        except ConnectionError:
            pass
        finally:
            _event_bus.unsubscribe(subscriber)
            logger.debug(
                "事件订阅结束，剩余订阅者：%d",
                _event_bus.subscriber_count(),
            )

    # ------------------------- RAG -------------------------
    def _rag_status_payload(self) -> Dict[str, Any]:
        friend = get_friend()
        status = friend.get_rag_status()
        status["rag_enabled"] = friend.rag_enabled
        status["embedding_model"] = friend.embedding_model
        return status

    def _handle_rag_config(self, data: Dict[str, Any]) -> None:
        settings = get_settings()
        if not settings.data:
            self._send_json(
                {"success": False, "error": "请先保存 LLM 后端配置"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        embedding_model = str(data.get("embedding_model") or "").strip()
        rag_enabled = bool(data.get("rag_enabled"))
        if rag_enabled and not embedding_model:
            self._send_json(
                {"success": False, "error": "启用 RAG 需要填写 Embedding 模型"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        try:
            settings.save_embedding(embedding_model, rag_enabled)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存 RAG 配置失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        friend = get_friend()
        logger.info(
            "保存 RAG 配置 -> embedding=%s enabled=%s",
            embedding_model or "-",
            rag_enabled,
        )
        with _chat_lock:
            friend.configure_rag(embedding_model, rag_enabled)

        self._send_json({"success": True, "status": self._rag_status_payload()})

    def _handle_rag_rebuild(self) -> None:
        friend = get_friend()
        with _chat_lock:
            status = friend.rebuild_rag()

        error = status.get("last_error", "")
        self._send_json(
            {
                "success": not error,
                "status": self._rag_status_payload(),
                "error": error,
            },
            HTTPStatus.OK if not error else HTTPStatus.BAD_REQUEST,
        )

    def _handle_rag_add(self, data: Dict[str, Any]) -> None:
        title = str(data.get("title") or "").strip()
        content = str(data.get("content") or "").strip()
        if not content:
            self._send_json(
                {"success": False, "error": "知识内容不能为空"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        friend = get_friend()
        try:
            with _chat_lock:
                status = friend.add_knowledge(title, content)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存知识失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        error = status.get("last_error", "")
        self._send_json(
            {
                "success": not error,
                "status": self._rag_status_payload(),
                "error": error,
            },
            HTTPStatus.OK if not error else HTTPStatus.BAD_REQUEST,
        )

    def _handle_rag_search(self, data: Dict[str, Any]) -> None:
        query = str(data.get("query") or "").strip()
        if not query:
            self._send_json(
                {"success": False, "error": "检索内容不能为空"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            top_k = int(data.get("top_k", 3))
        except (TypeError, ValueError):
            top_k = 3
        friend = get_friend()
        results = friend.rag.search(query, top_k=max(1, min(top_k, 10)))
        self._send_json({
            "success": True,
            "results": results,
            "status": self._rag_status_payload(),
        })

    # ------------------------- MCP 设置 -------------------------
    def _mcp_state_payload(self) -> Dict[str, Any]:
        return get_friend().mcp.public_state()

    def _handle_mcp_save(self, data: Dict[str, Any]) -> None:
        friend = get_friend()
        try:
            saved = friend.mcp.upsert_server(data)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": f"保存 MCP 配置失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"保存 MCP 配置失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        server_id = str(saved.get("id") or "")
        server = saved
        try:
            server = friend.mcp.reconnect(server_id)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        except Exception as e:
            logger.exception("连接 MCP 服务器失败：%s", server_id)
            server = friend.mcp.public_server(server_id) or server
            if not server.get("error"):
                server["error"] = f"连接 MCP 服务器失败：{e}"
        state = friend.mcp.public_state()
        server = friend.mcp.public_server(server_id) or server
        connected = bool(server and server.get("status") == "ready")
        self._send_json({
            "success": True,
            "server_id": server_id,
            "server": server,
            "connected": connected,
            "servers": state.get("servers", []),
            "summary": state.get("summary", {}),
        })

    def _handle_mcp_delete(self, data: Dict[str, Any]) -> None:
        server_id = str(data.get("id") or "").strip()
        if not server_id:
            self._send_json(
                {"success": False, "error": "缺少服务器 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            friend.mcp.delete_server(server_id)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"删除 MCP 配置失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        state = friend.mcp.public_state()
        self._send_json({
            "success": True,
            "servers": state.get("servers", []),
            "summary": state.get("summary", {}),
        })

    def _handle_mcp_reconnect(self, data: Dict[str, Any]) -> None:
        server_id = str(data.get("id") or "").strip()
        if not server_id:
            self._send_json(
                {"success": False, "error": "缺少服务器 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            server = friend.mcp.reconnect(server_id)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except Exception as e:
            logger.exception("重连 MCP 服务器失败：%s", server_id)
            server = friend.mcp.public_server(server_id)
            if server is not None and not server.get("error"):
                server["error"] = f"重连 MCP 服务器失败：{e}"
        state = friend.mcp.public_state()
        self._send_json({
            "success": True,
            "server": server,
            "connected": bool(server and server.get("status") == "ready"),
            "servers": state.get("servers", []),
            "summary": state.get("summary", {}),
        })

    # ------------------------- 上下文情况 -------------------------
    def _handle_context_detail(self, key: str) -> None:
        friend = get_friend()
        try:
            if key == "system":
                detail = friend.get_system_block_detail()
            elif key == "memory":
                detail = friend.get_memory_context_detail()
            elif key == "tools":
                detail = friend.get_tool_detail()
            elif key == "conversation":
                detail = friend.get_conversation_detail()
            elif key == "rag":
                detail = friend.get_rag_context_detail()
            else:
                raise ValueError(f"未知的上下文条目：{key or '（空）'}")
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return

        self._send_json({"success": True, "key": key, "detail": detail})

    def _send_context_saved(
        self,
        key: str,
        detail: Dict[str, Any],
        friend: AIFriend,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "success": True,
            "key": key,
            "detail": detail,
            "context": friend.get_context_usage(),
        }
        if extra:
            payload.update(extra)
        self._send_json(payload)

    def _context_busy(self) -> bool:
        with _turn_lock:
            return _current_turn is not None and not _current_turn.done

    def _handle_context_conversation_save(self, data: Dict[str, Any]) -> None:
        if self._context_busy():
            self._send_json(
                {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                HTTPStatus.CONFLICT,
            )
            return

        updates = data.get("updates")
        deletes = data.get("deletes")
        if updates is None:
            updates = []
        if deletes is None:
            deletes = []
        if not isinstance(updates, list) or not isinstance(deletes, list):
            self._send_json(
                {"success": False, "error": "updates / deletes 必须是列表"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if not updates and not deletes:
            self._send_json(
                {"success": False, "error": "没有需要保存的修改"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        friend = get_friend()
        with _chat_lock:
            try:
                result = friend.update_conversation(updates, deletes)
            except (OSError, ValueError) as e:
                self._send_json(
                    {"success": False, "error": f"保存对话历史失败：{e}"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

        detail = friend.get_conversation_detail()
        self._send_context_saved(
            "conversation",
            detail,
            friend,
            extra={"result": result},
        )

    # ------------------------- 日历与定时任务 -------------------------
    def _handle_blackboard_save(self, data: Dict[str, Any]) -> None:
        friend = get_friend()
        content = data.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            self._send_json(
                {"success": False, "error": "content 必须是字符串"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            board = friend.blackboard.save(content, updated_by="user")
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存小黑板失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "blackboard": board,
            "backup": (
                str(friend.blackboard.last_backup_path)
                if friend.blackboard.last_backup_path
                else None
            ),
        })

    def _handle_calendar_events(self, parsed: Any) -> None:
        friend = get_friend()
        query = parse_qs(parsed.query)
        month_text = query.get("month", [""])[0].strip()
        start = query.get("start", [""])[0].strip() or None
        end = query.get("end", [""])[0].strip() or None
        keyword = query.get("query", [""])[0].strip() or None
        event_type = query.get("type", [""])[0].strip() or None
        limit_text = query.get("limit", [""])[0].strip()
        try:
            limit = int(limit_text) if limit_text else 200
            if month_text:
                year_text, month_part = month_text.split("-", 1)
                year_value = int(year_text)
                month_value = int(month_part)
                events = friend.calendar.events_for_month(
                    year_value,
                    month_value,
                    event_type=event_type,
                )
                memories = friend.memory.get_memory_records_for_month(
                    year_value,
                    month_value,
                )
            else:
                events = friend.calendar.list_events(
                    start=start,
                    end=end,
                    query=keyword,
                    limit=limit,
                    event_type=event_type,
                )
                memories = friend.memory.get_memory_records(start=start, end=end)
                if keyword:
                    needle = keyword.lower()
                    memories = [
                        item for item in memories
                        if needle in str(item.get("content") or "").lower()
                    ]
        except (OSError, ValueError, TypeError) as e:
            self._send_json(
                {"success": False, "error": f"读取日历失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "events": events,
            "memories": memories,
            "status": friend.calendar.status(),
        })

    def _handle_calendar_add(self, data: Dict[str, Any]) -> None:
        friend = get_friend()
        try:
            event = friend.calendar.add_event(
                title=data.get("title"),
                date=data.get("date"),
                time=data.get("time", ""),
                notes=data.get("notes", ""),
                remind_minutes=data.get("remind_minutes", 15),
                event_type=data.get("type"),
            )
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存日历事项失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "event": event,
            "status": friend.calendar.status(),
        })

    def _handle_calendar_update(self, data: Dict[str, Any]) -> None:
        event_id = str(data.get("id") or "").strip()
        if not event_id:
            self._send_json(
                {"success": False, "error": "缺少事项 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        fields = {
            key: data[key]
            for key in ("title", "date", "time", "notes", "remind_minutes")
            if key in data
        }
        if "type" in data:
            fields["event_type"] = data["type"]
        if not fields:
            self._send_json(
                {"success": False, "error": "没有需要修改的字段"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            event = friend.calendar.update_event(event_id, **fields)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"修改日历事项失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "event": event,
            "status": friend.calendar.status(),
        })

    def _handle_calendar_delete(self, data: Dict[str, Any]) -> None:
        event_id = str(data.get("id") or "").strip()
        if not event_id:
            self._send_json(
                {"success": False, "error": "缺少事项 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            result = friend.calendar.delete_event(event_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"删除日历事项失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "id": result.get("id", event_id),
            "status": friend.calendar.status(),
        })

    def _handle_calendar_memory_delete(self, data: Dict[str, Any]) -> None:
        """日历页删除记忆；模型通过 delete_memory 工具按 ID 删除同一条日历事项。"""
        memory_id = str(data.get("id") or "").strip()
        if not memory_id:
            self._send_json(
                {"success": False, "error": "缺少记忆 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            result = friend.memory.delete_memory(memory_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"删除记忆失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        logger.info("日历删除记忆 -> %s", memory_id)
        self._send_json({
            "success": True,
            "id": result.get("id", memory_id),
            "memory": result.get("memory"),
        })

    def _handle_calendar_ack(self, data: Dict[str, Any]) -> None:
        """用户确认「已经看到」日历提醒，之后不再提醒。"""
        event_id = str(data.get("id") or "").strip()
        if not event_id:
            self._send_json(
                {"success": False, "error": "缺少事项 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            event = friend.calendar.acknowledge_event(event_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"确认提醒失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        logger.info("日历提醒已确认 -> %s", event_id[:8])
        publish_event({"type": "calendar_ack", "event_id": event_id})
        self._send_json({
            "success": True,
            "event": event,
            "status": friend.calendar.status(),
        })

    def _task_payload(self, friend: AIFriend) -> Dict[str, Any]:
        return {
            "tasks": friend.scheduled_tasks.list_tasks(include_runs=False),
            "status": friend.scheduled_tasks.status(),
            "scheduler": get_scheduler(friend).status(),
        }

    def _handle_tasks_list(self) -> None:
        friend = get_friend()
        payload = self._task_payload(friend)
        payload["success"] = True
        self._send_json(payload)

    def _handle_task_detail(self, parsed: Any) -> None:
        query = parse_qs(parsed.query)
        task_id = query.get("id", [""])[0].strip()
        friend = get_friend()
        task = friend.scheduled_tasks.get_task(task_id, include_runs=True)
        if task is None:
            self._send_json(
                {"success": False, "error": f"找不到任务：{task_id or '（空）'}"},
                HTTPStatus.NOT_FOUND,
            )
            return
        self._send_json({
            "success": True,
            "task": task,
            "scheduler": get_scheduler(friend).status(),
        })

    def _handle_task_add(self, data: Dict[str, Any]) -> None:
        friend = get_friend()
        try:
            task = friend.scheduled_tasks.add_task(
                name=data.get("name"),
                prompt=data.get("prompt"),
                schedule=data.get("schedule"),
                time=data.get("time", ""),
                weekdays=data.get("weekdays") or [],
                date=data.get("date", ""),
                interval_minutes=data.get("interval_minutes", 0),
                notify_chat=bool(data.get("notify_chat", True)),
                enabled=bool(data.get("enabled", True)),
            )
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存定时任务失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        payload = self._task_payload(friend)
        payload.update({"success": True, "task": task})
        self._send_json(payload)

    def _handle_task_update(self, data: Dict[str, Any]) -> None:
        task_id = str(data.get("id") or "").strip()
        if not task_id:
            self._send_json(
                {"success": False, "error": "缺少任务 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        fields = {
            key: data[key]
            for key in (
                "name", "prompt", "schedule", "time", "weekdays",
                "date", "interval_minutes", "notify_chat", "enabled",
            )
            if key in data
        }
        if not fields:
            self._send_json(
                {"success": False, "error": "没有需要修改的字段"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        for key in ("notify_chat", "enabled"):
            if key in fields:
                fields[key] = bool(fields[key])
        friend = get_friend()
        try:
            task = friend.scheduled_tasks.update_task(task_id, **fields)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"修改定时任务失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        payload = self._task_payload(friend)
        payload.update({"success": True, "task": task})
        self._send_json(payload)

    def _handle_task_delete(self, data: Dict[str, Any]) -> None:
        task_id = str(data.get("id") or "").strip()
        if not task_id:
            self._send_json(
                {"success": False, "error": "缺少任务 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            friend.scheduled_tasks.delete_task(task_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"删除定时任务失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        payload = self._task_payload(friend)
        payload.update({"success": True, "id": task_id})
        self._send_json(payload)

    def _handle_task_run(self, data: Dict[str, Any]) -> None:
        task_id = str(data.get("id") or "").strip()
        if not task_id:
            self._send_json(
                {"success": False, "error": "缺少任务 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        if friend.llm_adapter is None:
            self._send_json(
                {
                    "success": False,
                    "error": "尚未配置 LLM 后端，无法执行定时任务",
                    "needs_setup": True,
                },
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        scheduler = get_scheduler(friend)
        try:
            started = scheduler.run_task_async(task_id)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if not started:
            self._send_json(
                {"success": False, "running": True, "error": "任务正在执行"},
                HTTPStatus.CONFLICT,
            )
            return
        self._send_json({
            "success": True,
            "started": True,
            "task_id": task_id,
            "scheduler": scheduler.status(),
        })

    # ------------------------- 朋友设定 -------------------------
    def _handle_friend_save(self, data: Dict[str, Any]) -> None:
        name = str(data.get("name") or "").strip()
        content = str(data.get("system_prompt") or data.get("content") or "").strip()

        if not content:
            self._send_json(
                {"success": False, "error": "系统提示词不能为空"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if len(content) > MAX_PROMPT_LENGTH:
            self._send_json(
                {"success": False, "error": f"系统提示词过长（最多 {MAX_PROMPT_LENGTH} 个字符）"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if len(name) > MAX_NAME_LENGTH:
            self._send_json(
                {"success": False, "error": f"朋友名称过长（最多 {MAX_NAME_LENGTH} 个字符）"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        user_name: Optional[str] = None
        if "user_name" in data:
            user_name = str(data.get("user_name") or "").strip()
            if len(user_name) > MAX_NAME_LENGTH:
                self._send_json(
                    {
                        "success": False,
                        "error": f"用户名称过长（最多 {MAX_NAME_LENGTH} 个字符）",
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return

        friend = get_friend()
        logger.info("保存朋友设定 -> name=%s prompt=%d chars", name, len(content))
        send_key: Optional[str] = None
        if "send_key" in data:
            send_key = str(data.get("send_key") or "").strip().lower()
            if send_key not in SEND_KEY_OPTIONS:
                self._send_json(
                    {"success": False, "error": "发送方式必须是 enter 或 ctrl+enter"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
        with _chat_lock:
            try:
                friend.update_profile(name, content, send_key, user_name)
            except (OSError, ValueError) as e:
                self._send_json(
                    {"success": False, "error": f"保存朋友资料失败：{e}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return

        self._send_json({"success": True, **friend.get_profile()})

    # ------------------------- 系统设定 -------------------------
    def _handle_system_settings(self, data: Dict[str, Any]) -> None:
        kwargs: Dict[str, Any] = {}
        for key in ("send_key", "dynamic_session_title"):
            if key in data:
                kwargs[key] = data.get(key)
        if not kwargs:
            self._send_json(
                {"success": False, "error": "没有需要保存的设置"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        friend = get_friend()
        logger.info("保存系统设定 -> %s", kwargs)
        with _chat_lock:
            try:
                settings = friend.update_system_settings(**kwargs)
            except (OSError, ValueError) as e:
                logger.warning("保存系统设定失败：%s", e)
                self._send_json(
                    {"success": False, "error": f"保存系统设定失败：{e}"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

        logger.info(
            "系统设定已保存 -> send_key=%s dynamic_session_title=%s",
            settings.get("send_key"),
            settings.get("dynamic_session_title"),
        )
        self._send_json({"success": True, **settings})

    # ------------------------- 记忆设置 -------------------------
    def _handle_memory_settings(self, data: Dict[str, Any]) -> None:
        kwargs: Dict[str, Any] = {}
        for key in ("blackboard_max_chars",):
            if key in data:
                kwargs[key] = data.get(key)
        if not kwargs:
            self._send_json(
                {"success": False, "error": "没有需要保存的设置"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        friend = get_friend()
        logger.info("保存记忆设置 -> %s", kwargs)
        with _chat_lock:
            try:
                settings = friend.update_memory_settings(**kwargs)
            except (OSError, ValueError) as e:
                logger.warning("保存记忆设置失败：%s", e)
                self._send_json(
                    {"success": False, "error": f"保存记忆设置失败：{e}"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

        logger.info(
            "记忆设置已保存 -> blackboard_max_chars=%s",
            settings.get("blackboard_max_chars"),
        )
        self._send_json({"success": True, **settings})

    # ------------------------- 请求处理 -------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_empty(HTTPStatus.NO_CONTENT)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path in ("/", "/index.html"):
                self._serve_template("chat.html")
            elif path.startswith("/api/attachments/"):
                self._handle_attachment_get(path.rsplit("/", 1)[-1])
            elif path.startswith("/api/uploads/"):
                self._handle_attachment_get(path.rsplit("/", 1)[-1])
            elif path == "/settings":
                self._serve_template("settings.html")
            elif path == "/planner":
                self._serve_template("planner.html")
            elif path == "/favicon.ico":
                self._send_empty(HTTPStatus.NO_CONTENT)
            elif path == "/api/health":
                friend = get_friend()
                model_info = friend.llm_adapter.get_model_info() if friend.llm_adapter else None
                self._send_json({
                    "status": "ok",
                    "friend_name": friend.friend_name,
                    "has_llm": friend.llm_adapter is not None,
                    "needs_setup": friend.llm_adapter is None,
                    "rag_enabled": friend.rag_enabled,
                    "rag_chunks": len(friend.rag.chunks),
                    "mcp": friend.mcp.public_state().get("summary", {}),
                    "memory": friend.get_memory_status(fetch_window=False),
                    "workspace": friend.get_workspace_status(),
                    "model": model_info,
                    "timestamp": datetime.now().isoformat(),
                })
            elif path == "/api/llm/config":
                friend = get_friend()
                current = friend.llm_adapter.get_model_info() if friend.llm_adapter else None
                self._send_json({
                    "success": True,
                    "config": get_settings().public(),
                    "current": current,
                })
            elif path == "/api/rag/status":
                self._send_json({
                    "success": True,
                    "status": self._rag_status_payload(),
                })
            elif path == "/api/mcp/config":
                self._send_json({
                    "success": True,
                    **get_friend().mcp.public_state(),
                })
            elif path == "/api/friend":
                friend = get_friend()
                self._send_json({"success": True, **friend.get_profile()})
            elif path == "/api/system/settings":
                friend = get_friend()
                self._send_json({
                    "success": True,
                    **friend.get_system_settings(),
                })
            elif path == "/api/memory/settings":
                friend = get_friend()
                self._send_json({"success": True, **friend.get_memory_settings()})
            elif path == "/api/context/usage":
                self._send_json({
                    "success": True,
                    "context": get_friend().get_context_usage(),
                })
            elif path == "/api/context/detail":
                query = parse_qs(parsed.query)
                self._handle_context_detail(query.get("key", [""])[0])
            elif path == "/api/calendar/events":
                self._handle_calendar_events(parsed)
            elif path == "/api/tasks":
                self._handle_tasks_list()
            elif path == "/api/tasks/detail":
                self._handle_task_detail(parsed)
            elif path == "/api/blackboard":
                self._send_json({
                    "success": True,
                    "blackboard": get_friend().blackboard.read(),
                })
            elif path == "/api/chat/status":
                self._handle_chat_status()
            elif path == "/api/chat/resume":
                self._handle_chat_resume()
            elif path == "/api/events":
                self._handle_events()
            elif path == "/api/history/sessions":
                self._handle_history_sessions_list(parsed)
            elif path.startswith("/api/history/sessions/"):
                self._handle_history_session_detail(
                    path[len("/api/history/sessions/"):],
                    parsed,
                )
            elif path == "/api/history":
                query = parse_qs(parsed.query)
                try:
                    limit = int(query.get("limit", ["50"])[0])
                except (TypeError, ValueError):
                    limit = 50
                limit = max(1, min(limit, 500))
                include_hidden = str(
                    query.get("include_hidden", [""])[0]
                ).strip().lower() in ("1", "true", "yes", "on")
                friend = get_friend()
                history = friend.memory.get_visible_history(
                    limit,
                    include_hidden=include_hidden,
                )
                for entry in history:
                    if (
                        entry.get("kind") == "calendar_reminder"
                        and entry.get("event_id")
                    ):
                        event = friend.calendar.get_event(entry["event_id"])
                        entry["ackable"] = bool(
                            event and not event.get("acknowledged_at")
                        )
                self._send_json({
                    "success": True,
                    "history": history,
                    "session": friend.get_current_session(),
                })
            else:
                self._send_json(
                    {"success": False, "error": f"未找到接口：{path}"},
                    HTTPStatus.NOT_FOUND,
                )
        except Exception as e:
            traceback.print_exc()
            try:
                self._send_json(
                    {"success": False, "error": f"服务器内部错误：{e}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            except (ConnectionError, OSError):
                # 响应可能是 SSE 或客户端已经断开，无法再写 JSON
                pass

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/api/attachments", "/api/attachments/upload"):
            self._handle_attachment_upload(parsed)
            return

        try:
            data = self._read_json()
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return

        if path == "/api/chat/new":
            self._handle_chat_new()
            return

        if path == "/api/history/sessions/delete":
            self._handle_history_session_delete(data)
            return

        if path == "/api/history/sessions/continue":
            self._handle_history_session_continue(data)
            return

        if path == "/api/chat/stream":
            self._handle_chat_stream(data)
            return

        if path == "/api/chat/retry":
            self._handle_chat_retry(data)
            return

        if path == "/api/chat/stop":
            self._handle_chat_stop()
            return

        if path == "/api/chat":
            message = str(data.get("message") or "").strip()
            if not message:
                self._send_json(
                    {"success": False, "error": "消息不能为空"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            if len(message) > MAX_MESSAGE_LENGTH:
                self._send_json(
                    {"success": False, "error": f"消息过长（最多 {MAX_MESSAGE_LENGTH} 个字符）"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

            friend = get_friend()
            if friend.llm_adapter is None:
                self._send_json(
                    {
                        "success": False,
                        "error": "尚未配置 LLM 后端，请先在设置页配置",
                        "needs_setup": True,
                    },
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return

            with _turn_lock:
                busy = _current_turn is not None and not _current_turn.done
            if busy:
                self._send_json(
                    {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                    HTTPStatus.CONFLICT,
                )
                return

            try:
                with _chat_lock:
                    result = friend.handle_message(message)
            except RuntimeError as e:
                print(f"生成回复失败：{e}")
                self._send_json(
                    {"success": False, "error": str(e)},
                    HTTPStatus.BAD_GATEWAY,
                )
                return
            except Exception as e:
                traceback.print_exc()
                self._send_json(
                    {"success": False, "error": f"生成回复失败：{e}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return

            self._send_json({"success": True, **result})
            return

        if path == "/api/friend":
            self._handle_friend_save(data)
            return

        if path == "/api/system/settings":
            self._handle_system_settings(data)
            return

        if path == "/api/memory/settings":
            self._handle_memory_settings(data)
            return

        if path == "/api/context/conversation":
            self._handle_context_conversation_save(data)
            return

        if path == "/api/calendar/events":
            self._handle_calendar_add(data)
            return

        if path == "/api/calendar/events/update":
            self._handle_calendar_update(data)
            return

        if path == "/api/calendar/events/delete":
            self._handle_calendar_delete(data)
            return

        if path == "/api/calendar/memories/delete":
            self._handle_calendar_memory_delete(data)
            return

        if path == "/api/calendar/reminder/ack":
            self._handle_calendar_ack(data)
            return

        if path == "/api/tasks":
            self._handle_task_add(data)
            return

        if path == "/api/tasks/update":
            self._handle_task_update(data)
            return

        if path == "/api/tasks/delete":
            self._handle_task_delete(data)
            return

        if path == "/api/tasks/run":
            self._handle_task_run(data)
            return

        if path == "/api/blackboard":
            self._handle_blackboard_save(data)
            return

        if path == "/api/llm/models":
            self._handle_llm_models(data)
            return

        if path == "/api/llm/config":
            self._handle_llm_config(data)
            return

        if path == "/api/llm/clear":
            self._handle_llm_clear()
            return

        if path == "/api/rag/config":
            self._handle_rag_config(data)
            return

        if path == "/api/rag/rebuild":
            self._handle_rag_rebuild()
            return

        if path == "/api/rag/add":
            self._handle_rag_add(data)
            return

        if path == "/api/rag/search":
            self._handle_rag_search(data)
            return

        if path == "/api/mcp/servers":
            self._handle_mcp_save(data)
            return

        if path == "/api/mcp/servers/delete":
            self._handle_mcp_delete(data)
            return

        if path == "/api/mcp/reconnect":
            self._handle_mcp_reconnect(data)
            return

        self._send_json(
            {"success": False, "error": f"未找到接口：{path}"},
            HTTPStatus.NOT_FOUND,
        )

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("HTTP %s", format % args)


def run_server(
    host: str = "127.0.0.1",
    port: int = 5000,
    open_browser: bool = False,
    llm_options: Optional[Dict[str, Any]] = None,
) -> None:
    """运行 Web 服务器"""
    configure_logging()
    settings = get_settings()
    if llm_options is None:
        llm_options = settings.to_llm_options()
    friend = get_friend(llm_options)
    scheduler = get_scheduler(friend)
    scheduler.start()

    display_host = "localhost" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{display_host}:{port}"

    print("=" * 56)
    print("  AI 朋友 Web 服务")
    print("=" * 56)
    print(f"  聊天地址  : {url}")
    print(f"  设置页面  : {url}/settings")
    print(f"  日历页面  : {url}/planner")
    print(f"  定时任务  : 调度器已启动（每 {scheduler.check_interval:.0f} 秒检查）")
    window = friend.get_cached_context_window()
    print(f"  朋友名称  : {friend.friend_name}")
    print(f"  上下文窗口: {window if window else '首次请求时从后端获取'}")
    print(f"  分叉      : 只有主线可以触发支线")
    print(f"  工作空间  : {friend.workspace.root}")
    print(f"  记忆日历  : {friend.calendar.storage_dir}")
    print(f"  朋友资料  : {friend.profile.profile_path}")
    print(f"  LLM 配置  : {settings.config_path}")
    if friend.llm_adapter:
        info = friend.llm_adapter.get_model_info()
        print(f"  模型适配器: {info.get('type')}（{info.get('model_path')}）")
    else:
        print("  模型适配器: 未配置")
        print("  提示      : 请打开设置页面配置 LLM 后端")
    if friend.rag_enabled:
        print(f"  RAG       : 启用（{friend.embedding_model}，{len(friend.rag.chunks)} 个片段）")
    else:
        print("  RAG       : 关闭")
    print("=" * 56)
    print("按 Ctrl+C 停止服务\n")
    sys.stdout.flush()
    logger.info(
        "Web 服务启动 -> url=%s friend=%s workspace=%s",
        url,
        friend.friend_name,
        friend.workspace.root,
    )
    try:
        httpd = ThreadingHTTPServer((host, port), ChatHTTPRequestHandler)
    except OSError as e:
        scheduler.stop()
        friend.close()
        print(f"无法在 {host}:{port} 启动服务：{e}")
        print("请检查端口是否被占用，或使用 --port 指定其他端口。")
        raise SystemExit(1)

    httpd.daemon_threads = True

    if open_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n收到停止信号，正在关闭服务...")
    finally:
        scheduler.stop()
        friend.close()
        httpd.server_close()
        print("服务器已停止")


# 兼容旧调用名
serve = run_server


if __name__ == "__main__":
    run_server()
