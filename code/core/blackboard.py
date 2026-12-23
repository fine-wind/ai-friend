"""小黑板：用户和模型共享的临时信息板。

- 内容保存在纯文本 ``data/blackboard.txt``，文件里只有黑板原文，不包 JSON。
- 最后更新时间和写入者保存在同样纯文本的 ``data/blackboard.meta.txt``。
- 每次编辑（覆盖、追加、清空）前，先把旧内容备份到
  ``data/blackboard-backups/blackboard-<时间>.txt``；备份失败时不写入。
- 首次启动时，如果只有旧版 ``data/blackboard.json``，会自动导入其 ``content``
  到 txt，并把旧文件改名为 ``data/blackboard.json.migrated`` 保留。

主线和分叉都可以通过工具读写小黑板；小黑板内容不会自动注入对话上下文，
模型需要时调用 ``read_blackboard`` 读取。用户可以在 planner 页面查看和编辑。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import read_json, write_text_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BLACKBOARD_PATH = PROJECT_ROOT / "data" / "blackboard.txt"
DEFAULT_BACKUP_DIR_NAME = "blackboard-backups"
DEFAULT_MAX_CHARS = 4000
MIN_MAX_CHARS = 100
MAX_MAX_CHARS = 20000


class BlackboardStore:
    """读写纯文本小黑板（原子写入，线程安全，每次编辑前自动备份）。"""

    def __init__(
        self,
        path: Optional[str] = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        backup_dir: Optional[str] = None,
    ) -> None:
        requested = Path(path) if path else DEFAULT_BLACKBOARD_PATH
        if requested.suffix.lower() == ".json":
            # 兼容旧调用：传入旧 JSON 路径时改用同名 txt，并迁移旧内容。
            self.legacy_path: Optional[Path] = requested
            requested = requested.with_suffix(".txt")
        else:
            self.legacy_path = (
                requested.with_suffix(".json")
                if requested.suffix.lower() == ".txt"
                else None
            )
        self.path = requested
        self.meta_path = self.path.with_suffix(".meta.txt")
        self.backup_dir = (
            Path(backup_dir)
            if backup_dir
            else self.path.parent / DEFAULT_BACKUP_DIR_NAME
        )
        try:
            value = int(str(max_chars).strip())
        except (TypeError, ValueError):
            value = DEFAULT_MAX_CHARS
        self.max_chars = max(MIN_MAX_CHARS, min(MAX_MAX_CHARS, value))
        self._lock = threading.RLock()
        self.last_backup_path: Optional[Path] = None
        self.data: Dict[str, Any] = self._empty_data()
        self.load()

    @staticmethod
    def _empty_data() -> Dict[str, Any]:
        return {
            "content": "",
            "updated_at": "",
            "updated_by": "",
        }

    @staticmethod
    def _clean_updated_by(value: Any) -> str:
        text = str(value or "").strip()
        return text if text in ("user", "model") else ""

    @staticmethod
    def _format_meta(updated_at: str, updated_by: str) -> str:
        # 这是普通 key=value 文本，不是 JSON。
        return f"updated_at={updated_at}\nupdated_by={updated_by}\n"

    @staticmethod
    def _parse_meta(text: str) -> Dict[str, str]:
        meta: Dict[str, str] = {}
        for line in str(text or "").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in ("updated_at", "updated_by"):
                meta[key] = value.strip()
        return meta

    def _normalize(self, content: Any) -> str:
        if not isinstance(content, str):
            raise ValueError("content 必须是字符串")
        text = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(text) > self.max_chars:
            raise ValueError(f"小黑板内容过长（最多 {self.max_chars} 字）")
        return text

    def set_max_chars(self, max_chars: Any) -> int:
        """更新内容长度上限；不能小于当前已有内容长度。"""
        try:
            value = int(str(max_chars).strip())
        except (TypeError, ValueError) as e:
            raise ValueError("小黑板内容长度必须是整数") from e
        if not MIN_MAX_CHARS <= value <= MAX_MAX_CHARS:
            raise ValueError(
                f"小黑板内容长度必须是 {MIN_MAX_CHARS}-{MAX_MAX_CHARS} 之间的整数"
            )
        with self._lock:
            current_len = len(str(self.data.get("content") or ""))
            if value < current_len:
                raise ValueError(
                    f"当前小黑板已有 {current_len} 字，长度上限不能小于当前内容长度"
                )
            self.max_chars = value
            return self.max_chars

    @staticmethod
    def _migrated_legacy_path(legacy: Path) -> Path:
        target = legacy.with_name(legacy.name + ".migrated")
        counter = 1
        while target.exists():
            target = legacy.with_name(f"{legacy.name}.migrated-{counter}")
            counter += 1
        return target

    def _migrate_legacy_locked(self) -> None:
        """把唯一一次旧 JSON 小黑板迁移成纯文本；旧文件改名保留。"""
        legacy = self.legacy_path
        if legacy is None or self.path.exists() or not legacy.is_file():
            return
        raw = read_json(legacy)
        if not isinstance(raw, dict) or not isinstance(raw.get("content"), str):
            return
        content = raw["content"]
        if len(content) > self.max_chars:
            content = content[: self.max_chars]
        updated_at = str(raw.get("updated_at") or "").strip()
        if not updated_at:
            updated_at = datetime.now().isoformat(timespec="seconds")
        updated_by = self._clean_updated_by(raw.get("updated_by"))
        try:
            write_text_atomic(self.path, content)
            write_text_atomic(
                self.meta_path,
                self._format_meta(updated_at, updated_by),
            )
            legacy.replace(self._migrated_legacy_path(legacy))
        except OSError as e:
            print(f"迁移旧版小黑板失败：{legacy}：{e}")

    def load(self) -> Dict[str, Any]:
        """读取 txt 小黑板；不存在或读取失败时返回空内容。"""
        with self._lock:
            self._migrate_legacy_locked()
            self.data = self._empty_data()
            if not self.path.exists():
                return self.read()
            try:
                content = self.path.read_text(encoding="utf-8-sig")
            except OSError as e:
                print(f"读取小黑板失败：{self.path}：{e}")
                return self.read()
            if len(content) > self.max_chars:
                content = content[: self.max_chars]
            updated_at = ""
            updated_by = ""
            try:
                meta = self._parse_meta(
                    self.meta_path.read_text(encoding="utf-8-sig")
                )
                updated_at = meta.get("updated_at", "")
                updated_by = self._clean_updated_by(meta.get("updated_by"))
            except OSError:
                pass
            if not updated_at:
                try:
                    updated_at = datetime.fromtimestamp(
                        self.path.stat().st_mtime
                    ).isoformat(timespec="seconds")
                except OSError:
                    updated_at = ""
            self.data = {
                "content": content,
                "updated_at": updated_at,
                "updated_by": updated_by,
            }
            return self.read()

    def read(self) -> Dict[str, Any]:
        """返回小黑板当前内容及元信息（只读副本）。"""
        with self._lock:
            return {
                "content": self.data.get("content", ""),
                "updated_at": self.data.get("updated_at", ""),
                "updated_by": self.data.get("updated_by", ""),
                "max_chars": self.max_chars,
            }

    def _backup_locked(self) -> Path:
        """把编辑前的旧内容写成一份独立 txt 备份。"""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stamp = now.strftime("%Y%m%d-%H%M%S-%f")
        backup_path = self.backup_dir / f"blackboard-{stamp}.txt"
        counter = 1
        while backup_path.exists():
            backup_path = self.backup_dir / f"blackboard-{stamp}-{counter}.txt"
            counter += 1
        write_text_atomic(backup_path, str(self.data.get("content") or ""))
        return backup_path

    def _save_locked(self, content: str, updated_by: str) -> Dict[str, Any]:
        # 先备份成功，再改正文；备份失败则这次编辑不会发生。
        backup_path = self._backup_locked()
        updated_at = datetime.now().isoformat(timespec="seconds")
        updated_by = self._clean_updated_by(updated_by)
        write_text_atomic(self.path, content)
        write_text_atomic(
            self.meta_path,
            self._format_meta(updated_at, updated_by),
        )
        self.last_backup_path = backup_path
        self.data = {
            "content": content,
            "updated_at": updated_at,
            "updated_by": updated_by,
        }
        return self.read()

    def save(self, content: Any, updated_by: str = "user") -> Dict[str, Any]:
        """覆盖写入小黑板内容（传空字符串即清空）。"""
        text = self._normalize(content)
        with self._lock:
            return self._save_locked(text, updated_by)

    def append(self, content: Any, updated_by: str = "model") -> Dict[str, Any]:
        """在现有内容末尾追加一段内容。"""
        text = self._normalize(content)
        if not text:
            raise ValueError("要写入小黑板的内容不能为空")
        with self._lock:
            existing = str(self.data.get("content") or "")
            combined = f"{existing}\n{text}" if existing else text
            if len(combined) > self.max_chars:
                raise ValueError(
                    f"追加后小黑板超过 {self.max_chars} 字，"
                    "请用 mode=replace 覆盖写入，或先丢掉不用的旧内容"
                )
            return self._save_locked(combined, updated_by)

    def clear(self, updated_by: str = "user") -> Dict[str, Any]:
        """清空小黑板（清空前同样会先备份旧内容）。"""
        with self._lock:
            return self._save_locked("", updated_by)
