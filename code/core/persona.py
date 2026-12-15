"""主线人格。

主线人格由两部分组成：

1. 朋友设定里的系统提示词（基础人格）
2. 压缩记忆时从对话中沉淀下来的「行为调整」记录

行为调整保存在 ``data/persona.md``：

    # 主线人格

    - 更新时间：2026-12-14T12:00:00

    ## 行为调整

    - [2026-12-14T12:00:00] 回答尽量简短。

注入上下文时，系统提示词 + 行为调整的总长度受
``MemorySettingsStore.persona_budget_tokens(window_tokens)`` 限制；超出预算时优先保留
系统提示词，再按从新到旧的顺序保留行为调整。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .context_budget import estimate_tokens, truncate_to_tokens
from .storage import write_text_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PERSONA_PATH = PROJECT_ROOT / "data" / "persona.md"

MAX_ADJUSTMENTS = 50
MAX_ADJUSTMENT_CHARS = 200
_ADJUSTMENT_RE = re.compile(r"^\s*[-*]\s*(?:\[([^\]]+)\]\s*)?(.+?)\s*$")
_UPDATED_RE = re.compile(r"^-\s*更新时间[:：]\s*(.*)$")


class PersonaStore:
    """管理主线人格中的行为调整记录。"""

    def __init__(self, persona_path: Optional[str] = None) -> None:
        self.persona_path = Path(persona_path) if persona_path else DEFAULT_PERSONA_PATH
        self.adjustments: List[Dict[str, str]] = []
        self.updated_at = ""
        self.load()

    def load(self) -> None:
        """从 Markdown 读取行为调整；文件不存在时保持为空。"""
        self.adjustments = []
        self.updated_at = ""
        if not self.persona_path.exists():
            return
        try:
            text = self.persona_path.read_text(encoding="utf-8")
        except OSError as e:
            print(f"读取主线人格失败：{e}")
            return

        in_section = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("## "):
                in_section = stripped[3:].strip() == "行为调整"
                continue
            updated = _UPDATED_RE.match(line)
            if updated:
                self.updated_at = updated.group(1).strip()
                continue
            if not in_section:
                continue
            match = _ADJUSTMENT_RE.match(line)
            if not match:
                continue
            content = match.group(2).strip()
            if not content:
                continue
            self.adjustments.append({
                "text": content[:MAX_ADJUSTMENT_CHARS],
                "created_at": (match.group(1) or "").strip(),
                "source": "archive",
            })

    def add_adjustments(self, items: Iterable[Any], source: str = "compression") -> List[str]:
        """追加行为调整，自动去重并限制总量；返回实际新增的文本。"""
        existing = {item["text"] for item in self.adjustments}
        added: List[str] = []
        now = datetime.now().isoformat()
        for raw in items:
            text = " ".join(str(raw or "").split()).strip()
            if len(text) < 2:
                continue
            text = text[:MAX_ADJUSTMENT_CHARS]
            if text in existing or text in added:
                continue
            self.adjustments.append({
                "text": text,
                "created_at": now,
                "source": source,
            })
            existing.add(text)
            added.append(text)

        if added:
            self.adjustments = self.adjustments[-MAX_ADJUSTMENTS:]
            self.updated_at = now
            self.save()
        return added

    def replace_adjustments(self, items: Iterable[Any], source: str = "manual") -> List[Dict[str, str]]:
        """整体替换行为调整（页面手动编辑用）。

        相同文本保留原来的创建时间；空内容会被忽略并自动去重。
        """
        previous = {item["text"]: item for item in self.adjustments}
        now = datetime.now().isoformat()
        result: List[Dict[str, str]] = []
        seen = set()
        for raw in items:
            text = " ".join(str(raw or "").split()).strip()
            if not text:
                continue
            text = text[:MAX_ADJUSTMENT_CHARS]
            if text in seen:
                continue
            seen.add(text)
            old = previous.get(text) or {}
            result.append({
                "text": text,
                "created_at": old.get("created_at") or now,
                "source": old.get("source") or source,
            })

        self.adjustments = result[-MAX_ADJUSTMENTS:]
        self.updated_at = now
        self.save()
        return list(self.adjustments)

    def save(self) -> None:
        """把行为调整写成 Markdown。"""
        lines: List[str] = ["# 主线人格", ""]
        lines.append(f"- 更新时间：{self.updated_at or datetime.now().isoformat()}")
        lines.append("")
        lines.extend(["## 行为调整", ""])
        if not self.adjustments:
            lines.append("> 还没有从对话中沉淀的行为调整。")
        for item in self.adjustments:
            created = item.get("created_at", "")
            prefix = f"[{created}] " if created else ""
            lines.append(f"- {prefix}{item['text']}")
        lines.append("")
        try:
            write_text_atomic(self.persona_path, "\n".join(lines))
        except OSError as e:
            print(f"保存主线人格失败：{e}")

    def render(self, base_prompt: str, max_tokens: Optional[int]) -> str:
        """把基础人格和行为调整组合成注入上下文的文本。

        ``max_tokens`` 为 None 表示后端没有返回上下文窗口，此时不做预算截断。
        """

        base = (base_prompt or "").strip()
        adjustment_lines = [f"- {item['text']}" for item in reversed(self.adjustments)]

        if max_tokens is None:
            if not adjustment_lines:
                return base
            header = "## 行为调整（从对话中沉淀）"
            return base + "\n\n" + header + "\n" + "\n".join(reversed(adjustment_lines))

        budget = max(64, int(max_tokens))
        if not adjustment_lines:
            return truncate_to_tokens(base, budget)

        base_tokens = estimate_tokens(base)
        if base_tokens >= budget:
            return truncate_to_tokens(base, budget)

        header = "## 行为调整（从对话中沉淀）"
        remaining = budget - base_tokens - estimate_tokens(header) - 4
        kept: List[str] = []
        for line in adjustment_lines:
            cost = estimate_tokens(line)
            if cost > remaining:
                break
            kept.append(line)
            remaining -= cost

        if not kept:
            return base

        # 保留最早的在前，读起来更符合时间顺序。
        ordered = list(reversed(kept))
        return base + "\n\n" + header + "\n" + "\n".join(ordered)

    def render_block(
        self,
        max_tokens: Optional[int] = None,
        title: str = "## 人格（内在感觉）",
    ) -> str:
        """只渲染人格块（不含基础系统提示词），供新的上下文拼装使用。

        行为调整按从旧到新的顺序排列；预算不足时从最旧的开始丢弃，优先保留
        最近的感受。没有任何行为调整时返回空字符串。
        """
        if not self.adjustments:
            return ""
        lines = [f"- {item['text']}" for item in self.adjustments]
        if max_tokens is None:
            return f"{title}\n" + "\n".join(lines)

        budget = max(0, int(max_tokens) - estimate_tokens(title) - 1)
        if budget <= 0:
            return ""
        kept: List[str] = []
        remaining = budget
        for line in reversed(lines):
            cost = estimate_tokens(line) + 1
            if cost > remaining:
                break
            kept.append(line)
            remaining -= cost
        if not kept:
            return ""
        ordered = list(reversed(kept))
        return f"{title}\n" + "\n".join(ordered)

    def status(self) -> Dict[str, Any]:
        return {
            "adjustments": len(self.adjustments),
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "adjustments": list(self.adjustments),
            "updated_at": self.updated_at,
        }
