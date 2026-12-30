"""看板：用户和模型共享的记事板，由多条独立事项组成。

- 每条事项是一条独立记录（id / content / created_at / updated_at / updated_by），
  可以单独新增、修改、删除；保存在 ``data/blackboard.json``。
- 最后更新时间和写入者保存在看板文件里。
- 每次编辑（新增、修改、删除、覆盖、清空）前，先把旧内容（所有事项按顺序
  拼接的纯文本）备份到 ``data/blackboard-backups/blackboard-<时间>.txt``；
  备份失败时不写入。
- 迁移链（都只发生一次，旧文件改名保留）：
  1. 最旧的 ``data/blackboard.json``（纯 content 格式）→ 导入为一条事项；
  2. 旧版 ``data/blackboard.txt``（纯文本黑板）→ 导入为一条事项；
  迁移不算编辑，不产生备份。

主线和分叉都可以通过工具读写看板；看板内容不会自动注入对话上下文，
模型需要时调用 ``read_blackboard`` 读取。用户可以在 planner 页面以看板
形式查看和编辑。
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .storage import write_text_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BLACKBOARD_PATH = PROJECT_ROOT / "data" / "blackboard.json"
DEFAULT_BACKUP_DIR_NAME = "blackboard-backups"
DEFAULT_MAX_CHARS = 4000
MIN_MAX_CHARS = 100
MAX_MAX_CHARS = 20000


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class BlackboardStore:
    """看板存储：多条事项，原子写入，线程安全，每次编辑前自动备份。

    兼容旧接口：``read()`` 仍返回拼接后的 ``content``；``save()`` 用一条
    事项覆盖整个看板；``append()`` 追加一条新事项；``clear()`` 清空。
    """

    def __init__(
        self,
        path: Optional[str] = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        backup_dir: Optional[str] = None,
    ) -> None:
        requested = Path(path) if path else DEFAULT_BLACKBOARD_PATH
        # 兼容旧调用：传入旧 txt 路径时改用同名 json，并迁移旧内容。
        if requested.suffix.lower() == ".txt":
            self.legacy_txt_path: Optional[Path] = requested
            self.path = requested.with_suffix(".json")
        else:
            self.legacy_txt_path = (
                requested.with_suffix(".txt")
                if requested.suffix.lower() == ".json"
                else None
            )
            self.path = requested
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
        self.items: List[Dict[str, Any]] = []
        self.updated_at = ""
        self.updated_by = ""
        self.load()

    # ------------------------- 读取 -------------------------

    def _aggregate(self) -> str:
        return "\n".join(str(item.get("content") or "") for item in self.items)

    def read(self) -> Dict[str, Any]:
        """返回看板当前状态：事项列表 + 拼接后的纯文本（只读副本）。"""
        with self._lock:
            items = [dict(item) for item in self.items]
            return {
                "content": self._aggregate(),
                "items": items,
                "updated_at": self.updated_at,
                "updated_by": self.updated_by,
                "max_chars": self.max_chars,
            }

    def list_items(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self.items]

    # ------------------------- 写入 -------------------------

    @staticmethod
    def _clean_updated_by(value: Any) -> str:
        text = str(value or "").strip()
        return text if text in ("user", "model") else ""

    def _normalize(self, content: Any) -> str:
        if not isinstance(content, str):
            raise ValueError("content 必须是字符串")
        text = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(text) > self.max_chars:
            raise ValueError(f"单条事项内容过长（最多 {self.max_chars} 字）")
        return text

    def set_max_chars(self, max_chars: Any) -> int:
        """更新单条事项的内容长度上限；不能小于当前最长事项。"""
        try:
            value = int(str(max_chars).strip())
        except (TypeError, ValueError) as e:
            raise ValueError("看板内容长度必须是整数") from e
        if not MIN_MAX_CHARS <= value <= MAX_MAX_CHARS:
            raise ValueError(
                f"看板内容长度必须是 {MIN_MAX_CHARS}-{MAX_MAX_CHARS} 之间的整数"
            )
        with self._lock:
            longest = max(
                (len(str(item.get("content") or "")) for item in self.items),
                default=0,
            )
            if value < longest:
                raise ValueError(
                    f"当前最长的事项已有 {longest} 字，长度上限不能小于它"
                )
            self.max_chars = value
            return self.max_chars

    def _backup_locked(self, old_content: str) -> Path:
        """把编辑前的旧内容（拼接文本）写成一份独立 txt 备份。"""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stamp = now.strftime("%Y%m%d-%H%M%S-%f")
        backup_path = self.backup_dir / f"blackboard-{stamp}.txt"
        counter = 1
        while backup_path.exists():
            backup_path = self.backup_dir / f"blackboard-{stamp}-{counter}.txt"
            counter += 1
        write_text_atomic(backup_path, old_content)
        return backup_path

    def _commit_locked(
        self, new_items: List[Dict[str, Any]], updated_by: str, old_content: str
    ) -> Dict[str, Any]:
        # 先备份成功，再改看板；备份失败则这次编辑不会发生，
        # 内存里的 items 也保持原样。
        backup_path = self._backup_locked(old_content)
        self.items = new_items
        self.updated_at = _now()
        self.updated_by = self._clean_updated_by(updated_by)
        write_text_atomic(self.path, self._dump_locked())
        self.last_backup_path = backup_path
        return self.read()

    def _dump_locked(self) -> str:
        payload = {
            "items": self.items,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    def add_item(self, content: Any, updated_by: str = "model") -> Dict[str, Any]:
        """新增一条事项。"""
        text = self._normalize(content)
        if not text:
            raise ValueError("要写入看板的内容不能为空")
        now = _now()
        with self._lock:
            old_content = self._aggregate()
            new_items = self.items + [{
                "id": uuid.uuid4().hex,
                "content": text,
                "created_at": now,
                "updated_at": now,
                "updated_by": self._clean_updated_by(updated_by),
            }]
            return self._commit_locked(new_items, updated_by, old_content)

    def update_item(
        self, item_id: Any, content: Any, updated_by: str = "user"
    ) -> Dict[str, Any]:
        """修改指定事项的内容。"""
        target = str(item_id or "").strip()
        if not target:
            raise ValueError("缺少 item_id")
        text = self._normalize(content)
        if not text:
            raise ValueError("事项内容不能为空；如需删除请调用 delete_item")
        with self._lock:
            old_content = self._aggregate()
            new_items = [dict(item) for item in self.items]
            for item in new_items:
                if str(item.get("id")) == target:
                    item["content"] = text
                    item["updated_at"] = _now()
                    item["updated_by"] = self._clean_updated_by(updated_by)
                    return self._commit_locked(new_items, updated_by, old_content)
            raise ValueError(f"找不到事项：{target}")

    def delete_item(self, item_id: Any, updated_by: str = "user") -> Dict[str, Any]:
        """删除指定事项。"""
        target = str(item_id or "").strip()
        if not target:
            raise ValueError("缺少 item_id")
        with self._lock:
            old_content = self._aggregate()
            new_items = [dict(item) for item in self.items]
            for index, item in enumerate(new_items):
                if str(item.get("id")) == target:
                    del new_items[index]
                    return self._commit_locked(new_items, updated_by, old_content)
            raise ValueError(f"找不到事项：{target}")

    def save(self, content: Any, updated_by: str = "user") -> Dict[str, Any]:
        """覆盖写入：用一条事项替换整个看板（传空字符串即清空）。"""
        text = self._normalize(content)
        with self._lock:
            if not text:
                return self.clear(updated_by)
            now = _now()
            old_content = self._aggregate()
            new_items = [{
                "id": uuid.uuid4().hex,
                "content": text,
                "created_at": now,
                "updated_at": now,
                "updated_by": self._clean_updated_by(updated_by),
            }]
            return self._commit_locked(new_items, updated_by, old_content)

    def append(self, content: Any, updated_by: str = "model") -> Dict[str, Any]:
        """追加一条新事项（兼容旧接口）。"""
        return self.add_item(content, updated_by)

    def clear(self, updated_by: str = "user") -> Dict[str, Any]:
        """清空看板（清空前同样会先备份旧内容）。"""
        with self._lock:
            old_content = self._aggregate()
            return self._commit_locked([], updated_by, old_content)

    # ------------------------- 迁移 -------------------------

    @staticmethod
    def _migrated_path(legacy: Path, suffix: str = ".migrated") -> Path:
        target = legacy.with_name(legacy.name + suffix)
        counter = 1
        while target.exists():
            target = legacy.with_name(
                f"{legacy.name}{suffix}-{counter}"
            )
            counter += 1
        return target

    def _load_items_locked(self, payload: Any) -> Optional[List[Dict[str, Any]]]:
        """从 JSON 载荷解析事项列表；不是看板格式时返回 None。"""
        if not isinstance(payload, dict):
            return None
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return None
        items: List[Dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            content = str(raw.get("content") or "")
            if not content:
                continue
            items.append({
                "id": str(raw.get("id") or uuid.uuid4().hex),
                "content": content[: self.max_chars],
                "created_at": str(raw.get("created_at") or ""),
                "updated_at": str(raw.get("updated_at") or ""),
                "updated_by": self._clean_updated_by(raw.get("updated_by")),
            })
        self.updated_at = str(payload.get("updated_at") or "")
        self.updated_by = self._clean_updated_by(payload.get("updated_by"))
        return items

    def _migrate_legacy_locked(self) -> None:
        """把旧版纯文本 / 纯 content JSON 看板一次性迁移成事项列表。"""
        # 1) 旧版纯文本黑板（仅在规范 json 还不存在时迁移）。
        legacy_txt = self.legacy_txt_path
        if legacy_txt is not None and legacy_txt.is_file() and not self.path.exists():
            try:
                content = legacy_txt.read_text(encoding="utf-8-sig").strip()
            except OSError as e:
                print(f"迁移旧版看板失败：{legacy_txt}：{e}")
                return
            if content:
                now = _now()
                updated_at, updated_by = "", ""
                try:
                    meta_text = legacy_txt.with_suffix(".meta.txt").read_text(
                        encoding="utf-8-sig"
                    )
                    for line in meta_text.splitlines():
                        if "=" not in line:
                            continue
                        key, value = line.split("=", 1)
                        if key.strip() == "updated_at":
                            updated_at = value.strip()
                        elif key.strip() == "updated_by":
                            updated_by = self._clean_updated_by(value)
                except OSError:
                    pass
                self.items = [{
                    "id": uuid.uuid4().hex,
                    "content": content[: self.max_chars],
                    "created_at": updated_at or now,
                    "updated_at": updated_at or now,
                    "updated_by": updated_by,
                }]
                self.updated_at = updated_at
                self.updated_by = updated_by
                try:
                    write_text_atomic(self.path, self._dump_locked())
                    legacy_txt.replace(self._migrated_path(legacy_txt))
                except OSError as e:
                    print(f"迁移旧版看板失败：{legacy_txt}：{e}")
            else:
                try:
                    legacy_txt.replace(self._migrated_path(legacy_txt))
                except OSError:
                    pass
            return
        # 2) 更旧的纯 content JSON 看板：规范路径上存在但没有 items 字段。
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except ValueError:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("content"), str):
                content = raw["content"].strip()
                if content:
                    now = _now()
                    self.items = [{
                        "id": uuid.uuid4().hex,
                        "content": content[: self.max_chars],
                        "created_at": str(raw.get("updated_at") or now),
                        "updated_at": str(raw.get("updated_at") or now),
                        "updated_by": self._clean_updated_by(raw.get("updated_by")),
                    }]
                    self.updated_at = str(raw.get("updated_at") or "")
                    self.updated_by = self._clean_updated_by(raw.get("updated_by"))
                try:
                    # 先把旧文件改名保留，再写新格式，避免互相覆盖。
                    self.path.replace(
                        self._migrated_path(self.path, ".content-migrated")
                    )
                    write_text_atomic(self.path, self._dump_locked())
                except OSError as e:
                    print(f"迁移旧版看板失败：{self.path}：{e}")

    def load(self) -> Dict[str, Any]:
        """读取看板文件；不存在时先尝试迁移旧格式。"""
        with self._lock:
            self.items = []
            self.updated_at = ""
            self.updated_by = ""
            self._migrate_legacy_locked()
            if not self.path.exists():
                return self.read()
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as e:
                print(f"读取看板失败：{self.path}：{e}")
                return self.read()
            items = self._load_items_locked(payload)
            if items is not None:
                self.items = items
            return self.read()