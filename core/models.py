"""核心数据契约。所有 provider 输出统一模型；core/web/notifiers 不认识具体 agent。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, asdict

SCHEMA_VERSION = 1


@dataclass
class Window:
    id: str                      # 归一化 id："5h" / "7d" / "gemini-5h" / "claude-7d" ...
    label: str
    used_percent: float | None = None
    resets_at: int | None = None  # epoch 秒；None/0 = 未激活
    span_seconds: int | None = None
    remaining: float | None = None  # 具体剩余量（接口返回绝对值的 provider 才填）
    total: float | None = None
    unit: str | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


@dataclass
class QuotaSnapshot:
    provider: str
    account: str
    windows: list[Window] = field(default_factory=list)
    credits: dict | None = None   # {"kind":"cards","available":n,"cards":[...]} 或 {"kind":"balance","remaining":x}
    plan: str | None = None
    ok: bool = True
    error: str | None = None
    ignored: bool = False
    fetched_at: float = field(default_factory=time.time)
    source: str = ""

    def window(self, wid: str) -> Window | None:
        return next((w for w in self.windows if w.id == wid), None)

    def to_dict(self):
        d = asdict(self)
        d["windows"] = [w.to_dict() for w in self.windows]
        return d


@dataclass
class PingResult:
    provider: str
    account: str
    ok: bool
    message: str
    duration_s: float = 0.0
    attempts: int = 1
    verdict: str | None = None
    before: QuotaSnapshot | None = None
    after: QuotaSnapshot | None = None


@dataclass
class Event:
    type: str                    # daily_summary / alert / warn / info / model_watch / ping / rollover ...
    text: str
    level: str = "info"          # info / warn / alert
    provider: str | None = None
    account: str | None = None
    data: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)
    # 创建即定键：总线各订阅者独立线程，入库自增 id 赶不上 SSE 扇出，置顶/关闭须用预生成键
    key: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self):
        return asdict(self)