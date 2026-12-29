"""向量知识库（Embedding / RAG）的独立配置。

与 LLM 后端分开保存在 ``config/rag.json``，不读取或复用 ``config/llm.json``
中的地址、密钥。Embedding 服务使用 OpenAI 兼容的 ``/v1/embeddings`` 接口。

    {
      "base_url": "http://127.0.0.1:11434/v1",
      "api_key": "",
      "embedding_model": "nomic-embed-text",
      "rag_enabled": false,
      "updated_at": "2026-12-24T16:00:00"
    }

API Key 只保存在本机文件中，不会通过接口返回。
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .llm_settings import coerce_bool
from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "rag.json"


class RAGSettingsStore:
    """读写独立的 Embedding / 知识库配置（JSON 格式）。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self) -> Optional[Dict[str, Any]]:
        """加载配置；文件不存在或格式不正确时返回 None。"""
        self.data = {}
        if not self.config_path.exists():
            return None
        raw = read_json(self.config_path)
        if not isinstance(raw, dict):
            return None

        self.data = {
            "base_url": str(raw.get("base_url") or "").strip().rstrip("/"),
            "api_key": str(raw.get("api_key") or "").strip(),
            "embedding_model": str(raw.get("embedding_model") or "").strip(),
            "rag_enabled": coerce_bool(raw.get("rag_enabled", False)),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return self.data

    def save(
        self,
        base_url: str,
        embedding_model: str,
        rag_enabled: bool,
        api_key: str = "",
    ) -> Dict[str, Any]:
        """保存配置（原子写入，POSIX 下尝试权限 600）。"""
        base_url = (base_url or "").strip().rstrip("/")
        embedding_model = (embedding_model or "").strip()
        rag_enabled = bool(rag_enabled)
        if rag_enabled and not base_url:
            raise ValueError("启用知识库前请填写独立的 Embedding 接口地址")
        if rag_enabled and not embedding_model:
            raise ValueError("启用知识库前请填写 Embedding 模型")

        data = {
            "base_url": base_url,
            "api_key": (api_key or "").strip(),
            "embedding_model": embedding_model,
            "rag_enabled": rag_enabled,
            "updated_at": datetime.now().isoformat(),
        }
        write_json(self.config_path, data, mode=0o600)
        self.data = data
        return data

    def public(self) -> Dict[str, Any]:
        """返回可给前端展示的配置（不含 API Key）。"""
        return {
            "base_url": self.data.get("base_url", ""),
            "embedding_model": self.data.get("embedding_model", ""),
            "rag_enabled": bool(self.data.get("rag_enabled", False)),
            "api_key_set": bool(self.data.get("api_key")),
            "updated_at": self.data.get("updated_at", ""),
        }

    def get_api_key(self) -> str:
        return self.data.get("api_key", "")

    def to_rag_options(self) -> Dict[str, Any]:
        """转换为 AIFriend 的构造参数。

        即使没有配置 LLM，知识库也可以单独启用；反过来清除 LLM 配置不会影响这里。
        """
        return {
            "embedding_model": self.data.get("embedding_model", ""),
            "rag_enabled": bool(self.data.get("rag_enabled", False)),
            "embedding_base_url": self.data.get("base_url", ""),
            "embedding_api_key": self.data.get("api_key", ""),
        }

    def clear(self) -> None:
        """删除本地配置文件并清空内存配置。"""
        self.data = {}
        try:
            self.config_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"删除 RAG 配置失败：{e}")
