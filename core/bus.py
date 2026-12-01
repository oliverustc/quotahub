"""进程内事件总线：发布方不关心谁订阅。每个订阅者独立队列+线程，互不阻塞。"""
from __future__ import annotations

import queue
import threading
import time
from typing import Callable

from .models import Event


class Bus:
    def __init__(self):
        self._subs: list[tuple[Callable[[Event], bool], queue.Queue, threading.Thread]] = []
        self._lock = threading.Lock()
        self._closed = False

    def subscribe(self, handler: Callable[[Event], None], match: Callable[[Event], bool] | None = None):
        q: queue.Queue = queue.Queue(maxsize=1000)

        def loop():
            while True:
                ev = q.get()
                try:
                    if ev is None:
                        return
                    try:
                        handler(ev)
                    except Exception:
                        pass
                finally:
                    q.task_done()

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        with self._lock:
            self._subs.append((match or (lambda e: True), q, t))

    def publish(self, ev: Event):
        with self._lock:
            if self._closed:
                return
            subs = list(self._subs)
        for match, q, _ in subs:
            try:
                if match(ev):
                    q.put_nowait(ev)
            except queue.Full:
                pass

    def shutdown(self, timeout: float = 10.0):
        """停止接收新事件，投递退出哨兵并等待所有订阅者排空队列（受总超时保护）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subs = list(self._subs)
        deadline = time.monotonic() + timeout
        for _, q, _ in subs:
            rem = max(0.05, deadline - time.monotonic())
            try:
                q.put(None, timeout=rem)
            except queue.Full:
                pass
        for _, _, t in subs:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            t.join(timeout=rem)