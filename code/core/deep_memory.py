"""深度记忆归档。

主线记忆压缩时，会把一段较早的对话归档成四层，粒度从粗到细：

- ``brief``    简要：一句话
- ``overview`` 概况：一段话，保留关键事实与结论
- ``detail``   详细：结构化要点
- ``raw``      原生数据：原始消息

每条记录按日期和记录 ID 建目录，每一层单独一个文件，方便直接打开和检索：

    data/deep_memory/
    └── 2026-12-14/
        └── 20261214-120000-abc123/
            ├── meta.json      # 主题、时间、消息数、行为调整
            ├── brief.md       # 简要
            ├── overview.md    # 概况
            ├── detail.md      # 详细
            └── raw.json       # 原生数据（原始消息）

主线不直接检索归档，而是委派支线；支线使用 ``search_deep_memory`` 按
「简要 → 概况 → 详细 → 原生数据」逐级取用，再统一汇总回主线。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .logging_utils import get_logger, preview
from .storage import read_json, write_json, write_text_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARCHIVE_DIR = PROJECT_ROOT / "data" / "deep_memory"

LEVELS = ("brief", "overview", "detail", "raw")
LEVEL_LABELS = {
    "brief": "简要",
    "overview": "概况",
    "detail": "详细",
    "raw": "原生数据",
}
_LEVEL_FILES = {
    "brief": "brief.md",
    "overview": "overview.md",
    "detail": "detail.md",
}
_MAX_SEARCH_CHARS = 4000
_MAX_RAW_SEARCH_CHARS = 20000
_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

logger = get_logger("deep_memory")


def _normalize_raw(raw: Iterable[Any]) -> List[Dict[str, str]]:
    messages: List[Dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = str(item.get("content") or "").strip()
        if not role or not content:
            continue
        messages.append({
            "role": role,
            "content": content,
            "timestamp": str(item.get("timestamp") or ""),
            "id": str(item.get("id") or ""),
        })
    return messages


def truncate_text(text: str, limit: int) -> str:
    """按字符数截断，供工具返回使用。"""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


class DeepMemoryArchive:
    """管理深度记忆归档的存储与检索。"""

    def __init__(self, archive_dir: Optional[str] = None) -> None:
        self.archive_dir = Path(archive_dir) if archive_dir else DEFAULT_ARCHIVE_DIR
        self._migrate_legacy()

    # ------------------------- 路径与读取 -------------------------
    @staticmethod
    def _valid_id(record_id: str) -> bool:
        return bool(record_id) and bool(_ID_RE.match(record_id))

    @staticmethod
    def _date_folder(created_at: str, record_id: str) -> str:
        """从创建时间或记录 ID 推导日期目录。"""
        try:
            return datetime.fromisoformat(created_at).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            pass
        match = re.match(r"^(\d{4})(\d{2})(\d{2})", record_id)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        return datetime.now().strftime("%Y-%m-%d")

    def _record_dirs(self) -> List[Path]:
        if not self.archive_dir.exists():
            return []
        try:
            return [
                path.parent
                for path in self.archive_dir.glob("*/*/meta.json")
                if path.is_file()
            ]
        except OSError:
            return []

    def _find_record_dir(self, record_id: str) -> Optional[Path]:
        if not self._valid_id(record_id):
            return None
        try:
            for path in self.archive_dir.glob(f"*/{record_id}/meta.json"):
                if path.is_file():
                    return path.parent
        except OSError:
            pass
        return None

    def _read_record_dir(self, record_dir: Path) -> Optional[Dict[str, Any]]:
        meta = read_json(record_dir / "meta.json")
        if not isinstance(meta, dict):
            return None

        levels: Dict[str, Any] = {}
        for level, filename in _LEVEL_FILES.items():
            path = record_dir / filename
            text = ""
            if path.exists():
                try:
                    text = path.read_text(encoding="utf-8").strip()
                except OSError as e:
                    print(f"读取深度记忆文件失败：{path}：{e}")
            levels[level] = text

        raw = read_json(record_dir / "raw.json")
        levels["raw"] = raw if isinstance(raw, list) else []

        record = dict(meta)
        record["levels"] = levels
        record.setdefault("id", record_dir.name)
        record.setdefault("created_at", "")
        record.setdefault("topic", "")
        record.setdefault("message_count", len(levels["raw"]))
        record.setdefault("behavior_changes", [])
        return record

    def _iter_records(self) -> Iterable[Dict[str, Any]]:
        for record_dir in self._record_dirs():
            record = self._read_record_dir(record_dir)
            if record is not None:
                yield record

    # ------------------------- 写入 -------------------------
    def _write_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        record_id = str(record.get("id") or "").strip()
        if not self._valid_id(record_id):
            record_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"

        created_at = str(record.get("created_at") or datetime.now().isoformat())
        levels = record.get("levels") if isinstance(record.get("levels"), dict) else {}
        brief = str(levels.get("brief") or "").strip()
        overview = str(levels.get("overview") or "").strip()
        detail = str(levels.get("detail") or "").strip()
        raw = _normalize_raw(levels.get("raw") or [])

        behavior_changes = record.get("behavior_changes") or []
        if isinstance(behavior_changes, str):
            behavior_changes = [behavior_changes]
        behavior_changes = [
            str(item).strip()[:200]
            for item in behavior_changes
            if str(item).strip()
        ][:5]

        meta = {
            "version": "2.0",
            "id": record_id,
            "created_at": created_at,
            "source": str(record.get("source") or "compression"),
            "topic": str(record.get("topic") or "").strip()[:120],
            "message_count": len(raw),
            "message_ids": [
                message["id"] for message in raw if message.get("id")
            ],
            "behavior_changes": behavior_changes,
        }

        record_dir = (
            self.archive_dir
            / self._date_folder(created_at, record_id)
            / record_id
        )
        record_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(record_dir / "brief.md", brief + "\n")
        write_text_atomic(record_dir / "overview.md", overview + "\n")
        write_text_atomic(record_dir / "detail.md", detail + "\n")
        write_json(record_dir / "raw.json", raw, mode=0o600)
        write_json(record_dir / "meta.json", meta, mode=0o600)
        logger.info(
            "深度记忆归档写入：id=%s date=%s messages=%d",
            record_id,
            self._date_folder(created_at, record_id),
            len(raw),
        )

        return {
            **meta,
            "levels": {
                "brief": brief,
                "overview": overview,
                "detail": detail,
                "raw": raw,
            },
        }

    def add_record(
        self,
        brief: str,
        overview: str,
        detail: str,
        raw: Iterable[Any],
        *,
        topic: str = "",
        behavior_changes: Optional[Iterable[Any]] = None,
        source: str = "compression",
    ) -> Dict[str, Any]:
        """写入一条归档记录，返回完整记录。"""
        now = datetime.now()
        record_id = f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        return self._write_record({
            "id": record_id,
            "created_at": now.isoformat(),
            "source": source,
            "topic": topic,
            "behavior_changes": behavior_changes or [],
            "levels": {
                "brief": brief,
                "overview": overview,
                "detail": detail,
                "raw": list(raw),
            },
        })

    def _migrate_legacy(self) -> None:
        """把旧版根目录单文件归档迁移到「日期/记录/层级文件」结构。"""
        if not self.archive_dir.exists():
            return
        try:
            legacy_paths = sorted(self.archive_dir.glob("*.json"))
        except OSError:
            return
        for path in legacy_paths:
            if not path.is_file():
                continue
            record = read_json(path)
            if not isinstance(record, dict):
                continue
            if not isinstance(record.get("levels"), dict):
                continue
            try:
                self._write_record(record)
                legacy_dir = self.archive_dir / "_legacy"
                legacy_dir.mkdir(parents=True, exist_ok=True)
                target = legacy_dir / path.name
                counter = 1
                while target.exists():
                    target = legacy_dir / f"{path.stem}-{counter}{path.suffix}"
                    counter += 1
                path.replace(target)
                logger.info("旧版深度记忆已迁移：%s -> %s", path.name, target.name)
            except OSError as e:
                logger.exception("迁移深度记忆归档失败：%s", path)
                print(f"迁移深度记忆归档失败：{path}：{e}")

    # ------------------------- 查询 -------------------------
    def list_records(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """按时间倒序列出归档摘要。"""
        summaries = [self._summary(record) for record in self._iter_records()]
        summaries.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        if limit is not None and limit > 0:
            return summaries[:limit]
        return summaries

    def get_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        record_id = str(record_id or "").strip()
        if not self._valid_id(record_id):
            return None
        record_dir = self._find_record_dir(record_id)
        if record_dir is not None:
            return self._read_record_dir(record_dir)
        # 迁移失败或尚未迁移的旧单文件格式
        legacy = read_json(self.archive_dir / f"{record_id}.json")
        return legacy if isinstance(legacy, dict) else None

    @staticmethod
    def _levels(record: Dict[str, Any]) -> Dict[str, Any]:
        levels = record.get("levels")
        return levels if isinstance(levels, dict) else {}

    def _summary(self, record: Dict[str, Any]) -> Dict[str, Any]:
        levels = self._levels(record)
        return {
            "id": str(record.get("id") or ""),
            "created_at": str(record.get("created_at") or ""),
            "topic": str(record.get("topic") or ""),
            "brief": str(levels.get("brief") or ""),
            "message_count": int(record.get("message_count") or 0),
            "behavior_changes": list(record.get("behavior_changes") or []),
        }

    def render_level(self, record: Dict[str, Any], level: str) -> str:
        """按层级渲染一条记录。"""
        level = level if level in LEVELS else "overview"
        levels = self._levels(record)
        if level == "raw":
            messages = levels.get("raw") or []
            if not isinstance(messages, list):
                return ""
            role_labels = {"user": "用户", "ai": "朋友", "assistant": "朋友", "system": "系统"}
            lines: List[str] = []
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = role_labels.get(str(message.get("role") or ""), str(message.get("role") or ""))
                content = str(message.get("content") or "").strip()
                if not content:
                    continue
                timestamp = str(message.get("timestamp") or "")
                prefix = f"[{role}]"
                if timestamp:
                    prefix = f"[{role} · {timestamp}]"
                lines.append(f"{prefix} {content}")
            return "\n".join(lines)

        text = str(levels.get(level) or "").strip()
        if text:
            return text
        # 该层为空时依次退到更粗的层级
        order = ["detail", "overview", "brief"] if level == "detail" else ["brief", "overview", "detail"]
        for fallback in order:
            candidate = str(levels.get(fallback) or "").strip()
            if candidate:
                return candidate
        return ""

    def status(self) -> Dict[str, Any]:
        records = self.list_records()
        message_count = sum(int(item.get("message_count") or 0) for item in records)
        return {
            "records": len(records),
            "messages": message_count,
            "latest_at": records[0]["created_at"] if records else "",
        }

    # ------------------------- 检索 -------------------------
    @staticmethod
    def _terms(query: str) -> List[str]:
        lowered = str(query or "").lower().strip()
        if not lowered:
            return []
        terms = set(re.findall(r"[a-z0-9_]{2,}", lowered))
        for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]+", lowered):
            if len(run) <= 2:
                terms.add(run)
            else:
                terms.update(run[index:index + 2] for index in range(len(run) - 1))
        return sorted(terms)

    @staticmethod
    def _raw_text(record: Dict[str, Any]) -> str:
        levels = DeepMemoryArchive._levels(record)
        messages = levels.get("raw") or []
        if not isinstance(messages, list):
            return ""
        parts = [
            str(message.get("content") or "")
            for message in messages
            if isinstance(message, dict)
        ]
        return "\n".join(parts)[:_MAX_RAW_SEARCH_CHARS]

    def search(
        self,
        query: str,
        level: str = "overview",
        top_k: int = 3,
    ) -> List[Dict[str, Any]]:
        """在归档中检索，返回指定层级的内容。"""
        level = level if level in LEVELS else "overview"
        terms = self._terms(query)
        if not terms:
            return []
        logger.debug(
            "深度记忆检索 -> query=%s level=%s top_k=%s",
            preview(query, 160),
            level,
            top_k,
        )
        try:
            top_k = max(1, min(int(top_k), 10))
        except (TypeError, ValueError):
            top_k = 3

        exact = str(query or "").lower().strip()
        scored: List[tuple[float, Dict[str, Any]]] = []
        for record in self._iter_records():
            levels = self._levels(record)
            topic = str(record.get("topic") or "")
            brief = str(levels.get("brief") or "")
            overview = str(levels.get("overview") or "")
            detail = str(levels.get("detail") or "")
            raw_text = self._raw_text(record)

            fields = (
                (topic.lower(), 2.0),
                (brief.lower(), 2.0),
                (overview.lower(), 1.5),
                (detail.lower(), 1.0),
                (raw_text.lower(), 0.3),
            )
            score = 0.0
            for term in terms:
                for text, weight in fields:
                    if text:
                        score += text.count(term) * weight
            if exact:
                for text, weight in fields:
                    if exact in text:
                        score += 3.0 * weight
            if score <= 0:
                continue

            content = truncate_text(self.render_level(record, level), _MAX_SEARCH_CHARS)
            if not content:
                continue
            available_levels = [
                key
                for key in ("brief", "overview", "detail")
                if str(levels.get(key) or "").strip()
            ]
            if levels.get("raw"):
                available_levels.append("raw")
            scored.append((
                score,
                {
                    "id": str(record.get("id") or ""),
                    "created_at": str(record.get("created_at") or ""),
                    "topic": topic,
                    "level": level,
                    "level_label": LEVEL_LABELS[level],
                    "content": content,
                    "score": round(score, 3),
                    "message_count": int(record.get("message_count") or 0),
                    "available_levels": available_levels,
                },
            ))

        scored.sort(key=lambda item: (item[0], item[1].get("created_at", "")), reverse=True)
        results = [item for _, item in scored[:top_k]]
        logger.debug("深度记忆检索完成 <- %d 条", len(results))
        return results
