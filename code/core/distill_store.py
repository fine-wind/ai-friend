"""对话提炼存档。

每次 ``distill`` 都把提炼结果和被提炼的原消息保存成一份 JSON：

    data/distill/
    └── 20261216-110308.json
        {
          "提炼": "提炼后的总结",
          "原内容": [{"role": "user", "content": "..."}, ...]
        }

文件名就是保存时的本地时间（同秒重复时追加 ``-1``、``-2``）。聊天模型通过
``read_distill`` 工具读取最近一次、指定时间的提炼内容，或者读取当时的原消息。
"""

from __future__ import annotations

import copy
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .logging_utils import get_logger
from .storage import read_json, write_json

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DISTILL_DIR = PROJECT_ROOT / "data" / "distill"

_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TIME_NAME_RE = re.compile(r"^(\d{8}-\d{6})(?:-(\d+))?$")
_RESERVED_FIELDS = {"提炼", "原内容", "提炼的结果", "提炼的原始消息"}
_PROVENANCE_FIELDS = (
    "summary_message_id",
    "source_message_ids",
    "source_count",
    "declared_content_count",
    "source_start",
    "source_end",
    "archived_session_id",
)

logger = get_logger("distill_store")


def _timestamp_now() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _time_key(stem: str) -> tuple:
    """让 ``20261216-110308-2`` 排在 ``20261216-110308-10`` 前面。"""
    match = _TIME_NAME_RE.match(stem)
    if match:
        return (0, match.group(1), int(match.group(2) or 0))
    return (1, stem, 0)


class DistillStore:
    """管理 ``data/distill/<时间>.json`` 的写入和读取。"""

    def __init__(self, directory: Optional[str] = None) -> None:
        self.directory = (
            Path(directory) if directory else DEFAULT_DISTILL_DIR
        )

    # ------------------------- 写入 -------------------------
    def save(
        self,
        summary: str,
        original: Any,
        *,
        when: Optional[str] = None,
        level: Optional[int] = None,
        session_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """保存一份提炼记录；``when`` 主要供测试指定文件名。

        ``metadata`` 用来记录这次压缩的来源（摘要消息 id、被压缩的原消息 id、
        归档会话 id 等）。不传时文件仍只有 ``提炼`` / ``原内容`` 两个字段，
        保持旧记录和旧调用方的格式不变。
        """
        text = str(summary or "").strip()
        if not text:
            raise ValueError("提炼结果不能为空")
        stamp = str(when or "").strip() or _timestamp_now()
        if not _SAFE_REF_RE.match(stamp):
            raise ValueError(f"无效的提炼时间：{stamp}")

        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{stamp}.json"
        counter = 1
        while path.exists():
            path = self.directory / f"{stamp}-{counter}.json"
            counter += 1

        payload = {
            "提炼": text,
            "原内容": copy.deepcopy(original),
        }
        if level is not None:
            payload["level"] = max(1, int(level))
        if session_id:
            payload["session_id"] = str(session_id)
        if metadata:
            for key, value in metadata.items():
                if key in _RESERVED_FIELDS:
                    raise ValueError(f"提炼记录字段不能覆盖：{key}")
                if value is not None:
                    payload[key] = copy.deepcopy(value)
        write_json(path, payload, mode=0o600)
        logger.info(
            "提炼记录已保存 -> time=%s messages=%d",
            path.stem,
            len(original) if isinstance(original, list) else 0,
        )
        return {
            "time": path.stem,
            "file": str(path),
            "level": int(level) if level is not None else None,
        }

    def update_metadata(self, ref: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """给已有提炼记录补充元数据（如归档会话 id），不改动总结和原消息。"""
        path = self._resolve_ref(ref)
        data = read_json(path)
        if not isinstance(data, dict):
            raise ValueError(f"提炼记录损坏或格式不正确：{path.name}")
        for key, value in (updates or {}).items():
            if key in _RESERVED_FIELDS:
                raise ValueError(f"提炼记录字段不能覆盖：{key}")
            if value is None:
                data.pop(key, None)
            else:
                data[key] = copy.deepcopy(value)
        write_json(path, data, mode=0o600)
        paths = self._record_paths()
        latest = bool(paths) and path == paths[-1]
        return self._read_path(path, latest)

    # ------------------------- 读取 -------------------------
    def _record_paths(self) -> List[Path]:
        if not self.directory.exists():
            return []
        try:
            paths = [path for path in self.directory.glob("*.json") if path.is_file()]
        except OSError:
            return []
        return sorted(paths, key=lambda path: _time_key(path.stem))

    def times(self) -> List[str]:
        """所有提炼记录的时间（从旧到新）。"""
        return [path.stem for path in self._record_paths()]

    def _resolve_ref(self, ref: str) -> Path:
        text = str(ref or "").strip()
        if text.lower().endswith(".json"):
            text = text[:-5]
        if not text:
            raise ValueError("提炼时间不能为空")

        # 也接受完整路径，但只能指向本目录里的记录，避免路径穿越。
        if "/" in text or "\\" in text:
            candidate = Path(text).resolve()
            if candidate.parent != self.directory.resolve():
                raise ValueError(f"无效的提炼时间：{ref}")
            text = candidate.name
        if _SAFE_REF_RE.match(text):
            path = self.directory / f"{text}.json"
            if path.is_file():
                return path
        elif not re.search(r"\d", text):
            raise ValueError(f"无效的提炼时间：{ref}")

        # 宽松一点：允许模型把时间写成 2026-12-16 11:03:08。
        wanted = re.sub(r"\D", "", text)
        if wanted:
            matches = [
                candidate
                for candidate in self._record_paths()
                if re.sub(r"\D", "", candidate.stem) == wanted
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ValueError(
                    f"提炼时间「{ref}」对应多条记录："
                    + "、".join(path.stem for path in matches)
                )
        available = "、".join(self.times()) or "无"
        raise ValueError(
            f"找不到时间为「{ref}」的提炼记录；可用的时间：{available}"
        )

    def _read_path(self, path: Path, latest: bool) -> Dict[str, Any]:
        data = read_json(path)
        if not isinstance(data, dict):
            raise ValueError(f"提炼记录损坏或格式不正确：{path.name}")

        summary = data.get("提炼")
        if not isinstance(summary, str) or not summary.strip():
            # 兼容草图里的字段名（提炼的结果 / 提炼的原始消息）。
            summary = data.get("提炼的结果")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError(f"提炼记录缺少提炼结果：{path.name}")

        if "原内容" in data:
            original = data.get("原内容")
        else:
            original = data.get("提炼的原始消息", [])
        record = {
            "time": path.stem,
            "file": str(path),
            "提炼": summary.strip(),
            "原内容": original,
            "is_latest": latest,
        }
        try:
            record["level"] = int(data.get("level")) if data.get("level") is not None else None
        except (TypeError, ValueError):
            record["level"] = None
        if data.get("session_id"):
            record["session_id"] = str(data.get("session_id"))
        # 压缩来源：摘要消息 ← 被压缩的原消息 / 对应的归档会话。
        # 旧记录没有这些字段，读取时省略，保持兼容。
        for key in _PROVENANCE_FIELDS:
            if key in data:
                record[key] = copy.deepcopy(data[key])
        return record

    def read(self, when: Optional[str] = None) -> Dict[str, Any]:
        """读取最近一次（``when`` 为空）或指定时间的提炼记录。"""
        paths = self._record_paths()
        if not paths:
            raise ValueError("还没有提炼记录；请先调用 distill 保存一次提炼。")
        if when:
            path = self._resolve_ref(when)
            latest = path == paths[-1]
            return self._read_path(path, latest)
        return self._read_path(paths[-1], True)
