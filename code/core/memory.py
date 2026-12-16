"""
记忆管理模块

- **长期记忆**：只记重要内容（用户偏好、长期记忆、当前状态），保存在 `data/memory.md`
- **主线聊天记录**：逐条消息保存在 `data/main.json`

`data/memory.md` 示例：

    # 记忆

    - 用户 ID：89a7f9fe-...
    - 创建时间：2026-12-11T15:02:41
    - 更新时间：2026-12-11T16:30:00

    ## 当前状态

    - 情绪：neutral
    - 最近事件：

    ## 用户偏好

    - 称呼：小明

    ## 长期记忆

    > 用户喜欢喝咖啡。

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

`main.json` 里的 `messages` 只保存**本次会话**：记忆压缩会把整段会话归档到
`data/deep_memory/`，把要点写进人格与记忆，然后开一个新会话（`session.id` 变化、
`messages` 清空）。

部分消息是程序内部事件（分叉结果、日历提醒等），带 `hidden=true`，会进入模型
上下文但不会显示在聊天页面。

旧文件不会被读取或自动迁移。
"""

import copy
import json
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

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
# <background_event> 包裹，system 角色只留给系统提示词和工具规则。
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

_CORE_KEYS = {
    "version",
    "created_at",
    "updated_at",
    "user_id",
    "chat_history",
    "user_preferences",
    "knowledge_base",
    "memories",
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
        "memories": [],
        "relationships": {},
        "current_context": {
            "mood": "neutral",
            "recent_events": [],
        },
    }


def _new_session() -> Dict[str, Any]:
    """新建一个会话标识；压缩后会话重开。"""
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

    这些步骤只用于聊天页展示，不参与发给模型的消息拼装，也不计入会话压缩。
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


def _normalize_history_entry(
    item: Any,
    depth: int = 0,
) -> Optional[Dict[str, Any]]:
    """整理一条主线消息；提炼消息的 ``sourceMsg`` 树会递归整理。"""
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
        "archive_id",
        "brief",
        "event_id",
        "task_id",
        "tool_call_id",
        "tool_name",
        "tool_call_reasoning",
        "tool_call_reasoning_field",
        "instruction",
    ):
        if item.get(key):
            entry[key] = str(item[key])
    if isinstance(item.get("tool_arguments"), dict):
        entry["tool_arguments"] = dict(item["tool_arguments"])
    if item.get("content_count") is not None:
        try:
            entry["content_count"] = int(item["content_count"])
        except (TypeError, ValueError):
            pass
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
    # 提炼消息：原消息按树形嵌套保存在 sourceMsg 里（递归）。
    raw_sources = item.get("sourceMsg")
    if isinstance(raw_sources, list) and depth < 20:
        sources: List[Dict[str, Any]] = []
        for raw_source in raw_sources:
            normalized = _normalize_history_entry(raw_source, depth + 1)
            if normalized is not None:
                sources.append(normalized)
        if sources:
            entry["sourceMsg"] = sources
    return entry


def _iter_source_messages(entry: Any, depth: int = 0):
    """深度优先遍历一条消息的 sourceMsg 树，逐条产出被提炼掉的原消息。

    与 _normalize_history_entry 共用 20 层深度上限，避免异常数据导致无限递归。
    """
    if not isinstance(entry, dict) or depth >= 20:
        return
    sources = entry.get("sourceMsg")
    if not isinstance(sources, list):
        return
    for source in sources:
        if not isinstance(source, dict):
            continue
        yield {
            "content": str(source.get("content", "")),
            "role": str(source.get("role", "unknown")),
            "timestamp": str(source.get("timestamp", "")),
            "depth": depth + 1,
            "summary_id": str(entry.get("id", "")),
            "summary_brief": str(entry.get("brief", "")),
        }
        yield from _iter_source_messages(source, depth + 1)


def _clean_message_token(raw: Any) -> str:
    """去掉模型复制消息编号时可能带上的装饰符。"""
    text = str(raw or "").strip()
    text = re.sub(
        r"^(?:消息\s*ID\s*[:：]|消息ID\s*[:：]|msg\s*[:：])",
        "",
        text,
        flags=re.I,
    )
    return text.strip().strip("[]【】<>#\"'“”‘’ \t\r\n").strip()


def _resolve_message_position(history: List[Dict[str, Any]], token: str) -> int:
    """按完整 id 或唯一前缀找到顶层消息的位置。"""
    needle = _clean_message_token(token).lower()
    if not needle:
        raise ValueError("消息编号不能为空")
    exact = [
        index
        for index, entry in enumerate(history)
        if str(entry.get("id") or "").lower() == needle
    ]
    if exact:
        return exact[0]
    matches = [
        index
        for index, entry in enumerate(history)
        if str(entry.get("id") or "").lower().startswith(needle)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"消息编号前缀不唯一：{token}")
    raise ValueError(f"找不到消息：{token}")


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
    for memory in data.get("memories") or []:
        text = str(memory)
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

    raw_memories = "\n".join(sections.pop("长期记忆", [])).strip()
    for block in re.split(r"\n\s*\n", raw_memories):
        content = "\n".join(_strip_quote(line) for line in block.splitlines()).strip()
        if content:
            data["memories"].append(content)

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
    for key in ("user_preferences", "relationships", "current_context"):
        if not isinstance(data.get(key), dict):
            data[key] = _default_data()[key]

    return data


class MemoryManager:
    """管理长期记忆（Markdown）与主线聊天记录（JSON）"""

    def __init__(
        self,
        memory_path: Optional[str] = None,
        main_path: Optional[str] = None,
    ) -> None:
        self.memory_path = Path(memory_path) if memory_path else DEFAULT_MEMORY_PATH
        if main_path is not None:
            self.main_path = Path(main_path)
        elif memory_path is not None:
            self.main_path = self.memory_path.with_name("main.json")
        else:
            self.main_path = DEFAULT_MAIN_PATH
        self.memory_data: Dict[str, Any] = _default_data()
        self.session: Dict[str, Any] = _new_session()
        # 后台线程（分叉回调、定时任务、日历提醒）也会写历史，所有读写都串行化
        self._lock = threading.RLock()
        self._load()

    @staticmethod
    def _default_data() -> Dict[str, Any]:
        return _default_data()

    def _load(self) -> None:
        """加载 memory.md 和 main.json；缺失时创建默认文件，不做迁移"""
        if self.memory_path.exists():
            try:
                text = self.memory_path.read_text(encoding="utf-8")
            except OSError as e:
                print(f"加载记忆数据失败：{e}，将使用新的记忆数据")
                self.memory_data = _default_data()
                self.memory_data["chat_history"] = self._read_main_history() or []
                self._save_memory()
                return
            try:
                parsed = _parse_markdown(text)
            except Exception as e:  # 手动编辑出错时不要让服务起不来
                print(f"解析记忆文件失败：{e}，将使用新的记忆数据")
                parsed = None
            if parsed is None:
                self.memory_data = _default_data()
                self.memory_data["chat_history"] = self._read_main_history() or []
                self._save_memory()
                return
            self.memory_data = parsed
        else:
            self.memory_data = _default_data()
            self._save_memory()

        history = self._read_main_history()
        if history is None:
            history = []
            self._write_main_history(history)
        self.memory_data["chat_history"] = history

    def save(self) -> None:
        """公开的保存接口"""
        self._save()

    def reload(self) -> None:
        """从磁盘重新读取（手动编辑文件后调用）"""
        self._load()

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
        """把重要记忆渲染成 Markdown 并原子写入"""
        with self._lock:
            self.memory_data["updated_at"] = datetime.now().isoformat()
            try:
                write_text_atomic(self.memory_path, _render_markdown(self.memory_data))
            except OSError as e:
                print(f"保存记忆数据失败：{e}")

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

    # ------------------------- 消息提炼（树形原消息） -------------------------
    def resolve_distill_targets(self, message_ids: List[str]) -> Dict[str, Any]:
        """校验要提炼的消息：必须是顶层消息里连续的一段。

        返回 ``start`` / ``end``（顶层下标）、按历史顺序排列的 ``entries``
        与 ``ids``；校验失败抛 ``ValueError``。
        """
        with self._lock:
            history = self.memory_data.get("chat_history", [])
            if not isinstance(history, list):
                raise ValueError("对话历史不可用")
            positions: List[int] = []
            seen = set()
            for raw in message_ids or []:
                token = _clean_message_token(raw).lower()
                if not token or token in seen:
                    continue
                seen.add(token)
                position = _resolve_message_position(history, raw)
                positions.append(position)
            if not positions:
                raise ValueError("没有可提炼的消息")
            positions.sort()
            if positions != list(range(positions[0], positions[-1] + 1)):
                raise ValueError(
                    "只能提炼连续的一段消息；请选择相邻的消息编号"
                )
            entries = [history[index] for index in positions]
            return {
                "start": positions[0],
                "end": positions[-1],
                "entries": entries,
                "ids": [str(entry.get("id") or "") for entry in entries],
            }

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

    def distill_messages(
        self,
        message_ids: List[str],
        summary: str,
        *,
        reasoning: str = "",
        reasoning_field: str = "",
        instruction: str = "",
        content_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """用提炼结果替换连续的一段顶层消息。

        原消息完整保留在新消息的 ``sourceMsg`` 里（可多层嵌套），顶层只留下
        提炼后的摘要，模型上下文与压缩估算都只看得到摘要。``summary`` /
        ``instruction`` 由调用方生成，``content_count`` 记录这次提炼覆盖的原消息数量。
        """
        text = str(summary or "").strip()
        text = _strip_leaked_message_id(text).strip()
        if not text:
            raise ValueError("提炼结果不能为空")
        with self._lock:
            target = self.resolve_distill_targets(message_ids)
            history = self.memory_data.get("chat_history", [])
            entry = self._new_entry("ai", text)
            entry["kind"] = "distill"
            if instruction:
                entry["instruction"] = str(instruction)
            try:
                count_value = (
                    len(target["entries"])
                    if content_count is None
                    else int(content_count)
                )
            except (TypeError, ValueError):
                count_value = len(target["entries"])
            if count_value < 0:
                raise ValueError("content_count 不能为负数")
            entry["content_count"] = count_value
            entry["sourceMsg"] = copy.deepcopy(target["entries"])
            steps: List[Dict[str, Any]] = []
            if reasoning:
                steps.append({"type": "thinking", "text": str(reasoning)})
            steps.append({"type": "message", "text": text})
            normalized = _normalize_trace_steps(steps)
            if normalized:
                entry["steps"] = normalized
            if reasoning:
                entry["reasoning"] = str(reasoning)
                entry["reasoning_field"] = str(
                    reasoning_field or "reasoning_content"
                )
            history[target["start"]:target["end"] + 1] = [entry]
            self.memory_data["chat_history"] = history
            self._save_history()
            return entry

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

    def start_new_session(self) -> Dict[str, Any]:
        """开一个新会话：清空本次会话消息，换一个新的 session.id。"""
        with self._lock:
            self.session = _new_session()
            self.memory_data["chat_history"] = []
            self._write_main_history([])
            return dict(self.session)

    def get_session(self) -> Dict[str, Any]:
        """返回当前会话标识（id / started_at）。"""
        with self._lock:
            return dict(self.session)

    def replace_history(self, history: List[Dict[str, Any]]) -> None:
        """整体替换主线聊天记录（记忆压缩后使用）"""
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

    def search_source_messages(
        self,
        query: str,
        limit: int = 10,
    ) -> List[Dict]:
        """在提炼消息的 sourceMsg 树里检索被提炼掉的原消息。

        distill 之后原文沉进 sourceMsg，顶层只剩一条摘要；而
        get_recent_history 是纯切片，搜不到树里的内容。这个方法补上
        这个洞，让被提炼掉的原文还能被召回。
        """
        needle = str(query or "").strip().lower()
        if not needle:
            return []
        limit = max(1, limit)
        with self._lock:
            history = list(self.memory_data.get("chat_history") or [])
        results: List[Dict[str, Any]] = []
        # 从最近的消息往前找：越近的原文越可能还有用。
        for entry in reversed(history):
            if len(results) >= limit:
                break
            for found in _iter_source_messages(entry):
                if needle in found["content"].lower():
                    results.append(found)
                    if len(results) >= limit:
                        break
        return results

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
        """把记忆渲染成注入上下文的文本块（不含时间戳等易变字段）。

        只包含用户偏好、最近事件和长期记忆，情绪等每轮都会变的内容不进入
        上下文，保证没有压缩时这段文本逐字节稳定。
        """
        lines: List[str] = []
        preferences = self.memory_data.get("user_preferences") or {}
        for key, value in preferences.items():
            rendered = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False
            )
            rendered = " ".join(str(rendered).split())
            if rendered:
                lines.append(f"- 偏好·{key}：{rendered}")

        events = (self.memory_data.get("current_context") or {}).get("recent_events") or []
        for event in events:
            text = " ".join(str(event or "").split())
            if text:
                lines.append(f"- 最近事件：{text}")

        for memory in self.memory_data.get("memories") or []:
            text = " ".join(str(memory or "").split())
            if text:
                lines.append(f"- 事项：{text}")

        if not lines:
            return ""
        header = "## 记忆（记录的事项）"
        body = "\n".join(lines)
        if max_tokens is None:
            return f"{header}\n{body}"
        budget = max(0, int(max_tokens) - estimate_tokens(header) - 1)
        if budget <= 0:
            return ""
        return f"{header}\n{truncate_to_tokens(body, budget)}"

    def add_memories(self, items: List[str]) -> List[str]:
        """批量添加长期记忆，自动去重并跳过空内容。"""
        with self._lock:
            existing = {str(item) for item in self.memory_data.get("memories") or []}
            added: List[str] = []
            for raw in items:
                text = str(raw or "").strip()
                if not text or text in existing:
                    continue
                self.memory_data.setdefault("memories", []).append(text)
                existing.add(text)
                added.append(text)
            if added:
                self._save_memory()
            return added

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

    def add_memory(self, memory: str) -> None:
        """添加重要记忆"""
        with self._lock:
            self.memory_data.setdefault("memories", []).append(memory)
            self._save_memory()

    def get_memories(self) -> List[str]:
        """获取所有记忆"""
        return self.memory_data.get("memories", [])

    def get_memories_about(self, keyword: str) -> List[str]:
        """获取与特定关键词相关的记忆"""
        memories = self.memory_data.get("memories", [])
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
