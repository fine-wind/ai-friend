"""后台分叉任务的存储：delegate_task 受理时登记，主线之后按 task_id 查询结果。

任务持久化在 SQLite（与对话、日历、定时任务同库 friend.db），服务重启后
状态与结果仍然可查；重启时仍处于 running 的任务会被标记为中断。分叉的完整
输出另外落盘为分叉记录（branch_dir 下的 *.md），本存储只负责运行状态与最新结果。
"""

import threading
import time
from typing import Any, Dict, List, Optional

from .sqlite_store import connection, ensure_schema, lock_for


class BranchTaskStore:
    """线程安全的分叉任务存储（SQLite 持久化）。"""

    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_ERROR = "error"
    STATUS_STOPPED = "stopped"

    def __init__(self, db_path: Any) -> None:
        self.db_path = str(db_path)
        ensure_schema(self.db_path)
        self._lock = lock_for(self.db_path)
        self._mark_interrupted()

    def _mark_interrupted(self) -> None:
        """服务重启后，之前 running 的任务线程已不存在，统一标记为中断。"""
        with self._lock, connection(self.db_path) as conn:
            conn.execute(
                "UPDATE branch_tasks SET status = ?, error = ?, finished_at = ? "
                "WHERE status = ?",
                (
                    self.STATUS_ERROR,
                    "服务重启，任务被中断",
                    time.time(),
                    self.STATUS_RUNNING,
                ),
            )

    def register(self, task_id: str, task: str) -> None:
        """登记一个刚受理的分叉任务，状态为 running。"""
        with self._lock, connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO branch_tasks(id, task, status, result, error, created_at) "
                "VALUES(?, ?, ?, '', '', ?)",
                (str(task_id), str(task or ""), self.STATUS_RUNNING, time.time()),
            )

    def finish(
        self,
        task_id: str,
        result: str = "",
        error: str = "",
        status: str = "",
    ) -> None:
        """标记任务结束并写入结果；status 留空时按有无 error 记为 done/error。"""
        with self._lock, connection(self.db_path) as conn:
            final = status or (self.STATUS_ERROR if error else self.STATUS_DONE)
            conn.execute(
                "UPDATE branch_tasks SET status = ?, result = ?, error = ?, finished_at = ? "
                "WHERE id = ?",
                (final, str(result or ""), str(error or ""), time.time(), str(task_id)),
            )

    def stop(self, task_id: str) -> bool:
        """把仍在 running 的任务标记为 stopped；返回是否真的停掉了。"""
        with self._lock, connection(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE branch_tasks SET status = ?, result = '', error = ?, finished_at = ? "
                "WHERE id = ? AND status = ?",
                (
                    self.STATUS_STOPPED,
                    "任务被手动停止",
                    time.time(),
                    str(task_id),
                    self.STATUS_RUNNING,
                ),
            )
            return cur.rowcount > 0

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        """按 task_id 查询任务；不存在返回 None。"""
        with self._lock, connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM branch_tasks WHERE id = ?", (str(task_id),)
            ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def list(self, limit: int = 20) -> List[Dict[str, Any]]:
        """按创建时间倒序返回最近的任务快照。"""
        with self._lock, connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM branch_tasks ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [_row_to_entry(row) for row in rows]


def _row_to_entry(row: Any) -> Dict[str, Any]:
    finished = row["finished_at"]
    return {
        "task_id": str(row["id"]),
        "task": str(row["task"] or ""),
        "status": str(row["status"] or ""),
        "result": str(row["result"] or ""),
        "error": str(row["error"] or ""),
        "created_at": float(row["created_at"] or 0),
        "finished_at": float(finished) if finished is not None else None,
    }
