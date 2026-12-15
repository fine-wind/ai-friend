"""token 估算与按预算截断。

项目只依赖标准库，不引入真正的 tokenizer，所以这里使用近似估算：

- 中日韩字符：1 个字符 ≈ 1 token
- 其他字符：4 个字符 ≈ 1 token

上下文窗口大小不再由本地配置或默认值决定，而是由 LLM 后端返回；
未知时上层会显式标记为“未知”，不做任何假设。
"""

from __future__ import annotations

import re

_CJK_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)


def estimate_tokens(text: str) -> int:
    """估算一段文本占用的 token 数。"""
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = max(0, len(text) - cjk_count)
    return cjk_count + (other_count + 3) // 4


def truncate_to_tokens(text: str, max_tokens: int, marker: str = "…") -> str:
    """按 token 预算截断文本；预算不足时尽量保留前缀。"""
    if not text:
        return ""
    budget = max(1, int(max_tokens))
    if estimate_tokens(text) <= budget:
        return text

    # 二分查找能放下的最长前缀，避免逐字符重算。
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= budget:
            low = middle
        else:
            high = middle - 1

    prefix = text[:low].rstrip()
    if not prefix:
        return ""
    return prefix + marker
