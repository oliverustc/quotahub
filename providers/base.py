"""Provider 插件接口。新增 agent 只需实现本接口并在 config.yaml 注册，core 零改动。

能力声明制：调度器按能力派发任务——
  FREE_READ   零消耗额度读取（面板/采样/校验的基础）
  PING        最小请求锚定窗口（进固定网格）
  MODEL_WATCH ping 模型退役巡检
  CHECKIN     每日签到（幂等领取，config 按账号开关）
只声明 FREE_READ 的 agent 照常展示，自动跳过 ping 网格。
"""
from __future__ import annotations

import random
import subprocess
from dataclasses import dataclass

from core.models import QuotaSnapshot, PingResult, Event

FREE_READ = "free_read"
PING = "ping"
MODEL_WATCH = "model_watch"
CHECKIN = "checkin"

# pythonw.exe 启动子进程时，避免 Windows 为后台命令创建控制台窗口。
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_PING_PROMPTS = ("hi", "hello", "hey", "ok", "1", "yo")


def pick_ping_prompt(ping_conf: dict | None = None) -> str:
    """从极简词池随机抽取 ping 文本，避免同 IP 重复发送完全相同的固定字面量。"""
    raw = (ping_conf or {}).get("prompts")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, (list, tuple)):
        pool = [str(x).strip() for x in raw if str(x).strip()]
        if pool:
            return random.choice(pool)
    return random.choice(DEFAULT_PING_PROMPTS)


@dataclass
class Account:
    id: str
    label: str
    conf: dict    # provider 私有配置，core 不解读


class Provider:
    name: str = ""
    capabilities: set[str] = set()
    anchor_tolerance_s: int = 0   # 锚定判定：前后 resets_at 差超过此值才算新窗口

    def __init__(self, conf: dict):
        self.conf = conf

    def accounts(self) -> list[Account]:
        raise NotImplementedError

    def read(self, account: Account) -> QuotaSnapshot:
        """零消耗读取。失败时返回 ok=False 的快照，不抛异常。"""
        raise NotImplementedError

    def anchor_window(self, snap: QuotaSnapshot, account: Account):
        """返回用于锚定判定的 Window（默认取 '5h'）。"""
        return snap.window("5h")

    def window_is_active(self, window, now: float) -> bool:
        """判定锚定窗口当前是否处于已激活且未过期状态。
        默认只要 resets_at > now 即视为激活；空窗会漂移 resets_at 的 provider（如 Codex）需覆写。"""
        return bool(window and window.resets_at and window.resets_at > now)

    def display_windows(self, snap: QuotaSnapshot, account: Account):
        """ping 汇报行里展示的窗口子集（默认全部）。"""
        return snap.windows

    def ping(self, account: Account, budget_start: float) -> PingResult:
        """只负责发最小请求（含重试/护栏/清理）。前后读取与判定由 core.pipeline 通用完成。"""
        raise NotImplementedError

    def watch_models(self) -> list[Event]:
        """模型退役巡检。正常返回空列表，有风险才返回告警事件。"""
        return []

    def checkin(self, account: Account) -> dict:
        """每日签到（幂等）：先查活动状态，可领才领。返回
        {status: claimed/already/unavailable/error, amount?, validity_days?, next_refresh?, message?}。
        next_refresh 为上游给出的下一窗开门时刻（epoch 秒），core 据此做窗口去重。"""
        raise NotImplementedError
