"""聊天附件存储。

附件二进制保存在 ``data/uploads/<id>.bin``，元数据保存在同目录的
``<id>.json``。消息历史里只保存元数据，构造模型请求时再按需读取并编码。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_ATTACHMENT_BYTES = 30 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 8

_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".json", ".jsonl", ".csv", ".tsv", ".log",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".htm", ".css", ".scss",
    ".xml", ".yaml", ".yml", ".toml", ".ini", ".conf", ".sh", ".bat", ".ps1",
    ".sql", ".java", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cs", ".php",
}
_IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".tiff", ".avif",
}
_AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".m4a", ".ogg", ".oga", ".flac", ".aac", ".opus", ".wma",
}
_VIDEO_EXTENSIONS = {
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".mpeg", ".mpg", ".3gp",
}
_MIME_OVERRIDES = {
    ".md": "text/markdown",
    ".jsonl": "text/plain",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def clean_attachment_name(name: Any) -> str:
    value = str(name or "").replace("\\", "/").split("/")[-1]
    value = "".join(ch for ch in value if ch >= " " and ch != "\x7f").strip()
    if not value:
        value = "附件"
    return value[:160]


def guess_attachment_mime(name: str, mime: Any = None) -> str:
    value = str(mime or "").split(";", 1)[0].strip().lower()
    if value and value != "application/octet-stream":
        return value
    suffix = Path(name).suffix.lower()
    if suffix in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[suffix]
    guessed = mimetypes.guess_type(name)[0]
    return (guessed or "application/octet-stream").lower()


def attachment_kind(name: str, mime: str) -> str:
    value = str(mime or "").lower()
    suffix = Path(name).suffix.lower()
    if value.startswith("image/") or suffix in _IMAGE_EXTENSIONS:
        return "image"
    if value.startswith("audio/") or suffix in _AUDIO_EXTENSIONS:
        return "audio"
    if value.startswith("video/") or suffix in _VIDEO_EXTENSIONS:
        return "video"
    return "file"


def is_text_attachment(name: str, mime: str) -> bool:
    value = str(mime or "").lower()
    suffix = Path(name).suffix.lower()
    return (
        value.startswith("text/")
        or value in {
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-javascript",
            "application/x-yaml",
            "application/yaml",
            "application/x-python",
            "application/x-sh",
        }
        or suffix in _TEXT_EXTENSIONS
    )


class AttachmentStore:
    """按 id 管理聊天附件。"""

    def __init__(self, directory: str) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def _ensure_dir(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)

    def _data_path(self, attachment_id: str) -> Path:
        return self.directory / f"{attachment_id}.bin"

    def _meta_path(self, attachment_id: str) -> Path:
        return self.directory / f"{attachment_id}.json"

    def save(self, name: Any, mime: Any, data: bytes) -> Dict[str, Any]:
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("附件内容格式不正确")
        payload = bytes(data)
        if not payload:
            raise ValueError("附件内容为空")
        if len(payload) > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"附件过大（最多 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB）"
            )
        safe_name = clean_attachment_name(name)
        content_type = guess_attachment_mime(safe_name, mime)
        attachment_id = uuid.uuid4().hex
        meta: Dict[str, Any] = {
            "id": attachment_id,
            "name": safe_name,
            "mime": content_type,
            "kind": attachment_kind(safe_name, content_type),
            "size": len(payload),
            "created_at": datetime.now().isoformat(),
            "url": f"/api/attachments/{attachment_id}",
        }
        self._ensure_dir()
        data_path = self._data_path(attachment_id)
        meta_path = self._meta_path(attachment_id)
        try:
            data_path.write_bytes(payload)
            meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            try:
                data_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return meta

    def get(self, attachment_id: Any) -> Optional[Dict[str, Any]]:
        key = str(attachment_id or "").strip()
        if not ATTACHMENT_ID_RE.match(key):
            return None
        meta_path = self._meta_path(key)
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        raw["id"] = key
        raw.setdefault("url", f"/api/attachments/{key}")
        raw.setdefault("mime", guess_attachment_mime(str(raw.get("name") or "")))
        raw.setdefault("kind", attachment_kind(str(raw.get("name") or ""), raw["mime"]))
        return raw

    def read(self, attachment_id: Any) -> Optional[bytes]:
        meta = self.get(attachment_id)
        if meta is None:
            return None
        try:
            return self._data_path(meta["id"]).read_bytes()
        except OSError:
            return None

    def public(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(meta.get("id") or ""),
            "name": str(meta.get("name") or "附件"),
            "mime": str(meta.get("mime") or "application/octet-stream"),
            "kind": str(meta.get("kind") or "file"),
            "size": int(meta.get("size") or 0),
            "created_at": str(meta.get("created_at") or ""),
            "url": str(meta.get("url") or f"/api/attachments/{meta.get('id')}"),
        }

    def resolve(self, items: Optional[Iterable[Any]]) -> List[Dict[str, Any]]:
        """把客户端传来的 id / 元数据 / 内联数据统一解析成已保存的附件。"""
        if not items:
            return []
        if isinstance(items, (str, dict)):
            items = [items]
        resolved: List[Dict[str, Any]] = []
        seen = set()
        for item in list(items):
            if len(resolved) >= MAX_ATTACHMENTS_PER_MESSAGE:
                raise ValueError(
                    f"一条消息最多附带 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件"
                )
            meta: Optional[Dict[str, Any]] = None
            if isinstance(item, str):
                meta = self.get(item)
            elif isinstance(item, dict):
                attachment_id = str(item.get("id") or "").strip()
                if attachment_id:
                    meta = self.get(attachment_id)
                if meta is None:
                    inline = item.get("data")
                    if inline is None:
                        inline = item.get("content")
                    if isinstance(inline, str) and inline.strip():
                        name = item.get("name") or "附件"
                        mime = item.get("mime") or item.get("type")
                        decoded = _decode_inline(inline, name)
                        try:
                            meta = self.save(name, mime, decoded)
                        except ValueError as e:
                            raise ValueError(f"附件 {name} 无法保存：{e}") from e
            if meta is None:
                raise ValueError("附件不存在或已失效")
            meta = self.public(meta)
            attachment_id = meta["id"]
            if attachment_id in seen:
                continue
            seen.add(attachment_id)
            resolved.append(meta)
        return resolved


def _decode_inline(value: str, name: Any) -> bytes:
    raw = value.strip()
    if raw.startswith("data:"):
        header, _, raw = raw.partition(",")
        if ";base64" not in header:
            raise ValueError("不支持的 data URL 编码")
    try:
        return base64.b64decode(raw, validate=True)
    except Exception as e:
        raise ValueError(f"附件 {name} 的 base64 数据无效") from e

