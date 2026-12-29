"""SQLite 存储的公共工具。

项目只需要 Python 自带的 ``sqlite3``。对话记录、日历事项、定时任务现在都保存在
``data/friend.db`` 这一个 SQLite 数据库里；旧版 JSON 文件会在首次启动时自动迁移，
迁移完成后重命名为 ``*.migrated``，不会重复导入。

每次操作都使用短连接（打开 → 执行 → 关闭），这样 Windows 下的临时目录清理、
多线程 SSE 请求和多个会话克隆都不需要维护共享连接。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "friend.db"

SCHEMA_VERSION = "3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'live',
    title TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    archived_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT NOT NULL DEFAULT '',
    memory_session_id TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    level INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_sessions_kind ON sessions(kind);
CREATE INDEX IF NOT EXISTS idx_sessions_deleted ON sessions(deleted_at);

CREATE TABLE IF NOT EXISTS messages (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE ON UPDATE CASCADE,
    id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, id)
);
CREATE INDEX IF NOT EXISTS idx_messages_session_seq
    ON messages(session_id, seq);

CREATE TABLE IF NOT EXISTS calendar_events (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'user',
    date TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    remind_minutes INTEGER NOT NULL DEFAULT 15,
    reminded_at TEXT NOT NULL DEFAULT '',
    acknowledged_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_calendar_date ON calendar_events(date);
CREATE INDEX IF NOT EXISTS idx_calendar_deleted ON calendar_events(deleted_at);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    schedule TEXT NOT NULL DEFAULT 'daily',
    time TEXT NOT NULL DEFAULT '',
    weekdays TEXT NOT NULL DEFAULT '[]',
    date TEXT NOT NULL DEFAULT '',
    interval_minutes INTEGER NOT NULL DEFAULT 0,
    notify_chat INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT NOT NULL DEFAULT '',
    next_run_at TEXT NOT NULL DEFAULT '',
    last_run_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0,
    runs TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_tasks_deleted ON scheduled_tasks(deleted_at);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    """打开一个自动提交的 SQLite 连接（调用方负责 close）。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_schema(db_path: Path | str) -> None:
    """创建缺失的表并迁移旧库；可重复调用。并发首启时短暂重试。

    迁移内容：

    - 旧库补上 ``sessions.level``（默认 1）；
    - 单主会话：除 ``main`` 以外的旧 live 会话统一转为历史会话（``archive``），
      不能再作为并行会话继续聊天（消息一条都不丢）；
    - 会话层级：主会话 level 恒为 1；旧历史会话按 archivd_at / updated_at 从新
      到旧依次分配 2、3、4……（越旧层级越大）。
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    last_error: Optional[Exception] = None
    for attempt in range(5):
        conn = connect(path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "level" not in columns:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN level INTEGER NOT NULL DEFAULT 1"
                )
            migrated = conn.execute(
                "SELECT value FROM meta WHERE key = 'single_main_migrated'"
            ).fetchone()
            if migrated is None or str(migrated["value"]) != "1":
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE sessions
                        SET kind = 'archive',
                            archived_at = CASE
                                WHEN archived_at != '' THEN archived_at
                                WHEN updated_at != '' THEN updated_at
                                ELSE created_at
                            END
                        WHERE kind = 'live' AND id != 'main'
                        """
                    )
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('single_main_migrated', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            hierarchy = conn.execute(
                "SELECT value FROM meta WHERE key = 'hierarchy_levels_migrated'"
            ).fetchone()
            if hierarchy is None or str(hierarchy["value"]) != "1":
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "UPDATE sessions SET level = 1 WHERE id = 'main'"
                    )
                    rows = conn.execute(
                        "SELECT id FROM sessions WHERE id != 'main' "
                        "ORDER BY COALESCE(NULLIF(archived_at, ''), "
                        "NULLIF(updated_at, ''), created_at) DESC, id DESC"
                    ).fetchall()
                    for index, item in enumerate(rows, start=2):
                        conn.execute(
                            "UPDATE sessions SET level = ? WHERE id = ?",
                            (index, item["id"]),
                        )
                    conn.execute(
                        "INSERT INTO meta(key, value) "
                        "VALUES('hierarchy_levels_migrated', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version' "
                "AND CAST(value AS INTEGER) < ?",
                (SCHEMA_VERSION, int(SCHEMA_VERSION)),
            )
            return
        except sqlite3.OperationalError as e:  # 另一个线程/进程正在初始化
            last_error = e
            time.sleep(0.05 * (attempt + 1))
        finally:
            conn.close()
    if last_error is not None:
        raise last_error


@contextmanager
def connection(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE 取得写锁，出错回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def escape_like(value: str) -> str:
    """转义 LIKE 里的通配符，配合 ESCAPE '\\' 使用。"""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


# 每个数据库路径一把进程内锁，避免同一进程的多线程写事务互相 BUSY。
_locks: dict = {}
_locks_guard = threading.Lock()


def lock_for(db_path: Path | str) -> threading.RLock:
    key = str(Path(db_path).resolve())
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock
