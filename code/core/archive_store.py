"""历史会话（归档）存储接口。

底层数据现在全部保存在 SQLite 的 ``sessions`` / ``messages`` 表里（见
``conversation_store.py``）。这个模块保留原来的调用接口，并负责：

- ``list_sessions()``：按归档时间从新到旧返回未删除的归档会话摘要；
- ``list_deleted_sessions()``：已逻辑删除的会话（设置页「已删除会话」页面使用）；
- ``read()`` / ``read_transcript()``：读取完整消息或给模型阅读的简洁转录；
- ``delete_session()``：逻辑删除（写 ``deleted_at``，消息仍保留）；
- ``purge_session()``：用户手动彻底删除（从 SQLite 中删除会话和消息）。

当前唯一的主会话与历史会话的存储使用同一个 ``ConversationStore``；每个会话都
带 ``level``（会话层级）：主会话恒为 1，历史会话 2、3、4……越大越旧；/new、
压缩、修改会话等动作会让全部历史会话层级 +1。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .conversation_store import (
    BACKGROUND_EVENT_KINDS,
    ConversationStore,
    _AUTO_PROMPT_PREFIXES,
    _TITLE_MAX_CHARS,
    _PREVIEW_MAX_CHARS,
    collapse_whitespace,
    extract_title,
    normalize_archived_message,
    shorten_text,
    strip_leaked_message_id,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARCHIVE_DIR = PROJECT_ROOT / "data" / "archive"

TRANSCRIPT_DEFAULT_LIMIT = 30
TRANSCRIPT_MAX_LIMIT = 100
TRANSCRIPT_MAX_CONTENT_CHARS = 6000


class ArchiveStore:
    """SQLite 里的会话读取 / 逻辑删除 / 彻底删除接口。"""

    # 兼容旧调用：web_interface / 测试会通过 ArchiveStore._extract_title 取标题。
    _extract_title = staticmethod(extract_title)

    def __init__(
        self,
        directory: Optional[str] = None,
        conversation_store: Optional[ConversationStore] = None,
        db_path: Optional[str] = None,
    ) -> None:
        self.directory = Path(directory) if directory else DEFAULT_ARCHIVE_DIR
        if conversation_store is not None:
            self.store = conversation_store
        else:
            if db_path is None:
                db_path = str(self.directory.resolve().parent / "friend.db")
            legacy_dir = str(self.directory.resolve().parent)
            self.store = ConversationStore(str(db_path), legacy_dir=legacy_dir)
    # ------------------------- 列表 -------------------------
    def list_sessions(
        self,
        limit: Optional[int] = None,
        *,
        include_deleted: bool = False,
        level: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """未删除的归档会话摘要，按归档时间从新到旧。"""
        self.store.import_pending_legacy()
        summaries = self.store.list_sessions(
            kind="archive", deleted=None, level=level
        )
        if include_deleted:
            summaries = self.store.list_sessions(kind="archive", deleted=None)
            summaries += self.store.list_sessions(kind="archive", deleted=True)
            summaries.sort(key=lambda item: str(item.get("archived_at") or ""), reverse=True)
        if limit is not None and limit > 0:
            summaries = summaries[: int(limit)]
        return summaries

    def list_deleted_sessions(self) -> List[Dict[str, Any]]:
        """所有已逻辑删除的会话（包括历史归档与旧主会话）。"""
        self.store.import_pending_legacy()
        return self.store.list_deleted_sessions()

    def list_all_sessions(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """未删除的全部会话（live 与 archive 统一返回）。"""
        self.store.import_pending_legacy()
        return self.store.list_sessions(deleted=None, limit=limit)

    # ------------------------- 读取 -------------------------
    @staticmethod
    def _normalize_messages(raw_messages: Any) -> List[Dict[str, Any]]:
        if not isinstance(raw_messages, list):
            return []
        result: List[Dict[str, Any]] = []
        for index, item in enumerate(raw_messages):
            entry = normalize_archived_message(item, index)
            if entry is not None:
                result.append(entry)
        return result

    def _validate_id(self, session_id: str) -> str:
        text = str(session_id or "").strip()
        if not text:
            raise ValueError("历史会话 id 不能为空")
        if "/" in text or "\\" in text or not ConversationStore.valid_session_id(text):
            raise ValueError(f"无效的历史会话 id：{session_id}")
        return text

    def _resolve_row(
        self,
        session_id: str,
        *,
        include_deleted: bool = False,
        allow_live: bool = False,
    ) -> Dict[str, Any]:
        self.store.import_pending_legacy()
        sid = self._validate_id(session_id)
        row = self.store.get_session_row(sid, include_deleted=include_deleted)
        if row is None:
            available = "、".join(
                str(item.get("id")) for item in self.list_sessions()
            ) or "无"
            raise ValueError(
                f"找不到历史会话「{session_id}」；可用的会话 id：{available}"
            )
        if (
            not include_deleted
            and row.get("kind") != "archive"
            and not allow_live
        ):
            raise ValueError(f"找不到历史会话「{session_id}」")
        return row

    def _read_record(
        self,
        session_id: str,
        *,
        include_deleted: bool = False,
        allow_live: bool = False,
    ) -> Dict[str, Any]:
        row = self._resolve_row(
            session_id,
            include_deleted=include_deleted,
            allow_live=allow_live,
        )
        summary = self.store.summarize_session(
            row["id"], include_deleted=True
        ) or {}
        raw_messages = self.store.load_messages(row["id"])
        messages = self._normalize_messages(raw_messages)
        visible = [
            entry
            for entry in messages
            if not entry.get("hidden") and entry.get("kind") != "auto_trigger"
        ]
        return {
            "id": row["id"],
            "title": summary.get("title") or extract_title(messages),
            "archived_at": str(row.get("archived_at") or ""),
            "started_at": str(row.get("started_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
            "deleted_at": str(row.get("deleted_at") or ""),
            "kind": str(row.get("kind") or ""),
            "archived": row.get("kind") == "archive",
            "level": int(row.get("level") or 1),
            "preview": summary.get("preview") or "",
            "message_count": len(visible),
            "total_messages": len(messages),
            "messages": messages,
        }

    def read(
        self,
        session_id: str,
        include_hidden: bool = True,
        *,
        include_deleted: bool = False,
        allow_live: bool = False,
    ) -> Dict[str, Any]:
        """读取一次会话的完整消息；已逻辑删除的会话默认不可读。"""
        record = self._read_record(
            session_id,
            include_deleted=include_deleted,
            allow_live=allow_live,
        )
        if not include_hidden:
            record["messages"] = [
                entry for entry in record["messages"] if not entry.get("hidden")
            ]
        return record

    def delete_session(self, session_id: str) -> Dict[str, Any]:
        """逻辑删除一个会话（写 deleted_at，消息保留，可由用户彻底删除）。"""
        sid = self._validate_id(session_id)
        summary = self.store.soft_delete_session(sid)
        return summary

    def purge_session(self, session_id: str) -> Dict[str, Any]:
        """彻底删除一个已经逻辑删除的会话。"""
        sid = self._validate_id(session_id)
        return self.store.hard_delete_session(sid)

    # ------------------------- 给模型的简洁转录 -------------------------
    @staticmethod
    def _transcript_entries(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            kind = str(message.get("kind") or "")
            hidden = bool(message.get("hidden"))
            if kind == "auto_trigger":
                continue
            # 给模型的是用户可见的对话：后台事件里只有用户能看到的定时任务结果 /
            # 日历提醒保留；分支结果已经体现在对应回复和工具步骤里，不再重复注入。
            if hidden and kind not in ("calendar_reminder", "scheduled_task"):
                continue
            content = str(message.get("content") or "").strip()
            if not content:
                continue
            role = str(message.get("role") or "").strip()
            if role == "assistant":
                role = "ai"
            if role not in ("user", "ai", "system"):
                role = "user" if role == "tool" else (role or "user")
            entries.append({
                "index": len(entries) + 1,
                "role": role,
                "content": content,
                "timestamp": str(message.get("timestamp") or ""),
                **({"kind": kind} if kind else {}),
            })
        return entries

    def read_transcript(
        self,
        session_id: str,
        offset: int = 0,
        limit: int = TRANSCRIPT_DEFAULT_LIMIT,
    ) -> Dict[str, Any]:
        """读取会话的简洁转录（不含思考 / 工具过程），支持分页。"""
        try:
            record = self._read_record(session_id, allow_live=True)
        except ValueError:
            raise
        all_entries = self._transcript_entries(record["messages"])
        total = len(all_entries)
        start = max(0, int(offset))
        page_size = max(1, min(int(limit), TRANSCRIPT_MAX_LIMIT))
        end = min(total, start + page_size)
        page: List[Dict[str, Any]] = []
        for entry in all_entries[start:end]:
            item = dict(entry)
            content = str(item.get("content") or "")
            if len(content) > TRANSCRIPT_MAX_CONTENT_CHARS:
                item["content"] = (
                    content[:TRANSCRIPT_MAX_CONTENT_CHARS].rstrip() + "…（已截断）"
                )
                item["truncated"] = True
            page.append(item)
        note = "这是只读的会话记录（不包含思考与工具过程）。"
        if end < total:
            note += (
                f"需要后续消息时把 offset 设为 {end} 再调用 read_history_session。"
            )
        return {
            "ok": True,
            "session": {
                "id": record["id"],
                "title": record["title"],
                "archived_at": record["archived_at"],
                "message_count": record["message_count"],
                "deleted": bool(record.get("deleted_at")),
                "archived": bool(record.get("archived")),
                "level": int(record.get("level") or 1),
            },
            "total": total,
            "offset": start,
            "limit": page_size,
            "returned": len(page),
            "has_more": end < total,
            "messages": page,
            "note": note,
        }

    # ------------------------- 搜索 -------------------------
    def search_sessions(
        self,
        query: str,
        *,
        limit: int = 20,
        terms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """按消息正文搜索全部未删除会话（live + archive）。"""
        from .tools import split_search_terms

        search_terms = terms if terms is not None else split_search_terms(query)
        if not search_terms:
            return {"total": 0, "total_matches": 0, "sessions": []}
        return self.store.search_sessions(search_terms, limit=limit)

    def search_messages(
        self,
        query: str,
        *,
        limit: int = 10,
        offset: int = 0,
        terms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        from .tools import split_search_terms

        search_terms = terms if terms is not None else split_search_terms(query)
        if not search_terms:
            return {
                "ok": True,
                "terms": [],
                "total": 0,
                "returned": 0,
                "offset": 0,
                "has_more": False,
                "matches": [],
            }
        return self.store.search_messages(
            search_terms, limit=limit, offset=offset
        )
