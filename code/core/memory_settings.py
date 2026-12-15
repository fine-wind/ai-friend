"""记忆与人格设置。

设置用 JSON 记录，默认位于 ``config/memory.json``：

    {
      "compress_percent": 10,
      "persona_percent": 20,
      "memory_percent": 20,
      "updated_at": "2026-12-14T12:00:00"
    }

- ``compress_percent``：主线记忆压缩的百分比阈值（占上下文窗口）
- ``persona_percent``：人格（内在感觉）最多占上下文窗口的百分比
- ``memory_percent``：记忆（记录的事项）最多占上下文窗口的百分比

主线 token 数达到上下文窗口的 ``compress_percent`` 时触发压缩；
``persona_percent`` / ``memory_percent`` 分别限制注入上下文的人格块与记忆块。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "memory.json"

DEFAULT_COMPRESS_PERCENT = 10
DEFAULT_PERSONA_PERCENT = 20
DEFAULT_MEMORY_PERCENT = 20

MIN_PERCENT = 1
MAX_PERCENT = 100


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
    """读写记忆压缩与人格占比设置。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self) -> Dict[str, Any]:
        """从磁盘加载设置；文件缺失或损坏时使用默认值。"""
        defaults = {
            "compress_percent": DEFAULT_COMPRESS_PERCENT,
            "persona_percent": DEFAULT_PERSONA_PERCENT,
            "memory_percent": DEFAULT_MEMORY_PERCENT,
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
            "compress_percent": _coerce_int(
                raw.get("compress_percent"),
                DEFAULT_COMPRESS_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
            ),
            "persona_percent": _coerce_int(
                raw.get("persona_percent"),
                DEFAULT_PERSONA_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
            ),
            "memory_percent": _coerce_int(
                raw.get("memory_percent"),
                DEFAULT_MEMORY_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
            ),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return self.data

    def save(
        self,
        compress_percent: Optional[Any] = None,
        persona_percent: Optional[Any] = None,
        memory_percent: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """保存设置；未传入的字段保持当前值。"""
        if compress_percent is not None:
            compress_percent = _coerce_int(
                compress_percent,
                DEFAULT_COMPRESS_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
                strict=True,
            )
        else:
            compress_percent = self.data.get(
                "compress_percent", DEFAULT_COMPRESS_PERCENT
            )

        if persona_percent is not None:
            persona_percent = _coerce_int(
                persona_percent,
                DEFAULT_PERSONA_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
                strict=True,
            )
        else:
            persona_percent = self.data.get(
                "persona_percent", DEFAULT_PERSONA_PERCENT
            )

        if memory_percent is not None:
            memory_percent = _coerce_int(
                memory_percent,
                DEFAULT_MEMORY_PERCENT,
                MIN_PERCENT,
                MAX_PERCENT,
                strict=True,
            )
        else:
            memory_percent = self.data.get(
                "memory_percent", DEFAULT_MEMORY_PERCENT
            )

        data = {
            "compress_percent": compress_percent,
            "persona_percent": persona_percent,
            "memory_percent": memory_percent,
            "updated_at": datetime.now().isoformat(),
        }
        write_json(self.config_path, data)
        self.data = data
        return data

    def trigger_tokens(self, window_tokens: Optional[int]) -> Optional[int]:
        """返回压缩触发阈值；窗口未知时返回 None。"""
        percent = int(self.data.get("compress_percent", DEFAULT_COMPRESS_PERCENT))
        if percent <= 0 or not window_tokens or window_tokens <= 0:
            return None
        return max(1, round(window_tokens * percent / 100))

    def persona_budget_tokens(self, window_tokens: Optional[int]) -> Optional[int]:
        """返回人格（内在感觉）可占用的 token 预算；窗口未知时返回 None。"""
        percent = int(self.data.get("persona_percent", DEFAULT_PERSONA_PERCENT))
        if not window_tokens or window_tokens <= 0:
            return None
        budget = round(window_tokens * percent / 100)
        return max(64, budget)

    def memory_budget_tokens(self, window_tokens: Optional[int]) -> Optional[int]:
        """返回记忆（记录的事项）可占用的 token 预算；窗口未知时返回 None。"""
        percent = int(self.data.get("memory_percent", DEFAULT_MEMORY_PERCENT))
        if not window_tokens or window_tokens <= 0:
            return None
        budget = round(window_tokens * percent / 100)
        return max(64, budget)

    def public(self, window_tokens: Optional[int] = None) -> Dict[str, Any]:
        """返回可给前端展示的设置。"""
        return {
            "compress_percent": int(
                self.data.get("compress_percent", DEFAULT_COMPRESS_PERCENT)
            ),
            "persona_percent": int(
                self.data.get("persona_percent", DEFAULT_PERSONA_PERCENT)
            ),
            "memory_percent": int(
                self.data.get("memory_percent", DEFAULT_MEMORY_PERCENT)
            ),
            "trigger_tokens": self.trigger_tokens(window_tokens),
            "context_window_tokens": window_tokens,
            "updated_at": str(self.data.get("updated_at") or ""),
        }
