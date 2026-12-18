"""Antigravity provider：Win + 双 WSL 独立凭据账号、/usage /credits 免费读、
gemini-4-hydrogen-low 最小 ping（--settings 防扣点数 + UUID 会话精准清理）。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

from core.models import QuotaSnapshot, Window, PingResult, Event
from providers.base import Provider, Account, FREE_READ, PING, MODEL_WATCH, NO_CONSOLE_WINDOW, pick_ping_prompt
from .command import run_agy
from .reader import read_usage, read_credits, parse_iso, _parse_json_envelope
from .watch import watch_agy

H5, D7 = 18000, 604800
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _pool_of(group_name: str) -> str:
    low = (group_name or "").lower()
    if "gemini" in low:
        return "gemini"
    if "claude" in low or "gpt" in low:
        return "claude"
    return re.sub(r"[^a-z0-9]+", "-", low).strip("-") or "pool"


_POOL_CN = {"gemini": "Gemini", "claude": "Claude/GPT"}
_POOL_ORDER = {"gemini": 0, "claude": 1}


def _normalize(groups: list, account: str) -> list[Window]:
    windows = []
    for g in groups or []:
        pool = _pool_of(g.get("name"))
        for b in g.get("buckets") or []:
            w = b.get("window") or ""
            bid = str(b.get("id", ""))
            if w == "5h" or bid.endswith("-5h"):
                wid, span, wlabel = "5h", H5, "5小时"
            elif w == "weekly" or bid.endswith("-weekly"):
                wid, span, wlabel = "7d", D7, "7天"
            else:
                continue
            reset = parse_iso(b.get("reset_time")) or None
            if reset is None:
                continue   # 未激活的桶没有窗口信息，不展示
            rf = b.get("remaining_fraction")
            used = None if rf is None else max(0, min(100, round((1.0 - float(rf)) * 100)))
            windows.append(Window(id=f"{pool}-{wid}", label=f"{_POOL_CN.get(pool, pool)} {wlabel}",
                                  used_percent=used, resets_at=reset, span_seconds=span))
    windows.sort(key=lambda w: (_POOL_ORDER.get(w.id.split("-")[0], 9), w.id))
    return windows


def _settings_arg_for(cmd_prefix):
    """WSL 目标需 /mnt/c 形式路径，避免 wsl.exe 剥离双引号。"""
    if not os.path.isfile(SETTINGS_FILE):
        return None
    if (cmd_prefix[0] or "").lower().endswith("wsl.exe"):
        p = SETTINGS_FILE.replace("\\", "/")
        if len(p) >= 2 and p[1] == ":":
            p = f"/mnt/{p[0].lower()}{p[2:]}"
        return p
    return SETTINGS_FILE


def _cleanup_conversation(cmd_prefix, cid):
    """按 conversation_id 精准清理本次 ping 的 .db 与 brain 目录，绝不碰其他历史对话。"""
    if not cid or not _UUID_RE.match(cid):
        return
    try:
        if (cmd_prefix[0] or "").lower().endswith("wsl.exe") and "-d" in cmd_prefix:
            distro = cmd_prefix[cmd_prefix.index("-d") + 1]
            cmd = (
                f'rm -rf "$HOME/.gemini/antigravity-cli/conversations/{cid}.db" '
                f'"$HOME/.gemini/antigravity-cli/conversations/{cid}.db-wal" '
                f'"$HOME/.gemini/antigravity-cli/conversations/{cid}.db-shm" '
                f'"$HOME/.gemini/antigravity-cli/brain/{cid}"'
            )
            subprocess.run([cmd_prefix[0], "-d", distro, "--", "sh", "-c", cmd],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                           creationflags=NO_CONSOLE_WINDOW)
        else:
            base = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")
            for _ in range(4):
                pending = False
                for suffix in (".db", ".db-wal", ".db-shm"):
                    p = os.path.join(base, "conversations", f"{cid}{suffix}")
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pending = True
                bdir = os.path.join(base, "brain", cid)
                if os.path.isdir(bdir):
                    shutil.rmtree(bdir, ignore_errors=True)
                    if os.path.isdir(bdir):
                        pending = True
                if not pending:
                    break
                time.sleep(0.3)
    except Exception:
        pass


class AntigravityProvider(Provider):
    capabilities = {FREE_READ, PING, MODEL_WATCH}
    anchor_tolerance_s = 60

    def __init__(self, conf: dict):
        super().__init__(conf)
        self.anchor_tolerance_s = conf.get("anchor_tolerance_s", 60)

    def accounts(self) -> list[Account]:
        return [Account(id=a["id"], label=a["id"], conf=a)
                for a in self.conf.get("accounts") or []]

    def _bucket(self, account: Account) -> str:
        return account.conf.get("bucket") or "gemini"

    def anchor_window(self, snap: QuotaSnapshot, account: Account):
        return snap.window(f"{self._bucket(account)}-5h")

    def window_is_active(self, window, now: float) -> bool:
        if not window or not window.resets_at or window.resets_at <= now:
            return False
        if (window.used_percent or 0) > 0:
            return True
        # used_percent == 0 时，空窗期 /usage 会把 resets_at 漂移为 now + span（约 5h），视为未激活
        span = window.span_seconds or H5
        return abs(window.resets_at - (now + span)) > 120

    def display_windows(self, snap: QuotaSnapshot, account: Account):
        prefix = self._bucket(account) + "-"
        return [w for w in snap.windows if w.id.startswith(prefix)]

    def read(self, account: Account) -> QuotaSnapshot:
        cmd = account.conf["cmd"]
        timeout = self.conf.get("read_timeout_s", 45)
        # 同账号串行执行 /usage 与 /credits，避免 token 到期刷新时双进程并发非原子覆写 antigravity-oauth-token
        groups, l_err = read_usage(cmd, timeout)
        if l_err or not groups:
            return QuotaSnapshot(provider=self.name, account=account.id, ok=False,
                                 error=l_err or "空返回", source=f"/usage|{self._bucket(account)}")
        remaining, c_err = read_credits(cmd, timeout)
        credits = None if c_err else {"kind": "balance", "remaining": remaining}
        return QuotaSnapshot(provider=self.name, account=account.id,
                             windows=_normalize(groups, account.id), credits=credits,
                             source=f"/usage|{self._bucket(account)}")

    def ping(self, account: Account, budget_start: float) -> PingResult:
        pc = self.conf.get("ping") or {}
        retries = pc.get("retries", 2)
        retry_wait = pc.get("retry_wait_s", 30)
        budget = pc.get("budget_s", 300)
        timeout = pc.get("timeout_s", 150)
        print_timeout = pc.get("print_timeout", "120s")
        cmd_prefix = account.conf["cmd"]
        model = account.conf.get("ping_model") or self.conf.get("ping_model")
        last, t0, attempt = "", time.time(), 1
        for attempt in range(1, retries + 2):
            cid = ""
            try:
                t0 = time.time()
                prompt = pick_ping_prompt(pc)
                cmd = [*cmd_prefix, "-p", prompt, "--model", model, "--disable-slash-commands",
                       "--output-format", "json", "--print-timeout", print_timeout]
                s_arg = _settings_arg_for(cmd_prefix)
                if s_arg:
                    cmd.extend(["--settings", s_arg])
                r = run_agy(cmd, timeout=timeout)
                dt = round(time.time() - t0, 1)
                try:
                    data = _parse_json_envelope(r.stdout)
                except Exception:
                    data = None
                if isinstance(data, dict):
                    cid = data.get("conversation_id") or ""
                if r.returncode == 0 and (data is None or data.get("status", "SUCCESS") == "SUCCESS"):
                    resp = (data or {}).get("response") if isinstance(data, dict) else r.stdout
                    lines = [ln.strip() for ln in (resp or "").splitlines() if ln.strip()]
                    repl = lines[-1] if lines else "(no output)"
                    extra = f" [第{attempt}次尝试]" if attempt > 1 else ""
                    return PingResult(self.name, account.id, True,
                                      f"{account.id} OK {dt}s | {repl[:60]}{extra}",
                                      duration_s=dt, attempts=attempt)
                err_msg = (data or {}).get("error") if isinstance(data, dict) else ""
                err_tail = (err_msg or r.stderr or r.stdout or "").strip()[-120:]
                last = f"{account.id} FAIL rc={r.returncode} {dt}s | {err_tail}"
            except Exception as e:
                last = f"{account.id} ERROR {e}"
            finally:
                if cid:
                    _cleanup_conversation(cmd_prefix, cid)
            if attempt <= retries and (time.time() - budget_start) < budget:
                time.sleep(retry_wait)
            else:
                if attempt <= retries:
                    last += " [超过总时长预算，放弃重试]"
                break
        return PingResult(self.name, account.id, False, last,
                          duration_s=round(time.time() - t0, 1), attempts=attempt)

    def watch_models(self) -> list[Event]:
        return watch_agy(self.conf)


def create(conf: dict) -> Provider:
    return AntigravityProvider(conf)