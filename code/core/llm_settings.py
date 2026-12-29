"""
LLM 后端配置的持久化

配置用 JSON 记录，默认位于 `config/llm.json`，由网页设置页写入：

    {
      "backend": "openai",
      "base_url": "http://127.0.0.1:11434/v1",
      "model": "qwen2.5:7b",
      "api_key": "",
      "thinking_enabled": true,
      "thinking_level": "default",
      "generate_timeout": 300,
      "updated_at": "2026-12-11T15:39:02"
    }

API Key 只保存在本机文件中，不会通过接口返回。
Embedding / 知识库的地址、密钥和模型单独保存在 ``config/rag.json``。
旧文件不会被读取或自动迁移。
"""

import math
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "llm.json"
ALLOWED_BACKENDS = ("ollama", "lmstudio", "openai")
THINKING_LEVELS = ("default", "low", "high", "xhigh")
THINKING_EFFORT_LEVELS = ("low", "high", "xhigh")
DEFAULT_THINKING_LEVEL = "default"
DEFAULT_GENERATE_TIMEOUT = 300
MIN_GENERATE_TIMEOUT = 1
MAX_GENERATE_TIMEOUT = 3600


def validate_generate_timeout(value: Any) -> int:
    """校验响应等待时间（秒），仅接受 1-3600 的整数。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(
            f"响应等待时间必须是 {MIN_GENERATE_TIMEOUT}-{MAX_GENERATE_TIMEOUT} 之间的整数秒"
        )
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"响应等待时间必须是 {MIN_GENERATE_TIMEOUT}-{MAX_GENERATE_TIMEOUT} 之间的整数秒"
        ) from exc
    if (
        not math.isfinite(number)
        or not number.is_integer()
        or number < MIN_GENERATE_TIMEOUT
        or number > MAX_GENERATE_TIMEOUT
    ):
        raise ValueError(
            f"响应等待时间必须是 {MIN_GENERATE_TIMEOUT}-{MAX_GENERATE_TIMEOUT} 之间的整数秒"
        )
    return int(number)


def normalize_generate_timeout(value: Any) -> int:
    """旧配置缺省或值无效时回退到默认响应等待时间。"""
    try:
        return validate_generate_timeout(value)
    except ValueError:
        return DEFAULT_GENERATE_TIMEOUT


def normalize_thinking_level(value: Any, default: str = DEFAULT_THINKING_LEVEL) -> str:
    """把思考等级归一化为受支持的取值，无效时返回默认值。"""
    level = str(value or "").strip().lower()
    return level if level in THINKING_LEVELS else default


def coerce_bool(value: Any, default: bool = False) -> bool:
    """兼容 JSON 布尔值和配置文件里常见的字符串写法。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        return default
    if value is None:
        return default
    return bool(value)


class LLMSettingsStore:
    """读写 LLM 后端配置（JSON 格式）"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self) -> Optional[Dict[str, Any]]:
        """加载配置，文件不存在或格式不正确时返回 None"""
        self.data = {}
        if not self.config_path.exists():
            return None

        raw = read_json(self.config_path)
        if not isinstance(raw, dict):
            return None

        backend = str(raw.get("backend") or "").strip().lower()
        if backend not in ALLOWED_BACKENDS:
            print(f"LLM 配置中的后端类型无效：{backend}")
            return None

        self.data = {
            "backend": backend,
            "base_url": str(raw.get("base_url") or "").strip(),
            "model": str(raw.get("model") or "").strip(),
            "api_key": str(raw.get("api_key") or "").strip(),
            "thinking_enabled": coerce_bool(raw.get("thinking_enabled"), True),
            "thinking_level": normalize_thinking_level(raw.get("thinking_level")),
            "generate_timeout": normalize_generate_timeout(
                raw.get("generate_timeout", DEFAULT_GENERATE_TIMEOUT)
            ),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return self.data

    def _write_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        write_json(self.config_path, data, mode=0o600)
        self.data = data
        return data

    def save(
        self,
        backend: str,
        base_url: str = "",
        model: str = "",
        api_key: str = "",
        thinking_enabled: Optional[bool] = None,
        thinking_level: Optional[str] = None,
        generate_timeout: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """保存配置（原子写入，POSIX 下尝试权限 600）"""
        backend = (backend or "").strip().lower()
        if backend not in ALLOWED_BACKENDS:
            raise ValueError(f"不支持的后端类型：{backend}")

        if thinking_enabled is None:
            thinking_enabled = bool(self.data.get("thinking_enabled", True))

        if thinking_level is None:
            level = normalize_thinking_level(self.data.get("thinking_level"))
        else:
            level = str(thinking_level).strip().lower()
            if level not in THINKING_LEVELS:
                raise ValueError(
                    "思考等级必须是 " + "、".join(THINKING_LEVELS)
                )

        if generate_timeout is None:
            timeout = normalize_generate_timeout(
                self.data.get("generate_timeout", DEFAULT_GENERATE_TIMEOUT)
            )
        else:
            timeout = validate_generate_timeout(generate_timeout)

        data = {
            "backend": backend,
            "base_url": (base_url or "").strip(),
            "model": (model or "").strip(),
            "api_key": (api_key or "").strip(),
            "thinking_enabled": bool(thinking_enabled),
            "thinking_level": level,
            "generate_timeout": timeout,
            "updated_at": datetime.now().isoformat(),
        }
        return self._write_data(data)

    def public(self) -> Dict[str, Any]:
        """返回可给前端展示的配置（不含 API Key）"""
        return {
            "backend": self.data.get("backend", ""),
            "base_url": self.data.get("base_url", ""),
            "model": self.data.get("model", ""),
            "api_key_set": bool(self.data.get("api_key")),
            "thinking_enabled": bool(self.data.get("thinking_enabled", True)),
            "thinking_level": normalize_thinking_level(self.data.get("thinking_level")),
            "generate_timeout": normalize_generate_timeout(
                self.data.get("generate_timeout", DEFAULT_GENERATE_TIMEOUT)
            ),
        }

    def get_api_key(self) -> str:
        return self.data.get("api_key", "")

    def to_llm_options(self) -> Optional[Dict[str, Any]]:
        """转换为 AIFriend 的构造参数；无配置时返回 None（回退到环境变量）"""
        if not self.data:
            return None
        return {
            "llm_backend": self.data.get("backend"),
            "llm_base_url": self.data.get("base_url", ""),
            "llm_model": self.data.get("model", ""),
            "llm_api_key": self.data.get("api_key", ""),
            "llm_thinking_enabled": bool(self.data.get("thinking_enabled", True)),
            "llm_thinking_level": normalize_thinking_level(
                self.data.get("thinking_level")
            ),
            "llm_generate_timeout": normalize_generate_timeout(
                self.data.get("generate_timeout", DEFAULT_GENERATE_TIMEOUT)
            ),
            "llm_use_env": False,
        }

    def clear(self) -> None:
        """删除本地配置文件并清空内存配置"""
        self.data = {}
        try:
            self.config_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"删除 LLM 配置失败：{e}")
