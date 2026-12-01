"""按 config 发现并加载 provider 插件。约定：providers/<name>/__init__.py 暴露 create(conf)。"""
from __future__ import annotations

import importlib

from providers.base import Provider


def load_providers(conf: dict) -> list[Provider]:
    out = []
    for name, pc in (conf.get("providers") or {}).items():
        if not pc or not pc.get("enabled", False):
            continue
        mod = importlib.import_module(f"providers.{name}")
        p = mod.create(pc)
        p.name = name
        out.append(p)
    return out