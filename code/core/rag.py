"""
Embedding / RAG 索引（知识库文档目录与向量检索）

- 文档来源：data/knowledge/ 下的 .md / .markdown / .txt 文件
- 使用独立配置的 OpenAI 兼容 /v1/embeddings 接口生成向量（不复用 LLM 地址）
- 索引保存在 data/rag_index.json，本地余弦相似度检索
- 文档目录保存在 data/knowledge_catalog.json：文档 ID 稳定，删除只写入
  ``deleted_at`` 逻辑标记，原文件保留，可恢复
"""

import hashlib
import json
import math
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .storage import write_json, write_text_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KNOWLEDGE_DIR = PROJECT_ROOT / "data" / "knowledge"
DEFAULT_INDEX_PATH = PROJECT_ROOT / "data" / "rag_index.json"
DEFAULT_CATALOG_PATH = PROJECT_ROOT / "data" / "knowledge_catalog.json"

MAX_CHUNK_CHARS = 700
CHUNK_OVERLAP = 80
MAX_CHUNKS = 2000
MAX_TITLE_CHARS = 120
PREVIEW_CHARS = 180
SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt"}

EmbedFn = Callable[[List[str]], List[List[float]]]


def _split_text(text: str, max_chars: int = MAX_CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> List[str]:
    """按段落切分，超长段落再按字符窗口切分"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: List[str] = []
    current = ""

    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            start = 0
            while start < len(paragraph):
                end = min(start + max_chars, len(paragraph))
                piece = paragraph[start:end].strip()
                if piece:
                    chunks.append(piece)
                if end >= len(paragraph):
                    break
                start = max(end - overlap, start + 1)
            continue

        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) > max_chars and current:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate

    if current:
        chunks.append(current)
    return chunks


def _normalize(vector: List[float]) -> List[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        return vector
    return [value / norm for value in vector]


def _now_iso() -> str:
    return datetime.now().isoformat()


def _normalize_source(source: str) -> str:
    """把目录内的相对路径规范化为 / 分隔，拒绝越界路径。"""
    raw = str(source or "").replace("\\", "/").strip()
    path = Path(raw)
    if not raw or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"非法的知识文件路径：{source!r}")
    return path.as_posix()


class RAGIndex:
    """本地知识库向量索引与文档目录。"""

    def __init__(
        self,
        knowledge_dir: Optional[str] = None,
        index_path: Optional[str] = None,
        catalog_path: Optional[str] = None,
    ) -> None:
        self.knowledge_dir = Path(knowledge_dir) if knowledge_dir else DEFAULT_KNOWLEDGE_DIR
        self.index_path = Path(index_path) if index_path else DEFAULT_INDEX_PATH
        if catalog_path:
            self.catalog_path = Path(catalog_path)
        else:
            # 默认与实际知识目录同级：data/knowledge -> data/knowledge_catalog.json
            self.catalog_path = self.knowledge_dir.parent / f"{self.knowledge_dir.name}_catalog.json"
        self.embed_fn: Optional[EmbedFn] = None
        self.embedding_model = ""
        self.base_url = ""
        self.enabled = False
        self.chunks: List[Dict[str, Any]] = []
        self.metadata: Dict[str, Any] = {}
        self.last_error = ""
        self._catalog: Dict[str, Dict[str, Any]] = {}
        self._catalog_error = ""
        self._lock = threading.RLock()
        self._load_catalog()
        self._load()

    # ------------------------- 配置与加载 -------------------------
    def configure(self, embed_fn: Optional[EmbedFn], embedding_model: str, base_url: str = "") -> None:
        """配置 Embedding 函数；模型或地址变化时使旧索引失效。

        ``base_url`` 是独立的 Embedding 服务地址，不是 LLM 后端地址。
        """
        changed = (
            embedding_model != self.embedding_model
            or base_url.rstrip("/") != self.base_url.rstrip("/")
        )
        self.embed_fn = embed_fn
        self.embedding_model = (embedding_model or "").strip()
        self.base_url = (base_url or "").rstrip("/")
        # 直接使用 RAGIndex 的调用方可以注入自己的 embed_fn（测试或自定义服务）；
        # 生产配置是否具备独立地址由 AIFriend / RAGSettingsStore 校验。
        self.enabled = bool(self.embed_fn and self.embedding_model)

        if changed:
            self.chunks = []
            self.metadata = {}
            self.last_error = self._catalog_error
        # 配置后尝试加载匹配当前模型/地址的已有索引
        self._load()

    def _load(self) -> None:
        if not self.index_path.exists():
            return
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            self.last_error = f"读取索引失败：{e}"
            return
        if not isinstance(data, dict):
            return

        metadata = data.get("metadata") or {}
        if metadata.get("embedding_model") != self.embedding_model:
            return
        if metadata.get("base_url", "") != self.base_url:
            return

        chunks = data.get("chunks")
        if not isinstance(chunks, list):
            return
        self.chunks = [c for c in chunks if isinstance(c, dict) and c.get("vector")]
        self.metadata = metadata

    def _save(self) -> None:
        data = {"metadata": self.metadata, "chunks": self.chunks}
        try:
            write_text_atomic(
                self.index_path,
                json.dumps(data, ensure_ascii=False),
            )
        except OSError as e:
            self.last_error = f"保存索引失败：{e}"

    # ------------------------- 文档目录 -------------------------
    def _load_catalog(self) -> None:
        self._catalog = {}
        self._catalog_error = ""
        if not self.catalog_path.exists():
            return
        try:
            raw = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            self._catalog_error = f"读取知识目录失败：{e}"
            self.last_error = self._catalog_error
            return
        raw_documents = raw.get("documents") if isinstance(raw, dict) else None
        if not isinstance(raw_documents, dict):
            self._catalog_error = "知识目录文件格式异常"
            self.last_error = self._catalog_error
            return

        for doc_id, item in raw_documents.items():
            if not isinstance(item, dict):
                continue
            try:
                source = _normalize_source(item.get("source", ""))
            except ValueError:
                continue
            doc_id = str(item.get("id") or doc_id or "").strip()
            if not doc_id:
                continue
            self._catalog[doc_id] = {
                "id": doc_id,
                "title": str(item.get("title") or Path(source).stem).strip(),
                "source": source,
                "created_at": str(item.get("created_at") or ""),
                "updated_at": str(item.get("updated_at") or ""),
                "deleted_at": str(item.get("deleted_at") or ""),
            }

    def _ensure_catalog(self) -> None:
        if self._catalog_error:
            raise RuntimeError(self._catalog_error)
        self._reconcile_catalog()

    def _reconcile_catalog(self) -> None:
        """把磁盘上新增的 .md/.txt 文件登记到目录，不改变已有 ID/删除标记。"""
        if self._catalog_error:
            return
        known_sources = {record["source"] for record in self._catalog.values()}
        changed = False
        for path in self._raw_documents():
            try:
                source = _normalize_source(path.relative_to(self.knowledge_dir).as_posix())
            except (OSError, ValueError):
                continue
            if source in known_sources:
                continue
            try:
                stat = path.stat()
                timestamp = datetime.fromtimestamp(stat.st_mtime).isoformat()
            except OSError:
                timestamp = _now_iso()
            doc_id = self._make_doc_id(source)
            self._catalog[doc_id] = {
                "id": doc_id,
                "title": path.stem or source,
                "source": source,
                "created_at": timestamp,
                "updated_at": timestamp,
                "deleted_at": "",
            }
            known_sources.add(source)
            changed = True
        if changed:
            self._save_catalog()

    def _make_doc_id(self, source: str) -> str:
        base = "kb-" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:12]
        doc_id = base
        suffix = 2
        while doc_id in self._catalog and self._catalog[doc_id].get("source") != source:
            doc_id = f"{base}-{suffix}"
            suffix += 1
        return doc_id

    def _save_catalog(self) -> None:
        if self._catalog_error:
            raise RuntimeError(self._catalog_error)
        write_json(
            self.catalog_path,
            {"version": 1, "documents": self._catalog},
        )

    def _record_path(self, record: Dict[str, Any]) -> Optional[Path]:
        try:
            source = _normalize_source(record.get("source", ""))
        except ValueError:
            return None
        base = self.knowledge_dir.resolve()
        candidate = (self.knowledge_dir / source).resolve()
        if candidate != base and base not in candidate.parents:
            return None
        return candidate

    def _summary(self, record: Dict[str, Any], content: str) -> Dict[str, Any]:
        preview = re.sub(r"\s+", " ", content).strip()[:PREVIEW_CHARS]
        return {
            "id": record["id"],
            "title": record.get("title") or record.get("source") or record["id"],
            "source": record.get("source", ""),
            "created_at": record.get("created_at", ""),
            "updated_at": record.get("updated_at", ""),
            "deleted_at": record.get("deleted_at", ""),
            "deleted": bool(record.get("deleted_at")),
            "char_count": len(content),
            "chunk_count": len(_split_text(content)),
            "preview": preview,
        }

    def _document_payload(self, record: Dict[str, Any], content: str) -> Dict[str, Any]:
        payload = self._summary(record, content)
        payload["content"] = content
        return payload

    # ------------------------- 文档与状态 -------------------------
    def _raw_documents(self) -> List[Path]:
        if not self.knowledge_dir.exists():
            return []
        try:
            files = [
                path for path in self.knowledge_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
            ]
        except OSError:
            return []
        return sorted(files, key=lambda path: path.relative_to(self.knowledge_dir).as_posix())

    def documents(self, include_deleted: bool = False) -> List[Path]:
        """返回知识文档路径；默认只包含未逻辑删除且正文文件存在的文档。"""
        with self._lock:
            self._ensure_catalog()
            paths: List[Path] = []
            for record in self._catalog.values():
                if not include_deleted and record.get("deleted_at"):
                    continue
                path = self._record_path(record)
                if path is not None and path.is_file():
                    paths.append(path)
            return sorted(paths, key=lambda path: path.as_posix())

    def _file_signature(self) -> Dict[str, Dict[str, Any]]:
        by_source = {
            record["source"]: record
            for record in self._catalog.values()
            if not record.get("deleted_at")
        }
        signature: Dict[str, Dict[str, Any]] = {}
        for path in self.documents():
            source = path.relative_to(self.knowledge_dir).as_posix()
            try:
                content = path.read_bytes()
            except OSError:
                continue
            record = by_source.get(source, {})
            signature[source] = {
                "sha1": hashlib.sha1(content).hexdigest(),
                "size": len(content),
                "title": record.get("title", path.stem),
            }
        return signature

    def _is_stale(self) -> bool:
        if self.metadata.get("embedding_model") != self.embedding_model:
            return True
        if self.metadata.get("base_url", "") != self.base_url:
            return True
        return self.metadata.get("files") != self._file_signature()

    def _deleted_count(self) -> int:
        count = 0
        for record in self._catalog.values():
            if not record.get("deleted_at"):
                continue
            path = self._record_path(record)
            if path is not None and path.is_file():
                count += 1
        return count

    def status(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._ensure_catalog()
            except (OSError, RuntimeError) as e:
                self.last_error = str(e)
            active_documents = len(self.documents()) if not self._catalog_error else 0
            deleted_documents = self._deleted_count() if not self._catalog_error else 0
            return {
                "enabled": self.enabled,
                "embedding_model": self.embedding_model,
                "embedding_base_url": self.base_url,
                "documents": active_documents,
                "deleted_documents": deleted_documents,
                "chunks": len(self.chunks),
                "has_index": bool(self.chunks),
                "updated_at": self.metadata.get("updated_at", ""),
                "last_error": self.last_error,
            }

    # ------------------------- 建索引 -------------------------
    def rebuild(self) -> Dict[str, Any]:
        """重新读取活跃文档并生成向量；失败时保留旧索引。"""
        with self._lock:
            if not self.enabled or self.embed_fn is None:
                self.last_error = "未启用 Embedding 或未配置独立的 Embedding 接口/模型"
                return self.status()
            try:
                self._ensure_catalog()
            except (OSError, RuntimeError) as e:
                self.last_error = f"读取知识目录失败：{e}"
                return self.status()

            files = self.documents()
            if not files:
                self.chunks = []
                self.metadata = {
                    "embedding_model": self.embedding_model,
                    "base_url": self.base_url,
                    "files": {},
                    "updated_at": _now_iso(),
                }
                self.last_error = ""
                self._save()
                return self.status()

            by_source = {record["source"]: record for record in self._catalog.values()}
            texts: List[str] = []
            chunk_meta: List[Dict[str, Any]] = []
            read_errors: List[str] = []

            for path in files:
                source = path.relative_to(self.knowledge_dir).as_posix()
                record = by_source.get(source, {})
                try:
                    content = path.read_text(encoding="utf-8", errors="ignore")
                except OSError as e:
                    read_errors.append(f"读取 {path.name} 失败：{e}")
                    continue
                for index, piece in enumerate(_split_text(content)):
                    texts.append(piece)
                    chunk_meta.append({
                        "doc_id": record.get("id", ""),
                        "title": record.get("title", path.stem),
                        "source": source,
                        "index": index,
                        "text": piece,
                    })
                    if len(texts) >= MAX_CHUNKS:
                        break
                if len(texts) >= MAX_CHUNKS:
                    break

            if not texts:
                self.chunks = []
                self.metadata = {
                    "embedding_model": self.embedding_model,
                    "base_url": self.base_url,
                    "files": self._file_signature(),
                    "updated_at": _now_iso(),
                }
                self.last_error = "；".join(read_errors) or "没有可索引的文本"
                self._save()
                return self.status()

            try:
                vectors: List[List[float]] = []
                batch_size = 16
                for start in range(0, len(texts), batch_size):
                    batch = texts[start:start + batch_size]
                    vectors.extend(self.embed_fn(batch))
                if len(vectors) != len(texts):
                    raise RuntimeError("Embedding 返回数量与文本数量不一致")
            except Exception as e:
                self.last_error = f"生成 Embedding 失败：{e}"
                return self.status()

            new_chunks: List[Dict[str, Any]] = []
            for meta, vector in zip(chunk_meta, vectors):
                new_chunks.append({
                    **meta,
                    "vector": _normalize([float(v) for v in vector]),
                })

            self.chunks = new_chunks
            self.metadata = {
                "embedding_model": self.embedding_model,
                "base_url": self.base_url,
                "files": self._file_signature(),
                "updated_at": _now_iso(),
            }
            self.last_error = "；".join(read_errors)
            self._save()
            return self.status()

    # ------------------------- 文档 CRUD -------------------------
    def _find_record(self, doc_id: str) -> Dict[str, Any]:
        doc_id = str(doc_id or "").strip()
        if not doc_id:
            raise ValueError("文档 ID 不能为空")
        record = self._catalog.get(doc_id)
        if record is None:
            raise KeyError(f"未找到知识文档：{doc_id}")
        return record

    def _allocate_source(self, title: str) -> str:
        safe_title = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", title).strip("-")
        if not safe_title:
            safe_title = f"note-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        base = safe_title[:60].strip("-") or "note"
        sources = {record["source"].casefold() for record in self._catalog.values()}
        index = 1
        while True:
            name = f"{base}.md" if index == 1 else f"{base}-{index}.md"
            if name.casefold() not in sources and not (self.knowledge_dir / name).exists():
                return name
            index += 1

    def _mutation_result(
        self,
        record: Dict[str, Any],
        content: str,
        *,
        already_deleted: bool = False,
    ) -> Dict[str, Any]:
        if self.enabled and self.embed_fn is not None:
            status = self.rebuild()
        else:
            self.last_error = self._catalog_error
            status = self.status()
        status["document"] = self._summary(record, content)
        if already_deleted:
            status["already_deleted"] = True
        return status

    def add_document(self, title: str, content: str) -> Dict[str, Any]:
        """保存一篇新的知识文档；启用向量索引时立即重建索引。"""
        with self._lock:
            self._ensure_catalog()
            content = (content or "").strip()
            if not content:
                raise ValueError("知识内容不能为空")
            title = (title or "").strip()
            if len(title) > MAX_TITLE_CHARS:
                raise ValueError(f"知识标题最长 {MAX_TITLE_CHARS} 个字符")

            source = self._allocate_source(title)
            doc_id = self._make_doc_id(source)
            now = _now_iso()
            record = {
                "id": doc_id,
                "title": title or Path(source).stem,
                "source": source,
                "created_at": now,
                "updated_at": now,
                "deleted_at": "",
            }
            self.knowledge_dir.mkdir(parents=True, exist_ok=True)
            path = self.knowledge_dir / source
            write_text_atomic(path, content)
            self._catalog[doc_id] = record
            try:
                self._save_catalog()
            except OSError:
                self._catalog.pop(doc_id, None)
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            return self._mutation_result(record, content)

    def update_document(
        self,
        doc_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
    ) -> Dict[str, Any]:
        """修改标题和/或完整正文；ID、文件名保持不变，逻辑删除的文档需先恢复。"""
        with self._lock:
            self._ensure_catalog()
            record = self._find_record(doc_id)
            if record.get("deleted_at"):
                raise ValueError("该知识文档已逻辑删除，请先恢复后再修改")
            if title is None and content is None:
                raise ValueError("至少需要提供 title 或 content")

            new_title = record.get("title", "")
            new_content: Optional[str] = None
            if title is not None:
                new_title = str(title).strip()
                if not new_title:
                    raise ValueError("知识标题不能为空")
                if len(new_title) > MAX_TITLE_CHARS:
                    raise ValueError(f"知识标题最长 {MAX_TITLE_CHARS} 个字符")
            if content is not None:
                new_content = str(content).strip()
                if not new_content:
                    raise ValueError("知识内容不能为空")

            path = self._record_path(record)
            if path is None or not path.is_file():
                raise FileNotFoundError(f"知识正文文件不存在：{record.get('source', '')}")
            if new_content is not None:
                write_text_atomic(path, new_content)

            previous_title = record.get("title", "")
            previous_updated_at = record.get("updated_at", "")
            record["title"] = new_title
            record["updated_at"] = _now_iso()
            try:
                self._save_catalog()
            except OSError:
                record["title"] = previous_title
                record["updated_at"] = previous_updated_at
                raise

            stored_content = (
                new_content
                if new_content is not None
                else path.read_text(encoding="utf-8", errors="ignore")
            )
            return self._mutation_result(record, stored_content)

    def delete_document(self, doc_id: str) -> Dict[str, Any]:
        """逻辑删除：只写 deleted_at，不删除原文件，之后可恢复。"""
        with self._lock:
            self._ensure_catalog()
            record = self._find_record(doc_id)
            path = self._record_path(record)
            content = ""
            if path is not None and path.is_file():
                content = path.read_text(encoding="utf-8", errors="ignore")
            if record.get("deleted_at"):
                return self._mutation_result(
                    record,
                    content,
                    already_deleted=True,
                )

            now = _now_iso()
            record["deleted_at"] = now
            record["updated_at"] = now
            self._save_catalog()
            return self._mutation_result(record, content)

    def restore_document(self, doc_id: str) -> Dict[str, Any]:
        """恢复一篇被逻辑删除的知识文档。"""
        with self._lock:
            self._ensure_catalog()
            record = self._find_record(doc_id)
            path = self._record_path(record)
            if path is None or not path.is_file():
                raise FileNotFoundError(f"知识正文文件不存在，无法恢复：{record.get('source', '')}")
            if not record.get("deleted_at"):
                content = path.read_text(encoding="utf-8", errors="ignore")
                return self._mutation_result(record, content)

            record["deleted_at"] = ""
            record["updated_at"] = _now_iso()
            self._save_catalog()
            content = path.read_text(encoding="utf-8", errors="ignore")
            return self._mutation_result(record, content)

    def get_document(self, doc_id: str, include_deleted: bool = False) -> Dict[str, Any]:
        with self._lock:
            self._ensure_catalog()
            record = self._find_record(doc_id)
            if record.get("deleted_at") and not include_deleted:
                raise KeyError(f"知识文档已逻辑删除：{doc_id}")
            path = self._record_path(record)
            if path is None or not path.is_file():
                raise FileNotFoundError(f"知识正文文件不存在：{record.get('source', '')}")
            content = path.read_text(encoding="utf-8", errors="ignore")
            return self._document_payload(record, content)

    def list_documents(
        self,
        query: str = "",
        include_deleted: bool = False,
    ) -> List[Dict[str, Any]]:
        """列出文档摘要；query 按标题、文件名和正文做不区分大小写的关键词过滤。"""
        with self._lock:
            self._ensure_catalog()
            keyword = str(query or "").strip().casefold()
            documents: List[Dict[str, Any]] = []
            for record in self._catalog.values():
                if not include_deleted and record.get("deleted_at"):
                    continue
                path = self._record_path(record)
                if path is None or not path.is_file():
                    continue
                try:
                    content = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if keyword:
                    haystack = "\n".join([
                        record.get("title", ""),
                        record.get("source", ""),
                        content,
                    ]).casefold()
                    if keyword not in haystack:
                        continue
                documents.append(self._summary(record, content))
            documents.sort(
                key=lambda item: (item.get("updated_at", ""), item.get("title", "")),
                reverse=True,
            )
            return documents

    # ------------------------- 检索 -------------------------
    def _ensure_ready(self) -> bool:
        if not self.enabled or self.embed_fn is None:
            return False
        if self._is_stale():
            self.rebuild()
            if self._is_stale():
                return False
        return True

    def search(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []

        with self._lock:
            try:
                self._ensure_catalog()
            except (OSError, RuntimeError) as e:
                self.last_error = str(e)
                return []
            if not self._ensure_ready():
                return []
            if not self.chunks or self.embed_fn is None:
                return []

            active_by_id = {
                record["id"]: record
                for record in self._catalog.values()
                if not record.get("deleted_at")
            }
            active_by_source = {
                record["source"]: record
                for record in self._catalog.values()
                if not record.get("deleted_at")
            }
            try:
                query_vector = self.embed_fn([query])[0]
            except Exception as e:
                self.last_error = f"查询 Embedding 失败：{e}"
                return []

        query_vector = _normalize([float(v) for v in query_vector])
        scored: List[Dict[str, Any]] = []
        for chunk in self.chunks:
            source = str(chunk.get("source", ""))
            doc_id = str(chunk.get("doc_id") or "")
            record = active_by_id.get(doc_id) if doc_id else active_by_source.get(source)
            if record is None:
                # 旧索引没有 doc_id 时按来源兼容；已逻辑删除的文档在这里被排除。
                record = active_by_source.get(source)
            if record is None:
                continue
            vector = chunk.get("vector") or []
            if len(vector) != len(query_vector):
                continue
            score = sum(a * b for a, b in zip(query_vector, vector))
            if score <= 0:
                continue
            scored.append({
                "id": record["id"],
                "title": record.get("title") or record.get("source") or record["id"],
                "source": record.get("source", source),
                "text": chunk.get("text", ""),
                "score": round(score, 4),
            })

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:max(1, min(top_k, 10))]

    def clear(self) -> None:
        """删除向量索引并清空内存索引；不会删除知识文档或逻辑删除标记。"""
        with self._lock:
            self.chunks = []
            self.metadata = {}
            self.last_error = self._catalog_error
            try:
                self.index_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                self.last_error = f"删除索引失败：{e}"
