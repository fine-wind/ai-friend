"""
Embedding / RAG 索引

- 文档来源：data/knowledge/ 下的 .md / .txt 文件
- 使用当前 LLM 后端的 OpenAI 兼容 /v1/embeddings 生成向量
- 索引保存在 data/rag_index.json，本地余弦相似度检索
"""

import hashlib
import json
import math
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KNOWLEDGE_DIR = PROJECT_ROOT / "data" / "knowledge"
DEFAULT_INDEX_PATH = PROJECT_ROOT / "data" / "rag_index.json"

MAX_CHUNK_CHARS = 700
CHUNK_OVERLAP = 80
MAX_CHUNKS = 2000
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


class RAGIndex:
    """本地知识库向量索引"""

    def __init__(
        self,
        knowledge_dir: Optional[str] = None,
        index_path: Optional[str] = None,
    ) -> None:
        self.knowledge_dir = Path(knowledge_dir) if knowledge_dir else DEFAULT_KNOWLEDGE_DIR
        self.index_path = Path(index_path) if index_path else DEFAULT_INDEX_PATH
        self.embed_fn: Optional[EmbedFn] = None
        self.embedding_model = ""
        self.base_url = ""
        self.enabled = False
        self.chunks: List[Dict[str, Any]] = []
        self.metadata: Dict[str, Any] = {}
        self.last_error = ""
        self._lock = threading.RLock()
        self._load()

    # ------------------------- 配置与加载 -------------------------
    def configure(self, embed_fn: Optional[EmbedFn], embedding_model: str, base_url: str = "") -> None:
        """配置 Embedding 函数；模型或地址变化时使旧索引失效"""
        changed = (
            embedding_model != self.embedding_model
            or base_url.rstrip("/") != self.base_url.rstrip("/")
        )
        self.embed_fn = embed_fn
        self.embedding_model = (embedding_model or "").strip()
        self.base_url = (base_url or "").rstrip("/")
        self.enabled = bool(self.embed_fn and self.embedding_model)

        if changed:
            self.chunks = []
            self.metadata = {}
            self.last_error = ""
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
        if self.base_url and metadata.get("base_url") not in ("", self.base_url):
            return

        chunks = data.get("chunks")
        if not isinstance(chunks, list):
            return
        self.chunks = [c for c in chunks if isinstance(c, dict) and c.get("vector")]
        self.metadata = metadata

    def _save(self) -> None:
        data = {"metadata": self.metadata, "chunks": self.chunks}
        try:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.index_path.with_name(self.index_path.name + ".tmp")
            tmp_path.write_text(
                json.dumps(data, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp_path.replace(self.index_path)
        except OSError as e:
            self.last_error = f"保存索引失败：{e}"

    # ------------------------- 文档与状态 -------------------------
    def documents(self) -> List[Path]:
        if not self.knowledge_dir.exists():
            return []
        files = [
            path for path in self.knowledge_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
        ]
        return sorted(files)

    def _file_signature(self) -> Dict[str, Dict[str, Any]]:
        signature: Dict[str, Dict[str, Any]] = {}
        for path in self.documents():
            try:
                stat = path.stat()
                signature[str(path.relative_to(self.knowledge_dir))] = {
                    "mtime": int(stat.st_mtime),
                    "size": stat.st_size,
                }
            except OSError:
                continue
        return signature

    def _is_stale(self) -> bool:
        if not self.chunks:
            return True
        if self.metadata.get("embedding_model") != self.embedding_model:
            return True
        if self.base_url and self.metadata.get("base_url") not in ("", self.base_url):
            return True
        return self.metadata.get("files") != self._file_signature()

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "embedding_model": self.embedding_model,
            "documents": len(self.documents()),
            "chunks": len(self.chunks),
            "has_index": bool(self.chunks),
            "updated_at": self.metadata.get("updated_at", ""),
            "last_error": self.last_error,
        }

    # ------------------------- 建索引 -------------------------
    def rebuild(self) -> Dict[str, Any]:
        """重新读取文档并生成向量；失败时保留旧索引"""
        with self._lock:
            if not self.enabled or self.embed_fn is None:
                self.last_error = "未启用 Embedding 或未配置 Embedding 模型"
                return self.status()

            files = self.documents()
            if not files:
                self.chunks = []
                self.metadata = {
                    "embedding_model": self.embedding_model,
                    "base_url": self.base_url,
                    "files": {},
                    "updated_at": datetime.now().isoformat(),
                }
                self.last_error = ""
                self._save()
                return self.status()

            texts: List[str] = []
            chunk_meta: List[Dict[str, Any]] = []

            for path in files:
                try:
                    content = path.read_text(encoding="utf-8", errors="ignore")
                except OSError as e:
                    self.last_error = f"读取 {path.name} 失败：{e}"
                    continue
                source = str(path.relative_to(self.knowledge_dir))
                for index, piece in enumerate(_split_text(content)):
                    texts.append(piece)
                    chunk_meta.append({"source": source, "index": index, "text": piece})
                    if len(texts) >= MAX_CHUNKS:
                        break
                if len(texts) >= MAX_CHUNKS:
                    break

            if not texts:
                self.last_error = "没有可索引的文本"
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
                "updated_at": datetime.now().isoformat(),
            }
            self.last_error = ""
            self._save()
            return self.status()

    def add_document(self, title: str, content: str) -> Dict[str, Any]:
        """保存一篇知识文档并重建索引"""
        content = (content or "").strip()
        if not content:
            raise ValueError("知识内容不能为空")

        safe_title = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (title or "").strip()).strip("-")
        if not safe_title:
            safe_title = f"note-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        path = self.knowledge_dir / f"{safe_title[:60]}.md"
        path.write_text(content, encoding="utf-8")

        if not self.enabled or self.embed_fn is None:
            # 尚未配置 Embedding：先保存文件，等启用后再建立索引
            self.last_error = ""
            return self.status()
        return self.rebuild()

    # ------------------------- 检索 -------------------------
    def _ensure_ready(self) -> None:
        if not self.enabled or self.embed_fn is None:
            return
        if self._is_stale():
            self.rebuild()

    def search(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []

        with self._lock:
            self._ensure_ready()
            if not self.chunks or self.embed_fn is None:
                return []
            try:
                query_vector = self.embed_fn([query])[0]
            except Exception as e:
                self.last_error = f"查询 Embedding 失败：{e}"
                return []

        query_vector = _normalize([float(v) for v in query_vector])
        scored: List[Dict[str, Any]] = []
        for chunk in self.chunks:
            vector = chunk.get("vector") or []
            if len(vector) != len(query_vector):
                continue
            score = sum(a * b for a, b in zip(query_vector, vector))
            if score <= 0:
                continue
            scored.append({
                "source": chunk.get("source", ""),
                "text": chunk.get("text", ""),
                "score": round(score, 4),
            })

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:max(1, min(top_k, 10))]

    def clear(self) -> None:
        """删除索引文件并清空索引"""
        self.chunks = []
        self.metadata = {}
        self.last_error = ""
        try:
            self.index_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            self.last_error = f"删除索引失败：{e}"
