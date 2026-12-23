"""记忆管理模块

- **长期记忆**：直接记录在这个 agent 自己的日历（``data/calendar/YYYY-MM.json``）里，事项类型为
  ``memory``，按日期保存；不再读写 ``data/memory.md``。
- **主线聊天记录**：逐条消息保存在 `data/main.json`

`data/main.json` 示例：

    {
      "version": "2.0",
      "session": {"id": "...", "started_at": "2026-12-11T16:00:00"},
      "updated_at": "2026-12-11T16:30:00",
      "messages": [
        {"id": "...", "timestamp": "...", "role": "user", "content": "你好"},
        {"id": "...", "timestamp": "...", "role": "ai", "content": "你好呀"}
      ]
    }

`main.json` 里的 `messages` 只保存**本次会话**：调用 `distill` 后，提炼结果和
被提炼的原消息按时间保存到 `data/distill/`，然后开一个新会话（`session.id` 变化）。

部分消息是程序内部事件（分叉结果、日历提醒等），带 `hidden=true`，会进入模型
上下文但不会显示在聊天页面。

旧的 ``data/memory.md`` 不会被读取或写入。
"""

import json
import re
import threading
import uuid
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .calendar import MAX_TITLE_CHARS as CALENDAR_MAX_TITLE_CHARS
from .calendar import CalendarStore
from .context_budget import estimate_tokens, truncate_to_tokens
from .storage import (
    parse_markdown_fields,
    read_json,
    write_json,
    write_text_atomic,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MEMORY_PATH = PROJECT_ROOT / "data" / "memory.md"
DEFAULT_MAIN_PATH = PROJECT_ROOT / "data" / "main.json"
# 这些是后台任务产生的“数据”，不是规则；进入模型上下文时统一用 user 角色 +
# <background_event> 包裹，system 角色只留给系统提示词和规则。
BACKGROUND_EVENT_KINDS = {
    "branch_result",
    "scheduled_task",
    "calendar_reminder",
}

_LEAKED_MESSAGE_ID_RE = re.compile(
    r"^\[消息ID：[0-9A-Za-z_-]{1,16}\]\r?\n?"
)


def _strip_leaked_message_id(text: Any) -> str:
    """去掉模型复读到正文开头的消息编号标记（标记只应存在于模型请求里）。"""
    return _LEAKED_MESSAGE_ID_RE.sub("", str(text or ""), count=1)

# ------------------------- 长期记忆的相似度 -------------------------
#
# 长期记忆是「只追加」的：归一化后完全相同的内容跳过，相似但不同的内容都保留。
# 相似度只用来在 consolidate_memories() 里报告重复，不再删除或取代旧条目；
# 用户可在日历页删除；模型通过 delete_memory 工具按 ID 删除。
_MEMORY_NOISE_RE = re.compile(
    r"[\s\u3000,，。.、;；:：!！?？~～\-—–_()（）\[\]【】「」『』\"'“”‘’]+"
)
SUPERSEDE_THRESHOLD = 0.6
_MEMORY_OMITTED_NOTE = "- （另有 {count} 条更早的事项未显示，可用 search_memory 检索）"

# 长期记忆按日期记录（日历）。新建的记忆默认记在今天。
_MEMORY_DATE_RE = re.compile(
    r"(\d{4})\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*日?"
)


def _today_iso() -> str:
    return date_cls.today().isoformat()


def _coerce_memory_date(value: Any, field: str = "日期") -> str:
    """把日期统一成 YYYY-MM-DD；空值返回空字符串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date_cls.fromisoformat(text).isoformat()
    except ValueError:
        pass
    match = _MEMORY_DATE_RE.fullmatch(text)
    if match:
        try:
            return date_cls(
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
            ).isoformat()
        except ValueError:
            pass
    raise ValueError(f"{field}格式应为 YYYY-MM-DD：{value}")


def _memory_event_parts(content: str) -> tuple:
    """把记忆内容放进日历事项：标题放预览（最多 200 字），超长时备注放原文。"""
    text = str(content or "")
    one_line = " ".join(text.split())
    if len(one_line) <= CALENDAR_MAX_TITLE_CHARS:
        title = one_line
    else:
        title = one_line[:CALENDAR_MAX_TITLE_CHARS - 1].rstrip() + "…"
    notes = text if text != title else ""
    return title, notes


def _memory_event_content(event: Dict[str, Any]) -> str:
    """从日历的记忆事项里还原完整记忆内容。"""
    notes = str(event.get("notes") or "")
    if notes:
        return notes
    return str(event.get("title") or "")


def normalize_memory_text(text: Any) -> str:
    """去掉空白与标点、转小写，用于判断两条记忆是不是同一件事。"""
    return _MEMORY_NOISE_RE.sub("", str(text or "")).lower()


def _memory_bigrams(normalized: str) -> set:
    if len(normalized) < 2:
        return {normalized} if normalized else set()
    return {normalized[i:i + 2] for i in range(len(normalized) - 1)}


def memory_similarity(left: Any, right: Any) -> float:
    """两条记忆的相似度（0~1）：字符二元组的重合系数，对「长短包含」敏感。

    用 min(集合大小) 而不是并集做分母：同一件事写成不同长度的版本（先是
    「第一站北京」，后来补成「十站完整路线」）也能被识别出是同一簇。
    """
    a, b = normalize_memory_text(left), normalize_memory_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    grams_a, grams_b = _memory_bigrams(a), _memory_bigrams(b)
    shared = len(grams_a & grams_b)
    if not shared:
        return 0.0
    return shared / min(len(grams_a), len(grams_b))


_CORE_KEYS = {
    "version",
    "created_at",
    "updated_at",
    "user_id",
    "chat_history",
    "user_preferences",
    "knowledge_base",
    "memories",
    "memory_dates",
    "relationships",
    "current_context",
}


def _default_data() -> Dict[str, Any]:
    now = datetime.now().isoformat()
    return {
        "version": "2.0",
        "created_at": now,
        "updated_at": now,
        "user_id": str(uuid.uuid4()),
        "chat_history": [],
        "user_preferences": {},
        "knowledge_base": [],
        "relationships": {},
        "current_context": {
            "mood": "neutral",
            "recent_events": [],
        },
    }


def _new_session() -> Dict[str, Any]:
    """新建一个会话标识；会话重开。"""
    now = datetime.now().isoformat()
    return {"id": str(uuid.uuid4()), "started_at": now}


def _normalize_session(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return _new_session()
    session_id = str(raw.get("id") or "").strip()
    if not session_id:
        return _new_session()
    return {
        "id": session_id,
        "started_at": str(raw.get("started_at") or ""),
    }


def _normalize_trace_steps(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """整理消息里用于展示的步骤块（思考 / 回复 / 工具调用 / 工具结果）。

    这些步骤只用于聊天页展示，不参与发给模型的消息拼装。
    """
    if not isinstance(raw, list):
        return None
    steps: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind in ("thinking", "message"):
            text = item.get("text")
            if not isinstance(text, str) or not text:
                continue
            text = _strip_leaked_message_id(text)
            if not text:
                continue
            steps.append({"type": kind, "text": text})
        elif kind == "tool_call":
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            arguments = item.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {"_value": arguments}
            steps.append({
                "type": "tool_call",
                "id": str(item.get("id") or ""),
                "name": name,
                "arguments": arguments,
            })
        elif kind == "tool_result":
            result = item.get("result")
            if not isinstance(result, str):
                result = json.dumps(result, ensure_ascii=False)
            steps.append({
                "type": "tool_result",
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "result": result,
            })
    return steps or None


def _normalize_history_entry(item: Any) -> Optional[Dict[str, Any]]:
    """整理一条主线消息。"""
    if not isinstance(item, dict):
        return None
    role = str(item.get("role") or "").strip()
    content = str(item.get("content") or "")
    if role in ("ai", "assistant"):
        content = _strip_leaked_message_id(content)
    if not role or not content:
        return None
    entry: Dict[str, Any] = {
        "id": str(item.get("id") or uuid.uuid4()),
        "timestamp": str(item.get("timestamp") or ""),
        "role": role,
        "content": content,
    }
    raw_options = item.get("options")
    if isinstance(raw_options, list):
        options = [
            str(option).strip()
            for option in raw_options
            if str(option).strip()
        ]
        if options:
            entry["options"] = options
            entry["answered"] = bool(item.get("answered", False))
    if item.get("turn_id"):
        entry["turn_id"] = str(item["turn_id"])
    if item.get("hidden"):
        entry["hidden"] = True
    for key in (
        "kind",
        "event_id",
        "task_id",
        "tool_call_id",
        "tool_name",
        "tool_call_reasoning",
        "tool_call_reasoning_field",
    ):
        if item.get(key):
            entry[key] = str(item[key])
    if isinstance(item.get("tool_arguments"), dict):
        entry["tool_arguments"] = dict(item["tool_arguments"])
    # 兼容旧数据：后台任务输出曾经以 system 角色保存，读取时归为后台数据，
    # 避免把分支结果 / 定时任务结果 / 日历提醒送进 system。
    if (
        entry.get("role") == "system"
        and entry.get("kind") in BACKGROUND_EVENT_KINDS
    ):
        entry["role"] = "user"
    steps = _normalize_trace_steps(item.get("steps"))
    if steps:
        entry["steps"] = steps
    reasoning = item.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        entry["reasoning"] = reasoning
        entry["reasoning_field"] = str(
            item.get("reasoning_field") or "reasoning_content"
        )
    return entry


def _split_sections(text: str) -> Dict[str, List[str]]:
    """按 `## 标题` 切分，第一个二级标题之前的内容放在空字符串键下"""
    sections: Dict[str, List[str]] = {"": []}
    current = ""
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return sections


def _decode_value(value: str) -> Any:
    """偏好值优先按 JSON 解析，失败则当作普通字符串"""
    text = (value or "").strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _quote(line: str) -> str:
    return f"> {line}" if line else ">"


def _strip_quote(line: str) -> str:
    if line.startswith("> "):
        return line[2:]
    if line.startswith(">"):
        return line[1:]
    return line


def _render_markdown(data: Dict[str, Any]) -> str:
    context = data.get("current_context") or {}
    lines: List[str] = ["# 记忆", ""]
    lines.append(f"- 用户 ID：{data.get('user_id', '')}")
    lines.append(f"- 创建时间：{data.get('created_at', '')}")
    lines.append(f"- 更新时间：{data.get('updated_at', '')}")
    lines.append("")

    lines.extend(["## 当前状态", ""])
    lines.append(f"- 情绪：{context.get('mood', 'neutral')}")
    lines.append("- 最近事件：")
    for event in context.get("recent_events") or []:
        lines.append(f"  - {event}")
    lines.append("")

    lines.extend(["## 用户偏好", ""])
    preferences = data.get("user_preferences") or {}
    for key, value in preferences.items():
        rendered = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False
        )
        lines.append(f"- {key}：{rendered}")
    lines.append("")

    lines.extend(["## 长期记忆", ""])
    current_date = ""
    for day, _index, text in _sorted_memory_entries(data):
        if day != current_date:
            current_date = day
            lines.append(f"### {day}")
            lines.append("")
        for line in text.splitlines() or [""]:
            lines.append(_quote(line))
        lines.append("")

    extra: Dict[str, Any] = {}
    for key in ("knowledge_base", "relationships"):
        if data.get(key):
            extra[key] = data[key]
    for key, value in data.items():
        if key not in _CORE_KEYS and value not in (None, "", [], {}):
            extra[key] = value
    if extra:
        lines.extend(
            [
                "## 附加数据",
                "",
                "```json",
                json.dumps(extra, ensure_ascii=False, indent=2),
                "```",
                "",
            ]
        )

    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return text.rstrip("\n") + "\n"


def _parse_markdown(text: str) -> Optional[Dict[str, Any]]:
    if not text.strip():
        return None

    data = _default_data()
    sections = _split_sections(text)

    header = parse_markdown_fields("\n".join(sections.pop("", [])))
    if header.get("用户 ID"):
        data["user_id"] = header["用户 ID"]
    if header.get("创建时间"):
        data["created_at"] = header["创建时间"]
    if header.get("更新时间"):
        data["updated_at"] = header["更新时间"]

    state_lines = sections.pop("当前状态", [])
    state = parse_markdown_fields("\n".join(state_lines))
    if "情绪" in state:
        data["current_context"]["mood"] = state["情绪"] or "neutral"

    events: List[str] = []
    in_events = False
    for line in state_lines:
        stripped = line.strip()
        if stripped.startswith("- 最近事件") or stripped.startswith("* 最近事件"):
            in_events = True
            continue
        if not in_events:
            continue
        if not stripped:
            continue
        match = re.match(r"^\s+[-*]\s+(.*)$", line)
        if match:
            events.append(match.group(1).strip())
        else:
            in_events = False
    data["current_context"]["recent_events"] = events

    for line in sections.pop("用户偏好", []):
        match = re.match(r"^\s*[-*]\s*([^:：]+?)\s*[:：]\s*(.*?)\s*$", line)
        if match:
            data["user_preferences"][match.group(1).strip()] = _decode_value(
                match.group(2)
            )

    memory_lines = sections.pop("长期记忆", [])
    fallback_date = _default_memory_date(data)
    memory_dates = data.setdefault("memory_dates", {})
    current_legacy_date = ""
    block: List[str] = []

    def flush_memory_block() -> None:
        nonlocal block
        if not block:
            return
        content = "\n".join(_strip_quote(line) for line in block).strip()
        block = []
        if not content:
            return
        day = current_legacy_date or _infer_memory_date(content, fallback_date)
        data["memories"].append(content)
        memory_dates[normalize_memory_text(content)] = day

    for line in memory_lines:
        stripped = line.strip()
        if stripped.startswith("###"):
            flush_memory_block()
            heading = stripped[3:].strip()
            try:
                current_legacy_date = _coerce_memory_date(heading)
            except ValueError:
                current_legacy_date = ""
            continue
        if not stripped:
            flush_memory_block()
            continue
        block.append(line)
    flush_memory_block()

    extra_text = "\n".join(sections.pop("附加数据", []))
    match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", extra_text, re.S)
    if match:
        try:
            extra = json.loads(match.group(1))
        except json.JSONDecodeError:
            extra = None
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key not in ("created_at", "updated_at", "user_id"):
                    data[key] = value

    for key in ("chat_history", "knowledge_base", "memories"):
        if not isinstance(data.get(key), list):
            data[key] = []
    if not isinstance(data.get("memory_dates"), dict):
        data["memory_dates"] = {}
    for key in ("user_preferences", "relationships", "current_context"):
        if not isinstance(data.get(key), dict):
            data[key] = _default_data()[key]
    for memory in data["memories"]:
        key = normalize_memory_text(memory)
        if not data["memory_dates"].get(key):
            data["memory_dates"][key] = _infer_memory_date(
                memory,
                _default_memory_date(data),
            )

    return data


class MemoryManager:
    """管理长期记忆（直接读写这个 agent 自己的日历）与主线聊天记录（JSON）"""

    def __init__(
        self,
        memory_path: Optional[str] = None,
        main_path: Optional[str] = None,
        calendar: Optional[CalendarStore] = None,
    ) -> None:
        self.memory_path = Path(memory_path) if memory_path else DEFAULT_MEMORY_PATH
        if main_path is not None:
            self.main_path = Path(main_path)
        elif memory_path is not None:
            self.main_path = self.memory_path.with_name("main.json")
        else:
            self.main_path = DEFAULT_MAIN_PATH
        self.calendar = calendar or CalendarStore(
            str(self.memory_path.with_name("calendar.json"))
        )
        self.memory_data: Dict[str, Any] = _default_data()
        self.session: Dict[str, Any] = _new_session()
        # 后台线程（分叉回调、定时任务、日历提醒）也会写历史，所有读写都串行化
        self._lock = threading.RLock()
        self._load()

    @staticmethod
    def _default_data() -> Dict[str, Any]:
        return _default_data()

    def _load(self) -> None:
        """加载主线聊天记录；长期记忆在日历里，不再读取记忆文件。"""
        self.memory_data = _default_data()
        history = self._read_main_history()
        if history is None:
            history = []
            self._write_main_history(history)
        self.memory_data["chat_history"] = history

    def save(self) -> None:
        """公开的保存接口"""
        self._save()

    def reload(self) -> None:
        """重新读取主线聊天记录和日历文件。"""
        self.calendar.load()
        self._load()

    def _memory_events(self) -> List[Dict[str, Any]]:
        """日历里的事项类型为 memory 的记录，按记录日期和创建时间排列。"""
        events = self.calendar.all_events(event_type="memory")
        events = [
            dict(event) for event in events
            if event.get("type") == "memory"
        ]
        events.sort(key=lambda event: (
            str(event.get("date") or ""),
            str(event.get("created_at") or ""),
            str(event.get("id") or ""),
        ))
        return events

    def get_memory_records(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """返回日历里的记忆记录：``id / date / content``。

        日期是记录日期（按日历中的那一天展示），不是事项本身发生的日期。
        """
        start_date = _coerce_memory_date(start) if str(start or "").strip() else ""
        end_date = _coerce_memory_date(end) if str(end or "").strip() else ""
        if start_date and end_date and start_date > end_date:
            raise ValueError("开始日期不能晚于结束日期")
        with self._lock:
            records: List[Dict[str, Any]] = []
            for event in self._memory_events():
                day = str(event.get("date") or "")
                content = _memory_event_content(event)
                if not content.strip():
                    continue
                if start_date and day < start_date:
                    continue
                if end_date and day > end_date:
                    continue
                records.append({
                    "id": str(event.get("id") or ""),
                    "date": day,
                    "content": content,
                })
            return records

    def get_memory_records_for_month(
        self,
        year: int,
        month: int,
    ) -> List[Dict[str, Any]]:
        """返回某个月份的记忆记录（按记录日期筛选）。"""
        try:
            year_value = int(year)
            month_value = int(month)
        except (TypeError, ValueError) as e:
            raise ValueError("年份和月份必须是整数") from e
        if not 1 <= month_value <= 12:
            raise ValueError("月份应为 1-12")
        first = date_cls(year_value, month_value, 1)
        next_month = date_cls(
            first.year + (1 if first.month == 12 else 0),
            1 if first.month == 12 else first.month + 1,
            1,
        )
        return self.get_memory_records(
            start=first.isoformat(),
            end=(next_month - timedelta(days=1)).isoformat(),
        )

    def delete_memory(self, memory_id: str) -> Dict[str, Any]:
        """按 ID 删除日历里的一条记忆（供日历页和 delete_memory 工具调用）。"""
        target = str(memory_id or "").strip()
        if not target:
            raise ValueError("缺少记忆 ID")
        with self._lock:
            event = self.calendar.get_event(target)
            if event is None or event.get("type") != "memory":
                raise ValueError(f"找不到记忆：{target}")
            content = _memory_event_content(event)
            day = str(event.get("date") or "")
            self.calendar.delete_event(target)
            return {
                "ok": True,
                "id": target,
                "memory": {"id": target, "date": day, "content": content},
            }

    def _read_main_history(self) -> Optional[List[Dict[str, Any]]]:
        """读取 main.json；文件不存在返回 None"""
        if not self.main_path.exists():
            return None
        raw = read_json(self.main_path)
        if isinstance(raw, dict):
            self.session = _normalize_session(raw.get("session"))
            messages = raw.get("messages")
        else:
            messages = raw
        if not isinstance(messages, list):
            return []
        history: List[Dict[str, Any]] = []
        for item in messages:
            entry = _normalize_history_entry(item)
            if entry is not None:
                history.append(entry)
        return history

    def _write_main_history(self, history: List[Dict[str, Any]]) -> None:
        with self._lock:
            try:
                write_json(
                    self.main_path,
                    {
                        "version": "2.0",
                        "session": self.session,
                        "updated_at": datetime.now().isoformat(),
                        "messages": history,
                    },
                    mode=0o600,
                )
            except OSError as e:
                print(f"保存聊天记录失败：{e}")

    def _save_memory(self) -> None:
        """长期记忆在日历里；这里不再写记忆文件。"""
        with self._lock:
            self.memory_data["updated_at"] = datetime.now().isoformat()

    def _save_history(self) -> None:
        self._write_main_history(self.memory_data.get("chat_history", []))

    def _save(self) -> None:
        self._save_memory()
        self._save_history()

    def _new_entry(self, role: str, content: str) -> Dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now().isoformat(),
            "role": role,
            "content": content,
        }

    def append_message(
        self,
        role: str,
        content: str,
        turn_id: Optional[str] = None,
        kind: Optional[str] = None,
        hidden: bool = False,
        **extra: Any,
    ) -> Dict[str, Any]:
        """添加单条消息（role 为 user / ai / system）

        ``hidden=True`` 表示这是程序内部事件：会进入模型上下文，但不显示在聊天页。
        """
        with self._lock:
            if role == "user" and not hidden:
                self._mark_pending_ask_answered()
            if role in ("ai", "assistant"):
                content = _strip_leaked_message_id(content)
            entry = self._new_entry(role, content)
            if turn_id:
                entry["turn_id"] = turn_id
            if kind:
                entry["kind"] = str(kind)
            if hidden:
                entry["hidden"] = True
            for key, value in extra.items():
                if value is not None:
                    entry[key] = value
            if "steps" in entry:
                steps = _normalize_trace_steps(entry["steps"])
                if steps:
                    entry["steps"] = steps
                else:
                    entry.pop("steps", None)
            self.memory_data.setdefault("chat_history", []).append(entry)
            self._save_history()
            return entry

    def append_ask(
        self,
        question: str,
        options: List[str],
        turn_id: Optional[str] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        reasoning: Optional[str] = None,
        reasoning_field: Optional[str] = None,
    ) -> Dict[str, Any]:
        """记录一次提问；用户回答后由 append_message 标记为已答"""
        with self._lock:
            entry = self._new_entry("ai", _strip_leaked_message_id(question))
            entry["options"] = list(options)
            entry["answered"] = False
            if turn_id:
                entry["turn_id"] = turn_id
            normalized = _normalize_trace_steps(steps)
            if normalized:
                entry["steps"] = normalized
            if reasoning:
                entry["reasoning"] = str(reasoning)
                entry["reasoning_field"] = str(
                    reasoning_field or "reasoning_content"
                )
            self.memory_data.setdefault("chat_history", []).append(entry)
            self._save_history()
            return entry

    def _mark_pending_ask_answered(self) -> None:
        """把最近一条未回答的提问标记为已答"""
        for entry in reversed(self.memory_data.get("chat_history", [])):
            if entry.get("options") and not entry.get("answered"):
                entry["answered"] = True
                return

    # ------------------------- 消息提炼 -------------------------
    def resolve_distill_range(
        self,
        keep_latest: int = 0,
    ) -> Dict[str, Any]:
        """按「最后保留几条」选出要提炼的前缀连续消息。

        消息编号是程序内部使用的，不需要（也不应该）交给模型处理。
        """
        try:
            latest = int(keep_latest)
        except (TypeError, ValueError) as e:
            raise ValueError(
                "keep_latest 必须是非负整数"
            ) from e
        if latest < 0:
            raise ValueError("keep_latest 不能为负数")
        with self._lock:
            history = self.memory_data.get("chat_history", [])
            if not isinstance(history, list):
                raise ValueError("对话历史不可用")
            total = len(history)
            start = 0
            end = total - latest - 1
            if total == 0 or start > end:
                raise ValueError(
                    f"没有可提炼的消息：主线共 {total} 条，"
                    f"保留最后 {latest} 条后为空"
                )
            entries = history[start:end + 1]
            return {
                "start": start,
                "end": end,
                "entries": entries,
                "ids": [str(entry.get("id") or "") for entry in entries],
            }

    def append_chat(self, user_message: str, ai_response: str = "") -> List[Dict[str, Any]]:
        """添加一轮对话：分别记录用户消息和 AI 回复"""
        with self._lock:
            entries: List[Dict[str, Any]] = []
            if user_message:
                self._mark_pending_ask_answered()
                entries.append(self._new_entry("user", user_message))
            if ai_response:
                entries.append(
                    self._new_entry(
                        "ai",
                        _strip_leaked_message_id(ai_response),
                    )
                )
            if entries:
                self.memory_data.setdefault("chat_history", []).extend(entries)
                self._save_history()
            return entries

    def archive_main_history(self, archive_dir: Optional[Path] = None) -> Optional[Path]:
        """把当前主线聊天记录备份到归档目录

        返回归档文件路径；没有可备份的历史时返回 None。
        同一秒内重复备份会自动追加序号，避免覆盖。
        """
        history = self.memory_data.get("chat_history", [])
        if not isinstance(history, list) or not history:
            return None
        target_dir = Path(archive_dir) if archive_dir else self.main_path.parent / "archive"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = target_dir / f"main-{stamp}.json"
            counter = 1
            while path.exists():
                path = target_dir / f"main-{stamp}-{counter}.json"
                counter += 1
            write_json(
                path,
                {
                    "version": "1.0",
                    "archived_at": datetime.now().isoformat(),
                    "messages": history,
                },
                mode=0o600,
            )
            return path
        except OSError as e:
            print(f"备份聊天记录失败：{e}")
            return None

    def clear_history(self) -> None:
        """清空主线聊天记录并开一个新会话（长期记忆不受影响）"""
        self.start_new_session()

    def start_new_session(
        self,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """开一个新会话并换一个新的 session.id。

        ``history`` 为空时清空本次会话；传消息列表时把它作为新会话的初始消息
        （提炼时把最后保留的几条带进新会话）。只写一次 main.json。
        """
        with self._lock:
            self.session = _new_session()
            new_history = list(history) if history else []
            self.memory_data["chat_history"] = new_history
            self._write_main_history(new_history)
            return dict(self.session)

    def get_session(self) -> Dict[str, Any]:
        """返回当前会话标识（id / started_at）。"""
        with self._lock:
            return dict(self.session)

    def replace_history(self, history: List[Dict[str, Any]]) -> None:
        """整体替换主线聊天记录。"""
        with self._lock:
            self.memory_data["chat_history"] = list(history)
            self._write_main_history(self.memory_data["chat_history"])

    def get_recent_history(self, limit: int = 10) -> List[Dict]:
        """获取最近的对话历史"""
        with self._lock:
            history = self.memory_data.get("chat_history", [])
            if not isinstance(history, list):
                return []
            if limit is None or limit <= 0:
                return list(history)
            return list(history[-limit:])

    def get_visible_history(
        self,
        limit: int = 0,
        include_hidden: bool = False,
    ) -> List[Dict]:
        """获取聊天页要显示的历史；默认过滤程序内部事件（hidden）。

        ``include_hidden=True`` 时会把分叉结果、定时任务结果、自动轮次触发词
        一并返回，聊天页用单独的“后台消息”样式展示它们。
        """
        history = [
            entry
            for entry in self.get_recent_history(limit=0)
            if include_hidden or not entry.get("hidden")
        ]
        if limit and limit > 0:
            history = history[-limit:]
        return history

    def render_memory_block(self, max_tokens: Optional[int] = None) -> str:
        """把记忆渲染成文本块（供页面预览与统计使用，不含时间戳等易变字段）。

        只包含用户偏好、最近事件和长期记忆，情绪等每轮都会变的内容不进入
        上下文，保证这段文本逐字节稳定。

        预算不够时**保住最新的记忆**：偏好和最近事件始终保留，长期记忆从最新
        一条往前装，剩下的旧记忆不进上下文（它们还在日历里，可以用
        search_memory 检索到），并在块尾注明还有多少条没显示。输出顺序仍按
        写入先后（旧 -> 新），读起来是顺着的时间线。
        """
        fixed: List[str] = []
        preferences = self.memory_data.get("user_preferences") or {}
        for key, value in preferences.items():
            rendered = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False
            )
            rendered = " ".join(str(rendered).split())
            if rendered:
                fixed.append(f"- 偏好·{key}：{rendered}")

        events = (self.memory_data.get("current_context") or {}).get("recent_events") or []
        for event in events:
            text = " ".join(str(event or "").split())
            if text:
                fixed.append(f"- 最近事件：{text}")

        memories: List[str] = []
        for record in self.get_memory_records():
            text = " ".join(str(record.get("content") or "").split())
            if text:
                memories.append(f"- 事项：{text}")

        if not fixed and not memories:
            return ""
        header = "## 记忆（记录的事项）"
        if max_tokens is None:
            return f"{header}\n" + "\n".join(fixed + memories)

        budget = max(0, int(max_tokens) - estimate_tokens(header) - 1)
        if budget <= 0:
            return ""

        # 先给“还有多少条没显示”的提示留出位置，免得塞满预算后提示说不出口。
        reserve = estimate_tokens(_MEMORY_OMITTED_NOTE.format(count=99))
        item_budget = budget - reserve if budget > reserve + 40 else budget

        # 从最新一条往前装：装不下就停，剩下的都算“没显示”。
        picked: List[str] = []  # 最新的在前
        dropped = 0
        for index in range(len(memories) - 1, -1, -1):
            trial = fixed + list(reversed(picked + [memories[index]]))
            if estimate_tokens("\n".join(trial)) > item_budget:
                dropped = index + 1
                break
            picked.append(memories[index])

        chosen = list(reversed(picked))
        if not chosen and memories:
            # 最新一条都塞不下：宁可截断它，也不能让上下文里只剩旧记忆。
            remaining = item_budget - (
                estimate_tokens("\n".join(fixed)) if fixed else 0
            )
            if remaining > 16:
                chosen = [truncate_to_tokens(memories[-1], remaining)]
                dropped = len(memories) - 1

        body = fixed + chosen
        if dropped > 0:
            body.append(_MEMORY_OMITTED_NOTE.format(count=dropped))
        if not body:
            return ""
        return f"{header}\n" + "\n".join(body)

    def add_memories(
        self,
        items: List[Any],
        date: Optional[str] = None,
    ) -> List[str]:
        """批量添加长期记忆，跳过空内容和完全重复的内容。

        记忆按日期记录（默认今天）；这里只追加，不删除已有记忆。删除由
        日历页或 delete_memory 工具按 ID 进行。
        """
        base_date = _coerce_memory_date(date) if str(date or "").strip() else ""
        with self._lock:
            added: List[str] = []
            for raw in items:
                if isinstance(raw, dict):
                    text = " ".join(str(raw.get("content") or "").split())
                    raw_date = raw.get("date") or base_date
                else:
                    text = " ".join(str(raw or "").split())
                    raw_date = base_date
                if not text:
                    continue
                if self.add_memory(text, date=raw_date or None) == "saved":
                    added.append(text)
            return added

    def consolidate_memories(self) -> Dict[str, Any]:
        """只检查重复的记忆条目，不删除任何内容。

        这里不再自动合并或删掉条目；发现相似条目时只把它们列出来，方便
        用户到日历页或让模型通过 delete_memory 处理。
        """
        with self._lock:
            records = self.get_memory_records()
            memories = [str(item.get("content") or "") for item in records]
            count = len(memories)
            parent = list(range(count))

            def find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for i in range(count):
                for j in range(i + 1, count):
                    if memory_similarity(memories[i], memories[j]) >= SUPERSEDE_THRESHOLD:
                        root_i, root_j = find(i), find(j)
                        if root_i != root_j:
                            parent[root_i] = root_j

            clusters: Dict[int, List[int]] = {}
            for index in range(count):
                clusters.setdefault(find(index), []).append(index)

            groups: List[Dict[str, Any]] = []
            for members in sorted(clusters.values(), key=lambda group: max(group)):
                if len(members) > 1:
                    groups.append({
                        "entries": [memories[i] for i in members],
                        "dates": [records[i].get("date", "") for i in members],
                    })
            return {
                "before": count,
                "after": count,
                "merged_groups": 0,
                "duplicate_groups": len(groups),
                "groups": groups,
                "changed": False,
                "note": "这里只检查重复，不会自动删除或合并；可在日历页或通过 delete_memory 删除",
            }

    def get_context_window(self, max_messages: int = 50) -> str:
        """获取适合模型输入的历史上下文文本"""
        history = self.memory_data.get("chat_history", [])
        recent = history[-max_messages:] if max_messages > 0 else history
        return "\n".join(f"[{h['role']}] {h['content']}" for h in recent)

    def set_user_preference(self, key: str, value: Any) -> None:
        """设置用户偏好"""
        with self._lock:
            self.memory_data.setdefault("user_preferences", {})[key] = value
            self._save_memory()

    def get_user_preference(self, key: str, default: Any = None) -> Any:
        """获取用户偏好"""
        return self.memory_data.get("user_preferences", {}).get(key, default)

    def add_memory(self, memory: str, date: Optional[str] = None) -> str:
        """在这个 agent 自己的日历里添加一条记忆；完全重复的内容跳过，不删除旧条目。

        返回 'saved'（新保存）或 'duplicate'（已存在，跳过）。
        """
        text = " ".join(str(memory or "").split())
        if not text:
            raise ValueError("记忆内容不能为空")
        record_date = (
            _coerce_memory_date(date)
            if str(date or "").strip()
            else _today_iso()
        )
        with self._lock:
            records = self.get_memory_records()
            normalized = normalize_memory_text(text)
            if any(
                normalize_memory_text(record.get("content") or "") == normalized
                for record in records
            ):
                return "duplicate"
            title, notes = _memory_event_parts(text)
            self.calendar.add_event(
                title=title,
                date=record_date,
                time="",
                notes=notes,
                remind_minutes=0,
                event_type="memory",
            )
            return "saved"

    def replace_memory(self, keyword: str, new_content: str) -> Dict[str, Any]:
        """用唯一关键词定位一条旧记忆，原地替换成新内容。

        keyword 必须恰好命中一条记忆：0 条或多条命中时不做任何修改，
        返回候选列表让调用方缩小范围，避免误改。只改内容，不删除其他记忆；
        如果新内容已经存在于另一条记忆，拒绝修改。
        """
        key = str(keyword or "").strip()
        text = str(new_content or "").strip()
        if not key:
            raise ValueError("replaces 关键词不能为空")
        if not text:
            raise ValueError("新记忆内容不能为空")
        with self._lock:
            records = self.get_memory_records()
            matches = [
                i for i, record in enumerate(records)
                if key.lower() in str(record.get("content") or "").lower()
            ]
            if not matches:
                return {
                    "ok": False,
                    "error": f"没有记忆包含「{key}」，请先用 search_memory 核对关键词",
                    "matches": [],
                }
            if len(matches) > 1:
                return {
                    "ok": False,
                    "error": f"「{key}」命中 {len(matches)} 条记忆，请用更具体的关键词只命中要修改的那条",
                    "matches": [
                        str(records[i].get("content") or "")[:120]
                        for i in matches[:10]
                    ],
                }
            idx = matches[0]
            target = records[idx]
            old = str(target.get("content") or "")
            if old.strip() == text:
                return {"ok": True, "replaced": False, "note": "新内容与旧记忆相同，无需修改"}
            if any(
                str(record.get("content") or "").strip() == text
                for j, record in enumerate(records)
                if j != idx
            ):
                return {
                    "ok": False,
                    "error": "新内容已经存在于另一条记忆，未做修改（可到日历页或用 delete_memory 删除旧条目）",
                }
            title, notes = _memory_event_parts(text)
            self.calendar.update_event(
                str(target.get("id") or ""),
                title=title,
                notes=notes,
            )
            return {"ok": True, "replaced": True, "old": old, "saved": text}

    def get_memories(self) -> List[str]:
        """获取所有记忆"""
        return [
            str(record.get("content") or "")
            for record in self.get_memory_records()
        ]

    def get_memories_about(self, keyword: str) -> List[str]:
        """获取与特定关键词相关的记忆"""
        memories = self.get_memories()
        return [m for m in memories if keyword.lower() in str(m).lower()]

    def get_user_id(self) -> str:
        """获取用户 ID"""
        user_id = self.memory_data.get("user_id")
        if not user_id:
            user_id = str(uuid.uuid4())
            self.memory_data["user_id"] = user_id
            self._save_memory()
        return user_id

    def update_context(self, **kwargs: Any) -> None:
        """更新当前上下文"""
        with self._lock:
            context = self.memory_data.setdefault("current_context", {})
            for key, value in kwargs.items():
                context[key] = value
            self._save_memory()

    def read_file(self, file_path: str) -> str:
        """读取文件内容"""
        path = Path(file_path)
        if path.exists() and path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                print(f"读取文件失败：{e}")
        return ""

    def write_file(self, file_path: str, content: str) -> bool:
        """写入文件内容"""
        try:
            path = Path(file_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            return True
        except OSError as e:
            print(f"写入文件失败：{e}")
            return False

    def append_to_file(self, file_path: str, content: str, mode: str = "a") -> bool:
        """追加或写入文件"""
        try:
            path = Path(file_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, mode, encoding="utf-8") as f:
                f.write(content)
            return True
        except OSError as e:
            print(f"操作文件失败：{e}")
            return False

    def list_files(self, directory: str = ".") -> List[str]:
        """列出目录中的所有文件"""
        full_path = Path(directory)
        if full_path.exists() and full_path.is_dir():
            return [
                str(p.relative_to(full_path))
                for p in full_path.iterdir()
                if p.is_file()
            ]
        return []

    def edit_file(self, file_path: str, old_string: str, new_string: str) -> bool:
        """在文件中替换字符串"""
        try:
            content = self.read_file(file_path)
            if old_string in content:
                new_content = content.replace(old_string, new_string, 1)
                return self.write_file(file_path, new_content)
            return False
        except Exception as e:
            print(f"编辑文件失败：{e}")
            return False


# 全局实例
_global_memory: Optional[MemoryManager] = None


def get_memory() -> MemoryManager:
    """获取全局记忆管理器实例"""
    global _global_memory
    if _global_memory is None:
        _global_memory = MemoryManager()
    return _global_memory


def consolidate_memory_file(path: Optional[str] = None) -> Dict[str, Any]:
    """检查日历里的重复长期记忆（只报告，不删除）。"""
    manager = MemoryManager(memory_path=path)
    return manager.consolidate_memories()


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else None
    report = consolidate_memory_file(target)
    print(
        f"长期记忆：{report['before']} 条，发现 "
        f"{report.get('duplicate_groups', 0)} 组相似条目（未删除；可在日历页或由模型删除）"
    )
    for group in report.get("groups", []):
        print("- 相似条目：")
        for entry in group["entries"]:
            print(f"  · {entry[:80]}")
