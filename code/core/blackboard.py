"""小黑板：用户和模型共享的临时信息板。

内容保存在 JSON 文件里（默认 ``data/blackboard.json``）：

    {
      "content": "待办：...",
      "updated_at": "2026-12-16T16:30:00",
      "updated_by": "model"
    }

主线和分叉都可以通过工具读写小黑板；小黑板内容不会自动注入对话上下文，
模型需要时调用 ``read_blackboard`` 读取。用户可以在 planner 页面查看和编辑。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BLACKBOARD_PATH = PROJECT_ROOT / "data" / "blackboard.json"
DEFAULT_MAX_CHARS = 4000
MIN_MAX_CHARS = 100
MAX_MAX_CHARS = 20000


class BlackboardStore:
    """读写小黑板内容（原子写入 JSON，线程安全）。"""

    def __init__(
        self,
        path: Optional[str] = None,
        max_chars: int = DEFAULT_MAX_CHARS,
    ) -> None:
        self.path = Path(path) if path else DEFAULT_BLACKBOARD_PATH
        try:
            value = int(str(max_chars).strip())
        except (TypeError, ValueError):
            value = DEFAULT_MAX_CHARS
        self.max_chars = max(MIN_MAX_CHARS, min(MAX_MAX_CHARS, value))
        self._lock = threading.RLock()
        self.data: Dict[str, Any] = {
            "content": "",
            "updated_at": "",
            "updated_by": "",
        }
        self.load()

    def _normalize(self, content: Any) -> str:
        if not isinstance(content, str):
            raise ValueError("content 必须是字符串")
        text = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(text) > self.max_chars:
            raise ValueError(f"小黑板内容过长（最多 {self.max_chars} 字）")
        return text

    def set_max_chars(self, max_chars: Any) -> int:
        """更新内容长度上限；不能小于当前已有内容长度。"""
        try:
            value = int(str(max_chars).strip())
        except (TypeError, ValueError) as e:
            raise ValueError("小黑板内容长度必须是整数") from e
        if not MIN_MAX_CHARS <= value <= MAX_MAX_CHARS:
            raise ValueError(
                f"小黑板内容长度必须是 {MIN_MAX_CHARS}-{MAX_MAX_CHARS} 之间的整数"
            )
        with self._lock:
            current_len = len(str(self.data.get("content") or ""))
            if value < current_len:
                raise ValueError(
                    f"当前小黑板已有 {current_len} 字，长度上限不能小于当前内容长度"
                )
            self.max_chars = value
            return self.max_chars

    def load(self) -> Dict[str, Any]:
        """读取小黑板；文件不存在或格式不正确时返回空内容。"""
        with self._lock:
            raw = read_json(self.path)
            if not isinstance(raw, dict):
                self.data = {
                    "content": "",
                    "updated_at": "",
                    "updated_by": "",
                }
                return self.read()

            content = str(raw.get("content") or "")
            if len(content) > self.max_chars:
                content = content[:self.max_chars]
            updated_by = str(raw.get("updated_by") or "").strip()
            if updated_by not in ("user", "model"):
                updated_by = ""
            self.data = {
                "content": content,
                "updated_at": str(raw.get("updated_at") or ""),
                "updated_by": updated_by,
            }
            return self.read()

    def read(self) -> Dict[str, Any]:
        """返回小黑板当前内容及元信息（只读副本）。"""
        with self._lock:
            return {
                "content": self.data.get("content", ""),
                "updated_at": self.data.get("updated_at", ""),
                "updated_by": self.data.get("updated_by", ""),
                "max_chars": self.max_chars,
            }

    def _save_locked(self, content: str, updated_by: str) -> Dict[str, Any]:
        data = {
            "content": content,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "updated_by": updated_by if updated_by in ("user", "model") else "",
        }
        write_json(self.path, data)
        self.data = dict(data)
        return self.read()

    def save(self, content: Any, updated_by: str = "user") -> Dict[str, Any]:
        """覆盖写入小黑板内容（传空字符串即清空）。"""
        text = self._normalize(content)
        with self._lock:
            return self._save_locked(text, updated_by)

    def append(self, content: Any, updated_by: str = "model") -> Dict[str, Any]:
        """在现有内容末尾追加一段内容。"""
        text = self._normalize(content)
        if not text:
            raise ValueError("要写入小黑板的内容不能为空")
        with self._lock:
            existing = str(self.data.get("content") or "")
            combined = f"{existing}\n{text}" if existing else text
            if len(combined) > self.max_chars:
                raise ValueError(
                    f"追加后小黑板超过 {self.max_chars} 字，"
                    "请用 mode=replace 覆盖写入，或先丢掉不用的旧内容"
                )
            return self._save_locked(combined, updated_by)

    def clear(self, updated_by: str = "user") -> Dict[str, Any]:
        """清空小黑板。"""
        with self._lock:
            return self._save_locked("", updated_by)
