"""通用编排：ping 网格（前查→并行 ping→后查→判定）、静默采样、模型巡检。
只依赖 Provider 接口与能力声明，不认识任何具体 agent。"""
from __future__ import annotations

import datetime
import logging
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from . import analysis
from .models import QuotaSnapshot, Event, PingResult
from providers.base import FREE_READ, PING, MODEL_WATCH, CHECKIN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CHECKIN_LEASE_S = 120


def _parse_range(val, default: tuple[float, float]) -> tuple[float, float]:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        v = max(0.0, float(val))
        return (v, v)
    if isinstance(val, (list, tuple)) and len(val) == 2:
        lo, hi = max(0.0, float(val[0])), max(0.0, float(val[1]))
        return (min(lo, hi), max(lo, hi))
    return default


def _fmt(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"


def _windows_text(provider, snap, account) -> str:
    ws = provider.display_windows(snap, account)
    return " ".join(f"{w.label} 剩{'-' if w.used_percent is None else str(round(100 - w.used_percent)) + '%'}→{_fmt(w.resets_at)}"
                    for w in ws)


def _verdict(provider, account, pre, post) -> str:
    pw = provider.anchor_window(pre, account) if pre and pre.ok else None
    qw = provider.anchor_window(post, account) if post and post.ok else None
    pr = pw.resets_at if pw else None
    qr = qw.resets_at if qw else None
    if not qr:
        if post and post.ok:
            return "窗口未激活"
        return "状态未知"
    if pr is None:
        return "状态未知"
    if pr == 0 or abs(qr - pr) > provider.anchor_tolerance_s:
        return "锚定✔ 新窗口"
    return "窗口未过期(无需锚定)"


class Pipeline:
    def __init__(self, providers, store, bus, conf):
        self.providers = providers
        self.store = store
        self.bus = bus
        self.conf = conf
        self._checkin_lock = threading.Lock()

    def _targets(self, capability):
        return [(p, a) for p in self.providers if capability in p.capabilities for a in p.accounts()]

    def _ingest(self, provider, account, snap, count_rollover=True):
        if getattr(snap, "ignored", False):
            return
        with self.store.transaction():
            prev = self.store.latest(provider=provider.name, account=account.id, ok_only=True)
            self.store.add_snapshot(snap)
            if not snap.ok:
                return
            if prev and prev[0]["ts"] > snap.fetched_at:
                return
            events = analysis.after_snapshot(self.store, snap, prev, self.conf, count_rollover)
        for event in events:
            self.bus.publish(event)

    def _read_targets(self, targets, stagger_s: tuple[float, float] | None = None,
                      sleep_fn=time.sleep) -> list[QuotaSnapshot]:
        if not targets:
            return []
        if not stagger_s or stagger_s[1] <= 0:
            with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                futs = [ex.submit(p.read, a) for p, a in targets]
                snaps = []
                for (p, a), f in zip(targets, futs):
                    try:
                        snap = f.result()
                    except Exception as e:
                        snap = QuotaSnapshot(p.name, a.id, ok=False, error=str(e))
                    self._ingest(p, a, snap)
                    snaps.append(snap)
            return snaps

        # 跨 provider 并行，同 provider 内随机顺序错峰读取，打破同 IP 并发采样指纹
        lo, hi = min(stagger_s[0], stagger_s[1]), max(stagger_s[0], stagger_s[1])
        by_provider: dict[str, list[tuple]] = {}
        for p, a in targets:
            by_provider.setdefault(p.name, []).append((p, a))

        def run_group(group: list[tuple]) -> dict[tuple[str, str], QuotaSnapshot]:
            order = list(group)
            if len(order) > 1:
                random.shuffle(order)
            out = {}
            for idx, (p, a) in enumerate(order):
                if idx > 0:
                    delay = random.uniform(lo, hi)
                    if delay > 0:
                        sleep_fn(delay)
                try:
                    snap = p.read(a)
                except Exception as e:
                    snap = QuotaSnapshot(p.name, a.id, ok=False, error=str(e))
                self._ingest(p, a, snap)
                out[(p.name, a.id)] = snap
            return out

        results_map: dict[tuple[str, str], QuotaSnapshot] = {}
        with ThreadPoolExecutor(max_workers=len(by_provider)) as ex:
            futs = [ex.submit(run_group, grp) for grp in by_provider.values()]
            for f in futs:
                results_map.update(f.result())
        return [results_map[(p.name, a.id)] for p, a in targets]

    def read_all(self, stagger_s: tuple[float, float] | None = None,
                 sleep_fn=time.sleep) -> list[QuotaSnapshot]:
        return self._read_targets(self._targets(FREE_READ), stagger_s=stagger_s, sleep_fn=sleep_fn)

    def sample(self, sleep_fn=time.sleep):
        """静默采样：只更新状态/计数/阈值，不产生每日汇总。顺带兜底签到。"""
        sample_conf = (self.conf.get("jobs") or {}).get("sample") or {}
        raw_stagger = sample_conf.get("stagger_s")
        stagger = _parse_range(raw_stagger, (0.0, 0.0)) if raw_stagger is not None else None
        self.read_all(stagger_s=stagger, sleep_fn=sleep_fn)
        self.checkin()

    def _ping_one(self, provider, account, start, preflight=None, allow_reanchor=True, *,
                  skip_if_active: bool = False, wait_expire_max_s: float = 180.0,
                  post_expire_delay_s: tuple[float, float] = (20.0, 120.0),
                  sleep_fn=time.sleep):
        pre = preflight if preflight is not None else provider.read(account)
        self._ingest(provider, account, pre)
        if getattr(pre, "ignored", False):
            return PingResult(provider.name, account.id, True,
                              f"{account.id} 已忽略，跳过 ping",
                              verdict="已忽略(跳过)", attempts=0, before=pre, after=pre)
        if not allow_reanchor:
            w = provider.anchor_window(pre, account)
            if not w or not w.resets_at or w.resets_at <= time.time():
                res = PingResult(provider.name, account.id, False,
                                 f"{account.id} 窗口已过期，跳过手动 ping", attempts=0)
                self._record_ping(res)
                return res
        if skip_if_active and pre.ok:
            w = provider.anchor_window(pre, account)
            now = time.time()
            if provider.window_is_active(w, now):
                rem = w.resets_at - now
                if rem <= wait_expire_max_s:
                    lo, hi = _parse_range(post_expire_delay_s, (20.0, 120.0))
                    wait_s = max(0.0, rem) + (random.uniform(lo, hi) if hi > 0 else 0.0)
                    if wait_s > 0:
                        sleep_fn(wait_s)
                    start = time.time()
                else:
                    verdict = "窗口未过期(跳过)"
                    msg = f"{account.id} 窗口未过期，跳过 ping | {_windows_text(provider, pre, account)} | {verdict}"
                    res = PingResult(provider.name, account.id, True, msg,
                                     verdict=verdict, attempts=0, before=pre, after=pre)
                    self._record_ping(res)
                    return res
        res = provider.ping(account, start)
        post = provider.read(account)
        res.before, res.after = pre, post
        res.verdict = _verdict(provider, account, pre, post)
        if post.ok:
            res.message += f" | {_windows_text(provider, post, account)} | {res.verdict}"
        else:
            res.message += " | 窗口读取失败 | 状态未知"
        # ping 自己锚定的新窗口只写基线，不计轮转（避免下一轮采样重复计数）
        self._ingest(provider, account, post, count_rollover=False)
        self._record_ping(res)
        return res

    def ping_account(self, provider, account, *, skip_if_active: bool = True,
                     allow_reanchor: bool = True, wait_expire_max_s: float = 180.0,
                     post_expire_delay_s: tuple[float, float] = (20.0, 120.0),
                     sleep_fn=time.sleep) -> PingResult:
        """单账号执行一轮 ping（供动态链式调度调用）。"""
        try:
            return self._ping_one(
                provider, account, time.time(),
                allow_reanchor=allow_reanchor,
                skip_if_active=skip_if_active,
                wait_expire_max_s=wait_expire_max_s,
                post_expire_delay_s=post_expire_delay_s,
                sleep_fn=sleep_fn,
            )
        except Exception as e:
            failed = PingResult(provider.name, account.id, False, f"{account.id} ERROR {e}",
                                verdict="状态未知")
            self._record_ping(failed)
            return failed

    def _record_ping(self, res):
        self.store.add_ping(res)
        self.bus.publish(Event("ping", res.message, level="info" if res.ok else "warn",
                               provider=res.provider, account=res.account,
                               data={"ok": res.ok, "verdict": res.verdict}))

    def ping_grid(self, only_accounts: set[str] | None = None, *,
                  preflight: dict[tuple[str, str], QuotaSnapshot] | None = None,
                  allow_reanchor: bool = True):
        start = time.time()
        targets = [(p, a) for p, a in self._targets(PING)
                   if (only_accounts is None or a.id in only_accounts)
                   and (preflight is None or (p.name, a.id) in preflight)]
        results = []
        if targets:
            # 全部账号一层并行：任一账号超时不推迟其他账号的锚定时刻
            with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                futs = [ex.submit(self._ping_one, p, a, start,
                                  (preflight or {}).get((p.name, a.id)), allow_reanchor)
                        for p, a in targets]
                for (p, a), f in zip(targets, futs):
                    try:
                        results.append(f.result())
                    except Exception as e:
                        failed = PingResult(p.name, a.id, False, f"{a.id} ERROR {e}",
                                            verdict="状态未知")
                        results.append(failed)
                        self._record_ping(failed)
        elapsed = round(time.time() - start, 1)
        self.bus.publish(Event("info", f"⏱ 本轮并行耗时 {elapsed}s（{len(targets)} 个账号同时执行）"))
        order = [(p.name, a.id) for p, a in targets]
        summary = analysis.drain_summary(self.store, order)
        if summary:
            self.bus.publish(Event("daily_summary", f"📊 {summary}", data={"summary": summary}))
        return results

    def finish_round(self, order: list[tuple[str, str]] | None = None):
        """一轮动态 ping 全部账号收尾：补读非 PING provider + 增量汇总 + 推送飞书卡片图。"""
        if order is None:
            order = [(p.name, a.id) for p, a in self._targets(PING)]
        summary = analysis.drain_summary(self.store, order)
        if summary:
            self.bus.publish(Event("daily_summary", f"📊 {summary}", data={"summary": summary}))
        non_ping = [(p, a) for p, a in self._targets(FREE_READ) if PING not in p.capabilities]
        if non_ping:
            self._read_targets(non_ping)
        self.push_card()

    def ping_grid_with_card(self):
        self.ping_grid()
        # 推图前补读非 PING provider（如 qodercn），零消耗且不推迟 ping 锚定时刻
        non_ping = [(p, a) for p, a in self._targets(FREE_READ) if PING not in p.capabilities]
        if non_ping:
            self._read_targets(non_ping)
        self.push_card()

    def push_card(self, publish: bool = True) -> str | None:
        """渲染手机额度卡片并归档；publish 时发 card 事件，由通知器送飞书图片。"""
        try:
            from .card import render
            from .summary import build_summary

            img = render(build_summary(self.providers, self.store))
            out_dir = os.path.join(ROOT, self.conf.get("data_dir") or "data", "cards")
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, "latest.png")
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            try:
                img.save(tmp, format="PNG")
                os.replace(tmp, path)
            except Exception:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                raise
        except Exception as e:
            message = f"额度卡片渲染失败：{type(e).__name__}: {e}"
            logging.getLogger(__name__).warning("%s", message)
            self.bus.publish(Event("warn", message, level="warn"))
            return None
        if publish:
            self.bus.publish(Event("card", f"额度卡片已生成 {path}", data={"path": path}))
        return path

    def watch(self):
        for p in self.providers:
            if MODEL_WATCH not in p.capabilities:
                continue
            try:
                for ev in p.watch_models():
                    self.bus.publish(ev)
            except Exception as e:
                self.bus.publish(Event("model_watch", f"[{p.name} 模型哨兵] ⚠️ 巡检异常: {e}",
                                       level="warn", provider=p.name))

    def checkin(self):
        """每日签到：只处理 config 开启 checkin 的账号。幂等——上游 next_refresh 之前不重复尝试。
        进程内互斥 + SQLite 租约锁防跨进程并发；事务内合并状态防覆盖。"""
        if not self._checkin_lock.acquire(blocking=False):
            return
        try:
            for p in self.providers:
                if CHECKIN not in p.capabilities:
                    continue
                for a in p.accounts():
                    if not a.conf.get("checkin"):
                        continue
                    self._checkin_one(p, a)
        finally:
            self._checkin_lock.release()

    def _checkin_one(self, p, a):
        kid = f"{p.name}/{a.id}"
        token = uuid.uuid4().hex
        now = time.time()
        with self.store.transaction():
            state = self.store.kv_get("checkin", {})
            prev = state.get(kid) or {}
            if prev.get("status") in ("claimed", "already") and (prev.get("next_refresh") or 0) > now:
                return   # 本窗已领且未翻页
            inflight = self.store.kv_get("checkin_inflight", {})
            cur_lease = inflight.get(kid)
            if isinstance(cur_lease, dict) and (cur_lease.get("until") or 0) > now:
                return   # 另一进程/线程正在执行该账号签到
            inflight[kid] = {"token": token, "until": now + _CHECKIN_LEASE_S}
            self.store.kv_set("checkin_inflight", inflight)

        try:
            res = p.checkin(a)
        except Exception as e:
            res = {"status": "error", "message": f"{type(e).__name__}: {e}"}

        done_at = time.time()
        event = None
        with self.store.transaction():
            inflight = self.store.kv_get("checkin_inflight", {})
            if (inflight.get(kid) or {}).get("token") == token:
                inflight.pop(kid, None)
                self.store.kv_set("checkin_inflight", inflight)

            state = self.store.kv_get("checkin", {})
            cur = state.get(kid) or {}
            # 同窗已记录 claimed 时，不被后到的 already 降级覆盖
            if (res.get("status") == "already"
                    and cur.get("status") == "claimed"
                    and (cur.get("next_refresh") or 0) > done_at):
                return
            state[kid] = {**res, "ts": done_at}
            self.store.kv_set("checkin", state)

            if res.get("status") == "claimed":
                amt = res.get("amount")
                vd = f"（{res['validity_days']} 天有效）" if res.get("validity_days") else ""
                event = Event("checkin", f"{a.id} 签到 +{amt} credits{vd}",
                              provider=p.name, account=a.id, data=res)
            elif res.get("status") == "error":
                # 同一错误持续时只报一次，避免每轮采样刷屏
                if cur.get("status") != "error" or cur.get("message") != res.get("message"):
                    event = Event("checkin", f"{a.id} 签到失败：{res.get('message')}",
                                  level="warn", provider=p.name, account=a.id, data=res)
        if event is not None:
            self.bus.publish(event)
