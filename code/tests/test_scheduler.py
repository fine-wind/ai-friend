"""定时任务调度器测试。"""

import math
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.scheduler import TaskScheduler
from code.models.llm_adapter import LLMAdapter


class TextAdapter(LLMAdapter):
    """固定返回一句话的测试适配器。"""

    kind = "text"

    def __init__(self, text="今天晴，20 度。"):
        super().__init__("text")
        self.text = text

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return self.text

    def stream_chat(self, messages, tools=None):
        yield {"type": "text", "text": self.text}


class TaskSchedulerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.friend = AIFriend(
            memory_path=str(tmp / "memory.md"),
            profile_path=str(tmp / "friend.json"),
            branch_dir=str(tmp / "branches"),
            workspace_dir=str(tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )
        self.friend.llm_adapter = TextAdapter()
        self.scheduler = TaskScheduler(
            self.friend,
            self.friend.scheduled_tasks,
            run_lock=threading.Lock(),
            check_interval=5,
        )

    def tearDown(self):
        self.scheduler.stop()
        self._tmp.cleanup()

    def _add_task(self, name="早上查天气", schedule="interval", **kwargs):
        return self.friend.scheduled_tasks.add_task(
            name=name,
            prompt="查一下今天的天气",
            schedule=schedule,
            interval_minutes=60 if schedule == "interval" else 0,
            **kwargs,
        )

    def test_check_idle_compact_delegates_to_friend(self):
        called = []

        class StubFriend:
            def maybe_idle_compact(self):
                called.append(True)
                return {"ok": True}

        scheduler = TaskScheduler(
            StubFriend(),
            self.friend.scheduled_tasks,
            run_lock=threading.Lock(),
            check_interval=5,
        )
        result = scheduler.check_idle_compact()
        self.assertTrue(result["ok"])
        self.assertEqual(called, [True])

    def test_run_task_executes_and_notifies_chat(self):
        task = self._add_task()
        result = self.scheduler.run_task(task["id"], trigger="manual")

        self.assertTrue(result["ok"])
        self.assertEqual(result["task"]["last_status"], "success")
        self.assertIn("今天晴", result["task"]["last_result"])
        self.assertEqual(result["task"]["run_count"], 1)

        history = self.friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[0]["kind"], "scheduled_task")
        self.assertTrue(history[0]["hidden"])
        self.assertIn("早上查天气", history[0]["content"])
        self.assertIn("今天晴", history[0]["content"])
        # 推送的消息只发给模型，不显示在聊天页
        self.assertEqual(self.friend.memory.get_visible_history(50), [])

    def test_run_task_without_notify_chat(self):
        task = self._add_task(notify_chat=False)
        result = self.scheduler.run_task(task["id"])

        self.assertTrue(result["ok"])
        self.assertEqual(self.friend.get_recent_history(10), [])

    def test_run_task_without_llm_records_error(self):
        task = self._add_task()
        self.friend.llm_adapter = None
        result = self.scheduler.run_task(task["id"])

        self.assertFalse(result["ok"])
        self.assertEqual(result["task"]["last_status"], "error")
        self.assertIn("未配置", result["task"]["last_error"])
        self.assertEqual(self.friend.get_recent_history(10), [])

    def test_check_due_runs_overdue_task(self):
        task = self._add_task()
        self.friend.scheduled_tasks.tasks[0]["next_run_at"] = (
            datetime.now() - timedelta(minutes=1)
        ).isoformat()

        self.scheduler.check_due()

        updated = self.friend.scheduled_tasks.get_task(task["id"], include_runs=False)
        self.assertEqual(updated["last_status"], "success")
        self.assertGreaterEqual(updated["run_count"], 1)
        self.assertTrue(updated["next_run_at"])
        self.assertEqual(len(self.friend.get_recent_history(10)), 1)

    def test_run_task_async_and_running_guard(self):
        task = self._add_task()
        self.assertTrue(self.scheduler.run_task_async(task["id"]))

        deadline = datetime.now() + timedelta(seconds=5)
        while datetime.now() < deadline:
            current = self.friend.scheduled_tasks.get_task(task["id"], include_runs=False)
            if current.get("last_run_at"):
                break
            threading.Event().wait(0.02)

        current = self.friend.scheduled_tasks.get_task(task["id"], include_runs=False)
        self.assertEqual(current["last_status"], "success")
        self.assertEqual(len(self.friend.get_recent_history(10)), 1)

    def test_status(self):
        task = self._add_task()
        status = self.scheduler.status()
        self.assertFalse(status["running"])
        self.assertIn("check_interval", status)
        self.assertTrue(status["next_run_at"])
        self.assertEqual(status["next_task"], task["name"])
        self.assertFalse(math.isnan(status["check_interval"]))
        self.assertIn("pending_reminders", status)

    def test_calendar_reminder_pushed_to_mainline(self):
        event = self.friend.calendar.add_event(
            "项目上线",
            "2026-12-20",
            "09:30",
            remind_minutes=15,
        )
        triggered = threading.Event()
        self.friend.turn_trigger = lambda text, trigger_id=None: triggered.set()

        self.friend.notify_calendar_reminder(event)

        history = self.friend.get_recent_history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[0]["kind"], "calendar_reminder")
        self.assertFalse(history[0].get("hidden", False))
        self.assertIn("项目上线", history[0]["content"])
        self.assertTrue(triggered.wait(5))

        built = self.friend._build_messages([])
        wrapped = [
            item for item in built
            if item["role"] == "user"
            and '<background_event kind="calendar_reminder">' in item["content"]
        ]
        self.assertEqual(len(wrapped), 1)
        self.assertIn("项目上线", wrapped[0]["content"])

    def test_check_reminders_pushes_and_marks_reminded(self):
        event = self.friend.calendar.add_event(
            "开会",
            "2026-12-20",
            "10:00",
            remind_minutes=30,
        )
        # 不依赖真实时间：直接让这个事项进入待提醒列表
        self.friend.calendar.pending_reminders = lambda now=None: [
            self.friend.calendar.get_event(event["id"])
        ]
        self.friend.turn_trigger = lambda text, trigger_id=None: None

        self.scheduler.check_reminders()

        stored = self.friend.calendar.get_event(event["id"])
        self.assertTrue(stored["reminded_at"])
        kinds = [item.get("kind") for item in self.friend.get_recent_history(10)]
        self.assertIn("calendar_reminder", kinds)


if __name__ == "__main__":
    unittest.main()
