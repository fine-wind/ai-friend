"""工作空间文件与命令工具测试。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.workspace import Workspace, WorkspaceError


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "work"
        self.workspace = Workspace(str(self.root))

    def tearDown(self):
        self._tmp.cleanup()

    def test_write_read_edit_and_list(self):
        written = self.workspace.write_file("notes/a.txt", "hello")
        self.assertTrue(written["ok"])
        self.assertFalse(written["overwritten"])
        self.assertTrue((self.root / "notes" / "a.txt").is_file())

        with self.assertRaises(WorkspaceError):
            self.workspace.write_file("notes/a.txt", "again")

        overwritten = self.workspace.write_file(
            "notes/a.txt", "hello world", overwrite=True
        )
        self.assertTrue(overwritten["overwritten"])

        read = self.workspace.read_file("notes/a.txt")
        self.assertEqual(read["content"], "hello world")
        self.assertFalse(read["truncated"])

        edited = self.workspace.edit_file("notes/a.txt", "world", "there")
        self.assertEqual(edited["replacements"], 1)
        self.assertEqual(
            (self.root / "notes" / "a.txt").read_text(encoding="utf-8"),
            "hello there",
        )

        with self.assertRaises(WorkspaceError):
            self.workspace.edit_file("notes/a.txt", "missing", "x")

        listing = self.workspace.list_files(".", recursive=True)
        self.assertEqual(listing["entries"][0]["path"], "notes")
        self.assertEqual(listing["entries"][1]["path"], "notes/a.txt")

    def test_edit_requires_unique_match_unless_replace_all(self):
        self.workspace.write_file("a.txt", "x x")
        with self.assertRaises(WorkspaceError):
            self.workspace.edit_file("a.txt", "x", "y")
        result = self.workspace.edit_file("a.txt", "x", "y", replace_all=True)
        self.assertEqual(result["replacements"], 2)
        self.assertEqual(
            (self.root / "a.txt").read_text(encoding="utf-8"),
            "y y",
        )

    def test_path_traversal_is_rejected(self):
        outside = Path(self._tmp.name) / "outside.txt"
        outside.write_text("secret", encoding="utf-8")

        with self.assertRaises(WorkspaceError):
            self.workspace.read_file("../outside.txt")
        with self.assertRaises(WorkspaceError):
            self.workspace.write_file(str(outside), "hacked", overwrite=True)
        with self.assertRaises(WorkspaceError):
            self.workspace.list_files("..")

    def test_run_command(self):
        (self.root / "sub").mkdir(parents=True)
        result = self.workspace.run_command("echo hello", cwd="sub")
        self.assertTrue(result["ok"])
        self.assertIn("hello", result["stdout"].lower())
        self.assertEqual(result["cwd"], "sub")

        failed = self.workspace.run_command("exit 1")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["exit_code"], 1)

    def test_run_command_rejects_outside_cwd(self):
        with self.assertRaises(WorkspaceError):
            self.workspace.run_command("echo hello", cwd="..")

    def test_read_file_paging(self):
        text = "".join(f"line{i}\n" for i in range(1, 31))  # 30 行
        self.workspace.write_file("p.txt", text)

        page = self.workspace.read_file("p.txt", max_chars=40)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["start_line"], 1)
        self.assertEqual(page["total_lines"], 30)
        self.assertTrue(page["content"].endswith("\n"))
        self.assertIn("next_start_line", page)
        self.assertIn("hint", page)

        collected = page["content"]
        for _ in range(60):
            if not page["truncated"]:
                break
            page = self.workspace.read_file(
                "p.txt",
                max_chars=40,
                start_line=page["next_start_line"],
                start_char=page["next_start_char"],
            )
            collected += page["content"]
        # Windows 的文本写入会把 \n 转成 \r\n；比较时统一成 \n。
        self.assertEqual(collected.replace("\r\n", "\n"), text)

        tail = self.workspace.read_file("p.txt", start_line=25)
        self.assertFalse(tail["truncated"])
        self.assertTrue(tail["content"].startswith("line25"))

    def test_read_file_long_single_line_uses_start_char(self):
        self.workspace.write_file("one.txt", "x" * 50)
        head = self.workspace.read_file("one.txt", max_chars=10)
        self.assertTrue(head["truncated"])
        self.assertEqual(head["content"], "x" * 10)
        self.assertEqual(head["next_start_line"], 1)
        self.assertEqual(head["next_start_char"], 10)
        rest = self.workspace.read_file(
            "one.txt", max_chars=10, start_line=1, start_char=10
        )
        self.assertEqual(rest["content"], "x" * 10)

    def test_status_and_default_root_env(self):
        self.workspace.ensure()
        status = self.workspace.status()
        self.assertTrue(status["exists"])
        self.assertEqual(status["root"], str(self.root.resolve()))

        custom = Path(self._tmp.name) / "custom-work"
        with patch.dict(os.environ, {"AIFRIEND_WORKSPACE": str(custom)}):
            self.assertEqual(Workspace().root, custom.resolve())


if __name__ == "__main__":
    unittest.main()
