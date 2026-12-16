"""主线记忆压缩（会话归档）。

达到「上下文窗口的百分比阈值」时，把**当前会话的全部消息**交给模型归纳成四层，
写入深度记忆归档：

    简要 / 概况 / 详细 / 原生数据

然后：

1. 归纳出的「行为调整 / 感受」写进主线人格（``data/persona.md``）；
2. 会话主线与事项写进长期记忆（``data/memory.md`` 的长期记忆条目）；
3. 清空本次会话并换一个新的 ``session.id``，下一轮就是全新会话。

这样「本次会话」始终只有压缩之后的消息，压缩前的细节按需从深度记忆里检索。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from .context_budget import estimate_tokens
from .deep_memory import DeepMemoryArchive
from .logging_utils import elapsed_ms, get_logger, preview
from .memory import MemoryManager
from .memory_settings import MemorySettingsStore
from .persona import PersonaStore

MIN_SESSION_MESSAGES = 4
MIN_ARCHIVE_CHARS = 10

MAX_DETAIL_CHARS = 2400
MAX_TRANSCRIPT_CHARS = 12000
MAX_MEMORY_ITEM_CHARS = 400

ARCHIVE_SYSTEM_PROMPT = (
    "你是 AI 朋友的深度记忆归档器。把给定的会话压缩成四个层级，"
    "只输出一个 JSON 对象，不要代码块，也不要额外解释。字段如下：\n"
    "- topic：一句话主题，不超过 40 字\n"
    "- brief：简要，不超过 80 字，说明这段会话最重要的一件事\n"
    "- overview：概况，不超过 300 字，保留关键事实、结论和当前状态\n"
    "- detail：详细，用 Markdown 列表记录事件、决定、偏好和未决问题\n"
    "- behavior_changes：字符串数组，记录对话中确定下来、今后应保持的行为调整"
    "（用户的明确要求，或助手已经答应/采用的调整），会写进人格；"
    "没有就返回 []\n"
    "不要编造对话里没有的信息。"
)

_ROLE_LABELS = {"user": "用户", "ai": "朋友", "assistant": "朋友", "system": "系统"}

_BEHAVIOR_PATTERNS = (
    re.compile(r"(?:以后|今后|从现在开始|从今天开始)[^。！？!?\n]{2,80}"),
    re.compile(r"(?:不要再|别再|请一直|记得要)[^。！？!?\n]{2,80}"),
)

logger = get_logger("compression")


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型回复里提取 JSON 对象。"""
    stripped = (text or "").strip()
    if not stripped:
        return None
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    candidates = [stripped]
    start, end = stripped.find("{"), stripped.rfind("}")
    if start >= 0 and end > start:
        candidates.append(stripped[start:end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _text_list(value: Any, limit: int = 5) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: List[str] = []
    for item in value:
        text = " ".join(str(item or "").split()).strip()
        if text and text not in result:
            result.append(text[:200])
        if len(result) >= limit:
            break
    return result


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _transcript(messages: Iterable[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for message in messages:
        role = _ROLE_LABELS.get(str(message.get("role") or ""), str(message.get("role") or ""))
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        timestamp = str(message.get("timestamp") or "")
        prefix = f"[{role} · {timestamp}]" if timestamp else f"[{role}]"
        lines.append(f"{prefix} {content}")
    return _truncate("\n".join(lines), MAX_TRANSCRIPT_CHARS)


def _heuristic_behavior_changes(messages: Iterable[Dict[str, Any]]) -> List[str]:
    changes: List[str] = []
    for message in messages:
        if str(message.get("role") or "") != "user":
            continue
        content = str(message.get("content") or "")
        for pattern in _BEHAVIOR_PATTERNS:
            for match in pattern.finditer(content):
                text = match.group(0).strip()
                if text and text not in changes:
                    changes.append(text[:200])
                if len(changes) >= 3:
                    return changes
    return changes


class MemoryCompressor:
    """按阈值压缩主线，并写入深度记忆归档与主线人格。"""

    def __init__(
        self,
        memory: MemoryManager,
        archive: DeepMemoryArchive,
        persona: PersonaStore,
        settings: MemorySettingsStore,
    ) -> None:
        self.memory = memory
        self.archive = archive
        self.persona = persona
        self.settings = settings

    # ------------------------- 状态判断 -------------------------
    def history(self) -> List[Dict[str, Any]]:
        history = self.memory.memory_data.get("chat_history", [])
        return history if isinstance(history, list) else []

    def mainline_tokens(self) -> int:
        return sum(
            estimate_tokens(str(message.get("content") or ""))
            for message in self.history()
        )

    def can_compress(self, keep_tail: int = 0) -> bool:
        history = self._compressible(keep_tail)
        if len(history) < MIN_SESSION_MESSAGES:
            return False
        return (
            sum(len(str(item.get("content") or "")) for item in history)
            >= MIN_ARCHIVE_CHARS
        )

    def _compressible(self, keep_tail: int) -> List[Dict[str, Any]]:
        """返回本次要归档的消息；``keep_tail`` 条最近的留在新会话里。"""
        history = list(self.history())
        if keep_tail and keep_tail > 0:
            return history[:-keep_tail] if len(history) > keep_tail else []
        return history

    def _context_window(self, adapter: Optional[Any]) -> Optional[int]:
        getter = getattr(adapter, "get_context_window", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            logger.exception("获取上下文窗口失败")
            return None

    def should_compress(self, adapter: Optional[Any], keep_tail: int = 0) -> bool:
        window = self._context_window(adapter)
        threshold = self.settings.trigger_tokens(window)
        if not threshold or not self.can_compress(keep_tail):
            return False
        return self.mainline_tokens() >= threshold

    # ------------------------- 压缩入口 -------------------------
    def maybe_compress(
        self,
        adapter: Optional[Any],
        force: bool = False,
        keep_tail: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """按需压缩当前会话；返回本次压缩摘要，没有可压缩内容时返回 None。

        ``keep_tail`` 表示最近几条消息留在新会话里（进入新一轮时用来保留
        刚收到的用户消息）。
        """
        started = time.monotonic()
        window = self._context_window(adapter)
        threshold = self.settings.trigger_tokens(window)

        if force:
            if not self.can_compress(keep_tail):
                logger.debug("强制压缩跳过：会话消息不足")
                return None
        elif not self.should_compress(adapter, keep_tail):
            logger.debug(
                "未达到压缩阈值：tokens=%d threshold=%s window=%s",
                self.mainline_tokens(),
                threshold,
                window,
            )
            return None

        logger.info(
            "开始压缩会话：messages=%d tokens=%d threshold=%s window=%s force=%s",
            len(self.history()),
            self.mainline_tokens(),
            threshold,
            window,
            force,
        )
        item = self._compress_once(adapter, keep_tail=keep_tail)
        if item is None:
            return None

        result = {
            "count": 1,
            "records": [item],
            "archive_ids": [item["archive_id"]],
            "messages_archived": item["messages_archived"],
            "behavior_changes": item.get("behavior_changes", []),
            "memory_items": item.get("memory_items", []),
            "session": item.get("session", {}),
            "mainline_tokens": self.mainline_tokens(),
            "mainline_messages": len(self.history()),
            "trigger_tokens": threshold,
            "context_window_tokens": window,
        }
        logger.info(
            "会话归档完成：archived=%d mainline_tokens=%d（%dms）",
            result["messages_archived"],
            result["mainline_tokens"],
            elapsed_ms(started),
        )
        return result

    def _compress_once(
        self,
        adapter: Optional[Any],
        keep_tail: int = 0,
    ) -> Optional[Dict[str, Any]]:
        session = self.memory.get_session()
        history = list(self.history())
        tail = history[-keep_tail:] if keep_tail and keep_tail > 0 else []
        victims = self._compressible(keep_tail)
        if len(victims) < MIN_SESSION_MESSAGES:
            return None
        if sum(len(str(item.get("content") or "")) for item in victims) < MIN_ARCHIVE_CHARS:
            return None

        tokens_before = self.mainline_tokens()
        logger.info(
            "归纳整段会话：messages=%d chars=%d session=%s keep_tail=%d",
            len(victims),
            sum(len(str(item.get("content") or "")) for item in victims),
            session.get("id", "")[:8],
            len(tail),
        )
        summary = self._summarize(adapter, victims)

        record = self.archive.add_record(
            brief=summary["brief"],
            overview=summary["overview"],
            detail=summary["detail"],
            raw=victims,
            topic=summary["topic"],
            behavior_changes=summary["behavior_changes"],
            source="session",
        )

        added = self.persona.add_adjustments(
            summary["behavior_changes"],
            source=f"compression:{record['id']}",
        )

        brief = record["levels"]["brief"] or _truncate(
            str(victims[-1].get("content") or ""), 80
        )
        memory_items = self._memory_items(record, summary, brief)
        added_memories = self.memory.add_memories(memory_items)

        # 会话存档完成，开始新会话（保留 keep_tail 条消息）
        new_session = self.memory.start_new_session()
        if tail:
            self.memory.replace_history(tail)

        return {
            "archive_id": record["id"],
            "messages_archived": len(victims),
            "brief": brief,
            "overview": record["levels"]["overview"],
            "behavior_changes": added,
            "memory_items": added_memories,
            "session": new_session,
            "mainline_tokens_before": tokens_before,
            "mainline_tokens_after": self.mainline_tokens(),
        }

    def _memory_items(
        self,
        record: Dict[str, Any],
        summary: Dict[str, Any],
        brief: str,
    ) -> List[str]:
        """把一次会话归档的要点写进长期记忆。"""
        date = datetime.now().strftime("%Y-%m-%d")
        topic = str(summary.get("topic") or "").strip()
        prefix = f"{date} 会话纪要"
        if topic:
            prefix += f"·{topic}"
        items = [
            _truncate(f"{prefix}：{brief}（归档 {record['id']}）", MAX_MEMORY_ITEM_CHARS)
        ]
        overview = _truncate(str(summary.get("overview") or "").strip(), 200)
        if overview and overview != brief:
            items.append(
                _truncate(f"{date} 会话概况：{overview}", MAX_MEMORY_ITEM_CHARS)
            )
        return items

    # ------------------------- 归纳 -------------------------
    def _summarize(
        self,
        adapter: Optional[Any],
        victims: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        fallback = self._fallback_summary(victims)
        if adapter is None:
            logger.warning("没有可用的 LLM，归档使用本地摘要")
            return fallback

        started = time.monotonic()
        logger.info("归档模型请求 -> messages=%d tools=0", len(victims))
        try:
            messages = [
                {"role": "system", "content": ARCHIVE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": "请归档下面这段主线对话：\n\n" + _transcript(victims),
                },
            ]
            parts: List[str] = []
            for event in adapter.stream_chat(messages, tools=None):
                if event.get("type") == "text":
                    text = str(event.get("text") or "")
                    if text:
                        parts.append(text)
            raw_text = "".join(parts)
            logger.info(
                "归档模型响应 <- text=%d chars（%dms）",
                len(raw_text),
                elapsed_ms(started),
            )
            data = _extract_json(raw_text)
        except Exception as e:  # 归档失败不应影响正常对话
            logger.exception("归档模型调用失败，使用本地摘要")
            print(f"深度记忆归档失败，使用本地摘要：{e}")
            return fallback

        if not isinstance(data, dict):
            logger.warning("归档模型返回无法解析，使用本地摘要：%s", preview(raw_text, 300))
            return fallback

        brief = _text(data.get("brief"))
        overview = _text(data.get("overview"))
        detail = _text(data.get("detail"))
        topic = _text(data.get("topic"))

        return {
            "topic": topic[:120] or fallback["topic"],
            "brief": _truncate(brief, 120) or fallback["brief"],
            "overview": _truncate(overview, 500) or fallback["overview"],
            "detail": _truncate(detail, MAX_DETAIL_CHARS) or fallback["detail"],
            "behavior_changes": _text_list(data.get("behavior_changes")),
        }

    def _fallback_summary(self, victims: List[Dict[str, Any]]) -> Dict[str, Any]:
        user_texts = [
            str(message.get("content") or "").strip()
            for message in victims
            if str(message.get("role") or "") == "user"
        ]
        all_texts = [
            str(message.get("content") or "").strip()
            for message in victims
            if str(message.get("content") or "").strip()
        ]
        last_text = all_texts[-1] if all_texts else ""
        source_text = user_texts[-1] if user_texts else last_text
        topic = _truncate(source_text.splitlines()[0], 40) if source_text else "较早的主线对话"
        brief = _truncate(source_text, 80) or "较早的一段主线对话"
        overview_parts = [
            _truncate(text, 120) for text in user_texts[-5:]
        ]
        overview = _truncate("；".join(overview_parts), 400) or brief
        detail_lines = []
        for message in victims:
            role = _ROLE_LABELS.get(
                str(message.get("role") or ""),
                str(message.get("role") or ""),
            )
            content = _truncate(str(message.get("content") or "").strip(), 200)
            if content:
                detail_lines.append(f"- {role}：{content}")
        detail = _truncate("\n".join(detail_lines), MAX_DETAIL_CHARS) or brief

        return {
            "topic": topic,
            "brief": brief,
            "overview": overview,
            "detail": detail,
            "behavior_changes": _heuristic_behavior_changes(victims),
        }
