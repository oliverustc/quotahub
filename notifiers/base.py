"""Notifier 插件接口：订阅事件总线，互不知晓。新增通知渠道 = 加一个文件 + config 一段。"""
from __future__ import annotations

from core.models import Event


class Notifier:
    name = ""

    def __init__(self, conf: dict):
        self.conf = conf

    def match(self, ev: Event) -> bool:
        return True

    def handle(self, ev: Event):
        raise NotImplementedError