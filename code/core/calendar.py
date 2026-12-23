"""这个 agent 自己的日历（按日期存储的事项）。

日历归 agent 所有，用来记录 agent 自己的信息、正在做的事和它周遭的信息，只是借用
「日历」的概念按日期存储；也可以记录与用户相关的事项。

事项按日期所在的月份分片保存在 ``data/calendar/YYYY-MM.json``：

    {
      "version": "3.0",
      "month": "2026-12",
      "updated_at": "2026-12-14T12:00:00",
      "events": [
        {
          "id": "uuid",
          "title": "项目上线",
          "type": "user",
          "date": "2026-12-20",
          "time": "09:30",
          "notes": "提前准备好发布说明",
          "remind_minutes": 15,
          "reminded_at": "",
          "acknowledged_at": "",
          "created_at": "2026-12-14T12:00:00",
          "updated_at": "2026-12-14T12:00:00"
        }
      ]
    }

- 每个事项只有一个日期，时间是可选项；按日期和开始时间排序。
- ``remind_minutes``：提前多少分钟推送到主线，``0`` 表示不提醒；没有时间的
  事项按当天 09:00 计算开始时间。提前量不设上限（可以提前几个月）。
- ``type``：事项归属，``user`` 表示与用户相关的事项，``friend`` 表示 agent
  自己的事项（沿用旧类型值），``memory`` 表示这个日历里的记忆记录（由记忆
  功能直接写入）；旧文件里没有该字段的事项按 ``user`` 处理。记忆事项不提醒。
- ``reminded_at``：已经推送过一次的时间；``acknowledged_at``：用户明确
  「已经看到」的时间。已确认的事项不会再提醒。
- 写入某个事项时只重写它所在的月份文件，不再重写全部日历。
- 旧的单文件 ``data/calendar.json`` 会在首次启动时自动迁移；迁移完成后
  旧文件重命名为 ``data/calendar.json.migrated``，避免重复导入。
"""

from __future__ import annotations

import threading
import uuid
import re
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = PROJECT_ROOT / "data" / "calendar.json"

MAX_TITLE_CHARS = 200
MAX_NOTES_CHARS = 4000
MAX_EVENT_TYPE_CHARS = 40
# 单个自然月最多保存多少个事项；总量不再设全局上限。
MAX_EVENTS = 2000
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 500

DEFAULT_REMIND_MINUTES = 15
MIN_REMIND_MINUTES = 0  # 0 表示不提醒，提前量本身不设上限
DEFAULT_EVENT_HOUR = 9  # 没有时间的事项按当天 09:00 计算
REMIND_GRACE = timedelta(hours=1)  # 事项开始后 1 小时内补推一次

EVENT_TYPE_LABELS = {"user": "用户", "friend": "Agent 自己", "memory": "记忆"}
DEFAULT_EVENT_TYPE = "user"
SHARD_VERSION = "3.0"
_SHARD_FILE_RE = re.compile(r"^\d{4}-\d{2}\.json$")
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


class CalendarStore:
    """读写日历事项（按月份分片存储）。"""

    def __init__(self, calendar_path: Optional[str] = None) -> None:
        self.calendar_path = (
            Path(calendar_path) if calendar_path else DEFAULT_CALENDAR_PATH
        )
        # calendar_path 是兼容旧版的基路径（data/calendar.json）；
        # 新格式把事项按月写入同级目录 data/calendar/YYYY-MM.json。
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
        self._lock = threading.RLock()
        self._shard_counts: Dict[str, int] = {}
        self._dirty: set = set()
        self.load()

    @staticmethod
    def _shard_key(event_date: Any) -> str:
        return str(event_date or "")[:7]

    def _shard_path(self, key: str) -> Path:
        return self.storage_dir / f"{key}.json"

    def _count_shard(self, key: str) -> int:
        return sum(
            1
            for event in self.events
            if self._shard_key(event.get("date")) == key
        )

    # ------------------------- 读写文件 -------------------------
    def load(self) -> None:
        with self._lock:
            self.events = []
            self.updated_at = ""
            self._shard_counts = {}
            self._dirty = set()
            by_id: Dict[str, Dict[str, Any]] = {}
            if self.storage_dir.is_dir():
                try:
                    paths = sorted(self.storage_dir.iterdir())
                except OSError as e:
                    print(f"读取日历目录失败：{self.storage_dir}：{e}")
                    paths = []
                for path in paths:
                    if not path.is_file() or not _SHARD_FILE_RE.match(path.name):
                        continue
                    raw = read_json(path)
                    if not isinstance(raw, dict):
                        if raw is not None:
                            print(f"日历分片格式不正确：{path}，将跳过该分片")
                        continue
                    events = raw.get("events")
                    if not isinstance(events, list):
                        continue
                    valid = 0
                    for item in events:
                        if not isinstance(item, dict):
                            continue
                        try:
                            event = self._normalize_event(item)
                        except CalendarError:
                            continue
                        valid += 1
                        current = by_id.get(event["id"])
                        if current is None or (
                            str(event.get("updated_at") or "")
                            >= str(current.get("updated_at") or "")
                        ):
                            by_id[event["id"]] = event
                    key = path.stem
                    self._shard_counts[key] = (
                        self._shard_counts.get(key, 0) + valid
                    )
                    stamp = str(raw.get("updated_at") or "")
                    if stamp > self.updated_at:
                        self.updated_at = stamp

            migrated, legacy_ok = self._merge_legacy(by_id)
            self.events = sorted(by_id.values(), key=_sort_key)
            if migrated:
                self._dirty.update(migrated)
                try:
                    self._flush()
                except OSError as e:
                    print(f"迁移旧日历失败：{e}")
                    return
            if legacy_ok and self.legacy_path is not None:
                target = self.legacy_path.with_name(
                    self.legacy_path.name + ".migrated"
                )
                try:
                    self.legacy_path.replace(target)
                    print(
                        f"已迁移旧日历文件：{self.legacy_path} -> "
                        f"{self.storage_dir}/YYYY-MM.json"
                        f"（旧文件保留为 {target.name}）"
                    )
                except OSError as e:
                    print(f"重命名旧日历文件失败：{self.legacy_path}：{e}")

    def _merge_legacy(self, by_id: Dict[str, Dict[str, Any]]) -> tuple:
        """把旧版单文件里的事项并入 ``by_id``，返回（待写分片, 旧文件是否有效）。"""
        legacy = self.legacy_path
        if legacy is None or not legacy.is_file():
            return set(), False
        raw = read_json(legacy)
        if not isinstance(raw, dict):
            return set(), False
        events = raw.get("events")
        if not isinstance(events, list):
            return set(), False
        dirty = set()
        for item in events:
            if not isinstance(item, dict):
                continue
            try:
                event = self._normalize_event(item)
            except CalendarError:
                continue
            if event["id"] in by_id:
                continue
            by_id[event["id"]] = event
            dirty.add(self._shard_key(event["date"]))
        return dirty, True

    def _flush(self) -> None:
        """只重写有变化的月份分片；空分片直接删除。"""
        if not self._dirty:
            return
        keys = sorted(self._dirty)
        now = datetime.now().isoformat()
        grouped: Dict[str, List[Dict[str, Any]]] = {key: [] for key in keys}
        for event in self.events:
            key = self._shard_key(event.get("date"))
            if key in grouped:
                grouped[key].append(event)
        counts = {key: len(grouped[key]) for key in keys}
        # 先写事项变多的分片，最后写变少/清空的分片；中途中断也不丢事项。
        gained = [key for key in keys if counts[key] > self._shard_counts.get(key, 0)]
        same = [key for key in keys if counts[key] == self._shard_counts.get(key, 0)]
        lost = [key for key in keys if counts[key] < self._shard_counts.get(key, 0)]
        for key in gained + same + lost:
            events = grouped[key]
            path = self._shard_path(key)
            if not events:
                path.unlink(missing_ok=True)
            else:
                write_json(
                    path,
                    {
                        "version": SHARD_VERSION,
                        "month": key,
                        "updated_at": now,
                        "events": events,
                    },
                )
            self._shard_counts[key] = counts[key]
        self.updated_at = now
        self._dirty.clear()

    def _save(self, *shard_keys: str) -> None:
        self._dirty.update(key for key in shard_keys if key)
        self._flush()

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
        }

    # ------------------------- 查询 -------------------------
    def list_events(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
        event_type: Optional[str] = None,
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

        with self._lock:
            result: List[Dict[str, Any]] = []
            for event in self.events:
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

    def all_events(self, event_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回全部事项，不受列表 limit 限制（供记忆等内部功能使用）。"""
        type_filter = (
            _normalize_event_type(event_type)
            if event_type is not None and str(event_type).strip()
            else ""
        )
        with self._lock:
            return [
                dict(event)
                for event in self.events
                if not type_filter or event.get("type") == type_filter
            ]

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        target = str(event_id or "").strip()
        if not target:
            return None
        with self._lock:
            for event in self.events:
                if event.get("id") == target:
                    return dict(event)
        return None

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
        """返回到点待推送的提醒：没推送过、也没被用户确认过。"""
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
                self._save(self._shard_key(event.get("date")))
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
            self._save(self._shard_key(event.get("date")))
            return dict(event)

    # ------------------------- 写入 -------------------------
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
        }
        with self._lock:
            key = self._shard_key(event["date"])
            if self._count_shard(key) >= MAX_EVENTS:
                raise CalendarError(f"{key} 的日历事项最多 {MAX_EVENTS} 条")
            self.events.append(event)
            self.events.sort(key=_sort_key)
            self._save(key)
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
            old_key = self._shard_key(previous.get("date"))
            rescheduled = False
            if title is not None:
                event["title"] = _normalize_title(title)
            if date is not None:
                new_date = _normalize_date(date)
                new_key = self._shard_key(new_date)
                if new_key != old_key and self._count_shard(new_key) >= MAX_EVENTS:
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
            self._save(old_key, self._shard_key(event.get("date")))
            return dict(event)

    def delete_event(self, event_id: str) -> Dict[str, Any]:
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
            key = self._shard_key(event.get("date"))
            before = len(self.events)
            self.events = [
                event for event in self.events if event.get("id") != target
            ]
            if len(self.events) == before:
                raise CalendarError(f"找不到事项：{target}")
            self._save(key)
        return {"ok": True, "id": target}
