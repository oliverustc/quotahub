"""组合根：装配 config/store/bus/providers/pipeline/scheduler/notifiers。run.py 与 cli.py 共用。"""
from __future__ import annotations

import importlib
import os

import yaml

from .bus import Bus
from .store import Store
from .registry import load_providers
from .pipeline import Pipeline
from .scheduler import Scheduler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_conf(path: str | None = None) -> dict:
    with open(path or os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


class App:
    def __init__(self, conf_path: str | None = None, with_scheduler: bool = True):
        self.conf = load_conf(conf_path)
        self.data_dir = os.path.join(ROOT, self.conf.get("data_dir") or "data")
        self.store = Store(os.path.join(self.data_dir, "quota.db"))
        self.bus = Bus()
        self.providers = load_providers(self.conf)
        self.pipeline = Pipeline(self.providers, self.store, self.bus, self.conf)
        self.scheduler = Scheduler(self.pipeline, self.store, self.conf) if with_scheduler else None
        self.notifiers = []
        self.bus.subscribe(self.store.add_event)   # 所有事件留痕入库，供面板历史查询
        for name, nc in (self.conf.get("notifiers") or {}).items():
            if not nc or not nc.get("enabled", False):
                continue
            mod = importlib.import_module(f"notifiers.{name}")
            if name == "logfile":
                n = mod.create(nc, self.data_dir)
            else:
                n = mod.create(nc, ROOT)
            self.bus.subscribe(n.handle, n.match)
            self.notifiers.append(n)

    def start(self):
        if self.scheduler:
            self.scheduler.start()

    def shutdown(self, timeout: float = 10.0):
        if self.scheduler:
            self.scheduler.shutdown()
        self.bus.shutdown(timeout=timeout)