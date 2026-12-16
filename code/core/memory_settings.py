"""记忆设置。

设置用 JSON 记录，默认位于 ``config/memory.json``：

    {
      "blackboard_max_chars": 4000,
      "updated_at": "2026-12-14T12:00:00"
    }

- ``blackboard_max_chars``：小黑板内容最大长度（字）

主线和分叉都不会自动注入长期记忆，需要时由模型调用 ``search_memory`` 检索。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .blackboard import DEFAULT_MAX_CHARS, MAX_MAX_CHARS, MIN_MAX_CHARS
from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "memory.json"


def _coerce_int(
    value: Any,
    default: int,
    minimum: int,
    maximum: int,
    *,
    strict: bool = False,
) -> int:
    """把输入转成区间内的整数；strict 时非法值抛 ValueError。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        if strict:
            raise ValueError(f"必须是 {minimum}-{maximum} 之间的整数")
        return default
    if number < minimum or number > maximum:
        if strict:
            raise ValueError(f"必须是 {minimum}-{maximum} 之间的整数")
        return max(minimum, min(maximum, number))
    return number


class MemorySettingsStore:
    """读写记忆设置（目前保存小黑板内容长度上限）。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self) -> Dict[str, Any]:
        """从磁盘加载设置；文件缺失或损坏时使用默认值。"""
        defaults = {
            "blackboard_max_chars": DEFAULT_MAX_CHARS,
            "updated_at": "",
        }
        if not self.config_path.exists():
            self.data = defaults
            return self.data

        raw = read_json(self.config_path)
        if not isinstance(raw, dict):
            print(f"记忆设置格式不正确：{self.config_path}，将使用默认值")
            self.data = defaults
            return self.data

        self.data = {
            "blackboard_max_chars": _coerce_int(
                raw.get("blackboard_max_chars"),
                DEFAULT_MAX_CHARS,
                MIN_MAX_CHARS,
                MAX_MAX_CHARS,
            ),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return self.data

    @staticmethod
    def validate_blackboard_max_chars(value: Any) -> int:
        return _coerce_int(
            value,
            DEFAULT_MAX_CHARS,
            MIN_MAX_CHARS,
            MAX_MAX_CHARS,
            strict=True,
        )

    def save(
        self,
        blackboard_max_chars: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """保存设置；未传入的字段保持当前值。"""
        if blackboard_max_chars is not None:
            value = self.validate_blackboard_max_chars(blackboard_max_chars)
        else:
            value = int(
                self.data.get("blackboard_max_chars", DEFAULT_MAX_CHARS)
            )

        data = {
            "blackboard_max_chars": value,
            "updated_at": datetime.now().isoformat(),
        }
        write_json(self.config_path, data)
        self.data = data
        return data

    def public(self) -> Dict[str, Any]:
        """返回可给前端展示的设置。"""
        return {
            "blackboard_max_chars": int(
                self.data.get("blackboard_max_chars", DEFAULT_MAX_CHARS)
            ),
            "updated_at": str(self.data.get("updated_at") or ""),
        }
