"""日历事项存储测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.calendar import CalendarError, CalendarStore


class CalendarStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "calendar.json"
        self.store = CalendarStore(str(self.path))

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_list_and_persist(self):
        event = self.store.add_event(
            "和家人吃饭",
            "2026-12-20",
            "19:00",
            "带上生日礼物",
        )
        self.assertTrue(event["id"])
        self.assertEqual(event["title"], "和家人吃饭")
        self.assertEqual(event["date"], "2026-12-20")
        self.assertEqual(event["time"], "19:00")

        listed = self.store.list_events()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], event["id"])

        reloaded = CalendarStore(str(self.path))
        self.assertEqual(len(reloaded.events), 1)
        self.assertEqual(reloaded.events[0]["notes"], "带上生日礼物")

    def test_sorting_and_month_filter(self):
        self.store.add_event("下午事项", "2026-12-20", "15:00")
        self.store.add_event("全天事项", "2026-12-20")
        self.store.add_event("早上事项", "2026-12-20", "08:00")
        self.store.add_event("下个月", "2027-01-02", "10:00")

        events = self.store.list_events(start="2026-12-20", end="2026-12-20")
        self.assertEqual(
            [event["title"] for event in events],
            ["早上事项", "下午事项", "全天事项"],
        )
        december = self.store.events_for_month(2026, 12)
        self.assertEqual(len(december), 3)
        january = self.store.events_for_month(2027, 1)
        self.assertEqual(len(january), 1)

    def test_update_and_delete(self):
        event = self.store.add_event("原标题", "2026-12-20")
        updated = self.store.update_event(
            event["id"],
            title="新标题",
            time="09:30",
            notes="新备注",
        )
        self.assertEqual(updated["title"], "新标题")
        self.assertEqual(updated["time"], "09:30")
        self.assertEqual(updated["notes"], "新备注")

        result = self.store.delete_event(event["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(self.store.list_events(), [])
        with self.assertRaises(CalendarError):
            self.store.delete_event(event["id"])

    def test_validation(self):
        with self.assertRaises(CalendarError):
            self.store.add_event("", "2026-12-20")
        with self.assertRaises(CalendarError):
            self.store.add_event("标题", "2026/12/20")
        with self.assertRaises(CalendarError):
            self.store.add_event("标题", "2026-12-20", "25:00")
        with self.assertRaises(CalendarError):
            self.store.list_events(start="2026-12-21", end="2026-12-20")
        with self.assertRaises(CalendarError):
            self.store.events_for_month(2026, 13)

    def test_corrupt_file_uses_empty_calendar(self):
        self.path.write_text("{not-json", encoding="utf-8")
        store = CalendarStore(str(self.path))
        self.assertEqual(store.events, [])
        store.add_event("恢复写入", "2026-12-20")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["events"][0]["title"], "恢复写入")

    def test_remind_minutes_and_pending_reminders(self):
        from datetime import datetime, timedelta

        event = self.store.add_event("开会", "2026-12-20", "10:00", remind_minutes=30)
        self.assertEqual(event["remind_minutes"], 30)
        self.assertEqual(event["reminded_at"], "")
        self.assertEqual(event["acknowledged_at"], "")

        start = CalendarStore.event_datetime(event)
        remind_at = CalendarStore.remind_at(event)
        self.assertEqual(remind_at, start - timedelta(minutes=30))

        # 还没到提醒时间
        self.assertEqual(
            self.store.pending_reminders(remind_at - timedelta(minutes=1)),
            [],
        )
        # 到点后进入待推送
        pending = self.store.pending_reminders(remind_at + timedelta(seconds=1))
        self.assertEqual([item["id"] for item in pending], [event["id"]])

        # 推送后不再重复
        self.store.mark_reminded(event["id"])
        self.assertEqual(
            self.store.pending_reminders(remind_at + timedelta(minutes=1)),
            [],
        )

    def test_remind_minutes_zero_disables(self):
        event = self.store.add_event("不提醒", "2026-12-20", "10:00", remind_minutes=0)
        self.assertEqual(event["remind_minutes"], 0)
        self.assertIsNone(CalendarStore.remind_at(event))
        self.assertEqual(self.store.pending_reminders(), [])

    def test_acknowledge_stops_reminder(self):
        from datetime import timedelta

        event = self.store.add_event("提醒", "2026-12-20", "10:00", remind_minutes=15)
        start = CalendarStore.event_datetime(event)
        self.assertEqual(
            len(self.store.pending_reminders(start - timedelta(minutes=10))),
            1,
        )
        acknowledged = self.store.acknowledge_event(event["id"])
        self.assertTrue(acknowledged["acknowledged_at"])
        self.assertEqual(
            self.store.pending_reminders(start - timedelta(minutes=10)),
            [],
        )

    def test_rescheduling_clears_reminder_state(self):
        from datetime import timedelta

        event = self.store.add_event("提醒", "2026-12-20", "10:00")
        self.store.mark_reminded(event["id"])
        updated = self.store.update_event(event["id"], time="11:00")
        self.assertEqual(updated["reminded_at"], "")
        self.assertEqual(updated["acknowledged_at"], "")

    def test_remind_minutes_has_no_upper_limit(self):
        from datetime import timedelta

        with self.assertRaises(CalendarError):
            self.store.add_event("标题", "2026-12-20", remind_minutes=-1)

        # 提前 90 天也允许，提醒时间按分钟数精确回推
        event = self.store.add_event(
            "季度目标",
            "2027-03-01",
            "10:00",
            remind_minutes=60 * 24 * 90,
        )
        self.assertEqual(event["remind_minutes"], 60 * 24 * 90)
        start = CalendarStore.event_datetime(event)
        self.assertEqual(
            CalendarStore.remind_at(event),
            start - timedelta(minutes=60 * 24 * 90),
        )


if __name__ == "__main__":
    unittest.main()
