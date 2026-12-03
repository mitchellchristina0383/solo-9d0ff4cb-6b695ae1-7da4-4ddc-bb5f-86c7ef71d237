"""两个共用工位（station pool）。

需求中的“展开和渲染共用两个工位”在这里落地为一个固定 2 线程的任务队列：
外层/子 ZIP 展开、PNG 缩图、最终样张合成都是投递给这个池的叶子任务，
因此同一批的多页缩图最多两路并行，两批同时派出的任务也在同一队列里
公平排队、全部能够跑完。

编排线程（每批一个）只负责提交任务并等待 ``Future``，本身不占用工位；
工位任务之间也不会互相等待，所以不存在池内死锁。
"""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from typing import Any, Callable, Optional


class StationPool:
    """固定数量工位的任务队列，任务结果通过 :class:`Future` 返回。"""

    def __init__(self, stations: int = 2, name_prefix: str = "station") -> None:
        if stations < 1:
            raise ValueError("stations 至少为 1")
        self.stations = stations
        self._queue: "queue.Queue[Optional[tuple[Future, Callable[..., Any], tuple, dict]]]" = (
            queue.Queue()
        )
        self._state_lock = threading.Lock()
        self._active = 0
        self.peak_active = 0
        self._closed = False
        self._workers: list[threading.Thread] = []
        for i in range(stations):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"{name_prefix}-{i + 1}",
                daemon=True,
            )
            thread.start()
            self._workers.append(thread)

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
        """投递一个叶子任务，立即返回 Future。"""
        if self._closed:
            raise RuntimeError("工位池已关闭")
        future: Future = Future()
        self._queue.put((future, fn, args, kwargs))
        return future

    def active_count(self) -> int:
        with self._state_lock:
            return self._active

    def queue_size(self) -> int:
        return self._queue.qsize()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                future, fn, args, kwargs = item
                with self._state_lock:
                    self._active += 1
                    if self._active > self.peak_active:
                        self.peak_active = self._active
                try:
                    # 任务函数是纯叶子工作：解包 / 解码 / 排版，不向本池再投任务。
                    result = fn(*args, **kwargs)
                    future.set_result(result)
                except BaseException as exc:  # noqa: BLE001 - 交给等待方记录
                    if not future.done():
                        future.set_exception(exc)
                finally:
                    with self._state_lock:
                        self._active -= 1
            finally:
                self._queue.task_done()

    def shutdown(self, wait: bool = True, timeout: float = 10.0) -> None:
        """通知所有工位退出（队列中已投递的任务会先做完）。"""
        self._closed = True
        for _ in self._workers:
            self._queue.put(None)
        if wait:
            for thread in self._workers:
                thread.join(timeout=timeout)
