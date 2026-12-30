"""系统设定。

设置用 JSON 记录，默认位于 ``config/system.json``：

    {
      "send_key": "ctrl+enter",
      "dynamic_session_title": true,
      "updated_at": "2026-12-23T16:00:00"
    }

- ``send_key``：聊天页发送快捷键，``ctrl+enter``（默认）或 ``enter``
- ``dynamic_session_title``：内部开关，是否动态更新会话标题（默认开启）

旧版本的 ``config/friend.json`` 里可能还有 ``send_key``：首次启动且还没有
``system.json`` 时会沿用它，之后以 ``system.json`` 为准；朋友设定接口仍然
保留 ``send_key`` 字段以兼容旧调用方。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "system.json"

DEFAULT_SEND_KEY = "ctrl+enter"
SEND_KEY_OPTIONS = ("ctrl+enter", "enter")
DEFAULT_DYNAMIC_SESSION_TITLE = True
# 对话自动压缩：上下文占用达到该百分比时自动压缩（0 表示关闭）
DEFAULT_AUTO_COMPACT_PERCENT = 50
MAX_AUTO_COMPACT_PERCENT = 100
# 会话空闲多少分钟后自动压缩（0 表示关闭）
DEFAULT_IDLE_COMPACT_MINUTES = 60
MAX_IDLE_COMPACT_MINUTES = 1440

_TRUE_TEXTS = ("1", "true", "yes", "on", "y")
_FALSE_TEXTS = ("0", "false", "no", "off", "n")


def _coerce_bool(value: Any, default: bool, *, strict: bool = False) -> bool:
    """把输入转成布尔值；strict 时非法值抛 ValueError。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_TEXTS:
            return True
        if text in _FALSE_TEXTS:
            return False
    if strict:
        raise ValueError("必须是 true 或 false")
    return default


def _coerce_int_range(
    value: Any,
    default: int,
    minimum: int,
    maximum: int,
    *,
    strict: bool = False,
    label: str = "设置项",
) -> int:
    """把输入转成范围内的整数；strict 时非法值抛 ValueError。"""
    if isinstance(value, bool):
        if strict:
            raise ValueError(f"{label}必须是 {minimum}-{maximum} 的整数")
        return default
    try:
        number = int(str(value).strip()) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        if strict:
            raise ValueError(f"{label}必须是 {minimum}-{maximum} 的整数")
        return default
    if number < minimum or number > maximum:
        if strict:
            raise ValueError(f"{label}必须是 {minimum}-{maximum} 的整数")
        return default
    return number


def _coerce_send_key(value: Any, default: str, *, strict: bool = False) -> str:
    text = str(value or "").strip().lower()
    if text in SEND_KEY_OPTIONS:
        return text
    if strict:
        raise ValueError("send_key 必须是 ctrl+enter 或 enter")
    return default


class SystemSettingsStore:
    """读写系统设定（发送消息快捷键、是否动态更新会话标题）。"""

    def __init__(
        self,
        config_path: Optional[str] = None,
        legacy_profile_path: Optional[str] = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.legacy_profile_path = (
            Path(legacy_profile_path) if legacy_profile_path else None
        )
        self.data: Dict[str, Any] = {}
        self.load()

    def _legacy_send_key(self) -> Optional[str]:
        """从旧版 friend.json 中读取 send_key（仅在新配置文件不存在时使用）。"""
        if not self.legacy_profile_path or not self.legacy_profile_path.exists():
            return None
        raw = read_json(self.legacy_profile_path)
        if not isinstance(raw, dict):
            return None
        text = str(raw.get("send_key") or "").strip().lower()
        return text if text in SEND_KEY_OPTIONS else None

    def _defaults(self) -> Dict[str, Any]:
        return {
            "send_key": self._legacy_send_key() or DEFAULT_SEND_KEY,
            "dynamic_session_title": DEFAULT_DYNAMIC_SESSION_TITLE,
            "auto_compact_percent": DEFAULT_AUTO_COMPACT_PERCENT,
            "idle_compact_minutes": DEFAULT_IDLE_COMPACT_MINUTES,
            "updated_at": "",
        }

    def load(self) -> Dict[str, Any]:
        """从磁盘加载设置；文件缺失或损坏时使用默认值。"""
        defaults = self._defaults()
        if not self.config_path.exists():
            self.data = defaults
            return self.data

        raw = read_json(self.config_path)
        if not isinstance(raw, dict):
            print(f"系统设定格式不正确：{self.config_path}，将使用默认值")
            self.data = defaults
            return self.data

        self.data = {
            "send_key": _coerce_send_key(
                raw.get("send_key"), defaults["send_key"]
            ),
            "dynamic_session_title": _coerce_bool(
                raw.get("dynamic_session_title"),
                DEFAULT_DYNAMIC_SESSION_TITLE,
            ),
            "auto_compact_percent": _coerce_int_range(
                raw.get("auto_compact_percent"),
                DEFAULT_AUTO_COMPACT_PERCENT,
                0,
                MAX_AUTO_COMPACT_PERCENT,
                label="自动压缩阈值（%）",
            ),
            "idle_compact_minutes": _coerce_int_range(
                raw.get("idle_compact_minutes"),
                DEFAULT_IDLE_COMPACT_MINUTES,
                0,
                MAX_IDLE_COMPACT_MINUTES,
                label="空闲压缩时间（分钟）",
            ),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return self.data

    @staticmethod
    def validate_send_key(value: Any) -> str:
        return _coerce_send_key(value, DEFAULT_SEND_KEY, strict=True)

    @staticmethod
    def validate_dynamic_session_title(value: Any) -> bool:
        return _coerce_bool(value, DEFAULT_DYNAMIC_SESSION_TITLE, strict=True)

    @staticmethod
    def validate_auto_compact_percent(value: Any) -> int:
        return _coerce_int_range(
            value,
            DEFAULT_AUTO_COMPACT_PERCENT,
            0,
            MAX_AUTO_COMPACT_PERCENT,
            strict=True,
            label="自动压缩阈值（%）",
        )

    @staticmethod
    def validate_idle_compact_minutes(value: Any) -> int:
        return _coerce_int_range(
            value,
            DEFAULT_IDLE_COMPACT_MINUTES,
            0,
            MAX_IDLE_COMPACT_MINUTES,
            strict=True,
            label="空闲压缩时间（分钟）",
        )

    def save(
        self,
        send_key: Optional[Any] = None,
        dynamic_session_title: Optional[Any] = None,
        auto_compact_percent: Optional[Any] = None,
        idle_compact_minutes: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """保存设置；未传入的字段保持当前值。"""
        if send_key is not None:
            send_value = self.validate_send_key(send_key)
        else:
            send_value = str(self.data.get("send_key") or DEFAULT_SEND_KEY)

        if dynamic_session_title is not None:
            title_value = self.validate_dynamic_session_title(
                dynamic_session_title
            )
        else:
            title_value = bool(
                self.data.get(
                    "dynamic_session_title", DEFAULT_DYNAMIC_SESSION_TITLE
                )
            )

        if auto_compact_percent is not None:
            percent_value = self.validate_auto_compact_percent(auto_compact_percent)
        else:
            percent_value = int(
                self.data.get(
                    "auto_compact_percent", DEFAULT_AUTO_COMPACT_PERCENT
                )
            )

        if idle_compact_minutes is not None:
            idle_value = self.validate_idle_compact_minutes(idle_compact_minutes)
        else:
            idle_value = int(
                self.data.get(
                    "idle_compact_minutes", DEFAULT_IDLE_COMPACT_MINUTES
                )
            )

        data = {
            "send_key": send_value,
            "dynamic_session_title": title_value,
            "auto_compact_percent": percent_value,
            "idle_compact_minutes": idle_value,
            "updated_at": datetime.now().isoformat(),
        }
        write_json(self.config_path, data)
        self.data = data
        return data

    def public(self) -> Dict[str, Any]:
        """返回可给前端展示的设置。"""
        return {
            "send_key": str(self.data.get("send_key") or DEFAULT_SEND_KEY),
            "dynamic_session_title": bool(
                self.data.get(
                    "dynamic_session_title", DEFAULT_DYNAMIC_SESSION_TITLE
                )
            ),
            "auto_compact_percent": int(
                self.data.get(
                    "auto_compact_percent", DEFAULT_AUTO_COMPACT_PERCENT
                )
            ),
            "idle_compact_minutes": int(
                self.data.get(
                    "idle_compact_minutes", DEFAULT_IDLE_COMPACT_MINUTES
                )
            ),
            "updated_at": str(self.data.get("updated_at") or ""),
        }
