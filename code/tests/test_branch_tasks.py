"""后台分叉任务测试：SQLite 持久化、stop_task 停止、Web API。"""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.ai_friend import AIFriend
from code.core.branch_tasks import BranchTaskStore
from code.models.llm_adapter import LLMAdapter
from code.web import web_interface


class BlockingAdapter(LLMAdapter):
    """分叉里阻塞一段时间，模拟卡住的任务。"""

    def __init__(self):
        super().__init__("blocking")
        self.started = threading.Event()

    def can_use(self):
        return True

    def generate(self, prompt, history=None):
        return ""

    def stream_chat(self, messages, tools=None, cancel_event=None):
        self.started.set()
        time.sleep(2)
        yield {"type": "text", "text": "不该出现的文本"}


class BranchTaskStorePersistenceTest(unittest.TestCase):
    def test_persistence_and_restart_marks_running_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "friend.db")
            store = BranchTaskStore(db)
            store.register("t1", "任务一")
            store.finish("t1", result="结果一")
            store.register("t2", "任务二")

            reloaded = BranchTaskStore(db)
            done = reloaded.get("t1")
            self.assertIsNotNone(done)
            self.assertEqual(done["status"], "done")
            self.assertEqual(done["result"], "结果一")

            running = reloaded.get("t2")
            self.assertIsNotNone(running)
            self.assertEqual(running["status"], "error")
            self.assertIn("重启", running["error"])

            self.assertEqual(len(reloaded.list()), 2)
            self.assertIsNone(reloaded.get("no_such_id"))


class BranchStopTest(unittest.TestCase):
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
        self.adapter = BlockingAdapter()
        self.friend.llm_adapter = self.adapter

    def tearDown(self):
        self.friend.wait_for_branches(10)
        self.friend.close()
        self._tmp.cleanup()

    def test_stop_running_task(self):
        receipt = json.loads(self.friend._delegate({"task": "长时间任务"}, []))
        self.assertTrue(receipt["ok"])
        task_id = receipt["task_id"]
        self.assertTrue(self.adapter.started.wait(5))

        stopped = self.friend.stop_branch_task(task_id)
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["status"], "stopped")

        self.assertTrue(self.friend.wait_for_branches(10))
        entry = self.friend.branch_tasks.get(task_id)
        self.assertEqual(entry["status"], "stopped")
        self.assertIn("停止", entry["error"])

        # 被停止的任务不再回写主线通知
        history = self.friend.get_recent_history(10)
        self.assertFalse(
            [item for item in history if item.get("kind") == "branch_result"]
        )

        # 已结束的任务不能再次停止
        again = self.friend.stop_branch_task(task_id)
        self.assertFalse(again["ok"])
        self.assertIn("已结束", again["error"])

        # 不存在的任务
        missing = self.friend.stop_branch_task("no_such_id")
        self.assertFalse(missing["ok"])

        # 空 task_id
        empty = self.friend.stop_branch_task("")
        self.assertFalse(empty["ok"])


class BranchWebAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            web_interface.ChatHTTPRequestHandler,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self._test_tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._test_tmp.name)
        with web_interface._turn_lock:
            web_interface._current_turn = None
        web_interface._friend = AIFriend(
            memory_path=str(tmp / "memory.md"),
            profile_path=str(tmp / "friend.json"),
            branch_dir=str(tmp / "branches"),
            workspace_dir=str(tmp / "work"),
            llm_backend="none",
            llm_use_env=False,
        )

    def tearDown(self):
        with web_interface._turn_lock:
            web_interface._current_turn = None
        if web_interface._scheduler is not None:
            web_interface._scheduler.stop()
            web_interface._scheduler = None
        if web_interface._friend is not None:
            web_interface._friend.close()
        web_interface._friend = None
        self._test_tmp.cleanup()

    def _get_json(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def _post(self, path, payload):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def test_tasks_page_and_apis(self):
        friend = web_interface._friend
        friend.branch_tasks.register("task_a", "任务甲")
        friend.branch_tasks.finish("task_a", result="结果甲")

        with urllib.request.urlopen(self.base + "/tasks", timeout=5) as response:
            page = response.read().decode("utf-8")
        self.assertIn("后台任务", page)
        self.assertIn('data-site-nav="tasks"', page)

        status, data = self._get_json("/api/branch/tasks")
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertEqual(len(data["tasks"]), 1)
        self.assertEqual(data["tasks"][0]["task_id"], "task_a")

        status, data = self._get_json("/api/branch/tasks/detail?id=task_a")
        self.assertEqual(status, 200)
        self.assertEqual(data["task"]["result"], "结果甲")

        status, data = self._get_json("/api/branch/tasks/detail?id=missing")
        self.assertEqual(status, 404)
        self.assertFalse(data["success"])

    def test_stop_api(self):
        friend = web_interface._friend
        friend.branch_tasks.register("task_b", "任务乙")
        status, data = self._post("/api/branch/tasks/stop", {"task_id": "task_b"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(
            friend.branch_tasks.get("task_b")["status"],
            BranchTaskStore.STATUS_STOPPED,
        )

        # 已停止的任务再停一次返回 400
        status, data = self._post("/api/branch/tasks/stop", {"task_id": "task_b"})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])


class BranchRoundExhaustionTest(unittest.TestCase):
    """回归测试：分叉执行不设轮次上限，超过旧上限（6 轮）也能正常收尾。

    历史 bug：分支需要 N 轮工具调用才能完成时，循环在轮次上限处耗尽退出，
    模型没机会输出总结，分叉返回"没有返回内容"。现已改为无上限循环，
    仅在模型停止调用工具或任务被手动停止时结束。
    """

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

    def tearDown(self):
        self._tmp.cleanup()

    def test_more_tool_rounds_than_old_limit_still_returns_text(self):
        calls = {"n": 0}
        old_limit = 6  # 历史轮次上限，现已移除

        class ToolLoopAdapter(LLMAdapter):
            def __init__(self):
                super().__init__("toolloop")

            def can_use(self):
                return True

            def generate(self, prompt, history=None):
                return ""

            def stream_chat(self, messages, tools=None, cancel_event=None):
                calls["n"] += 1
                if calls["n"] > old_limit:
                    # 超过旧上限后输出文字总结，验证循环没有在上限处截断
                    yield {"type": "text", "text": "最终总结：任务完成"}
                    return
                yield {
                    "type": "tool_calls",
                    "tool_calls": [
                        {
                            "id": f"c{calls['n']}",
                            "name": "wait",
                            "arguments": {"milliseconds": 1},
                        }
                    ],
                }

        self.friend.llm_adapter = ToolLoopAdapter()
        result = self.friend._run_branch("轮次耗尽测试", [], save_record=False)

        # 前 old_limit 轮全部在调工具，没有产出任何文字
        self.assertEqual(calls["n"], old_limit + 1)
        # 无上限循环：第 7 轮及以后仍可继续，最终产出文字总结
        self.assertIn("最终总结", result)
        self.assertNotIn("没有返回内容", result)


if __name__ == "__main__":
    unittest.main()