"""对话取消令牌。

生成回复的线程和读取模型响应的线程可能不是同一个：用户点击停止时，需要
让阻塞中的 HTTP 读取也能尽快退出。``CancelToken`` 是一个带回调的
``threading.Event``，取消时可以关闭当前正在读取的响应连接。
"""

from __future__ import annotations

import threading
from typing import Callable, List


class CancelToken(threading.Event):
    """可取消事件：支持注册“取消时执行”的回调。"""

    def __init__(self) -> None:
        super().__init__()
        self._callbacks_lock = threading.Lock()
        self._callbacks: List[Callable[[], None]] = []

    def add_callback(self, callback: Callable[[], None]) -> None:
        run_now = False
        with self._callbacks_lock:
            if self.is_set():
                run_now = True
            else:
                self._callbacks.append(callback)
        if run_now:
            self._safe_call(callback)

    def remove_callback(self, callback: Callable[[], None]) -> None:
        with self._callbacks_lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

    def set(self) -> None:
        super().set()
        with self._callbacks_lock:
            callbacks = self._callbacks
            self._callbacks = []
        for callback in callbacks:
            self._safe_call(callback)

    def cancel(self) -> None:
        """语义化的取消入口（等同于 set）。"""
        self.set()

    @staticmethod
    def _safe_call(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:
            # 取消回调通常用于关闭连接，失败不应影响停止流程
            pass


class GenerationCancelled(RuntimeError):
    """生成被用户主动停止。"""

