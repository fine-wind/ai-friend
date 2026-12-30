"""LLM 配置（JSON）持久化测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.llm_settings import LLMSettingsStore
from code.core.system_settings import SystemSettingsStore


class LLMSettingsStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "llm.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_and_reload(self):
        store = LLMSettingsStore(str(self.path))
        store.save("openai", "http://127.0.0.1:8000", "m1", "secret-key")

        reloaded = LLMSettingsStore(str(self.path))
        self.assertEqual(reloaded.data["backend"], "openai")
        self.assertEqual(reloaded.data["base_url"], "http://127.0.0.1:8000")
        self.assertEqual(reloaded.data["model"], "m1")
        self.assertEqual(reloaded.get_api_key(), "secret-key")

        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["backend"], "openai")
        self.assertEqual(data["model"], "m1")

    def test_public_does_not_expose_key(self):
        store = LLMSettingsStore(str(self.path))
        store.save("ollama", "http://127.0.0.1:11434", "qwen2.5:7b", "secret-key")

        public = store.public()
        self.assertTrue(public["api_key_set"])
        self.assertNotIn("secret-key", json.dumps(public))
        self.assertNotIn("api_key", public)

    def test_thinking_settings_roundtrip(self):
        store = LLMSettingsStore(str(self.path))
        store.save(
            "openai",
            "http://127.0.0.1:8000",
            "m1",
            "k",
            thinking_enabled=False,
            thinking_level="xhigh",
        )

        reloaded = LLMSettingsStore(str(self.path))
        self.assertFalse(reloaded.data["thinking_enabled"])
        self.assertEqual(reloaded.data["thinking_level"], "xhigh")
        self.assertFalse(reloaded.public()["thinking_enabled"])
        self.assertEqual(reloaded.public()["thinking_level"], "xhigh")

        options = reloaded.to_llm_options()
        self.assertFalse(options["llm_thinking_enabled"])
        self.assertEqual(options["llm_thinking_level"], "xhigh")

    def test_thinking_settings_default_for_legacy_file(self):
        self.path.write_text(
            json.dumps({
                "backend": "openai",
                "base_url": "http://127.0.0.1:8000",
                "model": "m1",
            }),
            encoding="utf-8",
        )
        store = LLMSettingsStore(str(self.path))
        self.assertTrue(store.data["thinking_enabled"])
        self.assertEqual(store.data["thinking_level"], "default")
        self.assertEqual(store.data["generate_timeout"], 300)
        self.assertTrue(store.to_llm_options()["llm_thinking_enabled"])
        self.assertEqual(store.to_llm_options()["llm_thinking_level"], "default")
        self.assertEqual(store.to_llm_options()["llm_generate_timeout"], 300)

    def test_save_rejects_invalid_thinking_level(self):
        store = LLMSettingsStore(str(self.path))
        with self.assertRaises(ValueError):
            store.save(
                "openai",
                "http://127.0.0.1:8000",
                "m1",
                "k",
                thinking_level="medium",
            )

    def test_generate_timeout_roundtrip_and_partial_save_preserves_it(self):
        store = LLMSettingsStore(str(self.path))
        self.assertEqual(store.public()["generate_timeout"], 300)

        store.save(
            "openai",
            "http://127.0.0.1:8000",
            "m1",
            "k",
            generate_timeout="1800",
        )

        reloaded = LLMSettingsStore(str(self.path))
        self.assertEqual(reloaded.data["generate_timeout"], 1800)
        self.assertEqual(reloaded.public()["generate_timeout"], 1800)
        self.assertEqual(reloaded.to_llm_options()["llm_generate_timeout"], 1800)

        reloaded.save(
            "openai",
            "http://127.0.0.1:8000",
            "m1",
            "k",
            thinking_level="high",
        )
        self.assertEqual(reloaded.data["generate_timeout"], 1800)

    def test_save_rejects_invalid_generate_timeout(self):
        store = LLMSettingsStore(str(self.path))
        for value in (0, -1, 3601, 3.5, "oops", True, 10 ** 400):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    store.save(
                        "openai",
                        "http://127.0.0.1:8000",
                        "m1",
                        "k",
                        generate_timeout=value,
                    )

    def test_invalid_generate_timeout_in_file_falls_back_to_default(self):
        self.path.write_text(
            json.dumps({
                "backend": "openai",
                "base_url": "http://127.0.0.1:8000",
                "model": "m1",
                "generate_timeout": 99999,
            }),
            encoding="utf-8",
        )
        store = LLMSettingsStore(str(self.path))
        self.assertEqual(store.data["generate_timeout"], 300)
        self.assertEqual(store.public()["generate_timeout"], 300)

    def test_to_llm_options_uses_saved_config_only(self):
        store = LLMSettingsStore(str(self.path))
        store.save("lmstudio", "http://127.0.0.1:1234", "model-a", "")

        options = store.to_llm_options()
        self.assertEqual(options["llm_backend"], "lmstudio")
        self.assertEqual(options["llm_model"], "model-a")
        self.assertFalse(options["llm_use_env"])

    def test_empty_store_returns_none(self):
        store = LLMSettingsStore(str(self.path))
        self.assertIsNone(store.to_llm_options())
        self.assertEqual(store.public()["backend"], "")

    def test_invalid_backend_rejected(self):
        store = LLMSettingsStore(str(self.path))
        with self.assertRaises(ValueError):
            store.save("bogus", "", "", "")

    def test_clear_removes_file(self):
        store = LLMSettingsStore(str(self.path))
        store.save("openai", "http://127.0.0.1:8000", "m1", "k")
        self.assertTrue(self.path.exists())

        store.clear()
        self.assertFalse(self.path.exists())
        self.assertEqual(store.data, {})
        self.assertIsNone(store.to_llm_options())

    def test_invalid_json_is_ignored(self):
        self.path.write_text("not a config", encoding="utf-8")
        store = LLMSettingsStore(str(self.path))
        self.assertEqual(store.data, {})

    def test_invalid_backend_in_file_is_ignored(self):
        self.path.write_text(
            json.dumps({"backend": "bogus", "model": "m"}),
            encoding="utf-8",
        )
        store = LLMSettingsStore(str(self.path))
        self.assertEqual(store.data, {})

    def test_legacy_files_are_ignored(self):
        legacy_md = Path(self._tmp.name) / "llm.md"
        legacy_md.write_text(
            "# LLM 设定\n\n- 后端：openai\n- 模型：old-model\n",
            encoding="utf-8",
        )
        legacy_json = Path(self._tmp.name) / "llm_config.json"
        legacy_json.write_text(
            json.dumps({"backend": "openai", "model": "old-model"}),
            encoding="utf-8",
        )

        store = LLMSettingsStore(str(self.path))
        self.assertEqual(store.data, {})
        self.assertIsNone(store.to_llm_options())
        self.assertFalse(self.path.exists())
        self.assertTrue(legacy_md.exists())
        self.assertTrue(legacy_json.exists())


class SystemSettingsStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "system.json"
        self.profile_path = Path(self._tmp.name) / "friend.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults(self):
        store = SystemSettingsStore(str(self.path))
        self.assertEqual(store.public()["send_key"], "ctrl+enter")
        self.assertTrue(store.public()["dynamic_session_title"])
        self.assertFalse(self.path.exists())

    def test_legacy_friend_send_key_is_used_until_saved(self):
        self.profile_path.write_text(
            json.dumps({"name": "小虾", "send_key": "enter"}),
            encoding="utf-8",
        )
        store = SystemSettingsStore(
            str(self.path),
            legacy_profile_path=str(self.profile_path),
        )
        self.assertEqual(store.public()["send_key"], "enter")

        store.save(dynamic_session_title=False)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["send_key"], "enter")
        self.assertFalse(saved["dynamic_session_title"])
        self.assertTrue(saved["updated_at"])

    def test_save_and_reload(self):
        store = SystemSettingsStore(str(self.path))
        store.save(send_key="enter", dynamic_session_title=False)

        reloaded = SystemSettingsStore(str(self.path))
        self.assertEqual(reloaded.public()["send_key"], "enter")
        self.assertFalse(reloaded.public()["dynamic_session_title"])
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["send_key"], "enter")
        self.assertFalse(data["dynamic_session_title"])

    def test_partial_save_keeps_other_field(self):
        store = SystemSettingsStore(str(self.path))
        store.save(send_key="enter", dynamic_session_title=False)
        store.save(dynamic_session_title=True)
        self.assertEqual(store.public()["send_key"], "enter")
        self.assertTrue(store.public()["dynamic_session_title"])

    def test_invalid_values_are_rejected(self):
        store = SystemSettingsStore(str(self.path))
        with self.assertRaises(ValueError):
            store.save(send_key="bogus")
        with self.assertRaises(ValueError):
            store.save(dynamic_session_title="maybe")

    def test_compaction_defaults(self):
        store = SystemSettingsStore(str(self.path))
        self.assertEqual(store.public()["auto_compact_percent"], 50)
        self.assertEqual(store.public()["idle_compact_minutes"], 60)

    def test_compaction_settings_save_and_validate(self):
        store = SystemSettingsStore(str(self.path))
        store.save(auto_compact_percent=70, idle_compact_minutes=15)
        reloaded = SystemSettingsStore(str(self.path))
        self.assertEqual(reloaded.public()["auto_compact_percent"], 70)
        self.assertEqual(reloaded.public()["idle_compact_minutes"], 15)

        # 只改一个字段时另一个保持不变
        store.save(idle_compact_minutes=0)
        self.assertEqual(store.public()["auto_compact_percent"], 70)
        self.assertEqual(store.public()["idle_compact_minutes"], 0)

        with self.assertRaises(ValueError):
            store.save(auto_compact_percent=101)
        with self.assertRaises(ValueError):
            store.save(idle_compact_minutes=-1)

    def test_invalid_file_falls_back_to_defaults(self):
        self.path.write_text("not a config", encoding="utf-8")
        store = SystemSettingsStore(str(self.path))
        self.assertEqual(store.public()["send_key"], "ctrl+enter")
        self.assertTrue(store.public()["dynamic_session_title"])


if __name__ == "__main__":
    unittest.main()
