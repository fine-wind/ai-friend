"""主线指令。

默认使用 :data:`code.core.ai_friend.MAINLINE_HINT`。用户可以在聊天页的
「上下文情况」里把它改成自己的版本，保存到 ``config/mainline_hint.json``：

    {
      "text": "你处于对话主线……",
      "updated_at": "2026-12-14T12:00:00"
    }

文件不存在、内容为空或读取失败时回退到内置默认值；「恢复默认」会删除该文件。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "mainline_hint.json"
MAX_HINT_LENGTH = 20000


class MainlineHintStore:
    """管理主线指令的默认值与用户覆盖值。"""

    def __init__(self, config_path: Optional[str] = None, default_text: str = "") -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.default_text = str(default_text or "").strip()
        self.text = ""
        self.updated_at = ""
        self.load()

    def load(self) -> None:
        """读取自定义指令；文件缺失或损坏时保持使用默认值。"""
        self.text = ""
        self.updated_at = ""
        if not self.config_path.exists():
            return

        raw = read_json(self.config_path)
        if not isinstance(raw, dict):
            print(f"主线指令格式不正确：{self.config_path}，将使用默认指令")
            return

        text = str(raw.get("text") or "").strip()
        if len(text) > MAX_HINT_LENGTH:
            text = text[:MAX_HINT_LENGTH]
        self.text = text
        self.updated_at = str(raw.get("updated_at") or "")

    def current(self) -> str:
        """返回当前生效的指令：自定义优先，否则使用默认值。"""
        return self.text or self.default_text

    def is_customized(self) -> bool:
        """是否有用户保存的覆盖值。"""
        return bool(self.text)

    def save(self, text: str) -> None:
        """保存自定义指令；空内容等同于恢复默认。"""
        value = str(text or "").strip()
        if len(value) > MAX_HINT_LENGTH:
            raise ValueError(f"主线指令最多 {MAX_HINT_LENGTH} 个字符")
        if not value:
            self.reset()
            return

        updated_at = datetime.now().isoformat()
        write_json(
            self.config_path,
            {"text": value, "updated_at": updated_at},
        )
        self.text = value
        self.updated_at = updated_at

    def reset(self) -> None:
        """删除自定义指令，恢复内置默认值。"""
        try:
            self.config_path.unlink(missing_ok=True)
        except OSError as e:
            raise OSError(f"删除主线指令文件失败：{e}") from e
        self.text = ""
        self.updated_at = ""

    def to_dict(self) -> dict:
        return {
            "text": self.current(),
            "default_text": self.default_text,
            "customized": self.is_customized(),
            "updated_at": self.updated_at,
            "max_length": MAX_HINT_LENGTH,
        }
