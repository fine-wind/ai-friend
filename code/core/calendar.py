"""日历事项。

事项保存在 ``data/calendar.json``：

    {
      "version": "2.0",
      "updated_at": "2026-12-14T12:00:00",
      "events": [
        {
          "id": "uuid",
          "title": "项目上线",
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
- ``reminded_at``：已经推送过一次的时间；``acknowledged_at``：用户明确
  「已经看到」的时间。已确认的事项不会再提醒。
"""

from __future__ import annotations

import threading
import uuid
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = PROJECT_ROOT / "data" / "calendar.json"

MAX_TITLE_CHARS = 200
MAX_NOTES_CHARS = 4000
MAX_EVENTS = 2000
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 500

DEFAULT_REMIND_MINUTES = 15
MIN_REMIND_MINUTES = 0  # 0 表示不提醒，提前量本身不设上限
DEFAULT_EVENT_HOUR = 9  # 没有时间的事项按当天 09:00 计算
REMIND_GRACE = timedelta(hours=1)  # 事项开始后 1 小时内补推一次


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
    """读写日历事项。"""

    def __init__(self, calendar_path: Optional[str] = None) -> None:
        self.calendar_path = (
            Path(calendar_path) if calendar_path else DEFAULT_CALENDAR_PATH
        )
        self.events: List[Dict[str, Any]] = []
        self.updated_at = ""
        self._lock = threading.RLock()
        self.load()

    # ------------------------- 读写文件 -------------------------
    def load(self) -> None:
        with self._lock:
            self.events = []
            self.updated_at = ""
            if not self.calendar_path.exists():
                return
            raw = read_json(self.calendar_path)
            if not isinstance(raw, dict):
                print(f"日历文件格式不正确：{self.calendar_path}，将使用空日历")
                return
            self.updated_at = str(raw.get("updated_at") or "")
            events = raw.get("events")
            if not isinstance(events, list):
                return
            for item in events:
                if not isinstance(item, dict):
                    continue
                try:
                    event = self._normalize_event(item)
                except CalendarError:
                    continue
                self.events.append(event)
            self.events.sort(key=_sort_key)

    def _save(self) -> None:
        self.updated_at = datetime.now().isoformat()
        write_json(
            self.calendar_path,
            {
                "version": "2.0",
                "updated_at": self.updated_at,
                "events": self.events,
            },
        )

    @staticmethod
    def _normalize_event(item: Dict[str, Any]) -> Dict[str, Any]:
        now = datetime.now().isoformat()
        event_date = _normalize_date(item.get("date"))
        return {
            "id": str(item.get("id") or uuid.uuid4()),
            "title": _normalize_title(item.get("title")),
            "date": event_date,
            "time": _normalize_time(item.get("time")),
            "notes": _normalize_notes(item.get("notes")),
            "remind_minutes": _normalize_remind_minutes(item.get("remind_minutes")),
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
    ) -> List[Dict[str, Any]]:
        start_date = _normalize_date(start) if start else ""
        end_date = _normalize_date(end) if end else ""
        if start_date and end_date and start_date > end_date:
            raise CalendarError("开始日期不能晚于结束日期")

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
                if keyword:
                    haystack = (
                        f"{event.get('title', '')}\n{event.get('notes', '')}"
                    ).lower()
                    if keyword not in haystack:
                        continue
                result.append(dict(event))
            return result[:limit_value]

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        target = str(event_id or "").strip()
        if not target:
            return None
        with self._lock:
            for event in self.events:
                if event.get("id") == target:
                    return dict(event)
        return None

    def events_for_month(self, year: int, month: int) -> List[Dict[str, Any]]:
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
                self._save()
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
            self._save()
            return dict(event)

    # ------------------------- 写入 -------------------------
    def add_event(
        self,
        title: str,
        date: str,
        time: str = "",
        notes: str = "",
        remind_minutes: Any = DEFAULT_REMIND_MINUTES,
    ) -> Dict[str, Any]:
        now = datetime.now().isoformat()
        event = {
            "id": str(uuid.uuid4()),
            "title": _normalize_title(title),
            "date": _normalize_date(date),
            "time": _normalize_time(time),
            "notes": _normalize_notes(notes),
            "remind_minutes": _normalize_remind_minutes(remind_minutes),
            "reminded_at": "",
            "acknowledged_at": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            if len(self.events) >= MAX_EVENTS:
                raise CalendarError(f"日历事项最多 {MAX_EVENTS} 条")
            self.events.append(event)
            self.events.sort(key=_sort_key)
            self._save()
        return dict(event)

    def update_event(
        self,
        event_id: str,
        title: Optional[str] = None,
        date: Optional[str] = None,
        time: Optional[str] = None,
        notes: Optional[str] = None,
        remind_minutes: Optional[Any] = None,
    ) -> Dict[str, Any]:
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
            rescheduled = False
            if title is not None:
                event["title"] = _normalize_title(title)
            if date is not None:
                new_date = _normalize_date(date)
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
            if rescheduled:
                # 时间变了就重新提醒一次
                event["reminded_at"] = ""
                event["acknowledged_at"] = ""
            event["updated_at"] = datetime.now().isoformat()
            self.events.sort(key=_sort_key)
            self._save()
            return dict(event)

    def delete_event(self, event_id: str) -> Dict[str, Any]:
        target = str(event_id or "").strip()
        if not target:
            raise CalendarError("缺少事项 ID")
        with self._lock:
            before = len(self.events)
            self.events = [
                event for event in self.events if event.get("id") != target
            ]
            if len(self.events) == before:
                raise CalendarError(f"找不到事项：{target}")
            self._save()
        return {"ok": True, "id": target}
