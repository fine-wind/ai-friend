"""这个 agent 自己的日历（按日期存储的事项，SQLite）。

日历归 agent 所有，用来记录 agent 自己的信息、正在做的事和它周遭的信息，只是借用
「日历」的概念按日期存储；也可以记录与用户相关的事项。

事项保存在 ``data/friend.db`` 的 ``calendar_events`` 表里（旧版的
``data/calendar/YYYY-MM.json`` 与 ``data/calendar.json`` 会在首次启动时自动迁移，
旧文件改名为 ``*.migrated``）。

字段：

- ``title`` / ``date`` / ``time`` / ``notes`` / ``type``：事项本身的信息；``type``
  为 ``user``（与用户相关）、``friend``（agent 自己）、``memory``（记忆）或自定义分类。
- ``remind_minutes``：提前多少分钟推送到主线，``0`` 表示不提醒；没有时间的
  事项按当天 09:00 计算开始时间。记忆事项不提醒。
- ``reminded_at`` / ``acknowledged_at``：已经推送 / 用户确认看到的时间。
- ``deleted_at``：逻辑删除时间。模型工具与页面删除都只写这个字段；已删除事项
  不再提醒、不再出现在日历里，只有回收站能看到，并由用户手动彻底删除。

页面仍然可以修改事项；但暴露给模型的工具只有新增 / 查询 / 删除（逻辑删除），
不再提供修改工具。
"""

from __future__ import annotations

import threading
import uuid
import re
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .sqlite_store import (
    connection,
    ensure_schema,
    get_meta,
    lock_for,
    set_meta,
    transaction,
)
from .storage import read_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = PROJECT_ROOT / "data" / "calendar.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "friend.db"

MAX_TITLE_CHARS = 200
MAX_NOTES_CHARS = 4000
MAX_EVENT_TYPE_CHARS = 40
# 单个自然月最多保存多少个事项（只统计未删除的）；总量不再设全局上限。
MAX_EVENTS = 2000
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 500

DEFAULT_REMIND_MINUTES = 15
MIN_REMIND_MINUTES = 0  # 0 表示不提醒，提前量本身不设上限
DEFAULT_EVENT_HOUR = 9  # 没有时间的事项按当天 09:00 计算
REMIND_GRACE = timedelta(hours=1)  # 事项开始后 1 小时内补推一次

EVENT_TYPE_LABELS = {"user": "用户", "friend": "Agent 自己", "memory": "记忆"}
DEFAULT_EVENT_TYPE = "user"
_EVENT_TYPE_ALIASES = {
    "user": "user",
    "用户": "user",
    "用户事项": "user",
    "friend": "friend",
    "朋友": "friend",
    "朋友事项": "friend",
    "memory": "memory",
    "记忆": "memory",
    "记忆事项": "memory",
}
_SHARD_FILE_RE = re.compile(r"^\d{4}-\d{2}\.json$")
_MIGRATION_KEY = "calendar_migrated"

_EVENT_COLUMNS = (
    "id",
    "title",
    "type",
    "date",
    "time",
    "notes",
    "remind_minutes",
    "reminded_at",
    "acknowledged_at",
    "created_at",
    "updated_at",
    "deleted_at",
)


class CalendarError(ValueError):
    """日历操作失败（日期格式、标题为空等）。"""


def _normalize_date(value: Any, field: str = "日期") -> str:
    text = str(value or "").strip()
    if not text:
        raise CalendarError(f"{field}不能为空")
    try:
        return date_cls.fromisoformat(text).isoformat()
    except ValueError as e:
        raise CalendarError(f"{field}格式应为 YYYY-MM-DD：{value}") from e


def _normalize_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.strftime("%H:%M")
        except ValueError:
            continue
    raise CalendarError(f"时间格式应为 HH:MM：{value}")


def _normalize_title(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise CalendarError("事项标题不能为空")
    if len(text) > MAX_TITLE_CHARS:
        raise CalendarError(f"事项标题最多 {MAX_TITLE_CHARS} 个字符")
    return text


def _normalize_notes(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_NOTES_CHARS:
        raise CalendarError(f"事项备注最多 {MAX_NOTES_CHARS} 个字符")
    return text


def _normalize_event_type(value: Any, default: str = DEFAULT_EVENT_TYPE) -> str:
    """归一内置类型；其他非空文本作为自定义分类保留，空值使用 ``default``。"""
    text = " ".join(str(value or "").split())
    if not text:
        return default
    normalized = _EVENT_TYPE_ALIASES.get(text.lower())
    if normalized is not None:
        return normalized
    if len(text) > MAX_EVENT_TYPE_CHARS:
        raise CalendarError(f"事项分类最多 {MAX_EVENT_TYPE_CHARS} 个字符")
    return text


def _normalize_remind_minutes(value: Any, default: int = DEFAULT_REMIND_MINUTES) -> int:
    """把提醒提前量转成分钟数；0 表示不提醒，提前量本身不设上限。"""
    if value is None or str(value).strip() == "":
        return default
    try:
        minutes = int(str(value).strip())
    except (TypeError, ValueError) as e:
        raise CalendarError(f"提醒提前量应为整数分钟：{value}") from e
    if minutes < MIN_REMIND_MINUTES:
        raise CalendarError("提醒提前量不能小于 0（0 表示不提醒）")
    return minutes


def _sort_key(event: Dict[str, Any]) -> tuple:
    return (
        str(event.get("date") or ""),
        str(event.get("time") or "99:99"),
        str(event.get("title") or ""),
    )


def _row_to_event(row: Any) -> Dict[str, Any]:
    event = {key: row[key] for key in _EVENT_COLUMNS}
    event["remind_minutes"] = int(event.get("remind_minutes") or 0)
    for key in (
        "id", "title", "type", "date", "time", "notes", "reminded_at",
        "acknowledged_at", "created_at", "updated_at", "deleted_at",
    ):
        event[key] = str(event.get(key) or "")
    return event


def _event_values(event: Dict[str, Any]) -> tuple:
    return (
        event.get("id"),
        event.get("title", ""),
        event.get("type", DEFAULT_EVENT_TYPE),
        event.get("date", ""),
        event.get("time", ""),
        event.get("notes", ""),
        int(event.get("remind_minutes") or 0),
        event.get("reminded_at", ""),
        event.get("acknowledged_at", ""),
        event.get("created_at", ""),
        event.get("updated_at", ""),
        event.get("deleted_at", ""),
    )


class CalendarStore:
    """读写 SQLite 里的日历事项（逻辑删除 + 回收站）。"""

    def __init__(
        self,
        calendar_path: Optional[str] = None,
        *,
        db_path: Optional[str] = None,
    ) -> None:
        self.calendar_path = (
            Path(calendar_path) if calendar_path else DEFAULT_CALENDAR_PATH
        )
        self.db_path = (
            Path(db_path) if db_path else self.calendar_path.with_name("friend.db")
        )
        # 兼容旧版：默认日历路径是 data/calendar.json，旧分片在 data/calendar/。
        self.storage_dir = (
            self.calendar_path.with_suffix("")
            if self.calendar_path.suffix
            else self.calendar_path
        )
        self.legacy_path: Optional[Path] = (
            self.calendar_path if self.calendar_path.suffix else None
        )
        self.events: List[Dict[str, Any]] = []
        self.updated_at = ""
        self._lock = lock_for(self.db_path)
        ensure_schema(self.db_path)
        self.load()

    # ------------------------- 旧 JSON 迁移 -------------------------
    def _legacy_shards(self) -> List[Path]:
        directory = self.storage_dir
        if not directory.is_dir():
            return []
        try:
            return sorted(
                path
                for path in directory.iterdir()
                if path.is_file() and _SHARD_FILE_RE.match(path.name)
            )
        except OSError:
            return []

    def _migrate_legacy(self) -> None:
        with self._lock, connection(self.db_path) as conn:
            candidates: Dict[str, Dict[str, Any]] = {}
            pending_renames: List[Path] = []

            def collect(path: Path, raw: Any) -> None:
                events = (
                    raw.get("events") if isinstance(raw, dict) else None
                )
                if not isinstance(events, list):
                    return
                for item in events:
                    if not isinstance(item, dict):
                        continue
                    try:
                        event = self._normalize_event(item)
                    except CalendarError:
                        continue
                    current = candidates.get(event["id"])
                    if current is None or (
                        str(event.get("updated_at") or "")
                        >= str(current.get("updated_at") or "")
                    ):
                        candidates[event["id"]] = event

            legacy = self.legacy_path
            if legacy is not None and legacy.is_file():
                collect(legacy, read_json(legacy))
                pending_renames.append(legacy)
            for path in self._legacy_shards():
                collect(path, read_json(path))
                pending_renames.append(path)

            with transaction(conn):
                for event in candidates.values():
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO calendar_events(
                            id, title, type, date, time, notes, remind_minutes,
                            reminded_at, acknowledged_at, created_at, updated_at,
                            deleted_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        _event_values(event),
                    )
                set_meta(conn, _MIGRATION_KEY, "1")

            # 提交后再改名，避免中途失败后重复导入。
            pending_renames.sort(key=lambda p: len(str(p)))
            renamed: set = set()
            for path in pending_renames:
                if path in renamed:
                    continue
                renamed.add(path)
                target = path.with_name(path.name + ".migrated")
                try:
                    path.replace(target)
                except OSError as e:  # pragma: no cover - 文件系统异常
                    print(f"重命名旧日历文件失败：{path}：{e}")

    # ------------------------- 读取 -------------------------
    def load(self) -> None:
        with self._lock:
            self._migrate_legacy()
            with connection(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM calendar_events WHERE deleted_at = ''"
                ).fetchall()
            self.events = sorted(
                (_row_to_event(row) for row in rows), key=_sort_key
            )
            self.updated_at = max(
                (str(event.get("updated_at") or "") for event in self.events),
                default="",
            )

    @staticmethod
    def _normalize_event(item: Dict[str, Any]) -> Dict[str, Any]:
        now = datetime.now().isoformat()
        event_date = _normalize_date(item.get("date"))
        event_type = _normalize_event_type(item.get("type"))
        return {
            "id": str(item.get("id") or uuid.uuid4()),
            "title": _normalize_title(item.get("title")),
            "type": event_type,
            "date": event_date,
            "time": _normalize_time(item.get("time")),
            "notes": _normalize_notes(item.get("notes")),
            # 记忆事项只记录内容，不参与提醒。
            "remind_minutes": (
                0 if event_type == "memory"
                else _normalize_remind_minutes(item.get("remind_minutes"))
            ),
            "reminded_at": str(item.get("reminded_at") or ""),
            "acknowledged_at": str(item.get("acknowledged_at") or ""),
            "created_at": str(item.get("created_at") or now),
            "updated_at": str(item.get("updated_at") or now),
            "deleted_at": str(item.get("deleted_at") or ""),
        }

    # ------------------------- 查询 -------------------------
    def list_events(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
        event_type: Optional[str] = None,
        include_deleted: bool = False,
    ) -> List[Dict[str, Any]]:
        start_date = _normalize_date(start) if start else ""
        end_date = _normalize_date(end) if end else ""
        if start_date and end_date and start_date > end_date:
            raise CalendarError("开始日期不能晚于结束日期")
        type_filter = (
            _normalize_event_type(event_type)
            if event_type is not None and str(event_type).strip()
            else ""
        )
        keyword = str(query or "").strip().lower()
        try:
            limit_value = max(1, min(int(limit), MAX_LIST_LIMIT))
        except (TypeError, ValueError):
            limit_value = DEFAULT_LIST_LIMIT

        source = (
            self.all_events(include_deleted=True)
            if include_deleted
            else self.events
        )
        result: List[Dict[str, Any]] = []
        for event in source:
            event_date = str(event.get("date") or "")
            if start_date and event_date < start_date:
                continue
            if end_date and event_date > end_date:
                continue
            if type_filter and event.get("type") != type_filter:
                continue
            if keyword:
                haystack = (
                    f"{event.get('title', '')}\n{event.get('notes', '')}"
                ).lower()
                if keyword not in haystack:
                    continue
            result.append(dict(event))
        return result[:limit_value]

    def all_events(
        self,
        event_type: Optional[str] = None,
        include_deleted: bool = False,
    ) -> List[Dict[str, Any]]:
        """返回全部事项（默认只含未删除的），供记忆等内部功能使用。"""
        type_filter = (
            _normalize_event_type(event_type)
            if event_type is not None and str(event_type).strip()
            else ""
        )
        if not include_deleted:
            with self._lock:
                return [
                    dict(event)
                    for event in self.events
                    if not type_filter or event.get("type") == type_filter
                ]
        with connection(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM calendar_events").fetchall()
        events = [_row_to_event(row) for row in rows]
        if type_filter:
            events = [e for e in events if e.get("type") == type_filter]
        events.sort(key=_sort_key)
        return events

    def deleted_events(
        self,
        event_type: Optional[str] = None,
        month: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """已逻辑删除的事项，按删除时间从新到旧。"""
        type_filter = (
            _normalize_event_type(event_type)
            if event_type is not None and str(event_type).strip()
            else ""
        )
        month_text = str(month or "").strip()
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM calendar_events WHERE deleted_at != '' "
                "ORDER BY deleted_at DESC, updated_at DESC, id DESC"
            ).fetchall()
        events = [_row_to_event(row) for row in rows]
        if type_filter:
            events = [e for e in events if e.get("type") == type_filter]
        if month_text:
            events = [
                e for e in events
                if str(e.get("date") or "").startswith(month_text)
            ]
        return events

    def get_event(
        self,
        event_id: str,
        *,
        include_deleted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        target = str(event_id or "").strip()
        if not target:
            return None
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM calendar_events WHERE id = ?", (target,)
            ).fetchone()
        if row is None:
            return None
        event = _row_to_event(row)
        if event["deleted_at"] and not include_deleted:
            return None
        return event

    def events_for_month(
        self,
        year: int,
        month: int,
        event_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not 1 <= int(month) <= 12:
            raise CalendarError("月份应为 1-12")
        first = date_cls(int(year), int(month), 1)
        next_month = date_cls(
            first.year + (1 if first.month == 12 else 0),
            1 if first.month == 12 else first.month + 1,
            1,
        )
        return self.list_events(
            start=first.isoformat(),
            end=(next_month - timedelta(days=1)).isoformat(),
            limit=MAX_LIST_LIMIT,
            event_type=event_type,
        )

    def upcoming(self, days: int = 7) -> List[Dict[str, Any]]:
        try:
            span = max(1, min(int(days), 365))
        except (TypeError, ValueError):
            span = 7
        today = date_cls.today()
        return self.list_events(
            start=today.isoformat(),
            end=(today + timedelta(days=span - 1)).isoformat(),
            limit=MAX_LIST_LIMIT,
        )

    def status(self) -> Dict[str, Any]:
        today = date_cls.today().isoformat()
        with self._lock:
            next_event = next(
                (
                    dict(event)
                    for event in self.events
                    if str(event.get("date") or "") >= today
                ),
                None,
            )
            pending = len(self.pending_reminders())
            return {
                "events": len(self.events),
                "deleted": len(self.deleted_events()),
                "next_event": next_event,
                "pending_reminders": pending,
                "updated_at": self.updated_at,
            }

    # ------------------------- 提醒 -------------------------
    @staticmethod
    def event_datetime(event: Dict[str, Any]) -> datetime:
        """事项的开始时间；没有填写时间时按当天 09:00 计算。"""
        day = date_cls.fromisoformat(str(event.get("date")))
        text = str(event.get("time") or "").strip()
        if text:
            hour, minute = text.split(":")[:2]
            return datetime(day.year, day.month, day.day, int(hour), int(minute))
        return datetime(
            day.year, day.month, day.day, DEFAULT_EVENT_HOUR, 0
        )

    @classmethod
    def remind_at(cls, event: Dict[str, Any]) -> Optional[datetime]:
        """返回该事项的推送时间；``remind_minutes<=0`` 表示不提醒。"""
        try:
            minutes = int(event.get("remind_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            return None
        return cls.event_datetime(event) - timedelta(minutes=minutes)

    def pending_reminders(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """返回到点待推送的提醒：没推送过、也没被用户确认过、也没被删除。"""
        moment = now or datetime.now()
        result: List[Dict[str, Any]] = []
        with self._lock:
            for event in self.events:
                if event.get("reminded_at") or event.get("acknowledged_at"):
                    continue
                remind_at = self.remind_at(event)
                if remind_at is None:
                    continue
                start = self.event_datetime(event)
                if remind_at <= moment <= start + REMIND_GRACE:
                    result.append(dict(event))
        return result

    def _update_event_row(self, event: Dict[str, Any]) -> None:
        with connection(self.db_path) as conn:
            conn.execute(
                """
                UPDATE calendar_events SET
                    title = ?, type = ?, date = ?, time = ?, notes = ?,
                    remind_minutes = ?, reminded_at = ?, acknowledged_at = ?,
                    created_at = ?, updated_at = ?, deleted_at = ?
                WHERE id = ?
                """,
                (
                    event.get("title", ""),
                    event.get("type", DEFAULT_EVENT_TYPE),
                    event.get("date", ""),
                    event.get("time", ""),
                    event.get("notes", ""),
                    int(event.get("remind_minutes") or 0),
                    event.get("reminded_at", ""),
                    event.get("acknowledged_at", ""),
                    event.get("created_at", ""),
                    event.get("updated_at", ""),
                    event.get("deleted_at", ""),
                    event["id"],
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('calendar_updated_at', ?)",
                (str(event.get("updated_at") or ""),),
            )

    def mark_reminded(self, event_id: str, when: Optional[datetime] = None) -> Dict[str, Any]:
        """记录「已经推送到主线」，避免重复提醒。"""
        target = str(event_id or "").strip()
        moment = (when or datetime.now()).isoformat()
        with self._lock:
            event = next(
                (item for item in self.events if item.get("id") == target),
                None,
            )
            if event is None:
                raise CalendarError(f"找不到事项：{target}")
            if not event.get("reminded_at"):
                event["reminded_at"] = moment
                self._update_event_row(event)
                self.updated_at = max(self.updated_at, moment)
            return dict(event)

    def acknowledge_event(self, event_id: str) -> Dict[str, Any]:
        """用户明确表示「已经看到」：记录时间，之后不再提醒。"""
        target = str(event_id or "").strip()
        if not target:
            raise CalendarError("缺少事项 ID")
        with self._lock:
            event = next(
                (item for item in self.events if item.get("id") == target),
                None,
            )
            if event is None:
                raise CalendarError(f"找不到事项：{target}")
            event["acknowledged_at"] = datetime.now().isoformat()
            event["updated_at"] = event["acknowledged_at"]
            self._update_event_row(event)
            self.updated_at = event["updated_at"]
            return dict(event)

    # ------------------------- 写入 -------------------------
    def _count_month(self, key: str) -> int:
        return sum(
            1 for event in self.events
            if str(event.get("date") or "")[:7] == key
        )

    def add_event(
        self,
        title: str,
        date: str,
        time: str = "",
        notes: str = "",
        remind_minutes: Any = DEFAULT_REMIND_MINUTES,
        event_type: Any = DEFAULT_EVENT_TYPE,
    ) -> Dict[str, Any]:
        now = datetime.now().isoformat()
        event_type_value = _normalize_event_type(event_type)
        event = {
            "id": str(uuid.uuid4()),
            "title": _normalize_title(title),
            "type": event_type_value,
            "date": _normalize_date(date),
            "time": _normalize_time(time),
            "notes": _normalize_notes(notes),
            "remind_minutes": (
                0 if event_type_value == "memory"
                else _normalize_remind_minutes(remind_minutes)
            ),
            "reminded_at": "",
            "acknowledged_at": "",
            "created_at": now,
            "updated_at": now,
            "deleted_at": "",
        }
        with self._lock:
            key = str(event["date"])[:7]
            if self._count_month(key) >= MAX_EVENTS:
                raise CalendarError(f"{key} 的日历事项最多 {MAX_EVENTS} 条")
            with connection(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO calendar_events(
                        id, title, type, date, time, notes, remind_minutes,
                        reminded_at, acknowledged_at, created_at, updated_at,
                        deleted_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    _event_values(event),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) "
                    "VALUES('calendar_updated_at', ?)",
                    (now,),
                )
            self.events.append(event)
            self.events.sort(key=_sort_key)
            self.updated_at = now
        return dict(event)

    def update_event(
        self,
        event_id: str,
        title: Optional[str] = None,
        date: Optional[str] = None,
        time: Optional[str] = None,
        notes: Optional[str] = None,
        remind_minutes: Optional[Any] = None,
        event_type: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """页面上修改事项（模型工具不再提供修改功能）。"""
        target = str(event_id or "").strip()
        if not target:
            raise CalendarError("缺少事项 ID")
        with self._lock:
            index = next(
                (
                    index
                    for index, item in enumerate(self.events)
                    if item.get("id") == target
                ),
                None,
            )
            if index is None:
                raise CalendarError(f"找不到事项：{target}")
            previous = self.events[index]
            event = dict(previous)
            old_key = str(previous.get("date") or "")[:7]
            rescheduled = False
            if title is not None:
                event["title"] = _normalize_title(title)
            if date is not None:
                new_date = _normalize_date(date)
                new_key = new_date[:7]
                if new_key != old_key and self._count_month(new_key) >= MAX_EVENTS:
                    raise CalendarError(f"{new_key} 的日历事项最多 {MAX_EVENTS} 条")
                rescheduled = rescheduled or new_date != event.get("date")
                event["date"] = new_date
            if time is not None:
                new_time = _normalize_time(time)
                rescheduled = rescheduled or new_time != event.get("time")
                event["time"] = new_time
            if notes is not None:
                event["notes"] = _normalize_notes(notes)
            if remind_minutes is not None:
                event["remind_minutes"] = _normalize_remind_minutes(remind_minutes)
            if event_type is not None:
                event["type"] = _normalize_event_type(
                    event_type,
                    default=str(event.get("type") or DEFAULT_EVENT_TYPE),
                )
            if event.get("type") == "memory":
                event["remind_minutes"] = 0
            if rescheduled:
                # 时间变了就重新提醒一次
                event["reminded_at"] = ""
                event["acknowledged_at"] = ""
            event["updated_at"] = datetime.now().isoformat()
            self.events[index] = event
            self.events.sort(key=_sort_key)
            self._update_event_row(event)
            self.updated_at = event["updated_at"]
            return dict(event)

    def delete_event(self, event_id: str) -> Dict[str, Any]:
        """逻辑删除（写 deleted_at）。模型工具与页面删除都走这里。"""
        target = str(event_id or "").strip()
        if not target:
            raise CalendarError("缺少事项 ID")
        with self._lock:
            event = next(
                (item for item in self.events if item.get("id") == target),
                None,
            )
            if event is None:
                raise CalendarError(f"找不到事项：{target}")
            now = datetime.now().isoformat()
            event["deleted_at"] = now
            event["updated_at"] = now
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE calendar_events SET deleted_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, target),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) "
                    "VALUES('calendar_updated_at', ?)",
                    (now,),
                )
            self.events = [item for item in self.events if item.get("id") != target]
            self.updated_at = now
        return {
            "ok": True,
            "id": target,
            "deleted": True,
            "logical_delete": True,
            "deleted_at": now,
            "event": event,
        }

    def purge_event(self, event_id: str) -> Dict[str, Any]:
        """彻底删除一个已逻辑删除的事项（页面回收站里由用户手动触发）。"""
        target = str(event_id or "").strip()
        if not target:
            raise CalendarError("缺少事项 ID")
        with self._lock:
            with connection(self.db_path) as conn:
                row = conn.execute(
                    "SELECT deleted_at FROM calendar_events WHERE id = ?",
                    (target,),
                ).fetchone()
                if row is None:
                    raise CalendarError(f"找不到事项：{target}")
                if not row["deleted_at"]:
                    raise CalendarError("只能彻底删除已逻辑删除的事项")
                conn.execute(
                    "DELETE FROM calendar_events WHERE id = ?", (target,)
                )
        return {"ok": True, "id": target, "purged": True}

    def purge_deleted_events(self) -> int:
        """彻底删除全部已逻辑删除的事项，返回删除数量。"""
        with self._lock, connection(self.db_path) as conn:
            cur = conn.execute("DELETE FROM calendar_events WHERE deleted_at != ''")
            return int(cur.rowcount or 0)
