"""本地滚动日志：所有事件留痕，替代原 codex_ping.log / agy_ping.log。"""
from __future__ import annotations

import datetime
import logging
import os
from logging.handlers import RotatingFileHandler

from core.models import Event
from .base import Notifier


class LogfileNotifier(Notifier):
    name = "logfile"

    def __init__(self, conf: dict, data_dir: str):
        super().__init__(conf)
        path = os.path.join(data_dir, "logs", "events.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.log = logging.getLogger("quota-hub.events")
        self.log.setLevel(logging.INFO)
        self.log.propagate = False
        if not self.log.handlers:
            h = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(message)s"))
            self.log.addHandler(h)

    def handle(self, ev: Event):
        ts = datetime.datetime.fromtimestamp(ev.ts).strftime("%Y-%m-%d %H:%M:%S")
        self.log.info(f"{ts} | {ev.type} | {ev.text}")


def create(conf: dict, data_dir: str) -> Notifier:
    return LogfileNotifier(conf, data_dir)