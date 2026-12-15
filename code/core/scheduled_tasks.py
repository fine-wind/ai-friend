"""定时任务。

任务保存在 ``data/tasks.json``，由后台调度器按 ``next_run_at`` 执行：

    {
      "version": "1.0",
      "updated_at": "2026-12-14T12:00:00",
      "tasks": [
        {
          "id": "uuid",
          "name": "早上查天气",
          "prompt": "查一下今天的天气，简洁地告诉我",
          "schedule": "daily",
          "time": "08:00",
          "weekdays": [],
          "date": "",
          "interval_minutes": 0,
          "notify_chat": true,
          "enabled": true,
          "next_run_at": "2026-12-15T08:00:00",
          "created_at": "...",
          "updated_at": "...",
          "last_run_at": "",
          "last_status": "",
          "last_result": "",
          "last_error": "",
          "run_count": 0,
          "runs": []
        }
      ]
    }

支持的重复方式：

- ``daily``：每天固定时间
- ``weekly``：每周指定星期几的固定时间
- ``once``：指定日期和时间执行一次
- ``interval``：每隔 N 分钟执行一次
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
DEFAULT_TASKS_PATH = PROJECT_ROOT / "data" / "tasks.json"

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


class ScheduledTaskStore:
    """读写定时任务与执行记录。"""

    def __init__(self, tasks_path: Optional[str] = None) -> None:
        self.tasks_path = Path(tasks_path) if tasks_path else DEFAULT_TASKS_PATH
        self.tasks: List[Dict[str, Any]] = []
        self.updated_at = ""
        self._lock = threading.RLock()
        self.load()

    # ------------------------- 读写文件 -------------------------
    def load(self) -> None:
        with self._lock:
            self.tasks = []
            self.updated_at = ""
            if not self.tasks_path.exists():
                return
            raw = read_json(self.tasks_path)
            if not isinstance(raw, dict):
                print(f"定时任务文件格式不正确：{self.tasks_path}，将使用空任务列表")
                return
            self.updated_at = str(raw.get("updated_at") or "")
            tasks = raw.get("tasks")
            if not isinstance(tasks, list):
                return
            for item in tasks:
                if not isinstance(item, dict):
                    continue
                try:
                    task = self._normalize_task(item)
                except (ScheduledTaskError, ValueError):
                    continue
                self.tasks.append(task)
            self._sort()

    def _save(self) -> None:
        self.updated_at = datetime.now().isoformat()
        write_json(
            self.tasks_path,
            {
                "version": "1.0",
                "updated_at": self.updated_at,
                "tasks": self.tasks,
            },
        )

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

    def get_task(
        self,
        task_id: str,
        include_runs: bool = True,
    ) -> Optional[Dict[str, Any]]:
        target = str(task_id or "").strip()
        if not target:
            return None
        with self._lock:
            for task in self.tasks:
                if task.get("id") == target:
                    return self._public(task, include_runs=include_runs)
        return None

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
            return {
                "tasks": len(self.tasks),
                "enabled": len(enabled),
                "next_run_at": next_task.get("next_run_at") if next_task else "",
                "next_task": next_task.get("name") if next_task else "",
                "updated_at": self.updated_at,
            }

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
            self.tasks.append(task)
            self._sort()
            self._save()
        return self._public(task, include_runs=True)

    def update_task(self, task_id: str, **fields: Any) -> Dict[str, Any]:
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
            self._sort()
            self._save()
            return self._public(task, include_runs=True)

    def delete_task(self, task_id: str) -> Dict[str, Any]:
        target = str(task_id or "").strip()
        if not target:
            raise ScheduledTaskError("缺少任务 ID")
        with self._lock:
            before = len(self.tasks)
            self.tasks = [task for task in self.tasks if task.get("id") != target]
            if len(self.tasks) == before:
                raise ScheduledTaskError(f"找不到任务：{target}")
            self._sort()
            self._save()
        return {"ok": True, "id": target}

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
            self._sort()
            self._save()
            return self._public(task, include_runs=True)

    def next_run_for(self, task: Dict[str, Any]) -> str:
        return compute_next_run(
            task.get("schedule", ""),
            task.get("time", ""),
            task.get("weekdays") or [],
            task.get("date", ""),
            task.get("interval_minutes") or 0,
        )
