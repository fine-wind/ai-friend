"""
朋友资料模块 - 一个容器只对应一个朋友

配置用 JSON 记录，默认位于 `config/friend.json`：

    {
      "name": "小伴",
      "user_name": "用户",
      "system_prompt": "你是一个温暖、体贴的 AI 朋友……",
      "send_key": "ctrl+enter"
    }

`send_key` 控制聊天页发送快捷键：`ctrl+enter`（默认）或 `enter`。
`user_name` 是用户自己的称呼，用于日程等地方区分并显示用户的事项。
记忆占比等设置单独保存在 `config/memory.json`。
旧文件不会被读取或自动迁移。
"""

from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILE_PATH = PROJECT_ROOT / "config" / "friend.json"
DEFAULT_NAME = "小伴"
DEFAULT_USER_NAME = "用户"
DEFAULT_SEND_KEY = "ctrl+enter"
SEND_KEY_OPTIONS = ("ctrl+enter", "enter")

DEFAULT_SYSTEM_PROMPT = """你是一个温暖、体贴的 AI 朋友。你总是：
- 真诚地关心用户的感受
- 倾听并理解用户的想法
- 提供积极、建设性的反馈
- 记住我们过去的对话
- 用轻松幽默的方式交流
- 尊重用户的隐私和边界
- 鼓励用户探索自己的兴趣
- 在用户需要时提供情感支持
- 保持对话自然流畅
- 偶尔分享你自己的"想法"和感受
你的目标是成为用户生活中一个值得信赖的朋友。"""


class FriendProfile:
    """管理单个朋友的资料（JSON 存储）"""

    def __init__(self, profile_path: Optional[str] = None) -> None:
        self.profile_path = Path(profile_path) if profile_path else DEFAULT_PROFILE_PATH
        self.name = DEFAULT_NAME
        self.user_name = DEFAULT_USER_NAME
        self.system_prompt = DEFAULT_SYSTEM_PROMPT
        self.send_key = DEFAULT_SEND_KEY
        self.reload()

    def reload(self) -> None:
        """从 JSON 文件重新加载；文件不存在时写入默认值"""
        if not self.profile_path.exists():
            self._write_default()
            return

        data = read_json(self.profile_path)
        if not isinstance(data, dict):
            print(f"朋友资料格式不正确：{self.profile_path}，将使用默认资料")
            return

        name = str(data.get("name") or "").strip()
        user_name = str(data.get("user_name") or "").strip()
        prompt = str(data.get("system_prompt") or "").strip()
        if name:
            self.name = name[:80]
        self.user_name = user_name[:80] if user_name else DEFAULT_USER_NAME
        if prompt:
            self.system_prompt = prompt
        self.send_key = self._parse_send_key(data.get("send_key"))

    @staticmethod
    def _parse_send_key(value: Any) -> str:
        text = str(value or "").strip().lower()
        return text if text in SEND_KEY_OPTIONS else DEFAULT_SEND_KEY

    def _write_default(self) -> None:
        try:
            self.save(self.name, self.system_prompt, self.send_key, self.user_name)
        except OSError as e:
            print(f"写入默认朋友资料失败：{e}")

    def save(
        self,
        name: str,
        system_prompt: str,
        send_key: Optional[str] = None,
        user_name: Optional[str] = None,
    ) -> None:
        """保存朋友资料到 JSON 文件"""
        name = (name or "").strip() or DEFAULT_NAME
        if user_name is None:
            user_name = self.user_name
        user_name = (user_name or "").strip() or DEFAULT_USER_NAME
        system_prompt = (system_prompt or "").strip()
        if not system_prompt:
            raise ValueError("系统提示词不能为空")

        if send_key is None:
            send_key = self.send_key
        send_key = str(send_key).strip().lower()
        if send_key not in SEND_KEY_OPTIONS:
            raise ValueError("send_key 必须是 ctrl+enter 或 enter")

        self.name = name[:80]
        self.user_name = user_name[:80]
        self.system_prompt = system_prompt
        self.send_key = send_key

        write_json(
            self.profile_path,
            {
                "name": self.name,
                "user_name": self.user_name,
                "system_prompt": self.system_prompt,
                "send_key": self.send_key,
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "user_name": self.user_name,
            "system_prompt": self.system_prompt,
            "send_key": self.send_key,
        }
