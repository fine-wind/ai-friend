"""工作空间工具。

把文件操作和命令执行限制在一个固定根目录内，默认是容器里的 ``/work``。
本地 Windows 没有 ``/work`` 时默认使用项目根目录下的 ``work/``；也可以用
环境变量 ``AIFRIEND_WORKSPACE`` 覆盖。

注意：``run_command`` 只是把工作目录限制在工作空间内，命令本身仍在容器
里运行，可以访问容器文件系统；只应在可信环境中使用。
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .logging_utils import elapsed_ms, get_logger, preview
from .storage import write_text_atomic

logger = get_logger("workspace")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WORKSPACE = "/work"

MAX_LIST_RESULTS = 500
MAX_READ_CHARS = 20000
MAX_WRITE_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 20000
MAX_COMMAND_CHARS = 4000
DEFAULT_COMMAND_TIMEOUT = 30
MAX_COMMAND_TIMEOUT = 120


class WorkspaceError(ValueError):
    """工作空间操作失败（路径越界、文件不存在等）。"""


def default_workspace_root() -> Path:
    """返回默认工作空间根目录。"""
    configured = os.environ.get("AIFRIEND_WORKSPACE", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        # 本地 Windows 没有 /work，用项目下的 work/ 作为等价默认值
        return PROJECT_ROOT / "work"
    return Path(DEFAULT_WORKSPACE)


class Workspace:
    """受根目录约束的文件与命令工具。"""

    def __init__(self, root: Optional[str] = None) -> None:
        self.root = Path(root).expanduser() if root else default_workspace_root()
        try:
            self.root = self.root.resolve()
        except OSError:
            self.root = self.root.absolute()

    # ------------------------- 路径 -------------------------
    def ensure(self) -> Path:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise WorkspaceError(f"无法创建工作空间 {self.root}：{e}") from e
        return self.root

    def resolve(self, path: str = ".") -> Path:
        """把工作空间内的相对/绝对路径解析成真实路径，拒绝越界。"""
        text = str(path or ".").strip() or "."
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate.absolute()
        root = self.ensure().resolve()
        if resolved != root and not resolved.is_relative_to(root):
            raise WorkspaceError(f"路径越出工作空间：{path}")
        return resolved

    def relative(self, path: Path) -> str:
        try:
            relative = path.relative_to(self.root.resolve())
        except ValueError:
            return path.name
        return relative.as_posix() or "."

    def status(self) -> Dict[str, Any]:
        root = self.root
        exists = root.exists()
        files = 0
        if exists:
            try:
                files = sum(1 for item in root.iterdir() if item.is_file())
            except OSError:
                files = 0
        return {
            "root": str(root),
            "exists": exists,
            "files": files,
        }

    # ------------------------- 文件 -------------------------
    def list_files(
        self,
        path: str = ".",
        recursive: bool = False,
        max_results: int = 200,
    ) -> Dict[str, Any]:
        target = self.resolve(path)
        if not target.exists():
            raise WorkspaceError(f"路径不存在：{path}")
        try:
            limit = max(1, min(int(max_results), MAX_LIST_RESULTS))
        except (TypeError, ValueError):
            limit = 200
        logger.debug("列出工作空间：%s recursive=%s", self.relative(target), recursive)

        try:
            if target.is_file():
                items = [target]
            elif recursive:
                items = list(target.rglob("*"))
            else:
                items = list(target.iterdir())
        except OSError as e:
            raise WorkspaceError(f"读取目录失败：{e}") from e

        entries: List[Dict[str, Any]] = []
        for item in sorted(items, key=lambda value: value.as_posix()):
            try:
                resolved = item.resolve()
                root = self.root.resolve()
                if resolved != root and not resolved.is_relative_to(root):
                    continue
                is_dir = item.is_dir()
                entries.append({
                    "path": self.relative(item),
                    "type": "dir" if is_dir else "file",
                    "size": None if is_dir else item.stat().st_size,
                })
            except OSError:
                continue
            if len(entries) >= limit:
                break

        return {
            "ok": True,
            "root": str(self.root),
            "path": self.relative(target),
            "entries": entries,
            "truncated": len(entries) >= limit,
        }

    def read_file(self, path: str, max_chars: int = MAX_READ_CHARS) -> Dict[str, Any]:
        target = self.resolve(path)
        if not target.exists():
            raise WorkspaceError(f"文件不存在：{path}")
        if target.is_dir():
            raise WorkspaceError(f"这是一个目录，不是文件：{path}")
        try:
            raw = target.read_bytes()
        except OSError as e:
            raise WorkspaceError(f"读取文件失败：{e}") from e
        if b"\x00" in raw[:4096]:
            raise WorkspaceError(f"不支持二进制文件：{path}")
        text = raw.decode("utf-8", errors="replace")
        try:
            limit = max(1, min(int(max_chars), 100000))
        except (TypeError, ValueError):
            limit = MAX_READ_CHARS
        truncated = len(text) > limit
        logger.debug(
            "读取工作空间文件：%s size=%d chars=%d",
            self.relative(target),
            len(raw),
            len(text),
        )
        return {
            "ok": True,
            "path": self.relative(target),
            "content": text[:limit],
            "truncated": truncated,
            "size": len(raw),
        }

    def write_file(
        self,
        path: str,
        content: str,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        target = self.resolve(path)
        if target.exists() and target.is_dir():
            raise WorkspaceError(f"目标是一个目录：{path}")
        existed = target.exists()
        if existed and not overwrite:
            raise WorkspaceError(f"文件已存在（如需覆盖请设置 overwrite=true）：{path}")
        text = str(content or "")
        size = len(text.encode("utf-8"))
        if size > MAX_WRITE_BYTES:
            raise WorkspaceError(f"内容过大（最多 {MAX_WRITE_BYTES} 字节）")
        try:
            write_text_atomic(target, text)
        except OSError as e:
            raise WorkspaceError(f"写入文件失败：{e}") from e
        logger.info(
            "工作空间写入：%s bytes=%d overwrite=%s",
            self.relative(target),
            size,
            existed,
        )
        return {
            "ok": True,
            "path": self.relative(target),
            "bytes": size,
            "overwritten": existed,
        }

    def edit_file(
        self,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> Dict[str, Any]:
        old = str(old_string or "")
        if not old:
            raise WorkspaceError("old_string 不能为空")
        target = self.resolve(path)
        if not target.exists() or target.is_dir():
            raise WorkspaceError(f"文件不存在：{path}")
        try:
            content = target.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise WorkspaceError(f"读取文件失败：{e}") from e

        count = content.count(old)
        if count == 0:
            raise WorkspaceError("没有找到 old_string")
        if count > 1 and not replace_all:
            raise WorkspaceError(
                f"old_string 出现了 {count} 次；请提供更精确的文本，或设置 replace_all=true"
            )

        updated = content.replace(old, str(new_string or ""), -1 if replace_all else 1)
        try:
            write_text_atomic(target, updated)
        except OSError as e:
            raise WorkspaceError(f"写入文件失败：{e}") from e
        logger.info(
            "工作空间编辑：%s replacements=%d",
            self.relative(target),
            count if replace_all else 1,
        )
        return {
            "ok": True,
            "path": self.relative(target),
            "replacements": count if replace_all else 1,
        }

    # ------------------------- 命令 -------------------------
    def run_command(
        self,
        command: str,
        cwd: str = ".",
        timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT,
    ) -> Dict[str, Any]:
        command = str(command or "").strip()
        if not command:
            raise WorkspaceError("command 不能为空")
        if len(command) > MAX_COMMAND_CHARS:
            raise WorkspaceError(f"命令过长（最多 {MAX_COMMAND_CHARS} 个字符）")
        working_dir = self.resolve(cwd)
        if not working_dir.exists() or not working_dir.is_dir():
            raise WorkspaceError(f"工作目录不存在：{cwd}")
        try:
            timeout = max(1, min(int(timeout_seconds), MAX_COMMAND_TIMEOUT))
        except (TypeError, ValueError):
            timeout = DEFAULT_COMMAND_TIMEOUT

        logger.info(
            "工作空间命令 -> cwd=%s command=%s",
            self.relative(working_dir),
            preview(command, 300),
        )
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=str(working_dir),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            logger.warning("工作空间命令超时（%d 秒）：%s", timeout, preview(command, 200))
            raise WorkspaceError(f"命令执行超时（{timeout} 秒）") from e
        except OSError as e:
            logger.exception("工作空间命令启动失败")
            raise WorkspaceError(f"命令执行失败：{e}") from e

        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        logger.info(
            "工作空间命令 <- exit=%s stdout=%d stderr=%d（%dms）",
            completed.returncode,
            len(stdout),
            len(stderr),
            elapsed_ms(started),
        )
        return {
            "ok": completed.returncode == 0,
            "exit_code": completed.returncode,
            "cwd": self.relative(working_dir),
            "stdout": stdout[:MAX_OUTPUT_CHARS],
            "stderr": stderr[:MAX_OUTPUT_CHARS],
            "stdout_truncated": len(stdout) > MAX_OUTPUT_CHARS,
            "stderr_truncated": len(stderr) > MAX_OUTPUT_CHARS,
        }
