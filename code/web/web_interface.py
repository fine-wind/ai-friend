"""
Web 交互界面 - 提供网页聊天、SSE 流式对话与设置页面

只使用 Python 标准库实现，无需安装 Flask 等第三方依赖。
接口：
    GET  /                     聊天页面
    GET  /login                登录页面（配置了登录环境变量时）
    GET  /settings             设置页面
    GET  /planner              日历、定时任务与看板页面
    GET  /knowledge            知识库查看、编辑与回收站页面
    GET  /api/auth/session     当前登录状态
    POST /api/auth/login       登录（用户名、密码）
    POST /api/auth/logout      退出登录并注销服务端会话
    GET  /api/health           健康检查
    GET  /api/history          对话历史（?limit=50；?include_hidden=1 时包含后台事件）
    GET  /api/history/sessions 历史会话（归档）列表（读取 SQLite，不含已逻辑删除）
    GET  /api/history/sessions/<id> 某个会话的完整消息（只读）
    GET  /api/distill/<time>   一次对话压缩的摘要、原消息与来源记录
    GET  /api/chat/status      当前是否有回复在进行
    GET  /api/chat/queue       查看后端待发送队列
    POST /api/chat/queue/discard  丢弃一条或全部待发送消息
    POST /api/chat/queue/hold     设置/取消一条消息的编辑保留（暂停排空）
    POST /api/chat/queue/send   一次性发送整个待发送队列（合并为一轮，SSE 返回回复；interrupt=true 时先取队列再取消当前轮次）
    POST /api/chat/queue/update 原位更新一条待发送消息 {"queue_id": "...", "message": "...", "attachments": [...]}
    GET  /api/chat/resume      续接正在进行的 SSE 回复（刷新页面后使用）
    GET  /api/events           全局事件推送（分叉完成、日历提醒、自动轮次）
    GET  /api/friend           当前朋友的名称与系统提示词
    GET  /api/memory/settings  记忆设置（看板内容长度）与状态
    GET  /api/context/usage    当前主线上下文占用估算
    GET  /api/context/detail   某个上下文条目的详情（?key=system|tools|memory|conversation|rag）
    GET  /api/calendar/events  日历事项与当月记忆（?month=YYYY-MM 或 ?start=&end=&query=）
    GET  /api/tasks            定时任务列表与调度器状态
    GET  /api/tasks/detail     单个定时任务及运行历史（?id=）
    GET  /api/branch/tasks     后台分叉任务列表（?limit=；结果截断预览）
    GET  /api/branch/tasks/detail  单个后台任务详情（?id=；含完整结果）
    POST /api/branch/tasks/stop   停止运行中的后台任务 {"task_id"}
    GET  /api/blackboard       读取 planner 页面上的看板
    GET  /api/llm/config       当前 LLM 配置（不含密钥）
    GET  /api/rag/config       当前独立的 Embedding 配置（不含密钥）
    GET  /api/rag/status       RAG 索引状态
    GET  /api/rag/documents    知识文档列表（?q=&status=active|deleted|all）
    GET  /api/rag/document     单篇知识文档（?id=&include_deleted=1）
    POST /api/chat             非流式聊天（兼容接口，始终主会话）
    POST /api/chat/stream      SSE 流式聊天 {"message": "..."}（始终主会话）；
                               回复进行中默认进入后端待发送队列并返回 {"queued": true}，
                               带 "interrupt": true 时停止旧回复立即插话
    POST /api/chat/new         主动开启新会话（等价于发送 /new）：归档旧主会话、重置空白主会话
    POST /api/chat/compact     手动压缩当前会话（等价于发送 /compact）：摘要较早消息、原对话归档到历史
    POST /api/friend           保存朋友名称与系统提示词 {"name","system_prompt"}
    POST /api/memory/settings  保存记忆设置（看板内容长度）
    POST /api/context/conversation  修改 / 删除主线消息 {"updates","deletes"}
    POST /api/calendar/events  新建日历事项
    POST /api/calendar/events/update  修改日历事项
    POST /api/calendar/events/delete  逻辑删除日历事项
    POST /api/calendar/events/purge   彻底删除一条已逻辑删除的日历事项
    POST /api/calendar/memories/delete  删除日历中的一条记忆（记忆只能在这里删除）
    POST /api/calendar/reminder/ack   用户确认已看到提醒 {"id"}
    POST /api/tasks            新建定时任务
    POST /api/tasks/update     修改定时任务
    POST /api/tasks/delete     逻辑删除定时任务
    POST /api/tasks/purge      彻底删除一条已逻辑删除的定时任务
    POST /api/tasks/run        立即执行定时任务
    POST /api/blackboard       看板操作 {"action":"add|update|delete|clear","item_id","content"}；
                               兼容旧接口：只传 {"content": "..."} 时覆盖整个看板
    POST /api/llm/models       获取模型列表 {"backend","base_url","api_key"}
    POST /api/llm/config       保存并应用 LLM 配置
    POST /api/llm/clear        清除 LLM 配置
    POST /api/rag/config       保存 Embedding / RAG 配置
    POST /api/rag/rebuild      重建知识库索引
    POST /api/rag/add          添加知识文档
    POST /api/rag/update       修改知识标题或完整正文
    POST /api/rag/delete       逻辑删除知识文档（保留原文件）
    POST /api/rag/restore      恢复被逻辑删除的知识文档
    POST /api/rag/search       手动检索知识库
"""

from __future__ import annotations

import base64
import json
import os
import queue
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from code.core.ai_friend import AIFriend  # noqa: E402
from code.core.attachments import (  # noqa: E402
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
)
from code.core.auth import (  # noqa: E402
    AuthConfigError,
    AuthManager,
    SESSION_COOKIE_NAME,  # 兼容旧导入；实际 Cookie 名用 auth.cookie_name
)
from code.core.cancellation import CancelToken  # noqa: E402
from code.core.friend_profile import SEND_KEY_OPTIONS  # noqa: E402
from code.core.llm_settings import (  # noqa: E402
    DEFAULT_GENERATE_TIMEOUT,
    LLMSettingsStore,
    THINKING_LEVELS,
    coerce_bool,
    normalize_generate_timeout,
    normalize_thinking_level,
    validate_generate_timeout,
)
from code.core.logging_utils import (  # noqa: E402
    configure_logging,
    elapsed_ms,
    get_logger,
    preview,
)
from code.core.rag_settings import RAGSettingsStore  # noqa: E402
from code.core.scheduler import TaskScheduler  # noqa: E402
from code.models.llm_adapter import (  # noqa: E402
    DEFAULT_LMSTUDIO_URL,
    DEFAULT_OLLAMA_URL,
    list_models,
    load_env_file,
)

logger = get_logger("web")

TEMPLATE_DIR = PROJECT_ROOT / "code" / "templates"
STATIC_DIR = PROJECT_ROOT / "code" / "web" / "static"
SITE_NAV_MARKER = "<!-- @site-nav -->"
SITE_NAV_TEMPLATE = TEMPLATE_DIR / "_site_nav.html"
SITE_NAV_ACTIVE = {
    "chat.html": "chat",
    "planner.html": "planner",
    "tasks.html": "tasks",
    "knowledge.html": "knowledge",
    "settings.html": "settings",
}
MAX_BODY_BYTES = 1024 * 1024       # 1 MB
MAX_UPLOAD_BODY_BYTES = MAX_ATTACHMENT_BYTES + 64 * 1024
MAX_LOGIN_BODY_BYTES = 16 * 1024
MAX_MESSAGE_LENGTH = 4000
# 后端待发送队列上限
MAX_QUEUED_MESSAGES = 20
MAX_PROMPT_LENGTH = 20000
MAX_NAME_LENGTH = 80
BACKEND_DEFAULTS = {
    "ollama": DEFAULT_OLLAMA_URL,
    "lmstudio": DEFAULT_LMSTUDIO_URL,
    "openai": "",
}

_friend: Optional[AIFriend] = None
_friend_lock = threading.Lock()
_chat_lock = threading.Lock()  # 主会话写入 / 设置 / 归档的串行锁
_settings: Optional[LLMSettingsStore] = None
_rag_settings: Optional[RAGSettingsStore] = None
_turn_lock = threading.Lock()
_current_turn: Optional["ChatTurn"] = None
MAIN_SESSION_ID = "main"
_scheduler: Optional[TaskScheduler] = None
_scheduler_lock = threading.Lock()
# 未给 HTTPServer 注入 auth_manager 时保持原行为（不启用登录）。
_AUTH_DISABLED = AuthManager(None)
# 已下线的独立 PWA 入口（旧的主屏幕图标可能仍指向这些地址）。
_LEGACY_PWA_ENTRY_PATHS = frozenset({
    "/app", "/app/", "/app/index.html",
    "/pwa", "/pwa/", "/pwa/index.html",
})


def _safe_next_url(value: Optional[str]) -> str:
    """只允许登录后跳回本站路径，防止开放重定向。"""
    if not value or not isinstance(value, str):
        return "/"
    if any(ord(ch) < 32 for ch in value):
        return "/"
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    decoded_path = unquote(parsed.path)
    if decoded_path.startswith("//") or "\\" in decoded_path:
        return "/"
    if any(ord(ch) < 32 for ch in decoded_path):
        return "/"
    if decoded_path in ("/login", "/api/auth/login", "/api/auth/logout"):
        return "/"
    return value


class ChatTurn:
    """一次正在进行的对话轮次；事件缓存起来，供 SSE 重放/续接"""

    def __init__(self, turn_id: str, session_id: str = MAIN_SESSION_ID) -> None:
        self.id = turn_id
        self.session_id = session_id
        self.events: list[Dict[str, Any]] = []
        self.done = False
        self.condition = threading.Condition()
        self.cancel_token = CancelToken()
        self.user_message_id: Optional[str] = None
        self.cancelled = False
        self.failed = False

    def cancel(self) -> None:
        self.cancel_token.cancel()


class ChatSession:
    """一个可独立对话的会话运行时。

    主会话沿用历史全局变量兼容旧接口；额外会话各自持有独立的 AIFriend
    （不同 main 记录文件）和轮次，因此可以同时生成回复。
    """

    def __init__(
        self,
        session_id: str,
        friend: Optional[AIFriend],
        chat_lock: Optional[threading.Lock] = None,
        primary: bool = False,
    ) -> None:
        self.id = session_id
        self._friend = friend
        self.primary = primary
        self.chat_lock = chat_lock or threading.Lock()
        self.turn_lock = _turn_lock if primary else threading.Lock()
        self.turn: Optional[ChatTurn] = None
        # 后端待发送队列：回复进行中收到的消息在这里排队，
        # 页面关闭 / 刷新都不会丢失；当前轮次结束后自动依次发送。
        self.pending_lock = threading.Lock()
        self.pending: list[Dict[str, Any]] = []

    @property
    def friend(self) -> AIFriend:
        if self.primary:
            return get_friend()
        assert self._friend is not None
        return self._friend

    def current_turn(self) -> Optional[ChatTurn]:
        with self.turn_lock:
            return _current_turn if self.primary else self.turn

    def is_active(self) -> bool:
        turn = self.current_turn()
        return turn is not None and not turn.done


_primary_session = ChatSession(
    MAIN_SESSION_ID,
    None,
    chat_lock=_chat_lock,
    primary=True,
)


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
    session_id: str = MAIN_SESSION_ID,
) -> None:
    """为后台事件 / 工具结果开一轮自动主线：等本会话当前轮次结束后再开始。

    ``message`` 为空表示续接：后台事件或工具结果已经在主线历史里，不需要
    再伪造一条 user 消息；保留非空参数仅兼容旧调用和测试。
    """
    text = str(message or "").strip()
    continuation = not text
    deadline = time.monotonic() + AUTO_TURN_MAX_WAIT
    while time.monotonic() < deadline:
        runtime = _get_session_runtime(session_id)
        if runtime is None:
            logger.warning("自动轮次对应的会话已不存在：%s", session_id)
            return
        current = runtime.current_turn()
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
            session_id=runtime.id,
        )
        if turn is not None:
            logger.info(
                "自动轮次已启动 -> session=%s turn=%s continuation=%s",
                runtime.id,
                turn.id,
                continuation,
            )
            publish_event({
                "type": "turn_started",
                "turn_id": turn.id,
                "session_id": runtime.id,
                "auto": True,
            })
            return
        # 被用户刚发出的消息抢先了，稍等再试
        time.sleep(0.3)

    logger.warning("等待当前轮次超时，跳过自动轮次；结果已留在主线历史里")


def _auto_compact_check(friend: AIFriend) -> None:
    """一轮对话结束后检查上下文占用是否达到自动压缩阈值。"""
    try:
        friend.maybe_auto_compact()
    except Exception:
        logger.exception("自动压缩检查失败")


def bind_background_hooks(
    friend: AIFriend,
    session_id: str = MAIN_SESSION_ID,
) -> AIFriend:
    """把事件推送与自动轮次入口接到朋友实例上。"""
    sid = _normalize_session_id(session_id)

    def _publish_for_session(event: Dict[str, Any]) -> None:
        payload = dict(event)
        payload.setdefault("session_id", sid)
        publish_event(payload)

    friend.event_sink = _publish_for_session
    friend.turn_trigger = lambda text, trigger_id=None: _auto_turn(
        friend, text, trigger_id, session_id=sid
    )

    def _enqueue_branch_result(content: str, task_id: str) -> None:
        """分叉完成通知：不写后台消息，放进待发送队列由主线按序消费。

        主线忙时排队，等当前轮次结束后自动排空；主线空闲时立即开一轮。
        """
        runtime = _get_session_runtime(sid)
        if runtime is None:
            logger.warning("找不到会话运行时，丢弃分叉完成通知：task=%s", task_id)
            return
        with runtime.pending_lock:
            if len(runtime.pending) >= MAX_QUEUED_MESSAGES:
                logger.warning(
                    "待发送队列已满（%d 条），丢弃分叉完成通知：task=%s",
                    len(runtime.pending), task_id,
                )
                return
        enqueue_pending_message(runtime, content)
        logger.info("分叉完成通知已入队 -> session=%s task=%s", sid, task_id)
        if not _current_turn_is_active(sid):
            drain_pending_queue(runtime)

    friend.branch_result_enqueue = _enqueue_branch_result
    return friend


def _run_turn(
    friend: AIFriend,
    message: str,
    turn: ChatTurn,
    chat_lock: threading.Lock,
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
        with chat_lock:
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
                current.setdefault("session_id", turn.session_id)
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
                "session_id": turn.session_id,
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
        # 本轮结束（正常 / 取消 / 出错）后，自动发送后端队列里的下一条消息
        try:
            runtime = _get_session_runtime(turn.session_id)
            if runtime is not None:
                drain_pending_queue(runtime)
        except Exception:
            traceback.print_exc()
        # 用户轮次结束后检查上下文占用，超过阈值就在独立线程里自动压缩
        if not background_turn:
            try:
                threading.Thread(
                    target=_auto_compact_check,
                    args=(friend,),
                    name="auto-compact-check",
                    daemon=True,
                ).start()
            except Exception:
                logger.exception("启动自动压缩检查失败")


def start_chat_turn(
    friend: AIFriend,
    message: str,
    record_user: bool = True,
    continuation: bool = False,
    background_turn: bool = False,
    trigger_id: Optional[str] = None,
    attachments: Optional[list[Dict[str, Any]]] = None,
    user_message_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[ChatTurn]:
    """在指定会话启动一轮对话；同一会话已有回复在进行时返回 None

    ``record_user=False`` 用于后台事件 / 工具结果触发的自动轮次；
    ``continuation=True`` 表示不追加任何 user 消息，直接让主线续接历史里的
    后台事件或工具结果。
    """
    global _current_turn
    runtime = _get_session_runtime(session_id)
    if runtime is None:
        raise KeyError(_normalize_session_id(session_id))
    with runtime.turn_lock:
        current = _current_turn if runtime.primary else runtime.turn
        if current is not None and not current.done:
            return None
        turn = ChatTurn(uuid.uuid4().hex, runtime.id)
        turn.user_message_id = user_message_id
        if runtime.primary:
            _current_turn = turn
        else:
            runtime.turn = turn
        logger.info(
            "创建对话轮次 -> session=%s turn=%s chars=%d",
            runtime.id,
            turn.id,
            len(message),
        )

    # 先把用户消息同步落盘，保证刷新后一定能在历史里看到
    if record_user and not continuation:
        try:
            with runtime.chat_lock:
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
                runtime.chat_lock,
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
                "session_id": runtime.id,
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


def _current_turn_is_active(session_id: Optional[str] = None) -> bool:
    runtime = _get_session_runtime(session_id)
    return bool(runtime and runtime.is_active())


def enqueue_pending_message(
    runtime: "ChatSession",
    message: str,
    attachments: Optional[list[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """把一条消息放进会话的后端待发送队列。"""
    item = {
        "id": uuid.uuid4().hex,
        "message": message,
        "attachments": list(attachments or []),
        "created_at": datetime.now().isoformat(),
        "held": False,
    }
    with runtime.pending_lock:
        runtime.pending.append(item)
    return item


def pop_pending_message(runtime: "ChatSession") -> Optional[Dict[str, Any]]:
    with runtime.pending_lock:
        if runtime.pending:
            return runtime.pending.pop(0)
    return None


def set_pending_message_hold(
    runtime: "ChatSession",
    queue_id: str,
    held: bool,
) -> list[Dict[str, Any]]:
    """设置/取消某条待发送消息的「编辑保留」标记，返回剩余队列。

    被保留（held）的队首消息会暂停自动排空：前端正在编辑它时，
    后端不会把它按原文自动发出去；标记存在服务端，页面关闭也不丢。
    """
    with runtime.pending_lock:
        for item in runtime.pending:
            if item.get("id") == queue_id:
                item["held"] = bool(held)
                break
        return [dict(item) for item in runtime.pending]


def discard_pending_message(
    runtime: "ChatSession",
    queue_id: Optional[str] = None,
) -> list[Dict[str, Any]]:
    """丢弃一条（指定 id）或全部待发送消息，返回剩余队列。"""
    with runtime.pending_lock:
        if queue_id:
            runtime.pending = [
                item for item in runtime.pending if item.get("id") != queue_id
            ]
        else:
            runtime.pending = []
        return [dict(item) for item in runtime.pending]


def pending_queue_payload(runtime: "ChatSession") -> list[Dict[str, Any]]:
    with runtime.pending_lock:
        return [
            {
                "id": item.get("id"),
                "message": item.get("message"),
                "attachments": item.get("attachments") or [],
                "created_at": item.get("created_at"),
                "held": bool(item.get("held")),
            }
            for item in runtime.pending
        ]


def merge_pending_messages(items: list) -> tuple:
    """把一组待发送消息合并成一条消息与附件列表。"""
    parts = [str(item.get("message") or "").strip() for item in items]
    message = "\n".join(part for part in parts if part)
    attachments = []
    for item in items:
        attachments.extend(item.get("attachments") or [])
    return message, attachments


def update_pending_message(
    runtime: "ChatSession",
    queue_id: str,
    message: str,
    attachments: Optional[list[Dict[str, Any]]] = None,
) -> list[Dict[str, Any]]:
    """原位更新一条待发送消息的内容（保持队列位置），并解除编辑保留。"""
    with runtime.pending_lock:
        for item in runtime.pending:
            if item.get("id") == queue_id:
                item["message"] = message
                item["attachments"] = list(attachments or [])
                item["held"] = False
                break
        return [dict(item) for item in runtime.pending]


def drain_pending_queue(runtime: "ChatSession") -> None:
    """当前轮次结束后调用：队列里还有消息就自动开启下一轮。

    队列里任意一条消息处于「编辑保留」（held）状态时暂停排空，
    等前端保存/取消编辑后再继续，避免编辑中的消息被按原文抢先发出。
    队列全部就绪时，把所有消息合并成一轮一次性发出。
    """
    try:
        friend = runtime.friend
    except Exception:
        return
    if friend is None or friend.llm_adapter is None:
        return
    with runtime.pending_lock:
        if any(item.get("held") for item in runtime.pending):
            return
        items = list(runtime.pending)
        if not items:
            return
        runtime.pending = []
    message, attachments = merge_pending_messages(items)
    turn = start_chat_turn(
        friend,
        message,
        attachments=attachments or None,
        session_id=runtime.id,
    )
    if turn is None:
        # 被其它轮次抢占了，放回队首稍后再试
        with runtime.pending_lock:
            runtime.pending = items + runtime.pending
        return
    publish_event({
        "type": "turn_started",
        "turn_id": turn.id,
        "session_id": runtime.id,
        "queued": True,
    })


def cancel_current_turn(
    wait_timeout: float = 5.0,
    session_id: Optional[str] = None,
) -> Optional[ChatTurn]:
    """请求取消指定会话的当前轮次，并等待它释放本会话的对话锁。"""
    runtime = _get_session_runtime(session_id)
    if runtime is None:
        return None
    turn = runtime.current_turn()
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


def get_rag_settings() -> RAGSettingsStore:
    """获取独立的 Embedding / 知识库配置存储实例。"""
    global _rag_settings
    if _rag_settings is None:
        # 与 LLM 配置同目录的 rag.json；测试替换 LLM 配置路径时也会自动隔离。
        rag_path = Path(get_settings().config_path).with_name("rag.json")
        _rag_settings = RAGSettingsStore(str(rag_path))
    return _rag_settings


def get_friend(
    llm_options: Optional[Dict[str, Any]] = None,
) -> AIFriend:
    """获取或创建 AI 朋友实例（线程安全）"""
    global _friend
    with _friend_lock:
        if _friend is None:
            options = dict(llm_options or {})
            for key, value in get_rag_settings().to_rag_options().items():
                options.setdefault(key, value)
            _friend = bind_background_hooks(AIFriend(**options))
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


def _normalize_session_id(session_id: Optional[str]) -> str:
    """会话 id 规范化：空值表示主会话；其它 id 不再有对应会话。"""
    text = str(session_id or "").strip()
    if not text or text in ("main", "default", "current"):
        return MAIN_SESSION_ID
    return text


def _get_session_runtime(session_id: Optional[str] = None) -> Optional[ChatSession]:
    """只有一个主会话：其它会话 id 都不存在（旧的并行会话已转为历史归档）。"""
    if _normalize_session_id(session_id) != MAIN_SESSION_ID:
        return None
    return _primary_session


class ChatHTTPRequestHandler(BaseHTTPRequestHandler):
    """处理聊天页面的 HTTP 请求"""

    server_version = "AIFriend/1.1"
    sys_version = ""

    # ------------------------- 登录认证辅助 -------------------------
    def _auth_manager(self) -> AuthManager:
        manager = getattr(self.server, "auth_manager", None)
        return manager if isinstance(manager, AuthManager) else _AUTH_DISABLED

    def _session_token(self) -> Optional[str]:
        header_values = self.headers.get_all("Cookie") or []
        if not header_values:
            return None
        jar = SimpleCookie()
        try:
            jar.load("; ".join(header_values))
        except CookieError:
            return None
        # 每个服务实例使用自己的 Cookie 名：同一主机不同端口的实例
        # 共享浏览器 Cookie，但不会读完/覆盖对方的登录态。
        morsel = jar.get(self._auth_manager().cookie_name)
        if morsel is None or not morsel.value:
            return None
        return morsel.value

    def _is_authenticated(self) -> bool:
        auth = self._auth_manager()
        if not auth.enabled:
            return True
        return auth.authenticated_username(self._session_token()) is not None

    def _cookie_should_be_secure(self, auth: AuthManager) -> bool:
        if auth.force_secure_cookie:
            return True
        proto = str(self.headers.get("X-Forwarded-Proto") or "")
        return proto.split(",", 1)[0].strip().lower() == "https"

    def _build_session_cookie(
        self,
        auth: AuthManager,
        token: str = "",
        *,
        expire: bool = False,
    ) -> str:
        # Max-Age=0 用于退出登录时立即让浏览器删除 Cookie。
        parts = [
            f"{auth.cookie_name}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={'0' if expire else int(auth.session_ttl)}",
        ]
        if self._cookie_should_be_secure(auth):
            parts.append("Secure")
        return "; ".join(parts)

    def _redirect(self, location: str, status: int = HTTPStatus.FOUND) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _send_unauthorized(self) -> None:
        self._send_json(
            {
                "success": False,
                "error": "未登录或登录已过期",
                "login_url": "/login",
            },
            HTTPStatus.UNAUTHORIZED,
        )

    @staticmethod
    def _is_public_get(path: str) -> bool:
        return path in (
            "/login",
            "/api/auth/session",
            "/auth.js",
            "/site-nav.css",
            "/favicon.ico",
        )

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

    def _send_json(
        self,
        payload: Any,
        status: int = 200,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            body,
            "application/json; charset=utf-8",
            status,
            extra_headers=extra_headers,
        )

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

    def _drain_request_body(self, max_bytes: int) -> bool:
        """丢弃本次请求体，避免提前关闭连接时客户端收到 RST 而读不到响应。

        只读取不超过 max_bytes 的 Content-Length 请求体；超过上限时直接关闭连接。
        """
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            return False
        if length <= 0:
            return True
        if length > max_bytes:
            self.close_connection = True
            return False
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                self.close_connection = True
                return False
            remaining -= len(chunk)
        return True

    def _serve_template(self, filename: str) -> None:
        template_path = TEMPLATE_DIR / filename
        try:
            template = template_path.read_text(encoding="utf-8")
            if SITE_NAV_MARKER in template:
                nav = SITE_NAV_TEMPLATE.read_text(encoding="utf-8").strip()
                active = SITE_NAV_ACTIVE.get(filename, "")
                if active:
                    marker = f'data-site-nav="{active}"'
                    nav = nav.replace(
                        marker,
                        f'{marker} aria-current="page"',
                        1,
                    )
                template = template.replace(SITE_NAV_MARKER, nav)
            body = template.encode("utf-8")
        except OSError as e:
            self._send_bytes(
                f"无法读取页面模板 {template_path}：{e}".encode("utf-8"),
                "text/plain; charset=utf-8",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_bytes(body, "text/html; charset=utf-8")

    def _serve_static(self, filename: str, content_type: str) -> None:
        try:
            body = (STATIC_DIR / filename).read_bytes()
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"无法读取静态资源 {filename}：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_bytes(body, content_type)

    def _serve_auth_script(self) -> None:
        self._serve_static("auth.js", "application/javascript; charset=utf-8")

    def _serve_site_nav_style(self) -> None:
        self._serve_static("site-nav.css", "text/css; charset=utf-8")

    # ------------------------- 登录认证 -------------------------
    def _handle_auth_login(self) -> None:
        auth = self._auth_manager()
        if not auth.enabled:
            self._send_json(
                {"success": False, "error": "当前服务未启用登录认证"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            data = self._read_json(max_bytes=MAX_LOGIN_BODY_BYTES)
        except ValueError as e:
            self._send_json(
                {"success": False, "error": str(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return

        username = str(data.get("username") or "").strip()
        password = data.get("password")
        if not username or not isinstance(password, str) or not password:
            self._send_json(
                {"success": False, "error": "请输入用户名和密码"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        client_key = str(self.client_address[0]) if self.client_address else "_"
        result = auth.login(username, password, client_key)
        if result.success and result.token:
            logger.info("用户登录成功：username=%s client=%s", auth.username, client_key)
            self._send_json(
                {
                    "success": True,
                    "authenticated": True,
                    "auth_enabled": True,
                    "username": auth.username,
                },
                extra_headers={
                    "Set-Cookie": self._build_session_cookie(auth, result.token),
                },
            )
            return
        if result.retry_after:
            logger.warning("登录尝试过于频繁：client=%s retry_after=%s", client_key, result.retry_after)
            self._send_json(
                {
                    "success": False,
                    "error": f"尝试次数过多，请 {result.retry_after} 秒后再试",
                    "retry_after": result.retry_after,
                },
                HTTPStatus.TOO_MANY_REQUESTS,
                extra_headers={"Retry-After": str(result.retry_after)},
            )
            return
        logger.warning("登录失败：client=%s", client_key)
        self._send_json(
            {"success": False, "error": "用户名或密码错误"},
            HTTPStatus.UNAUTHORIZED,
        )

    def _handle_auth_logout(self) -> None:
        self._drain_request_body(MAX_BODY_BYTES)
        auth = self._auth_manager()
        token = self._session_token()
        if auth.enabled:
            auth.revoke_session(token)
        payload = {
            "success": True,
            "authenticated": not auth.enabled,
            "auth_enabled": auth.enabled,
        }
        extra_headers: Optional[Dict[str, str]] = None
        if auth.enabled:
            extra_headers = {
                "Set-Cookie": self._build_session_cookie(auth, expire=True),
            }
            logger.info("用户退出登录：client=%s", self.client_address[0] if self.client_address else "_")
        self._send_json(payload, extra_headers=extra_headers)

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

        if "generate_timeout" in data:
            try:
                generate_timeout = validate_generate_timeout(
                    data.get("generate_timeout")
                )
            except ValueError as e:
                self._send_json(
                    {"success": False, "error": str(e)},
                    HTTPStatus.BAD_REQUEST,
                )
                return
        else:
            generate_timeout = normalize_generate_timeout(
                stored.get("generate_timeout", DEFAULT_GENERATE_TIMEOUT)
            )

        friend = get_friend()
        logger.info(
            "保存 LLM 配置 -> backend=%s model=%s base_url=%s thinking=%s/%s timeout=%s秒",
            backend,
            model or "auto",
            base_url,
            "on" if thinking_enabled else "off",
            thinking_level,
            generate_timeout,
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
                generate_timeout=generate_timeout,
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
                generate_timeout=generate_timeout,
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

    def _request_session_id(self, data: Optional[Dict[str, Any]] = None) -> str:
        """读取会话 id：POST 用 JSON 字段，GET 用查询参数；缺省为主会话。"""
        raw = ""
        if isinstance(data, dict):
            raw = str(
                data.get("session_id") or data.get("chat_session_id") or ""
            ).strip()
        if not raw:
            query = parse_qs(urlparse(self.path).query)
            raw = str(query.get("session_id", [""])[0]).strip()
        return _normalize_session_id(raw)

    def _send_session_not_found(self, session_id: str) -> None:
        self._send_json(
            {"success": False, "error": f"会话不存在：{session_id}"},
            HTTPStatus.NOT_FOUND,
        )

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
        """读取单个归档会话（聊天页只读查看）。"""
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

    def _handle_distill_detail(self, raw_ref: str) -> None:
        """读取一次对话压缩的记录：摘要由哪些原消息压缩而来，以及原消息正文。"""
        ref = unquote(raw_ref).strip()
        if not ref:
            self._send_json(
                {"success": False, "error": "缺少提炼记录时间"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            record = get_friend().distill_store.read(ref)
        except ValueError as e:
            message = str(e)
            status = (
                HTTPStatus.NOT_FOUND
                if ("找不到" in message or "还没有提炼记录" in message)
                else HTTPStatus.BAD_REQUEST
            )
            self._send_json(
                {"success": False, "error": message},
                status,
            )
            return
        # 不把服务器上的绝对文件路径发给浏览器。
        record = dict(record)
        record.pop("file", None)
        self._send_json({"success": True, "record": record})

    def _handle_chat_stream(self, data: Dict[str, Any]) -> None:
        message = str(data.get("message") or "").strip()
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        session_id = runtime.id
        friend = runtime.friend
        raw_attachments = data.get("attachments")
        if raw_attachments is None:
            raw_attachments = data.get("attachment_ids")
        if raw_attachments is not None and not isinstance(raw_attachments, list):
            self._send_json(
                {"success": False, "error": "attachments 必须是列表"},
                HTTPStatus.BAD_REQUEST,
            )
            return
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

        if message.lower() == "/new":
            self._handle_new_conversation_command(friend, session_id)
            return

        if message.lower() == "/compact":
            self._handle_compact_command(friend, session_id)
            return

        logger.info(
            "收到聊天请求 -> session=%s chars=%d attachments=%d",
            session_id,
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

        # 回复进行中：默认放进后端待发送队列（页面关了也不会丢）；
        # 带 interrupt=true 时才停止旧回复立即插话。
        if _current_turn_is_active(session_id):
            if not data.get("interrupt"):
                with runtime.pending_lock:
                    if len(runtime.pending) >= MAX_QUEUED_MESSAGES:
                        self._send_json(
                            {
                                "success": False,
                                "error": f"待发送消息太多了（最多 {MAX_QUEUED_MESSAGES} 条）",
                            },
                            HTTPStatus.CONFLICT,
                        )
                        return
                item = enqueue_pending_message(runtime, message, attachments)
                with runtime.pending_lock:
                    position = len(runtime.pending)
                logger.info(
                    "消息已排队 -> session=%s queue_id=%s position=%d",
                    session_id,
                    item["id"],
                    position,
                )
                self._send_json({
                    "success": True,
                    "queued": True,
                    "queue_id": item["id"],
                    "position": position,
                    "session_id": session_id,
                })
                return
            cancel_current_turn(wait_timeout=5.0, session_id=session_id)
            if _current_turn_is_active(session_id):
                self._send_json(
                    {
                        "success": False,
                        "busy": True,
                        "error": "上一轮回复仍在停止中，请稍后再试",
                    },
                    HTTPStatus.CONFLICT,
                )
                return

        turn = start_chat_turn(
            friend,
            message,
            attachments=attachments,
            session_id=session_id,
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
                    "user_message_id": turn.user_message_id,
                })
            except ConnectionError:
                pass

    def _new_conversation_message(self) -> str:
        return "已开启新会话：旧会话已归档到历史。"

    def _perform_new_conversation(self, friend: AIFriend) -> Dict[str, Any]:
        """在取消旧轮次后归档旧主会话并重置为空白主会话。"""
        with _chat_lock:
            result = friend.new_conversation()
        # 新会话清空待发送队列，旧消息不该带进来
        runtime = _get_session_runtime(MAIN_SESSION_ID)
        if runtime is not None:
            discard_pending_message(runtime)
        result["success"] = True
        result["session_id"] = MAIN_SESSION_ID
        result["session"] = friend.get_current_session()
        result["message"] = self._new_conversation_message()
        return result

    def _handle_new_conversation_command(
        self,
        friend: AIFriend,
        session_id: str = MAIN_SESSION_ID,
    ) -> None:
        """``/new`` 命令：轮到旧回复结束（必要时先取消），再开启新会话。"""
        if _current_turn_is_active(session_id):
            cancel_current_turn(wait_timeout=5.0, session_id=session_id)
        if _current_turn_is_active(session_id):
            self._send_json(
                {
                    "success": False,
                    "busy": True,
                    "error": "上一轮回复仍在停止中，请稍后再试",
                },
                HTTPStatus.CONFLICT,
            )
            return
        try:
            result = self._perform_new_conversation(friend)
        except Exception as e:
            traceback.print_exc()
            self._send_json(
                {"success": False, "error": f"开启新会话失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        try:
            self._send_sse_headers()
            self._write_sse({
                "type": "done",
                "response": result["message"],
                "history_changed": True,
                "new_conversation": True,
                "notice": result["message"],
                "session": result["session"],
                "session_id": MAIN_SESSION_ID,
                "context_usage": friend.get_context_usage(),
                "timestamp": datetime.now().isoformat(),
                "archived_session_id": result.get("archived_session_id"),
                "archived_messages": result.get("archived_messages", 0),
            })
        except ConnectionError:
            pass

    def _compact_message(self, result: Dict[str, Any]) -> str:
        count = int(result.get("source_count") or 0)
        return (
            f"已把较早的 {count} 条消息压缩成一条摘要，"
            "原对话已归档到历史会话。"
        )

    def _handle_compact_command(
        self,
        friend: AIFriend,
        session_id: str = MAIN_SESSION_ID,
    ) -> None:
        """``/compact`` 命令：手动把主线较早的消息压缩成一条摘要。"""
        if _current_turn_is_active(session_id):
            self._send_sse_headers()
            try:
                self._write_sse({
                    "type": "error",
                    "error": "正在回复中，请等这一轮结束后再 /compact",
                    "needs_setup": False,
                })
            except ConnectionError:
                pass
            return
        try:
            result = friend.compact_conversation(reason="manual")
        except Exception as e:
            traceback.print_exc()
            result = {"ok": False, "error": f"压缩失败：{e}"}
        self._send_sse_headers()
        try:
            if not result.get("ok"):
                self._write_sse({
                    "type": "error",
                    "error": str(result.get("error") or "压缩失败"),
                    "needs_setup": False,
                })
                return
            self._write_sse({
                "type": "done",
                "response": self._compact_message(result),
                "history_changed": True,
                "session": friend.get_current_session(),
                "session_id": session_id,
                "context_usage": friend.get_context_usage(),
                "timestamp": datetime.now().isoformat(),
            })
        except ConnectionError:
            pass

    def _handle_chat_new(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/new``：显式执行与 ``/new`` 命令相同的动作。"""
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        friend = runtime.friend
        if _current_turn_is_active(runtime.id):
            cancel_current_turn(wait_timeout=5.0, session_id=runtime.id)
        if _current_turn_is_active(runtime.id):
            self._send_json(
                {"success": False, "busy": True, "error": "上一轮回复仍在停止中，请稍后再试"},
                HTTPStatus.CONFLICT,
            )
            return
        try:
            result = self._perform_new_conversation(friend)
        except Exception as e:
            traceback.print_exc()
            self._send_json(
                {"success": False, "error": f"开启新会话失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json(result)

    def _handle_chat_compact(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/compact``：手动压缩当前会话（等价于发送 /compact）。"""
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        friend = runtime.friend
        if _current_turn_is_active(runtime.id):
            self._send_json(
                {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                HTTPStatus.CONFLICT,
            )
            return
        try:
            result = friend.compact_conversation(reason="manual")
        except Exception as e:
            traceback.print_exc()
            result = {"ok": False, "error": f"压缩失败：{e}"}
        if not result.get("ok"):
            self._send_json(
                {
                    "success": False,
                    "error": result.get("error") or "压缩失败",
                },
                HTTPStatus.BAD_REQUEST,
            )
            return
        result["success"] = True
        result["response"] = self._compact_message(result)
        result["history_changed"] = True
        result["timestamp"] = datetime.now().isoformat()
        self._send_json(result)

    def _handle_chat_retry(self, data: Dict[str, Any]) -> None:
        """LLM 没有回应时重试最后一条用户消息（不会重复写入用户消息）。"""
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        session_id = runtime.id
        friend = runtime.friend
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
        if _current_turn_is_active(session_id):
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
            session_id=session_id,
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

    def _handle_chat_stop(self, data: Optional[Dict[str, Any]] = None) -> None:
        """停止指定会话正在生成的回复，不影响其它会话。"""
        requested_session = self._request_session_id(data)
        turn = cancel_current_turn(
            wait_timeout=5.0,
            session_id=requested_session,
        )
        if turn is None:
            self._send_json({
                "success": True,
                "stopped": False,
                "active": False,
                "session_id": requested_session,
            })
            return
        self._send_json({
            "success": True,
            "session_id": requested_session,
            "stopped": bool(turn.cancelled),
            "turn_id": turn.id,
            "active": not turn.done,
            "cancelled": bool(turn.cancelled),
        })

    def _handle_chat_resume(self) -> None:
        requested_session = self._request_session_id()
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        turn = runtime.current_turn()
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
        requested_session = self._request_session_id()
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        turn = runtime.current_turn()
        friend = runtime.friend
        active = bool(turn and not turn.done)
        retryable = False
        last_user_message_id = None
        if not active:
            try:
                history = friend.memory.get_visible_history(0)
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
            "session_id": runtime.id,
            "active": active,
            "turn_id": turn.id if turn else None,
            "done": bool(turn and turn.done),
            "cancelled": bool(turn and turn.cancelled),
            "failed": bool(turn and turn.failed),
            "retryable": retryable,
            "last_user_message_id": last_user_message_id,
            "queued_count": len(pending_queue_payload(runtime)),
        })

    def _handle_chat_queue(self) -> None:
        """``GET /api/chat/queue``：查看后端待发送队列。"""
        requested_session = self._request_session_id()
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        self._send_json({
            "success": True,
            "session_id": runtime.id,
            "items": pending_queue_payload(runtime),
        })

    def _handle_chat_queue_discard(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/queue/discard``：丢弃一条或全部待发送消息。"""
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        queue_id = str(data.get("queue_id") or "").strip() or None
        remaining = discard_pending_message(runtime, queue_id)
        self._send_json({
            "success": True,
            "session_id": runtime.id,
            "items": remaining,
        })

    def _handle_chat_queue_hold(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/queue/hold``：设置/取消某条消息的编辑保留标记。"""
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        queue_id = str(data.get("queue_id") or "").strip()
        if not queue_id:
            self._send_json({"success": False, "error": "缺少 queue_id"}, status=400)
            return
        held = bool(data.get("held"))
        remaining = set_pending_message_hold(runtime, queue_id, held)
        if not held and not _current_turn_is_active(runtime.id):
            # 取消保留后队列可能处于暂停状态：后端空闲就立刻恢复排空
            drain_pending_queue(runtime)
        self._send_json({
            "success": True,
            "session_id": runtime.id,
            "items": remaining,
        })
    def _handle_chat_queue_send(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/queue/send``：一次性发送整个待发送队列。

        把全部待发送消息合并成一轮对话，并以 SSE 流式返回回复。
        ``interrupt=True`` 表示插话：先把整个队列取走，再取消当前轮次，最后用这份队列开新一轮；
        这样旧轮次收尾时自动排空看到的是空队列，不会把消息抢走。
        回复进行中且未要求插话时返回 busy。
        """
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        friend = runtime.friend
        if friend.llm_adapter is None:
            self._send_json({
                "success": False,
                "error": "尚未配置 LLM 后端，请先在设置页配置",
                "needs_setup": True,
            }, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        interrupt = bool(data.get("interrupt"))
        active = _current_turn_is_active(runtime.id)
        if active and not interrupt:
            self._send_json({
                "success": False,
                "busy": True,
                "error": "正在回复中，请稍候",
            }, HTTPStatus.CONFLICT)
            return
        # 先把整个队列取走：后面取消旧轮次时，旧轮次收尾里的自动排空看到的是空队列，不会抢发
        with runtime.pending_lock:
            items = list(runtime.pending)
            runtime.pending = []
        if not items:
            if active and interrupt:
                # 用户要插话但队列已经空了：把当前回复停下来
                cancel_current_turn(session_id=runtime.id)
            self._send_json(
                {"success": False, "error": "没有待发送消息"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        message, attachments = merge_pending_messages(items)
        if len(message) > MAX_MESSAGE_LENGTH:
            with runtime.pending_lock:
                runtime.pending = items + runtime.pending
            self._send_json({
                "success": False,
                "error": f"消息过长（最多 {MAX_MESSAGE_LENGTH} 个字符）",
            }, HTTPStatus.BAD_REQUEST)
            return
        if active:
            # 插话：取消当前轮次并等它收尾（队列已在上面取走，自动排空拿不到东西）
            cancel_current_turn(session_id=runtime.id)
        logger.info(
            "一次性发送待发送队列 -> session=%s items=%d chars=%d attachments=%d interrupt=%s",
            runtime.id,
            len(items),
            len(message),
            len(attachments),
            interrupt,
        )
        turn = start_chat_turn(
            friend,
            message,
            attachments=attachments or None,
            session_id=runtime.id,
        )
        if turn is None:
            with runtime.pending_lock:
                runtime.pending = items + runtime.pending
            self._send_json({
                "success": False,
                "busy": True,
                "error": "正在回复中，请稍候",
            }, HTTPStatus.CONFLICT)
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

    def _handle_chat_queue_update(self, data: Optional[Dict[str, Any]] = None) -> None:
        """``POST /api/chat/queue/update``：原位更新一条待发送消息的内容。"""
        data = data or {}
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        queue_id = str(data.get("queue_id") or "").strip()
        if not queue_id:
            self._send_json({"success": False, "error": "缺少 queue_id"}, status=400)
            return
        message = str(data.get("message") or "").strip()
        raw_attachments = data.get("attachments")
        if raw_attachments is None:
            raw_attachments = []
        if not isinstance(raw_attachments, list):
            self._send_json(
                {"success": False, "error": "attachments 必须是列表"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            attachments = runtime.friend.resolve_attachments(raw_attachments)
        except ValueError as e:
            self._send_json({"success": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return
        if not message and not attachments:
            self._send_json(
                {"success": False, "error": "消息不能为空"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if len(message) > MAX_MESSAGE_LENGTH:
            self._send_json({
                "success": False,
                "error": f"消息过长（最多 {MAX_MESSAGE_LENGTH} 个字符）",
            }, HTTPStatus.BAD_REQUEST)
            return
        remaining = update_pending_message(runtime, queue_id, message, attachments)
        if not _current_turn_is_active(runtime.id):
            # 编辑保存后若后端空闲：把整个队列一次性发出
            drain_pending_queue(runtime)
        self._send_json({
            "success": True,
            "session_id": runtime.id,
            "items": remaining,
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
        status["embedding_base_url"] = friend.embedding_base_url
        status["embedding_api_key_set"] = bool(friend.embedding_api_key)
        return status

    @staticmethod
    def _rag_error_text(error: Exception) -> str:
        if isinstance(error, KeyError) and error.args:
            return str(error.args[0])
        return str(error)

    def _rag_mutation_payload(self, status: Dict[str, Any]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "success": True,
            "status": status,
            "document": status.get("document"),
        }
        error = str(status.get("last_error") or "")
        if error:
            payload["warning"] = f"文档操作已完成，但向量索引更新失败：{error}"
        return payload

    def _handle_rag_config(self, data: Dict[str, Any]) -> None:
        store = get_rag_settings()
        stored = store.data
        if "base_url" in data or "embedding_base_url" in data:
            raw_base_url = (
                data.get("base_url")
                if "base_url" in data
                else data.get("embedding_base_url")
            )
            base_url = str(raw_base_url or "").strip().rstrip("/")
        else:
            base_url = str(stored.get("base_url") or "").strip().rstrip("/")
        if "embedding_model" in data:
            embedding_model = str(data.get("embedding_model") or "").strip()
        else:
            embedding_model = str(stored.get("embedding_model") or "").strip()
        if "rag_enabled" in data:
            rag_enabled = coerce_bool(data.get("rag_enabled"), False)
        else:
            rag_enabled = bool(stored.get("rag_enabled", False))
        if rag_enabled and not base_url:
            self._send_json(
                {
                    "success": False,
                    "error": "启用知识库前请填写独立的 Embedding 接口地址（不会复用 LLM 后端地址）",
                },
                HTTPStatus.BAD_REQUEST,
            )
            return
        if rag_enabled and not embedding_model:
            self._send_json(
                {"success": False, "error": "启用知识库前请填写 Embedding 模型"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        same_target = (
            str(stored.get("base_url") or "").rstrip("/") == base_url
        )
        request_api_key = str(data.get("api_key") or "").strip()
        if data.get("clear_api_key"):
            api_key = ""
        elif request_api_key:
            api_key = request_api_key
        elif same_target:
            api_key = str(stored.get("api_key") or "")
        else:
            api_key = ""

        try:
            store.save(base_url, embedding_model, rag_enabled, api_key)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"保存 RAG 配置失败：{e}"},
                HTTPStatus.BAD_REQUEST if isinstance(e, ValueError) else HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        friend = get_friend()
        logger.info(
            "保存 RAG 配置 -> embedding=%s base_url=%s enabled=%s",
            embedding_model or "-",
            base_url or "-",
            rag_enabled,
        )
        with _chat_lock:
            friend.configure_rag(embedding_model, rag_enabled, base_url, api_key)

        self._send_json({
            "success": True,
            "status": self._rag_status_payload(),
            "config": store.public(),
        })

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

        self._send_json(self._rag_mutation_payload(status))

    def _handle_rag_list(self, parsed: Any) -> None:
        query = parse_qs(parsed.query)
        keyword = str((query.get("q") or [""])[0] or "").strip()[:200]
        state = str((query.get("status") or ["active"])[0] or "active").strip().lower()
        include_flag = str((query.get("include_deleted") or [""])[0] or "").strip().lower()
        if include_flag in ("1", "true", "yes", "on") and state == "active":
            state = "all"
        if state not in ("active", "deleted", "all"):
            self._send_json(
                {"success": False, "error": "status 必须是 active、deleted 或 all"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        documents = friend.list_knowledge(
            keyword,
            include_deleted=state in ("deleted", "all"),
        )
        if state == "deleted":
            documents = [item for item in documents if item.get("deleted")]
        self._send_json({
            "success": True,
            "documents": documents,
            "total": len(documents),
            "status": self._rag_status_payload(),
        })

    def _handle_rag_document_get(self, parsed: Any) -> None:
        query = parse_qs(parsed.query)
        doc_id = str((query.get("id") or [""])[0] or "").strip()
        include_flag = str((query.get("include_deleted") or [""])[0] or "").strip().lower()
        include_deleted = include_flag in ("1", "true", "yes", "on")
        if not doc_id:
            self._send_json(
                {"success": False, "error": "缺少文档 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            document = friend.get_knowledge(doc_id, include_deleted=include_deleted)
        except KeyError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except (ValueError, FileNotFoundError) as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND if isinstance(e, FileNotFoundError) else HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "document": document,
            "status": self._rag_status_payload(),
        })

    def _handle_rag_update(self, data: Dict[str, Any]) -> None:
        doc_id = str(data.get("id") or "").strip()
        if not doc_id:
            self._send_json(
                {"success": False, "error": "缺少文档 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if "title" not in data and "content" not in data:
            self._send_json(
                {"success": False, "error": "至少需要提供 title 或 content"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        title = data.get("title") if "title" in data else None
        content = data.get("content") if "content" in data else None
        friend = get_friend()
        try:
            with _chat_lock:
                status = friend.update_knowledge(
                    doc_id,
                    title=None if title is None else str(title),
                    content=None if content is None else str(content),
                )
        except KeyError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except FileNotFoundError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except ValueError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"修改知识失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json(self._rag_mutation_payload(status))

    def _handle_rag_delete(self, data: Dict[str, Any]) -> None:
        doc_id = str(data.get("id") or "").strip()
        if not doc_id:
            self._send_json(
                {"success": False, "error": "缺少文档 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            with _chat_lock:
                status = friend.delete_knowledge(doc_id)
        except KeyError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except ValueError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.BAD_REQUEST,
            )
            return
        except OSError as e:
            self._send_json(
                {"success": False, "error": f"逻辑删除知识失败：{e}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        payload = self._rag_mutation_payload(status)
        payload["logical_delete"] = True
        payload["already_deleted"] = bool(status.get("already_deleted"))
        self._send_json(payload)

    def _handle_rag_restore(self, data: Dict[str, Any]) -> None:
        doc_id = str(data.get("id") or "").strip()
        if not doc_id:
            self._send_json(
                {"success": False, "error": "缺少文档 id"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            with _chat_lock:
                status = friend.restore_knowledge(doc_id)
        except KeyError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except FileNotFoundError as e:
            self._send_json(
                {"success": False, "error": self._rag_error_text(e)},
                HTTPStatus.NOT_FOUND,
            )
            return
        except (ValueError, OSError) as e:
            self._send_json(
                {"success": False, "error": f"恢复知识失败：{self._rag_error_text(e)}"},
                HTTPStatus.BAD_REQUEST if isinstance(e, ValueError) else HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json(self._rag_mutation_payload(status))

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
        if not friend.rag.enabled:
            self._send_json({
                "success": False,
                "error": "向量检索未启用，请先在设置页配置独立的 Embedding 接口、模型并启用知识库",
                "results": [],
                "status": self._rag_status_payload(),
            }, HTTPStatus.BAD_REQUEST)
            return
        results = friend.rag.search(query, top_k=max(1, min(top_k, 10)))
        error = str(friend.rag.last_error or "")
        if error and not results:
            self._send_json({
                "success": False,
                "error": error,
                "results": [],
                "status": self._rag_status_payload(),
            }, HTTPStatus.BAD_REQUEST)
            return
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
        requested_session = self._request_session_id()
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        friend = runtime.friend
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

        self._send_json({
            "success": True,
            "session_id": runtime.id,
            "key": key,
            "detail": detail,
        })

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

    def _context_busy(self, session_id: Optional[str] = None) -> bool:
        return _current_turn_is_active(session_id)

    def _handle_context_conversation_save(self, data: Dict[str, Any]) -> None:
        requested_session = self._request_session_id(data)
        runtime = _get_session_runtime(requested_session)
        if runtime is None:
            self._send_session_not_found(requested_session)
            return
        if self._context_busy(runtime.id):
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

        friend = runtime.friend
        with runtime.chat_lock:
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
        action = str(data.get("action") or "").strip().lower()
        if action in ("add", "update", "delete", "clear"):
            item_id = data.get("item_id")
            content = data.get("content")
            try:
                if action == "clear":
                    board = friend.blackboard.clear(updated_by="user")
                elif action == "delete":
                    board = friend.blackboard.delete_item(
                        item_id, updated_by="user"
                    )
                elif action == "update":
                    board = friend.blackboard.update_item(
                        item_id, content, updated_by="user"
                    )
                else:
                    board = friend.blackboard.add_item(
                        content, updated_by="user"
                    )
            except (OSError, ValueError) as e:
                self._send_json(
                    {"success": False, "error": f"保存看板失败：{e}"},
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
            return
        # 兼容旧接口：只传 content 时覆盖整个看板（空字符串即清空）。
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
                {"success": False, "error": f"保存看板失败：{e}"},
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
        deleted_events = friend.calendar.deleted_events()
        self._send_json({
            "success": True,
            "events": events,
            "memories": memories,
            "deleted_events": deleted_events,
            "deleted_count": len(deleted_events),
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
            "logical_delete": True,
            "deleted_at": result.get("deleted_at", ""),
            "status": friend.calendar.status(),
        })

    def _handle_calendar_purge(self, data: Dict[str, Any]) -> None:
        """页面上手动彻底删除一条已逻辑删除的日历事项。"""
        event_id = str(data.get("id") or "").strip()
        if not event_id:
            self._send_json(
                {"success": False, "error": "缺少事项 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            result = friend.calendar.purge_event(event_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"彻底删除日历事项失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        self._send_json({
            "success": True,
            "id": result.get("id", event_id),
            "purged": True,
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
            "deleted_tasks": friend.scheduled_tasks.list_deleted_tasks(
                include_runs=False
            ),
            "status": friend.scheduled_tasks.status(),
            "scheduler": get_scheduler(friend).status(),
        }

    def _handle_branch_tasks_list(self, parsed: Any) -> None:
        """``GET /api/branch/tasks``：后台分叉任务列表（结果截断预览）。"""
        query = parse_qs(parsed.query)
        try:
            limit = int((query.get("limit") or ["50"])[0])
        except ValueError:
            limit = 50
        entries = get_friend().branch_tasks.list(limit=max(1, min(limit, 200)))
        tasks = []
        for entry in entries:
            item = dict(entry)
            result = item.get("result") or ""
            item["result_truncated"] = len(result) > 400
            if item["result_truncated"]:
                item["result"] = result[:400] + "…"
            tasks.append(item)
        self._send_json({"success": True, "tasks": tasks})

    def _handle_branch_task_detail(self, parsed: Any) -> None:
        """``GET /api/branch/tasks/detail``：单个后台任务详情（含完整结果）。"""
        query = parse_qs(parsed.query)
        task_id = (query.get("id") or [""])[0].strip()
        entry = get_friend().branch_tasks.get(task_id)
        if entry is None:
            self._send_json(
                {"success": False, "error": f"未找到任务 {task_id or '（未指定）'}"},
                HTTPStatus.NOT_FOUND,
            )
            return
        self._send_json({"success": True, "task": entry})

    def _handle_branch_task_stop(self, data: Dict[str, Any]) -> None:
        """``POST /api/branch/tasks/stop``：停止运行中的后台任务。"""
        result = get_friend().stop_branch_task(str(data.get("task_id") or ""))
        self._send_json(
            result,
            HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST,
        )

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

    def _handle_task_purge(self, data: Dict[str, Any]) -> None:
        """页面上手动彻底删除一条已逻辑删除的定时任务。"""
        task_id = str(data.get("id") or "").strip()
        if not task_id:
            self._send_json(
                {"success": False, "error": "缺少任务 ID"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        friend = get_friend()
        try:
            result = friend.scheduled_tasks.purge_task(task_id)
        except (OSError, ValueError) as e:
            self._send_json(
                {"success": False, "error": f"彻底删除定时任务失败：{e}"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        payload = self._task_payload(friend)
        payload.update({
            "success": True,
            "id": result.get("id", task_id),
            "purged": True,
        })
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
        for key in (
            "send_key",
            "dynamic_session_title",
            "auto_compact_percent",
            "idle_compact_minutes",
        ):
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
            "系统设定已保存 -> send_key=%s dynamic_session_title=%s "
            "auto_compact_percent=%s idle_compact_minutes=%s",
            settings.get("send_key"),
            settings.get("dynamic_session_title"),
            settings.get("auto_compact_percent"),
            settings.get("idle_compact_minutes"),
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
        auth = self._auth_manager()

        # 独立 PWA 入口已下线；手机上旧版「添加到主屏幕」的图标仍会打开
        # /app/（或 /pwa/）。统一跳回主站，避免登录后落到 404「未找到接口」。
        if path in _LEGACY_PWA_ENTRY_PATHS:
            self._redirect("/")
            return

        if (
            auth.enabled
            and not self._is_public_get(path)
            and not self._is_authenticated()
        ):
            if path.startswith("/api/"):
                self._send_unauthorized()
            else:
                self._redirect(f"/login?{urlencode({'next': self.path})}")
            return

        try:
            if path == "/login":
                if not auth.enabled:
                    self._redirect("/")
                    return
                next_url = _safe_next_url(
                    parse_qs(parsed.query).get("next", [""])[0]
                )
                if self._is_authenticated():
                    self._redirect(next_url)
                    return
                self._serve_template("login.html")
            elif path == "/auth.js":
                self._serve_auth_script()
            elif path == "/site-nav.css":
                self._serve_site_nav_style()
            elif path == "/api/auth/session":
                self._send_json({
                    "success": True,
                    **auth.session_payload(self._session_token()),
                })
            elif path in ("/", "/index.html"):
                # 每次打开聊天页都确认唯一的主会话存在：数据库里还没有 main
                # 时新建，之后始终复用同一条主会话。
                get_friend().memory.ensure_main_session_loaded()
                self._serve_template("chat.html")
            elif path.startswith("/api/attachments/"):
                self._handle_attachment_get(path.rsplit("/", 1)[-1])
            elif path.startswith("/api/uploads/"):
                self._handle_attachment_get(path.rsplit("/", 1)[-1])
            elif path == "/settings":
                self._serve_template("settings.html")
            elif path == "/planner":
                self._serve_template("planner.html")
            elif path == "/tasks":
                self._serve_template("tasks.html")
            elif path == "/knowledge":
                self._serve_template("knowledge.html")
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
                    "config": get_rag_settings().public(),
                })
            elif path == "/api/rag/config":
                self._send_json({
                    "success": True,
                    "config": get_rag_settings().public(),
                    "status": self._rag_status_payload(),
                })
            elif path == "/api/rag/documents":
                self._handle_rag_list(parsed)
            elif path == "/api/rag/document":
                self._handle_rag_document_get(parsed)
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
                requested_session = self._request_session_id()
                runtime = _get_session_runtime(requested_session)
                if runtime is None:
                    self._send_session_not_found(requested_session)
                    return
                self._send_json({
                    "success": True,
                    "session_id": runtime.id,
                    "context": runtime.friend.get_context_usage(),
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
            elif path == "/api/branch/tasks":
                self._handle_branch_tasks_list(parsed)
            elif path == "/api/branch/tasks/detail":
                self._handle_branch_task_detail(parsed)
            elif path == "/api/blackboard":
                self._send_json({
                    "success": True,
                    "blackboard": get_friend().blackboard.read(),
                })
            elif path == "/api/chat/status":
                self._handle_chat_status()
            elif path == "/api/chat/queue":
                self._handle_chat_queue()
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
            elif path.startswith("/api/distill/"):
                self._handle_distill_detail(path[len("/api/distill/"):])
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
                requested_session = self._request_session_id()
                runtime = _get_session_runtime(requested_session)
                if runtime is None:
                    self._send_session_not_found(requested_session)
                    return
                friend = runtime.friend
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
                    "session_id": runtime.id,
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
        auth = self._auth_manager()

        # 登录/退出是公开接口；其余所有 POST（包括附件上传）都必须先登录。
        if path == "/api/auth/login":
            self._handle_auth_login()
            return
        if path == "/api/auth/logout":
            self._handle_auth_logout()
            return
        if auth.enabled and not self._is_authenticated():
            self._drain_request_body(MAX_BODY_BYTES)
            self._send_unauthorized()
            return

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
            self._handle_chat_new(data)
            return

        if path == "/api/chat/compact":
            self._handle_chat_compact(data)
            return

        if path == "/api/chat/queue/discard":
            self._handle_chat_queue_discard(data)
            return

        if path == "/api/chat/queue/hold":
            self._handle_chat_queue_hold(data)
            return

        if path == "/api/chat/queue/send":
            self._handle_chat_queue_send(data)
            return

        if path == "/api/chat/queue/update":
            self._handle_chat_queue_update(data)
            return

        if path == "/api/chat/stream":
            self._handle_chat_stream(data)
            return

        if path == "/api/chat/retry":
            self._handle_chat_retry(data)
            return

        if path == "/api/branch/tasks/stop":
            self._handle_branch_task_stop(data)
            return

        if path == "/api/chat/stop":
            self._handle_chat_stop(data)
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

            if message.lower() == "/new":
                requested_session = self._request_session_id(data)
                runtime = _get_session_runtime(requested_session)
                if runtime is None:
                    self._send_session_not_found(requested_session)
                    return
                if _current_turn_is_active(runtime.id):
                    self._send_json(
                        {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                        HTTPStatus.CONFLICT,
                    )
                    return
                try:
                    result = self._perform_new_conversation(runtime.friend)
                except Exception as e:
                    traceback.print_exc()
                    self._send_json(
                        {"success": False, "error": f"开启新会话失败：{e}"},
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                    )
                    return
                result["response"] = result["message"]
                result["history_changed"] = True
                result["new_conversation"] = True
                result["timestamp"] = datetime.now().isoformat()
                self._send_json(result)
                return

            if message.lower() == "/compact":
                requested_session = self._request_session_id(data)
                runtime = _get_session_runtime(requested_session)
                if runtime is None:
                    self._send_session_not_found(requested_session)
                    return
                if _current_turn_is_active(runtime.id):
                    self._send_json(
                        {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                        HTTPStatus.CONFLICT,
                    )
                    return
                result = runtime.friend.compact_conversation(reason="manual")
                if not result.get("ok"):
                    self._send_json(
                        {
                            "success": False,
                            "error": result.get("error") or "压缩失败",
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                result["success"] = True
                result["response"] = self._compact_message(result)
                result["history_changed"] = True
                result["timestamp"] = datetime.now().isoformat()
                self._send_json(result)
                return

            requested_session = self._request_session_id(data)
            runtime = _get_session_runtime(requested_session)
            if runtime is None:
                self._send_session_not_found(requested_session)
                return
            session_id = runtime.id
            friend = runtime.friend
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

            if _current_turn_is_active(session_id):
                self._send_json(
                    {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                    HTTPStatus.CONFLICT,
                )
                return

            turn = start_chat_turn(
                friend,
                message,
                session_id=session_id,
            )
            if turn is None:
                self._send_json(
                    {"success": False, "busy": True, "error": "正在回复中，请稍候"},
                    HTTPStatus.CONFLICT,
                )
                return
            try:
                response_timeout = float(
                    friend.llm_adapter.resolve_generate_timeout()
                )
            except (AttributeError, TypeError, ValueError):
                response_timeout = DEFAULT_GENERATE_TIMEOUT
            wait_timeout = max(600.0, response_timeout + 5.0)
            with turn.condition:
                turn.condition.wait_for(lambda: turn.done, timeout=wait_timeout)
            done_event = next(
                (event for event in reversed(turn.events) if event.get("type") == "done"),
                None,
            )
            error_event = next(
                (event for event in reversed(turn.events) if event.get("type") == "error"),
                None,
            )
            if error_event is not None and done_event is None:
                self._send_json(
                    {
                        "success": False,
                        "error": f"生成回复失败：{error_event.get('error') or '模型调用失败'}",
                    },
                    HTTPStatus.BAD_GATEWAY,
                )
                return
            if done_event is None:
                self._send_json(
                    {"success": False, "error": "生成回复失败：模型未返回有效回复"},
                    HTTPStatus.BAD_GATEWAY,
                )
                return
            result = {
                key: value
                for key, value in done_event.items()
                if key != "type"
            }
            self._send_json({
                "success": True,
                "session_id": session_id,
                **result,
            })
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

        if path == "/api/calendar/events/purge":
            self._handle_calendar_purge(data)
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

        if path == "/api/tasks/purge":
            self._handle_task_purge(data)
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

        if path == "/api/rag/update":
            self._handle_rag_update(data)
            return

        if path == "/api/rag/delete":
            self._handle_rag_delete(data)
            return

        if path == "/api/rag/restore":
            self._handle_rag_restore(data)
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
    auth_manager: Optional[AuthManager] = None,
) -> None:
    """运行 Web 服务器"""
    load_env_file(include_auth=True)
    configure_logging()
    if auth_manager is None:
        try:
            auth_manager = AuthManager.from_env()
        except AuthConfigError as exc:
            logger.error("登录配置无效：%s", exc)
            print(f"登录配置无效：{exc}")
            raise SystemExit(1) from exc
    # 登录口令/哈希只需要在启动时进入内存中的 AuthManager；
    # 从进程环境移除，避免工作空间命令或 MCP stdio 子进程继承到这些密钥。
    for auth_env_name in ("AIFRIEND_PASSWORD", "AIFRIEND_PASSWORD_HASH"):
        os.environ.pop(auth_env_name, None)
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
    print(f"  知识库    : {url}/knowledge")
    if auth_manager.enabled:
        print(f"  登录      : 已启用（用户名：{auth_manager.username}）")
    else:
        print("  登录      : 未启用（可设置 AIFRIEND_PASSWORD_HASH 开启）")
    print(f"  定时任务  : 调度器已启动（每 {scheduler.check_interval:.0f} 秒检查）")
    window = friend.get_cached_context_window()
    print(f"  朋友名称  : {friend.friend_name}")
    print(f"  上下文窗口: {window if window else '首次请求时从后端获取'}")
    print(f"  分叉      : 只有主线可以触发支线")
    print(f"  工作空间  : {friend.workspace.root}")
    print(f"  SQLite 数据库: {friend.db_path}")
    print(f"  朋友资料  : {friend.profile.profile_path}")
    print(f"  LLM 配置  : {settings.config_path}")
    print(f"  RAG 配置  : {get_rag_settings().config_path}")
    if friend.llm_adapter:
        info = friend.llm_adapter.get_model_info()
        print(f"  模型适配器: {info.get('type')}（{info.get('model_path')}）")
    else:
        print("  模型适配器: 未配置")
        print("  提示      : 请打开设置页面配置 LLM 后端")
    if friend.rag_enabled:
        print(
            f"  RAG       : 启用（{friend.embedding_model} @ {friend.embedding_base_url}，"
            f"{len(friend.rag.chunks)} 个片段）"
        )
    else:
        print("  RAG       : 关闭")
    print("=" * 56)
    print("按 Ctrl+C 停止服务\n")
    sys.stdout.flush()
    logger.info(
        "Web 服务启动 -> url=%s friend=%s workspace=%s auth_enabled=%s",
        url,
        friend.friend_name,
        friend.workspace.root,
        auth_manager.enabled,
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
    # 登录配置属于当前服务实例；测试/嵌入方也可在创建后自行注入 auth_manager。
    httpd.auth_manager = auth_manager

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
