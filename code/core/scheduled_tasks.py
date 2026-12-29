"""定时任务（SQLite 存储 + 逻辑删除）。

任务保存在 ``data/friend.db`` 的 ``scheduled_tasks`` 表里，由后台调度器按
``next_run_at`` 执行。字段与旧版 ``data/tasks.json`` 保持一致，旧文件首次启动时
自动迁移并改名为 ``tasks.json.migrated``。

- 删除由模型工具或页面触发：只写 ``deleted_at``（逻辑删除），不再执行、
  不再出现在任务列表与调度器里；设置页 / 日程页的回收站能看到。
- 只有用户在页面回收站里手动点「彻底删除」才会真的从数据库删除。
- 页面仍然可以编辑任务；暴露给模型的工具只有新增 / 查询 / 删除，不再提供修改工具。

支持的重复方式：``daily`` 每天固定时间、``weekly`` 每周指定星期几、``once``
指定日期时间一次、``interval`` 每隔 N 分钟。
"""

from __future__ import annotations

import json
import threading
import uuid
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
DEFAULT_TASKS_PATH = PROJECT_ROOT / "data" / "tasks.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "friend.db"

SCHEDULE_TYPES = ("daily", "weekly", "once", "interval")
WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}
_WEEKDAY_ALIASES = {
    "mon": 1, "monday": 1, "周一": 1, "星期一": 1,
    "tue": 2, "tues": 2, "tuesday": 2, "周二": 2, "星期二": 2,
    "wed": 3, "wednesday": 3, "周三": 3, "星期三": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4, "周四": 4, "星期四": 4,
    "fri": 5, "friday": 5, "周五": 5, "星期五": 5,
    "sat": 6, "saturday": 6, "周六": 6, "星期六": 6,
    "sun": 7, "sunday": 7, "周日": 7, "周天": 7, "星期日": 7, "星期天": 7,
}

MAX_TASKS = 200
MAX_NAME_CHARS = 120
MAX_PROMPT_CHARS = 4000
MAX_RESULT_CHARS = 8000
MAX_RUNS = 20

_MIGRATION_KEY = "tasks_migrated"


class ScheduledTaskError(ValueError):
    """定时任务参数错误。"""


def _normalize_schedule(value: Any) -> str:
    text = str(value or "").strip().lower()
    aliases = {
        "daily": "daily", "每天": "daily", "每日": "daily",
        "weekly": "weekly", "每周": "weekly",
        "once": "once", "一次性": "once", "一次": "once",
        "interval": "interval", "间隔": "interval", "每隔": "interval",
    }
    schedule = aliases.get(text)
    if schedule is None:
        raise ScheduledTaskError("重复方式必须是 daily、weekly、once 或 interval")
    return schedule


def _normalize_weekdays(value: Any) -> List[int]:
    if value is None:
        return []
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ScheduledTaskError("weekdays 必须是星期列表")
    result: List[int] = []
    for raw in value:
        text = str(raw or "").strip().lower()
        if not text:
            continue
        try:
            number = int(text)
        except (TypeError, ValueError):
            number = _WEEKDAY_ALIASES.get(text, 0)
        if not 1 <= number <= 7:
            raise ScheduledTaskError(f"星期取值应为 1-7：{raw}")
        if number not in result:
            result.append(number)
    return sorted(result)


def _normalize_time(value: Any, required: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ScheduledTaskError("这个重复方式需要填写执行时间")
        return ""
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ScheduledTaskError(f"执行时间格式应为 HH:MM：{value}")


def _normalize_date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date_cls.fromisoformat(text).isoformat()
    except ValueError as e:
        raise ScheduledTaskError(f"日期格式应为 YYYY-MM-DD：{value}") from e


def _normalize_interval(value: Any) -> int:
    try:
        number = int(str(value or "0").strip())
    except (TypeError, ValueError):
        number = 0
    if not 1 <= number <= 10080:
        raise ScheduledTaskError("间隔分钟数必须在 1-10080 之间")
    return number


def _normalize_name(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ScheduledTaskError("任务名称不能为空")
    if len(text) > MAX_NAME_CHARS:
        raise ScheduledTaskError(f"任务名称最多 {MAX_NAME_CHARS} 个字符")
    return text


def _normalize_prompt(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ScheduledTaskError("任务内容不能为空")
    if len(text) > MAX_PROMPT_CHARS:
        raise ScheduledTaskError(f"任务内容最多 {MAX_PROMPT_CHARS} 个字符")
    return text


def _parse_dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    # 兼容手动写入带时区的时间：统一转成本地时间后再比较
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def compute_next_run(
    schedule: str,
    time: str = "",
    weekdays: Optional[List[int]] = None,
    date: str = "",
    interval_minutes: int = 0,
    now: Optional[datetime] = None,
) -> str:
    """计算下一次执行时间；一次性任务时间已过时返回空字符串。"""
    current = now or datetime.now()
    if schedule == "daily":
        hour, minute = (int(part) for part in time.split(":"))
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= current:
            candidate += timedelta(days=1)
        return candidate.isoformat()

    if schedule == "weekly":
        hour, minute = (int(part) for part in time.split(":"))
        days = set(weekdays or [])
        for offset in range(0, 8):
            day = current.date() + timedelta(days=offset)
            if day.isoweekday() not in days:
                continue
            candidate = datetime.combine(
                day,
                datetime.min.time(),
            ).replace(hour=hour, minute=minute)
            if candidate > current:
                return candidate.isoformat()
        return ""

    if schedule == "once":
        if not date:
            return ""
        target_date = date_cls.fromisoformat(date)
        hour, minute = (int(part) for part in time.split(":")) if time else (9, 0)
        candidate = datetime.combine(target_date, datetime.min.time()).replace(
            hour=hour, minute=minute
        )
        return candidate.isoformat() if candidate > current else ""

    if schedule == "interval":
        return (current + timedelta(minutes=max(1, interval_minutes))).isoformat()

    return ""


def describe_schedule(task: Dict[str, Any]) -> str:
    schedule = str(task.get("schedule") or "")
    time = str(task.get("time") or "")
    if schedule == "daily":
        return f"每天 {time}"
    if schedule == "weekly":
        days = "、".join(
            WEEKDAY_NAMES.get(int(day), str(day))
            for day in task.get("weekdays") or []
        )
        return f"每{days} {time}" if days else f"每周 {time}"
    if schedule == "once":
        return f"{task.get('date', '')} {time} 执行一次".strip()
    if schedule == "interval":
        return f"每 {task.get('interval_minutes', 0)} 分钟"
    return "未设置"


def _validate_schedule_fields(
    schedule: str,
    time: str,
    weekdays: List[int],
    date: str,
    interval_minutes: int,
) -> Dict[str, Any]:
    """把一组重复方式参数规范化，返回可直接写入任务字典的字段。"""
    schedule = _normalize_schedule(schedule)
    if schedule == "daily":
        return {
            "schedule": schedule,
            "time": _normalize_time(time, required=True),
            "weekdays": [],
            "date": "",
            "interval_minutes": 0,
        }
    if schedule == "weekly":
        days = _normalize_weekdays(weekdays)
        if not days:
            raise ScheduledTaskError("每周任务至少要选择一天")
        return {
            "schedule": schedule,
            "time": _normalize_time(time, required=True),
            "weekdays": days,
            "date": "",
            "interval_minutes": 0,
        }
    if schedule == "once":
        target_date = _normalize_date(date)
        if not target_date:
            raise ScheduledTaskError("一次性任务需要填写日期")
        normalized_time = _normalize_time(time, required=False) or "09:00"
        return {
            "schedule": schedule,
            "time": normalized_time,
            "weekdays": [],
            "date": target_date,
            "interval_minutes": 0,
        }
    if schedule == "interval":
        return {
            "schedule": schedule,
            "time": "",
            "weekdays": [],
            "date": "",
            "interval_minutes": _normalize_interval(interval_minutes),
        }
    raise ScheduledTaskError("未知的重复方式")


_TASK_COLUMNS = (
    "id", "name", "prompt", "schedule", "time", "weekdays", "date",
    "interval_minutes", "notify_chat", "enabled", "created_at", "updated_at",
    "deleted_at", "next_run_at", "last_run_at", "last_status", "last_result",
    "last_error", "run_count", "runs",
)


def _row_to_task(row: Any) -> Dict[str, Any]:
    try:
        weekdays = json.loads(row["weekdays"] or "[]")
    except (TypeError, ValueError):
        weekdays = []
    try:
        runs = json.loads(row["runs"] or "[]")
    except (TypeError, ValueError):
        runs = []
    return {
        "id": str(row["id"] or ""),
        "name": str(row["name"] or ""),
        "prompt": str(row["prompt"] or ""),
        "schedule": str(row["schedule"] or ""),
        "time": str(row["time"] or ""),
        "weekdays": weekdays if isinstance(weekdays, list) else [],
        "date": str(row["date"] or ""),
        "interval_minutes": int(row["interval_minutes"] or 0),
        "notify_chat": bool(row["notify_chat"]),
        "enabled": bool(row["enabled"]),
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
        "deleted_at": str(row["deleted_at"] or ""),
        "next_run_at": str(row["next_run_at"] or ""),
        "last_run_at": str(row["last_run_at"] or ""),
        "last_status": str(row["last_status"] or ""),
        "last_result": str(row["last_result"] or ""),
        "last_error": str(row["last_error"] or ""),
        "run_count": int(row["run_count"] or 0),
        "runs": runs if isinstance(runs, list) else [],
    }


def _task_row_values(task: Dict[str, Any]) -> tuple:
    return (
        task.get("id"),
        task.get("name", ""),
        task.get("prompt", ""),
        task.get("schedule", "daily"),
        task.get("time", ""),
        json.dumps(task.get("weekdays") or [], ensure_ascii=False),
        task.get("date", ""),
        int(task.get("interval_minutes") or 0),
        1 if task.get("notify_chat", True) else 0,
        1 if task.get("enabled", True) else 0,
        task.get("created_at", ""),
        task.get("updated_at", ""),
        task.get("deleted_at", ""),
        task.get("next_run_at", ""),
        task.get("last_run_at", ""),
        task.get("last_status", ""),
        task.get("last_result", ""),
        task.get("last_error", ""),
        int(task.get("run_count") or 0),
        json.dumps(task.get("runs") or [], ensure_ascii=False),
    )


_INSERT_SQL = (
    "INSERT OR REPLACE INTO scheduled_tasks("
    + ", ".join(_TASK_COLUMNS)
    + ") VALUES("
    + ",".join("?" for _ in _TASK_COLUMNS)
    + ")"
)

_UPDATE_SQL = (
    "UPDATE scheduled_tasks SET "
    + ", ".join(f"{name} = ?" for name in _TASK_COLUMNS[1:])
    + " WHERE id = ?"
)


class ScheduledTaskStore:
    """读写 SQLite 里的定时任务与执行记录（逻辑删除）。"""

    def __init__(
        self,
        tasks_path: Optional[str] = None,
        *,
        db_path: Optional[str] = None,
    ) -> None:
        self.tasks_path = Path(tasks_path) if tasks_path else DEFAULT_TASKS_PATH
        self.db_path = (
            Path(db_path) if db_path else self.tasks_path.with_name("friend.db")
        )
        self.tasks: List[Dict[str, Any]] = []
        self.updated_at = ""
        self._lock = lock_for(self.db_path)
        ensure_schema(self.db_path)
        self.load()

    # ------------------------- 旧 JSON 迁移 -------------------------
    def _migrate_legacy(self) -> None:
        with self._lock, connection(self.db_path) as conn:
            legacy_exists = self.tasks_path.is_file()
            raw = read_json(self.tasks_path) if legacy_exists else None
            with transaction(conn):
                tasks = raw.get("tasks") if isinstance(raw, dict) else None
                if isinstance(tasks, list):
                    for item in tasks:
                        if not isinstance(item, dict):
                            continue
                        try:
                            task = self._normalize_task(item)
                        except (ScheduledTaskError, ValueError):
                            continue
                        task["deleted_at"] = str(item.get("deleted_at") or "")
                        conn.execute(_INSERT_SQL, _task_row_values(task))
                set_meta(conn, _MIGRATION_KEY, "1")
            if legacy_exists:
                target = self.tasks_path.with_name(self.tasks_path.name + ".migrated")
                try:
                    self.tasks_path.replace(target)
                except OSError as e:  # pragma: no cover
                    print(f"重命名旧定时任务文件失败：{self.tasks_path}：{e}")

    def load(self) -> None:
        with self._lock:
            self._migrate_legacy()
            with connection(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM scheduled_tasks WHERE deleted_at = ''"
                ).fetchall()
            tasks: List[Dict[str, Any]] = []
            for row in rows:
                raw_task = _row_to_task(row)
                try:
                    task = self._normalize_task(raw_task)
                except (ScheduledTaskError, ValueError):
                    continue
                task["deleted_at"] = ""
                tasks.append(task)
            self.tasks = tasks
            self._sort()
            stamps = [
                str(task.get("updated_at") or "") for task in self.tasks
            ]
            self.updated_at = max(stamps, default="")

    @staticmethod
    def _normalize_task(item: Dict[str, Any]) -> Dict[str, Any]:
        schedule_fields = _validate_schedule_fields(
            item.get("schedule"),
            item.get("time"),
            item.get("weekdays") or [],
            item.get("date"),
            item.get("interval_minutes") or 0,
        )
        now = datetime.now().isoformat()
        task = {
            "id": str(item.get("id") or uuid.uuid4()),
            "name": _normalize_name(item.get("name")),
            "prompt": _normalize_prompt(item.get("prompt")),
            **schedule_fields,
            "notify_chat": bool(item.get("notify_chat", True)),
            "enabled": bool(item.get("enabled", True)),
            "created_at": str(item.get("created_at") or now),
            "updated_at": str(item.get("updated_at") or now),
            "deleted_at": str(item.get("deleted_at") or ""),
            "last_run_at": str(item.get("last_run_at") or ""),
            "last_status": str(item.get("last_status") or ""),
            "last_result": str(item.get("last_result") or "")[:MAX_RESULT_CHARS],
            "last_error": str(item.get("last_error") or "")[:MAX_RESULT_CHARS],
            "run_count": int(item.get("run_count") or 0),
            "runs": [],
        }
        next_run = str(item.get("next_run_at") or "")
        if not _parse_dt(next_run):
            next_run = compute_next_run(
                task["schedule"],
                task["time"],
                task["weekdays"],
                task["date"],
                task["interval_minutes"],
            )
        if task["schedule"] == "once" and not next_run:
            task["enabled"] = False
        task["next_run_at"] = next_run if task["enabled"] else ""

        runs = item.get("runs")
        if isinstance(runs, list):
            for run in runs[-MAX_RUNS:]:
                if not isinstance(run, dict):
                    continue
                task["runs"].append({
                    "at": str(run.get("at") or ""),
                    "trigger": str(run.get("trigger") or "schedule"),
                    "status": str(run.get("status") or ""),
                    "result": str(run.get("result") or "")[:MAX_RESULT_CHARS],
                    "error": str(run.get("error") or "")[:MAX_RESULT_CHARS],
                    "duration_ms": int(run.get("duration_ms") or 0),
                })
        return task

    def _sort(self) -> None:
        self.tasks.sort(
            key=lambda task: (
                0 if task.get("enabled") else 1,
                str(task.get("next_run_at") or "9999"),
                str(task.get("name") or ""),
            )
        )

    @staticmethod
    def _public(task: Dict[str, Any], include_runs: bool = False) -> Dict[str, Any]:
        data = dict(task)
        data["schedule_text"] = describe_schedule(task)
        data.pop("deleted_at", None)
        if not include_runs:
            data.pop("runs", None)
        return data

    # ------------------------- 查询 -------------------------
    def list_tasks(self, include_runs: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                self._public(task, include_runs=include_runs)
                for task in self.tasks
            ]

    def list_deleted_tasks(self, include_runs: bool = False) -> List[Dict[str, Any]]:
        with self._lock, connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE deleted_at != '' "
                "ORDER BY deleted_at DESC, updated_at DESC, id DESC"
            ).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            raw_task = _row_to_task(row)
            try:
                task = self._normalize_task(raw_task)
            except (ScheduledTaskError, ValueError):
                continue
            task["deleted_at"] = str(row["deleted_at"] or "")
            item = self._public(task, include_runs=include_runs)
            item["deleted_at"] = task["deleted_at"]
            item["were_enabled"] = bool(task.get("enabled"))
            item["enabled"] = False
            result.append(item)
        return result

    def get_task(
        self,
        task_id: str,
        include_runs: bool = True,
        *,
        include_deleted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        target = str(task_id or "").strip()
        if not target:
            return None
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (target,)
            ).fetchone()
        if row is None:
            return None
        raw_task = _row_to_task(row)
        if raw_task.get("deleted_at") and not include_deleted:
            return None
        try:
            task = self._normalize_task(raw_task)
        except (ScheduledTaskError, ValueError):
            return None
        if raw_task.get("deleted_at"):
            task["deleted_at"] = raw_task["deleted_at"]
        data = self._public(task, include_runs=include_runs)
        if raw_task.get("deleted_at"):
            data["deleted_at"] = raw_task["deleted_at"]
        return data

    def due_tasks(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        current = now or datetime.now()
        with self._lock:
            result = []
            for task in self.tasks:
                if not task.get("enabled"):
                    continue
                next_run = _parse_dt(task.get("next_run_at"))
                if next_run is not None and next_run <= current:
                    result.append(self._public(task, include_runs=False))
            return result

    def status(self) -> Dict[str, Any]:
        with self._lock:
            enabled = [task for task in self.tasks if task.get("enabled")]
            next_task = min(
                enabled,
                key=lambda task: task.get("next_run_at") or "9999",
                default=None,
            )
            deleted_count = self._count_deleted()
            return {
                "tasks": len(self.tasks),
                "enabled": len(enabled),
                "deleted": deleted_count,
                "next_run_at": next_task.get("next_run_at") if next_task else "",
                "next_task": next_task.get("name") if next_task else "",
                "updated_at": self.updated_at,
            }

    def _count_deleted(self) -> int:
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM scheduled_tasks WHERE deleted_at != ''"
            ).fetchone()
        return int(row["n"] or 0)

    # ------------------------- 写入 -------------------------
    def add_task(
        self,
        name: str,
        prompt: str,
        schedule: str,
        time: str = "",
        weekdays: Optional[List[Any]] = None,
        date: str = "",
        interval_minutes: int = 0,
        notify_chat: bool = True,
        enabled: bool = True,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        current = now or datetime.now()
        fields = _validate_schedule_fields(
            schedule, time, weekdays or [], date, interval_minutes
        )
        next_run = compute_next_run(
            fields["schedule"],
            fields["time"],
            fields["weekdays"],
            fields["date"],
            fields["interval_minutes"],
            now=current,
        )
        if fields["schedule"] == "once" and not next_run:
            raise ScheduledTaskError("一次性任务的时间已经过去，请选择将来的时间")
        timestamp = current.isoformat()
        task = {
            "id": str(uuid.uuid4()),
            "name": _normalize_name(name),
            "prompt": _normalize_prompt(prompt),
            **fields,
            "notify_chat": bool(notify_chat),
            "enabled": bool(enabled),
            "next_run_at": next_run if enabled else "",
            "created_at": timestamp,
            "updated_at": timestamp,
            "deleted_at": "",
            "last_run_at": "",
            "last_status": "",
            "last_result": "",
            "last_error": "",
            "run_count": 0,
            "runs": [],
        }
        with self._lock:
            if len(self.tasks) >= MAX_TASKS:
                raise ScheduledTaskError(f"定时任务最多 {MAX_TASKS} 个")
            with connection(self.db_path) as conn:
                conn.execute(_INSERT_SQL, _task_row_values(task))
            self.tasks.append(task)
            self._sort()
            self.updated_at = timestamp
        return self._public(task, include_runs=True)

    def update_task(self, task_id: str, **fields: Any) -> Dict[str, Any]:
        """页面上编辑任务（模型工具不再提供修改能力）。"""
        target = str(task_id or "").strip()
        if not target:
            raise ScheduledTaskError("缺少任务 ID")
        with self._lock:
            task = next(
                (item for item in self.tasks if item.get("id") == target),
                None,
            )
            if task is None:
                raise ScheduledTaskError(f"找不到任务：{target}")

            schedule_changed = any(
                key in fields
                for key in ("schedule", "time", "weekdays", "date", "interval_minutes")
            )
            current = datetime.now()
            updated = dict(task)
            if "name" in fields:
                updated["name"] = _normalize_name(fields["name"])
            if "prompt" in fields:
                updated["prompt"] = _normalize_prompt(fields["prompt"])
            if "notify_chat" in fields:
                updated["notify_chat"] = bool(fields["notify_chat"])

            if schedule_changed:
                schedule_fields = _validate_schedule_fields(
                    fields.get("schedule", updated["schedule"]),
                    fields.get("time", updated["time"]),
                    fields.get("weekdays", updated["weekdays"]),
                    fields.get("date", updated["date"]),
                    fields.get("interval_minutes", updated["interval_minutes"]),
                )
                updated.update(schedule_fields)

            if "enabled" in fields:
                updated["enabled"] = bool(fields["enabled"])

            if updated["enabled"]:
                if schedule_changed or "enabled" in fields or not updated.get("next_run_at"):
                    next_run = compute_next_run(
                        updated["schedule"],
                        updated["time"],
                        updated["weekdays"],
                        updated["date"],
                        updated["interval_minutes"],
                        now=current,
                    )
                    if updated["schedule"] == "once" and not next_run:
                        raise ScheduledTaskError(
                            "一次性任务的时间已经过去，请选择将来的时间"
                        )
                    updated["next_run_at"] = next_run
            else:
                updated["next_run_at"] = ""

            updated["updated_at"] = current.isoformat()
            # 全部校验通过后再替换原任务，避免失败时留下半截修改
            task.clear()
            task.update(updated)
            with connection(self.db_path) as conn:
                conn.execute(_UPDATE_SQL, _task_row_values(task)[1:] + (task["id"],))
            self._sort()
            self.updated_at = updated["updated_at"]
            return self._public(task, include_runs=True)

    def delete_task(self, task_id: str) -> Dict[str, Any]:
        """逻辑删除：写 deleted_at，停止调度，任务仍留在回收站。"""
        target = str(task_id or "").strip()
        if not target:
            raise ScheduledTaskError("缺少任务 ID")
        with self._lock:
            task = next(
                (item for item in self.tasks if item.get("id") == target),
                None,
            )
            if task is None:
                raise ScheduledTaskError(f"找不到任务：{target}")
            now = datetime.now().isoformat()
            task["deleted_at"] = now
            task["updated_at"] = now
            task["enabled"] = False
            task["next_run_at"] = ""
            with connection(self.db_path) as conn:
                conn.execute(_UPDATE_SQL, _task_row_values(task)[1:] + (target,))
            self.tasks = [item for item in self.tasks if item.get("id") != target]
            self.updated_at = now
            deleted = dict(task)
        return {
            "ok": True,
            "id": target,
            "deleted": True,
            "logical_delete": True,
            "deleted_at": now,
            "task": self._public(deleted, include_runs=True),
        }

    def purge_task(self, task_id: str) -> Dict[str, Any]:
        """彻底删除一个已逻辑删除的任务（页面回收站里由用户手动触发）。"""
        target = str(task_id or "").strip()
        if not target:
            raise ScheduledTaskError("缺少任务 ID")
        with self._lock, connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT deleted_at FROM scheduled_tasks WHERE id = ?", (target,)
            ).fetchone()
            if row is None:
                raise ScheduledTaskError(f"找不到任务：{target}")
            if not row["deleted_at"]:
                raise ScheduledTaskError("只能彻底删除已逻辑删除的任务")
            conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (target,))
        return {"ok": True, "id": target, "purged": True}

    def purge_deleted_tasks(self) -> int:
        with self._lock, connection(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM scheduled_tasks WHERE deleted_at != ''"
            )
            return int(cur.rowcount or 0)

    def record_run(
        self,
        task_id: str,
        status: str,
        result: str = "",
        error: str = "",
        trigger: str = "schedule",
        duration_ms: int = 0,
        next_run_at: str = "",
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        current = now or datetime.now()
        with self._lock:
            task = next(
                (item for item in self.tasks if item.get("id") == task_id),
                None,
            )
            if task is None:
                return None
            task["last_run_at"] = current.isoformat()
            task["last_status"] = str(status or "")
            task["last_result"] = str(result or "")[:MAX_RESULT_CHARS]
            task["last_error"] = str(error or "")[:MAX_RESULT_CHARS]
            task["run_count"] = int(task.get("run_count") or 0) + 1
            task["updated_at"] = current.isoformat()
            if task["schedule"] == "once":
                task["enabled"] = False
                task["next_run_at"] = ""
            elif task.get("enabled"):
                task["next_run_at"] = next_run_at or compute_next_run(
                    task["schedule"],
                    task["time"],
                    task["weekdays"],
                    task["date"],
                    task["interval_minutes"],
                    now=current,
                )
            else:
                task["next_run_at"] = ""
            run = {
                "at": current.isoformat(),
                "trigger": str(trigger or "schedule"),
                "status": str(status or ""),
                "result": str(result or "")[:MAX_RESULT_CHARS],
                "error": str(error or "")[:MAX_RESULT_CHARS],
                "duration_ms": int(duration_ms or 0),
            }
            runs = list(task.get("runs") or [])
            runs.append(run)
            task["runs"] = runs[-MAX_RUNS:]
            with connection(self.db_path) as conn:
                conn.execute(_UPDATE_SQL, _task_row_values(task)[1:] + (task["id"],))
            self._sort()
            self.updated_at = task["updated_at"]
            return self._public(task, include_runs=True)

    def next_run_for(self, task: Dict[str, Any]) -> str:
        return compute_next_run(
            task.get("schedule", ""),
            task.get("time", ""),
            task.get("weekdays") or [],
            task.get("date", ""),
            task.get("interval_minutes") or 0,
        )
