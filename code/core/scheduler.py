"""定时任务调度器。

在后台线程里定期做两件事：

1. 检查 ``ScheduledTaskStore``，把到期的任务交给
   ``AIFriend.run_scheduled_task`` 在独立上下文里执行；执行结果写回任务记录，
   并把结果推送到主线（必要时再自动开一轮回复）。
2. 检查 ``CalendarStore`` 里即将开始的事项，到点前推送到主线。

调度器只在 Web 服务启动时通过 :func:`code.web.web_interface.run_server`
启动；测试或其他入口可以直接调用 ``run_task`` 同步执行。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Dict, Optional

from .logging_utils import get_logger

logger = get_logger("scheduler")

DEFAULT_CHECK_INTERVAL = 15.0
MIN_CHECK_INTERVAL = 5.0
MAX_CHECK_INTERVAL = 300.0


class TaskScheduler:
    """按 ``next_run_at`` 执行定时任务。"""

    def __init__(
        self,
        friend: Any,
        tasks: Any,
        run_lock: Optional[threading.Lock] = None,
        check_interval: float = DEFAULT_CHECK_INTERVAL,
    ) -> None:
        self.friend = friend
        self.tasks = tasks
        self.run_lock = run_lock or threading.RLock()
        try:
            interval = float(check_interval)
        except (TypeError, ValueError):
            interval = DEFAULT_CHECK_INTERVAL
        self.check_interval = max(
            MIN_CHECK_INTERVAL,
            min(interval, MAX_CHECK_INTERVAL),
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()
        self._running_ids: set = set()
        self.started_at = ""
        self.last_check_at = ""
        self.last_error = ""

    # ------------------------- 生命周期 -------------------------
    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self.started_at = datetime.now().isoformat()
            self._thread = threading.Thread(
                target=self._loop,
                name="scheduled-tasks",
                daemon=True,
            )
            self._thread.start()
        logger.info("定时任务调度器已启动（每 %.0f 秒检查）", self.check_interval)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        logger.info("定时任务调度器已停止")

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            running = self._thread is not None and self._thread.is_alive()
            running_ids = sorted(self._running_ids)
        task_status = self.tasks.status()
        calendar = getattr(self.friend, "calendar", None)
        pending_reminders = (
            len(calendar.pending_reminders()) if calendar is not None else 0
        )
        return {
            "running": running,
            "started_at": self.started_at,
            "last_check_at": self.last_check_at,
            "last_error": self.last_error,
            "check_interval": self.check_interval,
            "running_ids": running_ids,
            "pending_reminders": pending_reminders,
            "next_run_at": task_status.get("next_run_at", ""),
            "next_task": task_status.get("next_task", ""),
        }

    # ------------------------- 调度循环 -------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_due()
            except Exception as e:  # 调度器自身异常不能杀掉线程
                self.last_error = str(e)
                logger.exception("定时任务检查失败")
            try:
                self.check_reminders()
            except Exception as e:
                self.last_error = str(e)
                logger.exception("日历提醒检查失败")
            try:
                self.check_idle_compact()
            except Exception as e:
                self.last_error = str(e)
                logger.exception("空闲压缩检查失败")
            self._stop.wait(self.check_interval)

    def check_reminders(self) -> None:
        """把即将开始的日历事项推送到主线。"""
        calendar = getattr(self.friend, "calendar", None)
        if calendar is None:
            return
        for event in calendar.pending_reminders():
            if self._stop.is_set():
                break
            try:
                # 先标记再推送，避免推送过程中异常导致重复提醒
                calendar.mark_reminded(str(event.get("id") or ""))
                with self.run_lock:
                    self.friend.notify_calendar_reminder(event)
            except Exception:
                logger.exception("日历提醒推送失败：%s", event.get("title"))

    def check_idle_compact(self) -> Optional[Dict[str, Any]]:
        """主线会话空闲超过设定时间时自动压缩一次。"""
        checker = getattr(self.friend, "maybe_idle_compact", None)
        if not callable(checker):
            return None
        return checker()

    def check_due(self) -> None:
        self.last_check_at = datetime.now().isoformat()
        self.last_error = ""
        due = self.tasks.due_tasks()
        for task in due:
            if self._stop.is_set():
                break
            try:
                self.run_task(task.get("id", ""), trigger="schedule")
            except Exception as e:
                self.last_error = str(e)
                logger.exception("定时任务执行异常：%s", task.get("name"))

    # ------------------------- 执行任务 -------------------------
    def run_task(self, task_id: str, trigger: str = "manual") -> Dict[str, Any]:
        """同步执行一个任务；返回执行结果和更新后的任务。"""
        task = self.tasks.get_task(task_id, include_runs=False)
        if task is None:
            raise ValueError(f"找不到任务：{task_id}")
        if not self._reserve(task_id):
            return {"ok": False, "running": True, "error": "任务正在执行"}
        try:
            return self._execute(task, trigger)
        finally:
            self._release(task_id)

    def run_task_async(self, task_id: str, trigger: str = "manual") -> bool:
        """在后台线程执行一个任务；已在使用时返回 False。"""
        task = self.tasks.get_task(task_id, include_runs=False)
        if task is None:
            raise ValueError(f"找不到任务：{task_id}")
        if not self._reserve(task_id):
            return False

        def worker() -> None:
            try:
                self._execute(task, trigger)
            except Exception:
                logger.exception("后台定时任务执行失败：%s", task.get("name"))
            finally:
                self._release(task_id)

        try:
            threading.Thread(
                target=worker,
                name=f"scheduled-task-{task_id[:8]}",
                daemon=True,
            ).start()
        except Exception:
            self._release(task_id)
            raise
        return True

    def _execute(self, task: Dict[str, Any], trigger: str) -> Dict[str, Any]:
        task_id = str(task.get("id") or "")
        name = str(task.get("name") or "定时任务")
        started = time.monotonic()
        status = "error"
        result = ""
        error = ""

        if self.friend.llm_adapter is None:
            error = "未配置可用的 LLM 后端"
        else:
            logger.info("定时任务开始 -> %s（%s）", name, trigger)
            try:
                with self.run_lock:
                    result = self.friend.run_scheduled_task(task.get("prompt", ""))
                status = "success"
            except Exception as e:
                error = str(e)
                logger.exception("定时任务失败：%s", name)
            try:
                with self.run_lock:
                    self._notify(task, result, error)
            except Exception:
                logger.exception("定时任务结果写入聊天失败：%s", name)

        duration_ms = int((time.monotonic() - started) * 1000)
        updated = self.tasks.record_run(
            task_id,
            status=status,
            result=result,
            error=error,
            trigger=trigger,
            duration_ms=duration_ms,
            next_run_at="",
        )
        logger.info(
            "定时任务结束 <- %s status=%s（%dms）",
            name,
            status,
            duration_ms,
        )
        if updated is None:
            return {"ok": False, "error": "任务已被删除"}
        return {"ok": status == "success", "task": updated, "error": error}

    def _notify(self, task: Dict[str, Any], result: str, error: str) -> None:
        if not task.get("notify_chat", True):
            return
        self.friend.notify_scheduled_task(task, result, error)

    # ------------------------- 运行中任务集合 -------------------------
    def _reserve(self, task_id: str) -> bool:
        target = str(task_id or "").strip()
        if not target:
            return False
        with self._state_lock:
            if target in self._running_ids:
                return False
            self._running_ids.add(target)
            return True

    def _release(self, task_id: str) -> None:
        with self._state_lock:
            self._running_ids.discard(str(task_id or "").strip())
