"""
文件存储工具

项目只依赖 Python 标准库，这里集中处理三件事：

- JSON 配置的读写：`config/friend.json`、`config/memory.json`、`config/llm.json`
- 文本文件的原子写入：分叉记录等
- 提炼记录（`data/distill/`）同样用原子 JSON 写入
- 解析 Markdown 里的 `- 键：值` 列表

对话记录、日历事项、定时任务已改为保存在 SQLite（`data/friend.db`，见
``sqlite_store.py`` 与 ``conversation_store.py``）。
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

_FIELD_RE = re.compile(r"^\s*[-*]\s*([^:：]+?)\s*[:：]\s*(.*?)\s*$")


def _atomic_replace(tmp_path: Path, path: Path) -> None:
    """Windows 上目标文件偶尔会被杀毒/索引程序短暂占用，重试几次。"""
    last_error: Optional[PermissionError] = None
    for attempt in range(5):
        try:
            tmp_path.replace(path)
            return
        except PermissionError as e:
            last_error = e
            time.sleep(0.02 * (attempt + 1))
    if last_error is not None:
        raise last_error


def read_json(path: Path) -> Optional[Any]:
    """读取 JSON；文件不存在或内容损坏时返回 None（损坏会打印提示）"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        print(f"读取 JSON 失败：{path}：{e}")
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        print(f"JSON 格式不正确：{path}：{e}")
        return None


def write_json(path: Path, data: Any, mode: Optional[int] = None) -> None:
    """原子写入 JSON：先写 `.tmp` 再替换，避免中断时留下半个文件"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(text, encoding="utf-8")
    _atomic_replace(tmp_path, path)
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def write_text_atomic(path: Path, content: str) -> None:
    """原子写入文本（Markdown/记录文件）"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    _atomic_replace(tmp_path, path)


def parse_markdown_fields(text: str) -> Dict[str, str]:
    """解析 Markdown 里的 `- 键：值` 列表"""
    fields: Dict[str, str] = {}
    for line in text.splitlines():
        match = _FIELD_RE.match(line)
        if match:
            fields[match.group(1).strip()] = match.group(2).strip()
    return fields
