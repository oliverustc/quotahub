"""Qoder CN provider：零消耗读月度套餐/加购/组织资源包桶。
无 5h 锚定窗口（额度按订阅周期重置），故只声明 FREE_READ，自动跳过 ping 网格。
会话 token 仅内存缓存（到期前复用，401 时 refresh/重交换），绝不落盘。"""
from __future__ import annotations

import os
import threading
import time
import urllib.error

from core.models import QuotaSnapshot, Window
from providers.base import Provider, Account, FREE_READ, CHECKIN
from . import reader

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MONTH = 2592000
# 上游用 9999-12-31 作"无到期"哨兵，不能当成真实重置点（2100-01-01 以上一律过滤）
NEVER_RESET_MS = 4102444800000


def _ms(v) -> int:
    return int(v) if isinstance(v, (int, float)) and v > 0 else 0


def _reset_s(ms: int):
    return ms // 1000 if 0 < ms < NEVER_RESET_MS else None


def _percent(bucket: dict):
    p = bucket.get("percentage")
    if isinstance(p, (int, float)):
        return round(p * 100, 2)
    total = bucket.get("total") or 0
    return round((bucket.get("used") or 0) / total * 100, 2) if total else None


def _values(bucket: dict):
    total = bucket.get("total") if bucket.get("total") is not None else bucket.get("cap")
    rem = bucket.get("remaining")
    if rem is None and total is not None and bucket.get("used") is not None:
        rem = total - bucket["used"]
    return rem, total, bucket.get("unit")


def normalize(usage: dict, status: dict | None, account: str) -> QuotaSnapshot:
    status = status or {}
    reset = _reset_s(_ms(status.get("nextResetAt"))) or _reset_s(_ms(usage.get("expiresAt")))
    windows = []
    for wid, label, key, span in (("plan", "套餐月度", "userQuota", MONTH),
                                  ("addon", "加购", "addOnQuota", None),
                                  ("org", "组织资源包", "orgResourcePackage", None)):
        b = usage.get(key)
        if not b:
            continue
        rem, total, unit = _values(b)
        windows.append(Window(id=wid, label=label, used_percent=_percent(b),
                              resets_at=reset if wid == "plan" else None,
                              span_seconds=span, remaining=rem, total=total, unit=unit))
    plan = status.get("userTag") or usage.get("userType")
    if status.get("orgName"):
        plan = f"{plan} · {status['orgName']}"
    return QuotaSnapshot(provider="qodercn", account=account, windows=windows,
                         plan=plan, source="openapi quota/usage")


def parse_checkin(feed: dict) -> dict:
    """纯解析活动面 → 签到判定（不触网）。CLAIM_BENEFIT 行才是每日签到；
    VIEW_DETAILS（banner）忽略。validity 仅 RELATIVE_DAYS 口径才给天数。"""
    rows = feed.get("campaigns") or (feed.get("data") or {}).get("campaigns") or []
    daily = next((c for c in rows if c.get("actionType") == "CLAIM_BENEFIT"), None)
    if not daily:
        return {"status": "unavailable", "message": "上游今日未下发签到活动"}
    end = daily.get("endAt")
    nxt = int(end) if isinstance(end, (int, float)) and end > 0 else None
    b = daily.get("benefit") or {}
    v = b.get("validity") or {}
    base = {"amount": b.get("amount"),
            "validity_days": v.get("days") if v.get("mode") == "RELATIVE_DAYS" else None,
            "next_refresh": nxt, "campaign_id": daily.get("campaignId")}
    st = daily.get("claimStatus")
    if st == "CLAIMED":
        return {**base, "status": "already"}
    if st == "CLAIMABLE":
        return {**base, "status": "claimable"}
    return {**base, "status": "unavailable", "message": f"活动状态 {st}"}


class QoderCNProvider(Provider):
    capabilities = {FREE_READ, CHECKIN}

    def __init__(self, conf: dict):
        super().__init__(conf)
        self._sessions: dict[str, dict] = {}
        self._acct_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _acct_lock(self, acct_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._acct_locks.get(acct_id)
            if lock is None:
                lock = threading.Lock()
                self._acct_locks[acct_id] = lock
            return lock

    def accounts(self) -> list[Account]:
        return [Account(id=a["id"], label=a["id"], conf=a)
                for a in self.conf.get("accounts") or []]

    def _env_path(self) -> str:
        p = self.conf.get("env_file") or ".env"
        return p if os.path.isabs(p) else os.path.join(ROOT, p)

    def _session(self, acct_id: str, pat: str, timeout: float) -> dict:
        with self._acct_lock(acct_id):
            sess = self._sessions.get(acct_id)
            if sess and sess["exp"] > time.time() + 60:
                return sess
            machine = reader.machine_identity()
            jt = reader.exchange(pat, machine, timeout)
            sess = {"sot": jt.get("securityOauthToken") or "",
                    "rt": jt.get("refreshToken") or "",
                    "exp": _ms(jt.get("expireTime")) / 1000,
                    "uid": jt.get("id") or "", "machine": machine}
            if not sess["sot"]:
                raise ValueError("jobToken 交换未返回 securityOauthToken")
            self._sessions[acct_id] = sess
            return sess

    def _renew(self, acct_id: str, pat: str, old: dict, timeout: float) -> dict:
        with self._acct_lock(acct_id):
            cur = self._sessions.get(acct_id)
            if cur and cur["sot"] and cur["sot"] != old["sot"] and cur["exp"] > time.time() + 60:
                return cur
            try:
                jt = reader.refresh(pat, old["sot"], old["rt"], old["machine"], timeout)
                if not jt.get("securityOauthToken"):
                    raise ValueError("refresh 无 token")
            except Exception:
                jt = reader.exchange(pat, old["machine"], timeout)
            sess = {"sot": jt.get("securityOauthToken") or "",
                    "rt": jt.get("refreshToken") or old["rt"],
                    "exp": _ms(jt.get("expireTime")) / 1000,
                    "uid": jt.get("id") or old["uid"], "machine": old["machine"]}
            if not sess["sot"]:
                raise ValueError("jobToken 续期未返回 securityOauthToken")
            self._sessions[acct_id] = sess
            return sess

    def read(self, account: Account) -> QuotaSnapshot:
        timeout = self.conf.get("read_timeout_s", 20)
        token_env = account.conf.get("token_env") or ""
        env_path = self._env_path()
        try:
            pat = reader.load_env(env_path).get(token_env)
            if not pat:
                return QuotaSnapshot(provider=self.name, account=account.id, ok=False,
                                     error=f"{os.path.basename(env_path)} 缺少 {token_env}",
                                     source="openapi quota/usage")
            sess = self._session(account.id, pat, timeout)
            try:
                usage = reader.quota_usage(sess["sot"], timeout)
            except urllib.error.HTTPError as e:
                if e.code not in (401, 403):
                    raise
                sess = self._renew(account.id, pat, sess, timeout)
                usage = reader.quota_usage(sess["sot"], timeout)
            try:
                status = reader.user_status(usage.get("userId") or sess["uid"],
                                            sess["machine"], timeout)
            except Exception:
                status = None   # 套餐/重置时间降级：用 quota 自带 expiresAt
            snap = normalize(usage, status, account.id)
            snap.provider = self.name
            return snap
        except urllib.error.HTTPError as e:
            detail = e.read(200).decode("utf-8", "replace")[:160]
            return QuotaSnapshot(provider=self.name, account=account.id, ok=False,
                                 error=f"HTTP {e.code} {detail}", source="openapi quota/usage")
        except Exception as e:
            return QuotaSnapshot(provider=self.name, account=account.id, ok=False,
                                 error=f"{type(e).__name__}: {e}", source="openapi quota/usage")

    def checkin(self, account: Account) -> dict:
        timeout = self.conf.get("read_timeout_s", 20)
        token_env = account.conf.get("token_env") or ""
        env_path = self._env_path()
        pat = reader.load_env(env_path).get(token_env)
        if not pat:
            return {"status": "error", "message": f"{os.path.basename(env_path)} 缺少 {token_env}"}
        try:
            sess = self._session(account.id, pat, timeout)
            try:
                feed = reader.campaigns(sess["sot"], timeout)
            except urllib.error.HTTPError as e:
                if e.code not in (401, 403):
                    raise
                sess = self._renew(account.id, pat, sess, timeout)
                feed = reader.campaigns(sess["sot"], timeout)
            d = parse_checkin(feed)
            if d["status"] != "claimable":
                return {k: v for k, v in d.items() if k != "campaign_id"}
            try:
                data = reader.claim(sess["sot"], d["campaign_id"], timeout)
            except urllib.error.HTTPError as e:
                if e.code == 409:   # 重复领取幂等：已领过
                    return {"status": "already", "amount": d["amount"],
                            "validity_days": d["validity_days"], "next_refresh": d["next_refresh"]}
                raise
            out = {"amount": d["amount"], "validity_days": d["validity_days"],
                   "next_refresh": d["next_refresh"]}
            if str(data.get("status") or "") == "CLAIMED":
                return {**out, "status": "claimed"}
            return {**out, "status": "error", "message": f"领取未完成（上游状态 {data.get('status')}）"}
        except urllib.error.HTTPError as e:
            detail = e.read(200).decode("utf-8", "replace")[:160]
            return {"status": "error", "message": f"HTTP {e.code} {detail}"}
        except Exception as e:
            return {"status": "error", "message": f"{type(e).__name__}: {e}"}


def create(conf: dict) -> Provider:
    return QoderCNProvider(conf)
