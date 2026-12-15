"""兼容旧导入路径：存储工具在 `storage.py`。

新代码请直接 `from .storage import ...`。
"""

from .storage import (  # noqa: F401
    parse_markdown_fields as parse_fields,
    read_json,
    write_json,
    write_text_atomic,
)
