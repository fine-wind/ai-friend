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
        shard = self.path.with_suffix("") / "2026-12.json"
        data = json.loads(shard.read_text(encoding="utf-8"))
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

    def test_event_type_defaults_filter_and_update(self):
        user_event = self.store.add_event("用户事项", "2026-12-20")
        friend_event = self.store.add_event(
            "朋友事项", "2026-12-20", event_type="friend"
        )
        self.assertEqual(user_event["type"], "user")
        self.assertEqual(friend_event["type"], "friend")

        friend_only = self.store.list_events(event_type="friend")
        self.assertEqual([event["id"] for event in friend_only], [friend_event["id"]])
        user_only = self.store.events_for_month(2026, 12, event_type="user")
        self.assertEqual([event["id"] for event in user_only], [user_event["id"]])
        self.assertEqual(len(self.store.list_events()), 2)

        updated = self.store.update_event(user_event["id"], event_type="friend")
        self.assertEqual(updated["type"], "friend")
        self.assertEqual(len(self.store.list_events(event_type="friend")), 2)
        self.assertEqual(self.store.list_events(event_type="user"), [])

        # 非内置类型按自定义分类保存，并可按该分类筛选
        custom = self.store.add_event(
            "工作事项", "2026-12-21", event_type=" 工作  项目 "
        )
        self.assertEqual(custom["type"], "工作 项目")
        custom_only = self.store.list_events(event_type="工作 项目")
        self.assertEqual([event["id"] for event in custom_only], [custom["id"]])
        updated_custom = self.store.update_event(
            custom["id"], event_type="学习"
        )
        self.assertEqual(updated_custom["type"], "学习")
        self.assertEqual(self.store.list_events(event_type="学习")[0]["id"], custom["id"])

        with self.assertRaises(CalendarError):
            self.store.add_event(
                "超长分类", "2026-12-20", event_type="类" * 41
            )

    def test_legacy_event_without_type_defaults_to_user(self):
        self.path.write_text(
            json.dumps({
                "version": "2.0",
                "events": [
                    {
                        "id": "legacy",
                        "title": "旧事项",
                        "date": "2026-12-20",
                    }
                ],
            }),
            encoding="utf-8",
        )
        store = CalendarStore(str(self.path))
        self.assertEqual(store.events[0]["type"], "user")
        shard = self.path.with_suffix("") / "2026-12.json"
        self.assertTrue(shard.exists())
        self.assertTrue(self.path.with_name("calendar.json.migrated").exists())
        reloaded = CalendarStore(str(self.path))
        self.assertEqual(len(reloaded.events), 1)
        self.assertEqual(reloaded.events[0]["id"], "legacy")

    def test_events_are_stored_in_month_shards(self):
        self.store.add_event("十二月一", "2026-12-01")
        self.store.add_event("十二月二", "2026-12-20")
        self.store.add_event("一月", "2027-01-05")
        shard_dir = self.path.with_suffix("")
        self.assertEqual(
            sorted(path.name for path in shard_dir.glob("*.json")),
            ["2026-12.json", "2027-01.json"],
        )
        december = json.loads(
            (shard_dir / "2026-12.json").read_text(encoding="utf-8")
        )
        january = json.loads(
            (shard_dir / "2027-01.json").read_text(encoding="utf-8")
        )
        self.assertEqual(december["version"], "3.0")
        self.assertEqual(december["month"], "2026-12")
        self.assertEqual(len(december["events"]), 2)
        self.assertEqual(len(january["events"]), 1)

    def test_add_only_rewrites_its_month_shard(self):
        self.store.add_event("十二月", "2026-12-20")
        self.store.add_event("一月", "2027-01-05")
        shard_dir = self.path.with_suffix("")
        december = shard_dir / "2026-12.json"
        january = shard_dir / "2027-01.json"
        january_before = january.read_text(encoding="utf-8")
        december_before = december.read_text(encoding="utf-8")

        self.store.add_event("另一条十二月", "2026-12-21")

        self.assertEqual(january.read_text(encoding="utf-8"), january_before)
        self.assertNotEqual(december.read_text(encoding="utf-8"), december_before)

    def test_moving_event_between_months_moves_its_shard(self):
        event = self.store.add_event("搬迁", "2026-12-20")
        updated = self.store.update_event(event["id"], date="2027-01-05")
        self.assertEqual(updated["date"], "2027-01-05")
        shard_dir = self.path.with_suffix("")
        self.assertFalse((shard_dir / "2026-12.json").exists())
        january = json.loads(
            (shard_dir / "2027-01.json").read_text(encoding="utf-8")
        )
        self.assertEqual([item["id"] for item in january["events"]], [event["id"]])
        reloaded = CalendarStore(str(self.path))
        self.assertEqual(len(reloaded.events), 1)
        self.assertEqual(reloaded.events[0]["date"], "2027-01-05")

    def test_month_cap_replaces_global_cap(self):
        from unittest import mock

        with mock.patch("code.core.calendar.MAX_EVENTS", 1):
            store = CalendarStore(str(self.path))
            store.add_event("十二月", "2026-12-20")
            with self.assertRaises(CalendarError):
                store.add_event("同月第二条", "2026-12-21")
            # 不同月份各自计数，不会被全局上限挡住
            store.add_event("一月", "2027-01-05")
        self.assertEqual(len(store.events), 2)


if __name__ == "__main__":
    unittest.main()
