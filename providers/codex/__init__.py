"""Codex provider：双账号（独立 CODEX_HOME）、免费 RPC 读数、gpt-6-luna 最小 ping、重置卡。"""
from __future__ import annotations

import os
import subprocess
import time

from core.models import QuotaSnapshot, Window, PingResult, Event
from providers.base import Provider, Account, FREE_READ, PING, MODEL_WATCH, NO_CONSOLE_WINDOW, pick_ping_prompt
from .rpc import read_limits
from .watch import watch_codex

def _window_label(minutes, slot):
    if not minutes:
        return slot, "主窗口" if slot == "primary" else "次窗口"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days}d", f"{days}天"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}h", f"{hours}小时"
    return f"{minutes}m", f"{minutes}分钟"


def _normalize(res: dict, account: str) -> QuotaSnapshot:
    legacy = res.get("rateLimits") or {}
    buckets = dict(res.get("rateLimitsByLimitId") or {})
    legacy_id = legacy.get("limitId") or "codex"
    if legacy:
        buckets.setdefault(legacy_id, legacy)
    default_bucket = buckets.pop("codex", {})
    windows = []
    for limit_id, bucket in [("codex", default_bucket), *buckets.items()]:
        used_ids = set()
        for slot in ("primary", "secondary"):
            data = bucket.get(slot)
            if data is None:
                continue
            minutes = data.get("windowDurationMins")
            wid, label = _window_label(minutes, slot)
            if wid in used_ids:
                wid = f"{wid}:{slot}"
            used_ids.add(wid)
            if limit_id != "codex":
                wid = f"{limit_id}:{wid}"
                label = f"{bucket.get('limitName') or limit_id} · {label}"
            windows.append(Window(id=wid, label=label, used_percent=data.get("usedPercent"),
                                  resets_at=data.get("resetsAt"),
                                  span_seconds=minutes * 60 if minutes else None))

    rc = res.get("rateLimitResetCredits") or {}
    details = rc.get("credits")
    cards = None if details is None else [
        {"id": c.get("id"), "title": c.get("title"), "granted_at": c.get("grantedAt"),
         "expires_at": c.get("expiresAt"), "status": c.get("status")} for c in details
    ]
    credits = {"kind": "cards", "available": rc.get("availableCount"), "cards": cards}
    return QuotaSnapshot(provider="codex", account=account, windows=windows,
                         credits=credits, plan=default_bucket.get("planType") or legacy.get("planType"),
                         source="app-server RPC")


class CodexProvider(Provider):
    capabilities = {FREE_READ, PING, MODEL_WATCH}
    anchor_tolerance_s = 0   # 与原 codex_ping 一致：resetsAt 变化即视为新窗口

    def accounts(self) -> list[Account]:
        return [Account(id=a["id"], label=a["id"], conf=a)
                for a in self.conf.get("accounts") or []]

    def window_is_active(self, window, now: float) -> bool:
        # Codex 空窗时服务端会把 resetsAt 漂移成 now+5h，只有已产生消耗才算真正激活
        return bool(window and window.resets_at and window.resets_at > now
                    and (window.used_percent or 0) > 0)

    def read(self, account: Account) -> QuotaSnapshot:
        home = os.path.expanduser(account.conf.get("codex_home") or "~/.codex")
        res, err = read_limits(self.conf["exe"], home, self.conf.get("read_timeout_s", 90))
        if err or not res:
            return QuotaSnapshot(provider=self.name, account=account.id, ok=False,
                                 error=err or "空返回", source="app-server RPC")
        snap = _normalize(res, account.id)
        snap.provider = self.name
        return snap

    def ping(self, account: Account, budget_start: float) -> PingResult:
        pc = self.conf.get("ping") or {}
        retries = pc.get("retries", 2)
        retry_wait = pc.get("retry_wait_s", 60)
        budget = pc.get("budget_s", 600)
        timeout = pc.get("timeout_s", 300)
        model = account.conf.get("ping_model") or self.conf.get("ping_model")
        env = dict(os.environ)
        env["CODEX_HOME"] = os.path.expanduser(account.conf.get("codex_home") or "~/.codex")
        last, t0, attempt = "", time.time(), 1
        for attempt in range(1, retries + 2):
            try:
                t0 = time.time()
                prompt = pick_ping_prompt(pc)
                r = subprocess.run(
                    [self.conf["exe"], "exec", prompt, "--ephemeral", "--skip-git-repo-check",
                     "-c", f"model={model}"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout,
                    cwd=os.path.expanduser("~"), env=env,
                    creationflags=NO_CONSOLE_WINDOW)
                dt = round(time.time() - t0, 1)
                if r.returncode == 0:
                    tail = (r.stdout or r.stderr or "").strip().splitlines()
                    repl = tail[-1] if tail else "(no output)"
                    extra = f" [第{attempt}次尝试]" if attempt > 1 else ""
                    return PingResult(self.name, account.id, True,
                                      f"{account.id} OK {dt}s | {repl[:60]}{extra}",
                                      duration_s=dt, attempts=attempt)
                last = f"{account.id} FAIL rc={r.returncode} {dt}s | {(r.stderr or '')[-100:]}"
            except Exception as e:
                last = f"{account.id} ERROR {e}"
            if attempt <= retries and (time.time() - budget_start) < budget:
                time.sleep(retry_wait)
            else:
                if attempt <= retries:
                    last += " [超过总时长预算，放弃重试]"
                break
        return PingResult(self.name, account.id, False, last,
                          duration_s=round(time.time() - t0, 1), attempts=attempt)

    def watch_models(self) -> list[Event]:
        return watch_codex(self.conf)


def create(conf: dict) -> Provider:
    return CodexProvider(conf)
