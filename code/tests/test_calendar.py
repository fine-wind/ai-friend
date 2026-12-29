"""日历事项存储测试（SQLite + 逻辑删除 + 回收站彻底删除）。"""

import json
import sqlite3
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

    def test_add_list_and_persist_in_sqlite(self):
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
        self.assertEqual(event["deleted_at"], "")

        listed = self.store.list_events()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], event["id"])

        reloaded = CalendarStore(str(self.path))
        self.assertEqual(len(reloaded.events), 1)
        self.assertEqual(reloaded.events[0]["notes"], "带上生日礼物")
        self.assertTrue(self.store.db_path.exists())
        # 已不再写 JSON 文件。
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.with_suffix("").exists() and list(self.path.with_suffix("").glob("*.json")))
        conn = sqlite3.connect(self.store.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM calendar_events WHERE deleted_at = ''"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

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

    def test_update_and_logical_delete_then_purge(self):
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
        self.assertTrue(result["logical_delete"])
        self.assertTrue(result["deleted_at"])
        self.assertEqual(self.store.list_events(), [])
        self.assertIsNone(self.store.get_event(event["id"]))

        # 逻辑删除后记录仍在 SQLite 里，并出现在已删除列表 / 回收站。
        deleted = self.store.deleted_events()
        self.assertEqual([item["id"] for item in deleted], [event["id"]])
        self.assertTrue(self.store.get_event(event["id"], include_deleted=True))
        conn = sqlite3.connect(self.store.db_path)
        try:
            row = conn.execute(
                "SELECT deleted_at FROM calendar_events WHERE id = ?",
                (event["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertTrue(row[0])

        # 重复逻辑删除会失败；已删除的事项可以彻底删除。
        with self.assertRaises(CalendarError):
            self.store.delete_event(event["id"])
        purged = self.store.purge_event(event["id"])
        self.assertTrue(purged["purged"])
        self.assertEqual(self.store.deleted_events(), [])
        with self.assertRaises(CalendarError):
            self.store.purge_event(event["id"])
        with self.assertRaises(CalendarError):
            self.store.delete_event(event["id"])

    def test_purge_rejects_active_event(self):
        event = self.store.add_event("仍在的任务", "2026-12-20")
        with self.assertRaises(CalendarError):
            self.store.purge_event(event["id"])
        self.assertEqual(len(self.store.list_events()), 1)

    def test_deleted_event_survives_reload_until_purged(self):
        event = self.store.add_event("待删除", "2026-12-20")
        self.store.delete_event(event["id"])
        reloaded = CalendarStore(str(self.path))
        self.assertEqual(reloaded.list_events(), [])
        self.assertEqual(
            [item["id"] for item in reloaded.deleted_events()], [event["id"]]
        )
        reloaded.purge_event(event["id"])
        again = CalendarStore(str(self.path))
        self.assertEqual(again.deleted_events(), [])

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

    def test_corrupt_legacy_file_uses_empty_calendar(self):
        legacy_dir = Path(self._tmp.name) / "legacy-corrupt"
        legacy_dir.mkdir()
        legacy = legacy_dir / "calendar.json"
        legacy.write_text("{not-json", encoding="utf-8")
        store = CalendarStore(str(legacy))
        self.assertEqual(store.events, [])
        store.add_event("恢复写入", "2026-12-20")
        self.assertEqual(len(store.list_events()), 1)
        self.assertTrue((legacy_dir / "calendar.json.migrated").exists())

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

        # 逻辑删除的事项不会再提醒
        with self.assertRaises(CalendarError):
            self.store.purge_event(event["id"])
        self.store.delete_event(event["id"])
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

    def test_legacy_single_file_migration(self):
        legacy_dir = Path(self._tmp.name) / "legacy"
        legacy_dir.mkdir()
        legacy = legacy_dir / "calendar.json"
        legacy.write_text(
            json.dumps({
                "version": "2.0",
                "events": [
                    {
                        "id": "legacy",
                        "title": "旧事项",
                        "date": "2026-12-20",
                        "type": "memory",
                        "notes": "旧备注",
                    }
                ],
            }),
            encoding="utf-8",
        )
        store = CalendarStore(str(legacy))
        self.assertEqual(store.events[0]["type"], "memory")
        self.assertEqual(store.events[0]["id"], "legacy")
        self.assertTrue((legacy_dir / "calendar.json.migrated").exists())
        self.assertFalse(legacy.exists())
        # 数据在 SQLite 里，重新加载仍然能读到；不会重复导入。
        reloaded = CalendarStore(str(legacy))
        self.assertEqual(len(reloaded.events), 1)
        self.assertEqual(reloaded.events[0]["id"], "legacy")
        self.assertEqual(reloaded.events[0]["notes"], "旧备注")

    def test_legacy_month_shards_migration(self):
        legacy_dir = Path(self._tmp.name) / "legacy-shards"
        shard_dir = legacy_dir / "calendar"
        shard_dir.mkdir(parents=True)
        (shard_dir / "2026-12.json").write_text(
            json.dumps({
                "version": "3.0",
                "month": "2026-12",
                "events": [
                    {"id": "s1", "title": "分片一", "date": "2026-12-01"},
                    {"id": "s2", "title": "分片二", "date": "2026-12-20"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (shard_dir / "2027-01.json").write_text(
            json.dumps({
                "version": "3.0",
                "month": "2027-01",
                "events": [
                    {"id": "s3", "title": "一月", "date": "2027-01-05"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        store = CalendarStore(str(legacy_dir / "calendar.json"))
        self.assertEqual(
            sorted(e["id"] for e in store.events), ["s1", "s2", "s3"]
        )
        self.assertEqual(
            sorted(path.name for path in shard_dir.glob("*.json")), []
        )
        self.assertTrue((shard_dir / "2026-12.json.migrated").exists())
        self.assertTrue((shard_dir / "2027-01.json.migrated").exists())
        changed = store.update_event("s1", date="2027-01-06")
        self.assertEqual(changed["date"], "2027-01-06")
        self.assertEqual(len(CalendarStore(str(legacy_dir / "calendar.json")).events), 3)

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
