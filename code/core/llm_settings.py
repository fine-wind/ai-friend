"""
LLM 后端配置的持久化

配置用 JSON 记录，默认位于 `config/llm.json`，由网页设置页写入：

    {
      "backend": "openai",
      "base_url": "http://127.0.0.1:11434/v1",
      "model": "qwen2.5:7b",
      "api_key": "",
      "embedding_model": "",
      "rag_enabled": false,
      "thinking_enabled": true,
      "thinking_level": "default",
      "updated_at": "2026-12-11T15:39:02"
    }

API Key 只保存在本机文件中，不会通过接口返回。
旧文件不会被读取或自动迁移。
"""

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
            "embedding_model": str(raw.get("embedding_model") or "").strip(),
            "rag_enabled": bool(raw.get("rag_enabled", False)),
            "thinking_enabled": coerce_bool(raw.get("thinking_enabled"), True),
            "thinking_level": normalize_thinking_level(raw.get("thinking_level")),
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
        embedding_model: Optional[str] = None,
        rag_enabled: Optional[bool] = None,
        thinking_enabled: Optional[bool] = None,
        thinking_level: Optional[str] = None,
    ) -> Dict[str, Any]:
        """保存配置（原子写入，POSIX 下尝试权限 600）"""
        backend = (backend or "").strip().lower()
        if backend not in ALLOWED_BACKENDS:
            raise ValueError(f"不支持的后端类型：{backend}")

        if embedding_model is None:
            embedding_model = self.data.get("embedding_model", "")
        if rag_enabled is None:
            rag_enabled = bool(self.data.get("rag_enabled", False))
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

        data = {
            "backend": backend,
            "base_url": (base_url or "").strip(),
            "model": (model or "").strip(),
            "api_key": (api_key or "").strip(),
            "embedding_model": (embedding_model or "").strip(),
            "rag_enabled": bool(rag_enabled),
            "thinking_enabled": bool(thinking_enabled),
            "thinking_level": level,
            "updated_at": datetime.now().isoformat(),
        }
        return self._write_data(data)

    def save_embedding(self, embedding_model: str, rag_enabled: bool) -> Dict[str, Any]:
        """只更新 Embedding / RAG 配置，保留 LLM 后端配置"""
        if not self.data:
            raise ValueError("请先配置 LLM 后端")
        data = dict(self.data)
        data["embedding_model"] = (embedding_model or "").strip()
        data["rag_enabled"] = bool(rag_enabled)
        data["updated_at"] = datetime.now().isoformat()
        return self._write_data(data)

    def public(self) -> Dict[str, Any]:
        """返回可给前端展示的配置（不含 API Key）"""
        return {
            "backend": self.data.get("backend", ""),
            "base_url": self.data.get("base_url", ""),
            "model": self.data.get("model", ""),
            "api_key_set": bool(self.data.get("api_key")),
            "embedding_model": self.data.get("embedding_model", ""),
            "rag_enabled": bool(self.data.get("rag_enabled", False)),
            "thinking_enabled": bool(self.data.get("thinking_enabled", True)),
            "thinking_level": normalize_thinking_level(self.data.get("thinking_level")),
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
            "embedding_model": self.data.get("embedding_model", ""),
            "rag_enabled": bool(self.data.get("rag_enabled", False)),
            "llm_thinking_enabled": bool(self.data.get("thinking_enabled", True)),
            "llm_thinking_level": normalize_thinking_level(
                self.data.get("thinking_level")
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
