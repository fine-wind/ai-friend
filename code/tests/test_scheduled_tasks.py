"""定时任务存储测试。"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.scheduled_tasks import (
    ScheduledTaskError,
    ScheduledTaskStore,
    compute_next_run,
    describe_schedule,
)


class ScheduledTaskStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "tasks.json"
        self.store = ScheduledTaskStore(str(self.path))
        self.now = datetime(2026, 12, 14, 15, 0, 0)  # 周一

    def tearDown(self):
        self._tmp.cleanup()

    def _add_daily(self, name="每天早上查天气"):
        return self.store.add_task(
            name=name,
            prompt="查一下今天的天气",
            schedule="daily",
            time="08:00",
            notify_chat=True,
            now=self.now,
        )

    def test_daily_next_run(self):
        task = self._add_daily()
        self.assertEqual(task["schedule"], "daily")
        self.assertEqual(task["schedule_text"], "每天 08:00")
        self.assertEqual(
            datetime.fromisoformat(task["next_run_at"]),
            datetime(2026, 12, 15, 8, 0, 0),
        )
        self.assertTrue(task["enabled"])

    def test_weekly_next_run(self):
        task = self.store.add_task(
            name="每周一三",
            prompt="整理资料",
            schedule="weekly",
            time="09:30",
            weekdays=[1, 3],
            now=self.now,
        )
        self.assertEqual(task["weekdays"], [1, 3])
        self.assertEqual(task["schedule_text"], "每周一、周三 09:30")
        self.assertEqual(
            datetime.fromisoformat(task["next_run_at"]),
            datetime(2026, 12, 16, 9, 30, 0),
        )

    def test_once_and_interval(self):
        once = self.store.add_task(
            name="一次性提醒",
            prompt="提醒我交报告",
            schedule="once",
            date="2026-12-20",
            time="10:00",
            now=self.now,
        )
        self.assertEqual(
            datetime.fromisoformat(once["next_run_at"]),
            datetime(2026, 12, 20, 10, 0, 0),
        )

        interval = self.store.add_task(
            name="间隔任务",
            prompt="喝水",
            schedule="interval",
            interval_minutes=30,
            now=self.now,
        )
        self.assertEqual(
            datetime.fromisoformat(interval["next_run_at"]),
            self.now + timedelta(minutes=30),
        )
        self.assertEqual(interval["schedule_text"], "每 30 分钟")

        with self.assertRaises(ScheduledTaskError):
            self.store.add_task(
                name="过期一次性",
                prompt="来不及了",
                schedule="once",
                date="2026-12-01",
                time="10:00",
                now=self.now,
            )

    def test_due_tasks(self):
        task = self._add_daily()
        self.assertEqual(self.store.due_tasks(self.now), [])

        self.store.tasks[0]["next_run_at"] = (
            self.now - timedelta(minutes=1)
        ).isoformat()
        due = self.store.due_tasks(self.now)
        self.assertEqual([item["id"] for item in due], [task["id"]])

        self.store.tasks[0]["enabled"] = False
        self.assertEqual(self.store.due_tasks(self.now), [])

    def test_update_recomputes_or_clears_next_run(self):
        task = self._add_daily()
        updated = self.store.update_task(task["id"], time="20:00")
        self.assertEqual(updated["time"], "20:00")
        self.assertTrue(updated["next_run_at"])

        disabled = self.store.update_task(task["id"], enabled=False)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["next_run_at"], "")

        enabled = self.store.update_task(task["id"], enabled=True)
        self.assertTrue(enabled["enabled"])
        self.assertTrue(enabled["next_run_at"])

        with self.assertRaises(ScheduledTaskError):
            self.store.update_task(task["id"], schedule="once", date="2026-12-01")

    def test_record_run_and_history(self):
        task = self._add_daily()
        updated = self.store.record_run(
            task["id"],
            status="success",
            result="今天晴",
            trigger="schedule",
            duration_ms=123,
            next_run_at="2026-12-16T08:00:00",
            now=self.now,
        )
        self.assertEqual(updated["last_status"], "success")
        self.assertEqual(updated["last_result"], "今天晴")
        self.assertEqual(updated["run_count"], 1)
        self.assertEqual(len(updated["runs"]), 1)
        self.assertEqual(updated["runs"][0]["duration_ms"], 123)
        self.assertEqual(updated["next_run_at"], "2026-12-16T08:00:00")

        for _ in range(25):
            updated = self.store.record_run(
                task["id"],
                status="error",
                error="失败了",
                next_run_at="2026-12-16T08:00:00",
                now=self.now,
            )
        self.assertEqual(len(updated["runs"]), 20)
        self.assertEqual(updated["run_count"], 26)

        once = self.store.add_task(
            name="一次性",
            prompt="执行一次",
            schedule="once",
            date="2026-12-20",
            time="10:00",
            now=self.now,
        )
        finished = self.store.record_run(
            once["id"],
            status="success",
            result="完成",
            now=self.now,
        )
        self.assertFalse(finished["enabled"])
        self.assertEqual(finished["next_run_at"], "")

    def test_persist_and_status(self):
        task = self._add_daily()
        reloaded = ScheduledTaskStore(str(self.path))
        self.assertEqual(len(reloaded.tasks), 1)
        self.assertEqual(reloaded.tasks[0]["id"], task["id"])
        self.assertEqual(reloaded.tasks[0]["prompt"], task["prompt"])

        status = reloaded.status()
        self.assertEqual(status["tasks"], 1)
        self.assertEqual(status["enabled"], 1)
        self.assertEqual(status["next_task"], "每天早上查天气")

    def test_validation_and_delete(self):
        with self.assertRaises(ScheduledTaskError):
            self.store.add_task("", "内容", "daily", time="08:00")
        with self.assertRaises(ScheduledTaskError):
            self.store.add_task("名称", "", "daily", time="08:00")
        with self.assertRaises(ScheduledTaskError):
            self.store.add_task("名称", "内容", "bogus")
        with self.assertRaises(ScheduledTaskError):
            self.store.add_task("名称", "内容", "weekly", time="08:00")
        with self.assertRaises(ScheduledTaskError):
            self.store.add_task("名称", "内容", "interval", interval_minutes=0)

        task = self._add_daily()
        result = self.store.delete_task(task["id"])
        self.assertTrue(result["logical_delete"])
        self.assertTrue(result["deleted_at"])
        self.assertEqual(self.store.list_tasks(), [])
        with self.assertRaises(ScheduledTaskError):
            self.store.delete_task(task["id"])
        # 逻辑删除后仍在数据库里，只有用户手动彻底删除才会移除。
        deleted = self.store.list_deleted_tasks()
        self.assertEqual([item["id"] for item in deleted], [task["id"]])
        self.assertTrue(deleted[0]["deleted_at"])
        reloaded = ScheduledTaskStore(str(self.path))
        self.assertEqual(reloaded.list_tasks(), [])
        self.assertEqual(
            [item["id"] for item in reloaded.list_deleted_tasks()],
            [task["id"]],
        )
        purged = self.store.purge_task(task["id"])
        self.assertTrue(purged["purged"])
        self.assertEqual(self.store.list_deleted_tasks(), [])
        with self.assertRaises(ScheduledTaskError):
            self.store.purge_task(task["id"])

    def test_purge_rejects_active_task(self):
        task = self._add_daily()
        with self.assertRaises(ScheduledTaskError):
            self.store.purge_task(task["id"])
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_deleted_task_is_not_due(self):
        task = self.store.add_task(
            name="到点任务",
            prompt="执行",
            schedule="interval",
            interval_minutes=1,
            now=self.now,
        )
        self.assertEqual(self.store.due_tasks(self.now + timedelta(minutes=5))[0]["id"], task["id"])
        self.store.delete_task(task["id"])
        self.assertEqual(self.store.due_tasks(self.now + timedelta(minutes=5)), [])

    def test_legacy_tasks_json_migration(self):
        legacy_dir = Path(self._tmp.name) / "legacy-tasks"
        legacy_dir.mkdir()
        legacy = legacy_dir / "tasks.json"
        legacy.write_text(
            json.dumps({
                "version": "1.0",
                "tasks": [{
                    "id": "legacy-task",
                    "name": "旧任务",
                    "prompt": "旧内容",
                    "schedule": "daily",
                    "time": "09:00",
                    "notify_chat": True,
                    "enabled": True,
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        store = ScheduledTaskStore(str(legacy))
        self.assertEqual([t["id"] for t in store.list_tasks()], ["legacy-task"])
        self.assertTrue((legacy_dir / "tasks.json.migrated").exists())
        self.assertFalse(legacy.exists())
        reloaded = ScheduledTaskStore(str(legacy))
        self.assertEqual([t["id"] for t in reloaded.list_tasks()], ["legacy-task"])

    def test_compute_next_run_helpers(self):
        now = datetime(2026, 12, 14, 15, 0, 0)
        self.assertEqual(
            compute_next_run("daily", "08:00", now=now),
            "2026-12-15T08:00:00",
        )
        self.assertEqual(
            compute_next_run("weekly", "09:00", [1, 3], now=now),
            "2026-12-16T09:00:00",
        )
        self.assertEqual(
            compute_next_run("once", "10:00", date="2026-12-20", now=now),
            "2026-12-20T10:00:00",
        )
        self.assertEqual(
            compute_next_run("once", "10:00", date="2026-12-01", now=now),
            "",
        )
        self.assertEqual(
            describe_schedule({
                "schedule": "weekly",
                "time": "09:00",
                "weekdays": [1, 5],
            }),
            "每周一、周五 09:00",
        )


if __name__ == "__main__":
    unittest.main()
