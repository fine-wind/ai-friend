"""对话记录（唯一主会话 + 历史归档）的 SQLite 存储。

所有会话都在 ``data/friend.db`` 的 ``sessions`` 与 ``messages`` 两张表里：

- ``sessions.kind``：``live`` 只有唯一的主会话 ``main``（聊天只使用它），
  ``archive`` 是只读的历史会话。旧版本遗留的并行 live 会话会在首次启动时转成
  ``archive``，不会丢消息。主会话 / 历史会话就用 ``id == 'main'`` 和 ``kind``
  区分，历史会话按时间排序。
- ``sessions.deleted_at``：逻辑删除时间。非空表示已删除，默认查询与模型工具都看不到；
  只有设置页的「已删除会话」页面能看到，并由用户手动彻底删除。
- ``messages.data``：单条消息的完整 JSON（steps / reasoning / attachments /
  options 等展示字段全部保留），其余列用于排序、计数与搜索。

旧版的 ``data/main.json``、``data/sessions/*.json`` 和 ``data/archive/*.json`` 会在
首次打开数据库时迁移进来，迁移完把旧文件改名为 ``*.migrated``。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .sqlite_store import (
    DEFAULT_DB_PATH,
    connection,
    ensure_schema,
    escape_like,
    get_meta,
    lock_for,
    set_meta,
    transaction,
)
from .storage import read_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAIN_PATH = PROJECT_ROOT / "data" / "main.json"

BACKGROUND_EVENT_KINDS = {
    "branch_result",
    "scheduled_task",
    "calendar_reminder",
}

_LEAKED_MESSAGE_ID_RE = re.compile(
    r"^\[消息ID：[0-9A-Za-z_-]{1,16}\]\r?\n?"
)
_STAMP_RE = re.compile(r"main-(\d{8})-(\d{6})")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_AUTO_PROMPT_PREFIXES = ("查一下最近事项", "请帮我查一下最近事项")
_TITLE_MAX_CHARS = 48
_PREVIEW_MAX_CHARS = 120
_SEARCH_SNIPPET_CHARS = 300

SESSION_KIND_LIVE = "live"
SESSION_KIND_ARCHIVE = "archive"


# ------------------------- 文本工具 -------------------------
def collapse_whitespace(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def shorten_text(text: Any, limit: int) -> str:
    collapsed = collapse_whitespace(text)
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "…"


def looks_like_auto_prompt(text: Any) -> bool:
    collapsed = collapse_whitespace(text)
    return any(collapsed.startswith(prefix) for prefix in _AUTO_PROMPT_PREFIXES)


def strip_leaked_message_id(text: Any) -> str:
    """去掉模型复读到正文开头的消息编号标记（标记只应存在于模型请求里）。"""
    return _LEAKED_MESSAGE_ID_RE.sub("", str(text or ""), count=1)


def extract_title(messages: Sequence[Dict[str, Any]]) -> str:
    """从消息里选一个会话标题：第一条真正由用户发送的可见消息。"""

    def visible(entry: Dict[str, Any]) -> bool:
        return not entry.get("hidden") and entry.get("kind") != "auto_trigger"

    for entry in messages:
        if not visible(entry) or entry.get("role") != "user":
            continue
        content = collapse_whitespace(entry.get("content"))
        if content and not looks_like_auto_prompt(content):
            return shorten_text(content, _TITLE_MAX_CHARS)
    return "新会话" if any(visible(entry) for entry in messages) else "未命名会话"


def normalize_trace_steps(raw: Any) -> Optional[List[Dict[str, Any]]]:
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
            text = strip_leaked_message_id(text)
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


def normalize_history_entry(item: Any) -> Optional[Dict[str, Any]]:
    """整理一条可继续会话的消息；保留全部展示字段（steps / attachments 等）。"""
    if not isinstance(item, dict):
        return None
    role = str(item.get("role") or "").strip()
    content = str(item.get("content") or "")
    if role in ("ai", "assistant"):
        content = strip_leaked_message_id(content)
    if not role:
        return None
    if not content and not item.get("attachments") and not item.get("options"):
        return None
    entry: Dict[str, Any] = dict(item)
    entry["id"] = str(item.get("id") or uuid.uuid4())
    entry["timestamp"] = str(item.get("timestamp") or "")
    entry["role"] = "ai" if role in ("ai", "assistant") else role
    entry["content"] = content
    raw_options = item.get("options")
    if isinstance(raw_options, list):
        options = [
            str(option).strip() for option in raw_options if str(option).strip()
        ]
        if options:
            entry["options"] = options
            entry["answered"] = bool(item.get("answered", False))
        else:
            entry.pop("options", None)
    for key in (
        "turn_id",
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
    if item.get("hidden"):
        entry["hidden"] = True
    else:
        entry.pop("hidden", None)
    if isinstance(item.get("tool_arguments"), dict):
        entry["tool_arguments"] = dict(item["tool_arguments"])
    # 兼容旧数据：后台任务输出曾经以 system 角色保存，读取时归为后台数据。
    if (
        entry.get("role") == "system"
        and entry.get("kind") in BACKGROUND_EVENT_KINDS
    ):
        entry["role"] = "user"
    steps = normalize_trace_steps(item.get("steps"))
    if steps:
        entry["steps"] = steps
    else:
        entry.pop("steps", None)
    reasoning = item.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        entry["reasoning"] = reasoning
        entry["reasoning_field"] = str(
            item.get("reasoning_field") or "reasoning_content"
        )
    else:
        entry.pop("reasoning", None)
        entry.pop("reasoning_field", None)
    return entry


def normalize_archived_message(item: Any, index: int) -> Optional[Dict[str, Any]]:
    """整理一条归档消息：尽量保留原字段，只做必要的角色 / 类型整理。"""
    if not isinstance(item, dict):
        return None
    entry = dict(item)
    role = str(entry.get("role") or "").strip()
    if not role:
        return None
    if role == "assistant":
        role = "ai"
    kind = str(entry.get("kind") or "")
    if role == "system" and kind in BACKGROUND_EVENT_KINDS:
        role = "user"
    entry["role"] = role
    content = entry.get("content")
    entry["content"] = "" if content is None else str(content)
    if not entry.get("id"):
        entry["id"] = f"archived-{index + 1}"
    entry["id"] = str(entry["id"])
    if not isinstance(entry.get("timestamp"), str):
        entry["timestamp"] = ""
    return entry


TOOL_ROLE = "tool"
TOOL_STEP_TYPES = ("tool_call", "tool_result")


def _tool_step_content(step: Dict[str, Any]) -> str:
    """工具调用行的 content 摘要（仅供直接查库时使用，搜索默认不含工具行）。"""
    step_type = str(step.get("type") or "")
    name = str(step.get("name") or "").strip()
    if step_type == "tool_call":
        arguments = step.get("arguments")
        text = (
            json.dumps(arguments, ensure_ascii=False)
            if arguments is not None
            else ""
        )
        summary = f"{name} {text}".strip()
    else:
        summary = str(step.get("result") or "")
        if name:
            summary = f"{name}: {summary}"
    return shorten_text(summary, 300)


def _expand_entry(
    entry: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Tuple[int, Dict[str, Any]]]]:
    """把一条消息拆成「消息行 + 工具调用行」。

    返回（存库用的消息，[(原 steps 下标, 工具 step)]）。消息行里的 steps 只保留
    非工具步骤，并记下原 steps 总数 ``step_count``，读取时据此把工具步骤按原
    位置拼回去。没有工具步骤时原样返回。
    """
    steps = entry.get("steps")
    if not isinstance(steps, list):
        return entry, []
    kept: List[Any] = []
    tool_steps: List[Tuple[int, Dict[str, Any]]] = []
    for index, step in enumerate(steps):
        if (
            isinstance(step, dict)
            and str(step.get("type") or "") in TOOL_STEP_TYPES
        ):
            tool_steps.append((index, step))
        else:
            kept.append(step)
    if not tool_steps:
        return entry, []
    stored = dict(entry)
    stored["steps"] = kept
    stored["step_count"] = len(steps)
    return stored, tool_steps


def _merge_tool_steps(
    entry: Dict[str, Any],
    tool_steps: Sequence[Tuple[int, Dict[str, Any]]],
) -> Dict[str, Any]:
    """把独立存放的工具调用行按原下标拼回消息的 steps（还原成拆分前的格式）。"""
    entry = dict(entry)
    step_count = entry.pop("step_count", None)
    if not isinstance(step_count, int) or step_count <= 0:
        return entry
    kept = entry.get("steps")
    if not isinstance(kept, list):
        kept = []
    tool_indices = {index for index, _ in tool_steps}
    positions = [i for i in range(step_count) if i not in tool_indices]
    full: List[Any] = [None] * step_count
    for position, step in zip(positions, kept):
        full[position] = step
    for index, step in tool_steps:
        if 0 <= index < step_count:
            full[index] = step
    steps = [step for step in full if step is not None]
    if steps:
        entry["steps"] = steps
    else:
        entry.pop("steps", None)
    return entry


def reassemble_entries(
    parsed_items: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """把按 seq 顺序读出的行数据还原成消息列表（工具行拼回所属消息）。

    工具调用行总是紧跟在所属消息行之后；遇到孤儿工具行（前面没有带
    ``step_count`` 的消息）时直接丢弃。旧格式数据没有工具行，原样通过。
    """
    messages: List[Dict[str, Any]] = []
    pending_entry: Optional[Dict[str, Any]] = None
    pending_tools: List[Tuple[int, Dict[str, Any]]] = []
    for parsed in parsed_items:
        if not isinstance(parsed, dict):
            continue
        if (
            str(parsed.get("role") or "") == TOOL_ROLE
            and "step_index" in parsed
        ):
            step = parsed.get("step")
            try:
                index = int(parsed.get("step_index"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if isinstance(step, dict) and pending_entry is not None:
                pending_tools.append((index, step))
            continue
        if pending_entry is not None:
            messages.append(_merge_tool_steps(pending_entry, pending_tools))
            pending_entry = None
            pending_tools = []
        step_count = parsed.get("step_count")
        if isinstance(step_count, int) and step_count > 0:
            pending_entry = parsed
            pending_tools = []
        else:
            parsed.pop("step_count", None)
            messages.append(parsed)
    if pending_entry is not None:
        messages.append(_merge_tool_steps(pending_entry, pending_tools))
    return messages


def _message_columns(entry: Dict[str, Any]) -> tuple:
    return (
        str(entry.get("id") or uuid.uuid4()),
        str(entry.get("role") or ""),
        str(entry.get("content") or ""),
        str(entry.get("timestamp") or ""),
        1 if entry.get("hidden") else 0,
        str(entry.get("kind") or ""),
        json.dumps(entry, ensure_ascii=False),
    )


def _unique_entries(
    messages: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    seen: set = set()
    result: List[Dict[str, Any]] = []
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        message_id = str(entry.get("id") or uuid.uuid4())
        base = message_id
        suffix = 2
        while message_id in seen:
            message_id = f"{base}-{suffix}"
            suffix += 1
        seen.add(message_id)
        entry["id"] = message_id
        result.append(entry)
    return result


class ConversationStore:
    """会话与消息的 SQLite 存储（唯一主会话 / 只读历史归档统一存放）。"""

    def __init__(
        self,
        db_path: Optional[str] = None,
        legacy_dir: Optional[str] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.legacy_dir = (
            Path(legacy_dir) if legacy_dir else self.db_path.parent
        )
        ensure_schema(self.db_path)
        self._lock = lock_for(self.db_path)
        self._migrate_legacy()

    def import_pending_legacy(self) -> None:
        """若数据目录里又出现了旧版 JSON 会话文件，就再迁移一次。"""
        directory = self.legacy_dir
        try:
            if not directory.is_dir():
                return
            main_file = directory / "main.json"
            sessions_dir = directory / "sessions"
            archive_dir = directory / "archive"
            has_files = main_file.is_file()
            if not has_files and sessions_dir.is_dir():
                has_files = any(sessions_dir.glob("*.json"))
            if not has_files and archive_dir.is_dir():
                has_files = any(archive_dir.glob("*.json"))
            if has_files:
                self._migrate_legacy()
        except OSError:
            return

    # ------------------------- 旧 JSON 迁移 -------------------------
    @staticmethod
    def _archived_at_from_name(path: Path, raw: Dict[str, Any]) -> str:
        value = str(raw.get("archived_at") or "").strip()
        if value:
            return value
        match = _STAMP_RE.search(path.stem)
        if not match:
            return ""
        stamp = match.group(1) + match.group(2)
        try:
            return datetime.strptime(stamp, "%Y%m%d%H%M%S").isoformat()
        except ValueError:
            return ""

    def _migrate_legacy(self) -> None:
        key = "conversations_migrated"
        with self._lock, connection(self.db_path) as conn:
            legacy_dir = self.legacy_dir
            pending_renames: List[Tuple[Path, Path]] = []
            with transaction(conn):
                # 主会话
                main_path = legacy_dir / "main.json"
                if main_path.is_file():
                    raw = read_json(main_path)
                    if isinstance(raw, dict) or isinstance(raw, list):
                        self._import_live_file(conn, "main", main_path, raw)
                        pending_renames.append(
                            (main_path, main_path.with_name(main_path.name + ".migrated"))
                        )
                # 并行会话
                sessions_dir = legacy_dir / "sessions"
                if sessions_dir.is_dir():
                    for path in sorted(sessions_dir.glob("*.json")):
                        if not path.is_file():
                            continue
                        sid = path.stem
                        if not _SAFE_ID_RE.fullmatch(sid):
                            continue
                        raw = read_json(path)
                        if not isinstance(raw, (dict, list)):
                            continue
                        if self._import_live_file(conn, sid, path, raw):
                            pending_renames.append(
                                (path, path.with_name(path.name + ".migrated"))
                            )
                # 历史归档
                archive_dir = legacy_dir / "archive"
                if archive_dir.is_dir():
                    for path in sorted(archive_dir.glob("*.json")):
                        if not path.is_file():
                            continue
                        raw = read_json(path)
                        if isinstance(raw, list):
                            raw = {"messages": raw}
                        if not isinstance(raw, dict) or not isinstance(
                            raw.get("messages"), list
                        ):
                            continue
                        messages = [
                            entry
                            for i, item in enumerate(raw.get("messages") or [])
                            if (entry := normalize_archived_message(item, i)) is not None
                        ]
                        archived_at = self._archived_at_from_name(path, raw)
                        inserted = self._insert_session(
                            conn,
                            session_id=path.stem,
                            kind=SESSION_KIND_ARCHIVE,
                            title=extract_title(messages),
                            started_at=str(raw.get("started_at") or ""),
                            archived_at=archived_at,
                            created_at=archived_at,
                            updated_at=archived_at,
                            memory_session_id="",
                            meta={},
                        )
                        if inserted:
                            self._insert_messages(conn, path.stem, messages)
                        pending_renames.append(
                            (path, path.with_name(path.name + ".migrated"))
                        )
                set_meta(conn, key, "1")
            # 提交后再重命名旧文件，失败也不重复导入（有 meta 标记）。
            for source, target in pending_renames:
                try:
                    source.replace(target)
                except OSError as e:  # pragma: no cover - 文件系统异常
                    print(f"重命名旧会话文件失败：{source}：{e}")

    def _import_live_file(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        path: Path,
        raw: Any,
    ) -> bool:
        if isinstance(raw, dict):
            session_raw = raw.get("session")
            messages_raw = raw.get("messages")
            updated_at = str(raw.get("updated_at") or "")
        elif isinstance(raw, list):
            session_raw = None
            messages_raw = raw
            updated_at = ""
        else:
            return False
        if not isinstance(messages_raw, list):
            return False
        messages = [
            entry
            for item in messages_raw
            if (entry := normalize_history_entry(item)) is not None
        ]
        if isinstance(session_raw, dict):
            started_at = str(session_raw.get("started_at") or "")
            memory_session_id = str(session_raw.get("id") or "")
        else:
            started_at = ""
            memory_session_id = ""
        now = datetime.now().isoformat()
        inserted = self._insert_session(
            conn,
            session_id=session_id,
            kind=SESSION_KIND_LIVE,
            title=extract_title(messages),
            started_at=started_at or now,
            archived_at="",
            created_at=started_at or now,
            updated_at=updated_at or start_at_or_now(started_at),
            memory_session_id=memory_session_id or str(uuid.uuid4()),
            meta={"migrated_from": path.name},
        )
        if inserted:
            self._insert_messages(conn, session_id, messages)
        return True

    # ------------------------- 会话 -------------------------
    @staticmethod
    def valid_session_id(session_id: str) -> bool:
        text = str(session_id or "").strip()
        return bool(text) and bool(_SAFE_ID_RE.fullmatch(text)) and text not in (".", "..")

    def get_session_row(
        self,
        session_id: str,
        *,
        include_deleted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        target = str(session_id or "").strip()
        if not target:
            return None
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (target,)
            ).fetchone()
        if row is None:
            return None
        if row["deleted_at"] and not include_deleted:
            return None
        return self._row_to_session(row)

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        try:
            meta = json.loads(data.get("meta") or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        data["meta"] = meta
        data["archived"] = data.get("kind") == SESSION_KIND_ARCHIVE
        return data

    def _insert_session(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        kind: str,
        title: str = "",
        started_at: str = "",
        archived_at: str = "",
        created_at: str = "",
        updated_at: str = "",
        deleted_at: str = "",
        memory_session_id: str = "",
        meta: Optional[Dict[str, Any]] = None,
    ) -> bool:
        now = datetime.now().isoformat()
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO sessions(
                id, kind, title, started_at, archived_at, created_at,
                updated_at, deleted_at, memory_session_id, meta
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                session_id,
                kind,
                title,
                started_at or now,
                archived_at,
                created_at or now,
                updated_at or now,
                deleted_at,
                memory_session_id,
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )
        return cur.rowcount > 0

    def ensure_live_session(
        self,
        session_id: str,
        *,
        memory_session_id: Optional[str] = None,
        started_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """确保 live 会话存在；已存在时原样返回（不复活已删除会话）。"""
        sid = str(session_id or "").strip()
        if not self.valid_session_id(sid):
            raise ValueError(f"无效的会话 id：{session_id}")
        now = datetime.now().isoformat()
        with self._lock, connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (sid,)
            ).fetchone()
            if row is not None:
                if row["deleted_at"]:
                    raise ValueError(f"会话已删除：{sid}")
                return self._row_to_session(row)
            with transaction(conn):
                self._insert_session(
                    conn,
                    session_id=sid,
                    kind=SESSION_KIND_LIVE,
                    title="",
                    started_at=started_at or now,
                    created_at=now,
                    updated_at=now,
                    memory_session_id=memory_session_id or str(uuid.uuid4()),
                    meta={},
                )
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (sid,)
            ).fetchone()
            return self._row_to_session(row)

    def ensure_main_session(self) -> Dict[str, Any]:
        """确保唯一的主会话 ``main`` 存在；已存在时原样返回。

        只有这里会新建主会话：第一次打开（数据库里还没有 ``main``），或者用户
        逻辑删除了旧的主会话（旧行改名成 ``deleted-main-<时间>`` 留在回收站，
        新建一条空白 ``main``）。
        """
        with self._lock, connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = 'main'"
            ).fetchone()
            if row is not None and not row["deleted_at"]:
                return self._row_to_session(row)
            with transaction(conn):
                if row is not None:
                    now = datetime.now().isoformat()
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                    tombstone = f"deleted-main-{stamp}"
                    counter = 1
                    while conn.execute(
                        "SELECT 1 FROM sessions WHERE id = ?", (tombstone,)
                    ).fetchone() is not None:
                        tombstone = f"deleted-main-{stamp}-{counter}"
                        counter += 1
                    title = str(row["title"] or "")
                    if not title:
                        entries: List[Dict[str, Any]] = []
                        for item in conn.execute(
                            "SELECT data FROM messages WHERE session_id = 'main' ORDER BY seq"
                        ).fetchall():
                            try:
                                parsed = json.loads(item["data"] or "{}")
                            except (TypeError, ValueError):
                                continue
                            if (
                                isinstance(parsed, dict)
                                and str(parsed.get("role") or "") != TOOL_ROLE
                            ):
                                entries.append(parsed)
                        title = extract_title(entries)
                    # 外键 ON UPDATE CASCADE 会把 messages.session_id 一起改掉。
                    conn.execute(
                        """
                        UPDATE sessions
                        SET id = ?, kind = 'archive', title = ?, archived_at = ?,
                            updated_at = ?, memory_session_id = ''
                        WHERE id = 'main'
                        """,
                        (tombstone, title, now, now),
                    )
                now = datetime.now().isoformat()
                self._insert_session(
                    conn,
                    session_id="main",
                    kind=SESSION_KIND_LIVE,
                    title="",
                    started_at=now,
                    created_at=now,
                    updated_at=now,
                    memory_session_id=str(uuid.uuid4()),
                    meta={},
                )
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = 'main'"
            ).fetchone()
            return self._row_to_session(row)

    def start_new_main_conversation(self) -> Dict[str, Any]:
        """发送 ``/new``：把当前主会话归档为历史会话，并重置为空白主会话。

        - 当前主会话的全部消息复制成一条 ``kind=archive`` 的历史会话行；
        - ``main`` 本身仍是同一行，但清空消息、换新的 ``memory_session_id`` 和
          ``started_at``，成为一条全新的空白主会话。

        主会话当前没有消息时不创建空的历史行，但仍会重置主会话标识。
        """
        with self._lock, connection(self.db_path) as conn:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM sessions WHERE id = 'main'"
                ).fetchone()
                if row is None or row["deleted_at"]:
                    raise ValueError("找不到主会话")
                messages: List[Dict[str, Any]] = []
                parsed_items: List[Dict[str, Any]] = []
                for item in conn.execute(
                    "SELECT data FROM messages WHERE session_id = 'main' ORDER BY seq"
                ).fetchall():
                    try:
                        entry = json.loads(item["data"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    if isinstance(entry, dict):
                        parsed_items.append(entry)
                # 工具调用行拼回消息，归档后仍是完整的消息列表。
                messages = reassemble_entries(parsed_items)
                now = datetime.now().isoformat()
                archived_id = ""
                if messages:
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                    base = f"main-{stamp}"
                    archived_id = base
                    counter = 1
                    while conn.execute(
                        "SELECT 1 FROM sessions WHERE id = ?", (archived_id,)
                    ).fetchone() is not None:
                        archived_id = f"{base}-{counter}"
                        counter += 1
                    self._insert_session(
                        conn,
                        session_id=archived_id,
                        kind=SESSION_KIND_ARCHIVE,
                        title=extract_title(messages),
                        started_at=str(row["started_at"] or now),
                        archived_at=now,
                        created_at=now,
                        updated_at=now,
                        memory_session_id="",
                        meta={"source_session": "main"},
                    )
                    self._insert_messages(conn, archived_id, messages)
                conn.execute("DELETE FROM messages WHERE session_id = 'main'")
                conn.execute(
                    "UPDATE sessions SET title = '', started_at = ?, updated_at = ?, "
                    "memory_session_id = ? WHERE id = 'main'",
                    (now, now, str(uuid.uuid4())),
                )
            archived_summary = (
                self._summary_from_row(
                    conn, self._row_to_session(
                        conn.execute(
                            "SELECT * FROM sessions WHERE id = ?", (archived_id,)
                        ).fetchone()
                    )
                )
                if archived_id
                else None
            )
        return {
            "archived_session_id": archived_id or None,
            "archived_messages": len(messages),
            "archived": archived_summary,
            "session_id": "main",
        }

    def update_session_fields(self, session_id: str, **fields: Any) -> None:
        allowed = {
            "title",
            "started_at",
            "archived_at",
            "updated_at",
            "deleted_at",
            "memory_session_id",
            "kind",
            "meta",
        }
        updates: List[str] = []
        values: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "meta":
                value = json.dumps(value or {}, ensure_ascii=False)
            updates.append(f"{key} = ?")
            values.append(value)
        if not updates:
            return
        values.append(str(session_id))
        with self._lock, connection(self.db_path) as conn:
            conn.execute(
                f"UPDATE sessions SET {', '.join(updates)} WHERE id = ?",
                values,
            )

    def touch_session(self, session_id: str, when: Optional[str] = None) -> None:
        self.update_session_fields(
            session_id, updated_at=when or datetime.now().isoformat()
        )

    # ------------------------- 消息 -------------------------
    def _insert_messages(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        messages: Sequence[Dict[str, Any]],
    ) -> None:
        rows = []
        seq = 0
        for entry in _unique_entries(messages):
            message_id = str(entry.get("id") or uuid.uuid4())
            stored_entry, tool_steps = _expand_entry(entry)
            _, role, content, timestamp, hidden, kind, data = (
                _message_columns(stored_entry)
            )
            rows.append(
                (session_id, message_id, seq, role, content, timestamp, hidden, kind, data)
            )
            seq += 1
            if not tool_steps:
                continue
            entry_timestamp = str(entry.get("timestamp") or "")
            for index, step in tool_steps:
                step_type = str(step.get("type") or "")
                tool_data = {
                    "role": TOOL_ROLE,
                    "kind": step_type,
                    "step_index": index,
                    "step": step,
                    "parent_id": message_id,
                    "timestamp": entry_timestamp,
                }
                rows.append(
                    (
                        session_id,
                        f"{message_id}#t{index}",
                        seq,
                        TOOL_ROLE,
                        _tool_step_content(step),
                        entry_timestamp,
                        1,
                        step_type,
                        json.dumps(tool_data, ensure_ascii=False),
                    )
                )
                seq += 1
        if rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO messages(
                    session_id, id, seq, role, content, timestamp,
                    hidden, kind, data
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                rows,
            )

    def replace_messages(
        self,
        session_id: str,
        messages: Sequence[Dict[str, Any]],
    ) -> None:
        """整体替换一个会话的消息（当前会话每次保存时调用）。"""
        sid = str(session_id or "").strip()
        if not sid:
            return
        now = datetime.now().isoformat()
        with self._lock, connection(self.db_path) as conn:
            with transaction(conn):
                conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
                self._insert_messages(conn, sid, messages)
                title = extract_title(messages) if messages else ""
                conn.execute(
                    "UPDATE sessions SET updated_at = ?, title = ? WHERE id = ?",
                    (now, title, sid),
                )

    def load_messages(
        self,
        session_id: str,
        *,
        include_hidden: bool = True,
    ) -> List[Dict[str, Any]]:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT data FROM messages WHERE session_id = ? ORDER BY seq",
                (str(session_id),),
            ).fetchall()
        parsed_items: List[Dict[str, Any]] = []
        for row in rows:
            try:
                entry = json.loads(row["data"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(entry, dict):
                parsed_items.append(entry)
        # 工具调用行在这里拼回所属消息的 steps，调用方看到的始终是一条条完整消息。
        messages = reassemble_entries(parsed_items)
        if not include_hidden:
            messages = [
                entry for entry in messages if not entry.get("hidden")
            ]
        return messages

    @staticmethod
    def _message_counts(conn: sqlite3.Connection, session_id: str) -> Dict[str, Any]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN hidden = 0 AND kind != 'auto_trigger' THEN 1 ELSE 0 END)
                    AS visible,
                MAX(CASE WHEN hidden = 0 AND kind != 'auto_trigger' THEN timestamp END)
                    AS last_visible_at
            FROM messages WHERE session_id = ? AND role != 'tool'
            """,
            (session_id,),
        ).fetchone()
        total = int(row["total"] or 0)
        visible = int(row["visible"] or 0)
        last_at = str(row["last_visible_at"] or "")
        if total and not last_at:
            last = conn.execute(
                "SELECT MAX(timestamp) AS last_at FROM messages "
                "WHERE session_id = ? AND role != 'tool'",
                (session_id,),
            ).fetchone()
            last_at = str(last["last_at"] or "")
        return {"total": total, "visible": visible, "last_at": last_at}

    @staticmethod
    def _preview(conn: sqlite3.Connection, session_id: str) -> str:
        row = conn.execute(
            """
            SELECT content FROM messages
            WHERE session_id = ? AND hidden = 0 AND kind != 'auto_trigger'
              AND role != 'tool'
            ORDER BY seq DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        if row is not None and str(row["content"] or "").strip():
            return shorten_text(row["content"], _PREVIEW_MAX_CHARS)
        row = conn.execute(
            "SELECT content FROM messages "
            "WHERE session_id = ? AND role != 'tool' ORDER BY seq DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if row is not None:
            return shorten_text(row["content"], _PREVIEW_MAX_CHARS)
        return ""

    def _summary_from_row(
        self, conn: sqlite3.Connection, row: Dict[str, Any]
    ) -> Dict[str, Any]:
        counts = self._message_counts(conn, row["id"])
        title = str(row.get("title") or "")
        if not title or title == "未命名会话":
            messages = self.load_messages(row["id"])
            title = extract_title(messages)
        preview = self._preview(conn, row["id"])
        updated_at = str(row.get("updated_at") or "")
        archived_at = str(row.get("archived_at") or "")
        return {
            "id": row["id"],
            "session_id": row["id"],
            "title": title or "未命名会话",
            "preview": preview,
            "message_count": counts["visible"],
            "total_messages": counts["total"],
            "last_message_at": counts["last_at"],
            "started_at": str(row.get("started_at") or ""),
            "archived_at": archived_at,
            "created_at": str(row.get("created_at") or ""),
            "updated_at": updated_at or archived_at,
            "deleted_at": str(row.get("deleted_at") or ""),
            "kind": row.get("kind") or SESSION_KIND_LIVE,
            "archived": row.get("kind") == SESSION_KIND_ARCHIVE,
            "memory_session_id": str(row.get("memory_session_id") or ""),
        }

    def summarize_session(
        self,
        session_id: str,
        *,
        include_deleted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (str(session_id),)
            ).fetchone()
            if row is None:
                return None
            if row["deleted_at"] and not include_deleted:
                return None
            return self._summary_from_row(conn, self._row_to_session(row))

    def list_sessions(
        self,
        *,
        kind: Optional[str] = None,
        deleted: Optional[bool] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """列出会话摘要。

        ``deleted=None`` 只返回未删除；``deleted=True`` 只返回已删除；
        ``deleted=False`` 同 None。``kind`` 可筛选 live / archive。
        """
        clauses: List[str] = []
        params: List[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if deleted is True:
            clauses.append("deleted_at != ''")
        elif deleted is False or deleted is None:
            clauses.append("deleted_at = ''")
        sql = "SELECT * FROM sessions"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with connection(self.db_path) as conn:
            rows = [
                self._row_to_session(row)
                for row in conn.execute(sql, params).fetchall()
            ]
            summaries = [self._summary_from_row(conn, row) for row in rows]
        if deleted is True:
            summaries.sort(
                key=lambda item: (
                    str(item.get("deleted_at") or ""),
                    str(item.get("updated_at") or ""),
                    str(item.get("id") or ""),
                ),
                reverse=True,
            )
        else:
            summaries.sort(
                key=lambda item: (
                    str(item.get("archived_at") or item.get("updated_at") or ""),
                    str(item.get("last_message_at") or ""),
                    str(item.get("id") or ""),
                ),
                reverse=True,
            )
        if limit is not None and limit > 0:
            summaries = summaries[:limit]
        return summaries

    def list_deleted_sessions(self) -> List[Dict[str, Any]]:
        return self.list_sessions(deleted=True)

    # ------------------------- 归档 / 逻辑删除 -------------------------
    def archive_session(
        self,
        session_id: str,
        *,
        messages: Optional[Sequence[Dict[str, Any]]] = None,
        archived_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """把当前会话的消息复制成一个归档会话；不删除或修改源会话。"""
        sid = str(session_id or "").strip()
        if messages is None:
            messages = self.load_messages(sid)
        messages = [dict(entry) for entry in messages if isinstance(entry, dict)]
        if not messages:
            return None
        with self._lock, connection(self.db_path) as conn:
            with transaction(conn):
                source = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (sid,)
                ).fetchone()
                if source is None:
                    return None
                now = archived_at or datetime.now().isoformat()
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                prefix = "main" if sid == "main" else sid
                base = f"{prefix}-{stamp}"
                archive_id = base
                counter = 1
                while conn.execute(
                    "SELECT 1 FROM sessions WHERE id = ?", (archive_id,)
                ).fetchone() is not None:
                    archive_id = f"{base}-{counter}"
                    counter += 1
                self._insert_session(
                    conn,
                    session_id=archive_id,
                    kind=SESSION_KIND_ARCHIVE,
                    title=extract_title(messages),
                    started_at=str(source["started_at"] or ""),
                    archived_at=now,
                    created_at=now,
                    updated_at=now,
                    memory_session_id="",
                    meta={"source_session": sid},
                )
                self._insert_messages(conn, archive_id, messages)
            summary = self._summary_from_row(
                conn,
                self._row_to_session(
                    conn.execute(
                        "SELECT * FROM sessions WHERE id = ?", (archive_id,)
                    ).fetchone()
                ),
            )
        return summary

    def soft_delete_session(self, session_id: str) -> Dict[str, Any]:
        """逻辑删除一个会话：只写入 deleted_at，消息仍保留在数据库里。"""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("缺少会话 id")
        now = datetime.now().isoformat()
        with self._lock, connection(self.db_path) as conn:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (sid,)
                ).fetchone()
                if row is None or row["deleted_at"]:
                    raise ValueError(f"找不到会话：{sid}")
                title = str(row["title"] or "")
                if not title:
                    counts = self._message_counts(conn, sid)
                    if counts["total"]:
                        title = extract_title(self.load_messages(sid))
                conn.execute(
                    "UPDATE sessions SET deleted_at = ?, title = ?, updated_at = ? WHERE id = ?",
                    (now, title, now, sid),
                )
            summary = self._summary_from_row(
                conn,
                self._row_to_session(
                    conn.execute(
                        "SELECT * FROM sessions WHERE id = ?", (sid,)
                    ).fetchone()
                ),
            )
        return summary

    def hard_delete_session(
        self,
        session_id: str,
        *,
        require_deleted: bool = True,
    ) -> Dict[str, Any]:
        """彻底删除一个已逻辑删除的会话（消息随外键级联删除）。"""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("缺少会话 id")
        with self._lock, connection(self.db_path) as conn:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (sid,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"找不到会话：{sid}")
                if require_deleted and not row["deleted_at"]:
                    raise ValueError("只能彻底删除已在回收站里的会话")
                summary = self._summary_from_row(
                    conn, self._row_to_session(row)
                )
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        return summary

    # ------------------------- 搜索 -------------------------
    @staticmethod
    def _match_clause(terms: Sequence[str]) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        for term in terms:
            clauses.append("m.content LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(term)}%")
        return (" AND ".join(clauses) if clauses else "1=1"), params

    def search_messages(
        self,
        terms: Sequence[str],
        *,
        limit: int = 10,
        offset: int = 0,
        include_deleted: bool = False,
        include_hidden: bool = True,
        kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """在消息正文里做多关键词 AND 搜索（最新消息在前）。"""
        terms = [str(term) for term in terms if str(term).strip()]
        if not terms:
            return {
                "ok": True,
                "terms": [],
                "total": 0,
                "returned": 0,
                "offset": 0,
                "has_more": False,
                "matches": [],
            }
        where, params = self._match_clause(terms)
        # 工具调用行单独成行后不参与正文搜索，保持搜索结果与拆分前一致。
        where += " AND m.role != 'tool'"
        extra: List[str] = []
        if not include_deleted:
            extra.append("s.deleted_at = ''")
        if not include_hidden:
            extra.append("m.hidden = 0")
        if kind:
            extra.append("s.kind = ?")
            params.append(kind)
        condition = f"WHERE {where}" + (
            " AND " + " AND ".join(extra) if extra else ""
        )
        total = 0
        matches: List[Dict[str, Any]] = []
        try:
            limit_value = max(1, int(limit))
        except (TypeError, ValueError):
            limit_value = 10
        try:
            offset_value = max(0, int(offset))
        except (TypeError, ValueError):
            offset_value = 0
        with connection(self.db_path) as conn:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM messages m "
                    "JOIN sessions s ON s.id = m.session_id " + condition,
                    params,
                ).fetchone()["n"]
            )
            rows = conn.execute(
                """
                SELECT m.session_id, m.id AS message_id, m.role, m.content,
                       m.timestamp, m.hidden, m.kind AS message_kind,
                       s.title AS session_title, s.kind AS session_kind,
                       s.archived_at, s.deleted_at
                FROM messages m JOIN sessions s ON s.id = m.session_id
                """
                + condition
                + " ORDER BY m.timestamp DESC, m.seq DESC, m.session_id DESC "
                  "LIMIT ? OFFSET ?",
                params + [limit_value, offset_value],
            ).fetchall()
            title_cache: Dict[str, str] = {}
            for row in rows:
                sid = str(row["session_id"])
                title = str(row["session_title"] or "")
                if not title:
                    if sid not in title_cache:
                        title = extract_title(self.load_messages(sid))
                        title_cache[sid] = title
                    else:
                        title = title_cache[sid]
                content = str(row["content"] or "")
                truncated = len(content) > _SEARCH_SNIPPET_CHARS
                snippet = shorten_text(content, _SEARCH_SNIPPET_CHARS) if truncated else content
                matches.append({
                    "session_id": sid,
                    "session_title": title or "未命名会话",
                    "archived": row["session_kind"] == SESSION_KIND_ARCHIVE,
                    "message_id": str(row["message_id"]),
                    "role": str(row["role"] or ""),
                    "timestamp": str(row["timestamp"] or ""),
                    "hidden": bool(row["hidden"]),
                    "kind": str(row["message_kind"] or ""),
                    "content": snippet,
                    "truncated": truncated,
                })
        return {
            "ok": True,
            "terms": terms,
            "total": total,
            "returned": len(matches),
            "offset": offset_value,
            "limit": limit_value,
            "has_more": offset_value + len(matches) < total,
            "matches": matches,
        }

    def search_sessions(
        self,
        terms: Sequence[str],
        *,
        limit: int = 20,
        include_deleted: bool = False,
        kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按消息正文搜索会话，返回带命中片段的会话摘要列表。"""
        terms = [str(term) for term in terms if str(term).strip()]
        if not terms:
            return {"total": 0, "total_matches": 0, "sessions": []}
        where, params = self._match_clause(terms)
        # 工具调用行单独成行后不参与正文搜索，保持搜索结果与拆分前一致。
        where += " AND m.role != 'tool'"
        extra = [] if include_deleted else ["s.deleted_at = ''"]
        if kind:
            extra.append("s.kind = ?")
            params.append(kind)
        condition = f"WHERE {where}" + (
            " AND " + " AND ".join(extra) if extra else ""
        )
        try:
            limit_value = max(1, int(limit))
        except (TypeError, ValueError):
            limit_value = 20
        with connection(self.db_path) as conn:
            grouped = conn.execute(
                """
                SELECT m.session_id, COUNT(*) AS match_count,
                       MAX(m.timestamp) AS last_match_at,
                       SUM(CASE WHEN m.hidden = 0 THEN 1 ELSE 0 END) AS visible_matches
                FROM messages m JOIN sessions s ON s.id = m.session_id
                """
                + condition
                + " GROUP BY m.session_id ORDER BY last_match_at DESC, m.session_id DESC",
                params,
            ).fetchall()
            total_matches = sum(int(row["match_count"] or 0) for row in grouped)
            total_sessions = len(grouped)
            results: List[Dict[str, Any]] = []
            for group in grouped[:limit_value]:
                sid = str(group["session_id"])
                row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (sid,)
                ).fetchone()
                if row is None:
                    continue
                summary = self._summary_from_row(conn, self._row_to_session(row))
                hit_row = conn.execute(
                    """
                    SELECT content, role, timestamp, id AS message_id
                    FROM messages
                    WHERE session_id = ? AND content LIKE ? ESCAPE '\\'
                      AND role != 'tool'
                    ORDER BY timestamp DESC, seq DESC LIMIT 1
                    """,
                    (sid, f"%{escape_like(terms[0])}%"),
                ).fetchone()
                content = str(hit_row["content"]) if hit_row is not None else ""
                truncated = len(content) > _SEARCH_SNIPPET_CHARS
                summary.update({
                    "match_count": int(group["match_count"] or 0),
                    "visible_match_count": int(group["visible_matches"] or 0),
                    "matched_at": str(group["last_match_at"] or ""),
                    "snippet": shorten_text(content, _SEARCH_SNIPPET_CHARS)
                    if truncated
                    else content,
                    "snippet_truncated": truncated,
                    "snippet_role": str(hit_row["role"]) if hit_row is not None else "",
                })
                results.append(summary)
        return {
            "total": total_sessions,
            "total_matches": total_matches,
            "returned": len(results),
            "sessions": results,
        }


def start_at_or_now(started_at: str) -> str:
    return started_at or datetime.now().isoformat()
