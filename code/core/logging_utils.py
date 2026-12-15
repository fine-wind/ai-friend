"""统一日志配置。

默认输出到标准输出，Docker 可以直接用 ``docker compose logs -f`` 查看。
日志级别由 ``AIFRIEND_LOG_LEVEL`` 控制（DEBUG / INFO / WARNING / ERROR），
默认 INFO。
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any

DEFAULT_FORMAT = "%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}
_CONFIGURED = False
_PACKAGE_LOGGER = logging.getLogger("ai_friend")
if not any(isinstance(handler, logging.NullHandler) for handler in _PACKAGE_LOGGER.handlers):
    _PACKAGE_LOGGER.addHandler(logging.NullHandler())


def configure_logging(level: str | None = None) -> None:
    """配置根日志器；重复调用不会重复添加 handler。"""
    global _CONFIGURED
    if _CONFIGURED:
        return

    name = (level or os.environ.get("AIFRIEND_LOG_LEVEL", "INFO")).strip().upper()
    resolved = _LEVELS.get(name, logging.INFO)

    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
        root.addHandler(handler)
    root.setLevel(resolved)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """获取带统一前缀的 logger。"""
    return logging.getLogger(f"ai_friend.{name}")


def preview(value: Any, limit: int = 200) -> str:
    """把日志里的长文本压成一行并截断，避免刷屏。"""
    text = str(value if value is not None else "").replace("\r", "\\r").replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def elapsed_ms(started: float) -> int:
    """返回从 started 到现在的毫秒数。"""
    return int((time.monotonic() - started) * 1000)
