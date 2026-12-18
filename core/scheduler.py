"""APScheduler 调度：任务全部来自 config，按能力派发到 pipeline。
支持两种 ping_grid 模式：
  1. 动态链式模式（配置 root_window）：每日在 root_window 内为同 provider 多账号独立抽根
     （保证最小间距），每轮按各账号真实 resets_at + 随机延迟动态预约下一轮，并支持重启自恢复。
  2. 经典固定网格模式（仅配置 cron）：沿用 CronTrigger 全量触发，保持向后兼容。
"""
from __future__ import annotations

import datetime
import logging
import random
import re
import threading
import time

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from core.models import QuotaSnapshot, Window
from core.pipeline import _parse_range
from providers.base import PING

_LOG = logging.getLogger(__name__)


def _parse_hhmm(text: str) -> tuple[int, int]:
    parts = str(text).strip().split(":")
    return int(parts[0]), int(parts[1])


def _day_ts(day: datetime.date, hhmm: str, tz) -> float:
    h, m = _parse_hhmm(hhmm)
    return datetime.datetime(day.year, day.month, day.day, h, m, tzinfo=tz).timestamp()


def _safe_id(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", text)


def sample_root_times(n: int, start_ts: float, end_ts: float,
                      min_gap_s: float = 180.0, rng: random.Random | None = None) -> list[float]:
    """在 [start_ts, end_ts] 内为 n 个账号抽取随机触发时刻：
    严格保证任意两号间隔 >= min(min_gap_s, span / n)，且每天先后顺序与间隔全部随机。"""
    if n <= 0:
        return []
    r = rng or random
    span = max(0.0, float(end_ts) - float(start_ts))
    if n == 1 or span <= 0.0:
        return [start_ts + (r.uniform(0.0, span) if span > 0 else 0.0) for _ in range(n)]
    eff_gap = min(max(0.0, float(min_gap_s)), span / n)
    slack = max(0.0, span - eff_gap * (n - 1))
    us = sorted(r.uniform(0.0, slack) for _ in range(n))
    times = [start_ts + u + i * eff_gap for i, u in enumerate(us)]
    r.shuffle(times)
    return times


def _avoid_collision(target_ts: float, existing: list[float],
                     gap_range: tuple[float, float], rng: random.Random | None = None) -> float:
    """只往后顺延，确保同 provider 两次 ping 至少相隔 gap_range[0]，绝不提前到 resets_at 之前。"""
    r = rng or random
    lo, hi = min(gap_range[0], gap_range[1]), max(gap_range[0], gap_range[1])
    if lo <= 0 and hi <= 0:
        return target_ts
    ts = float(target_ts)
    ordered = sorted(existing)
    for _ in range(len(ordered) + 2):
        bumped = False
        for t in ordered:
            if abs(ts - t) < lo:
                ts = max(ts, t) + (r.uniform(lo, hi) if hi > lo else lo)
                bumped = True
                break
        if not bumped:
            break
    return ts


class Scheduler:
    def __init__(self, pipeline, store, conf, *, now_fn=None, rng: random.Random | None = None):
        self.pipeline = pipeline
        self.store = store
        self.conf = conf
        self._now_fn = now_fn or time.time
        self._rng = rng or random.Random()
        self._plan_lock = threading.Lock()
        self._tz = datetime.datetime.now().astimezone().tzinfo
        self.sched = BackgroundScheduler(timezone=self._tz)

        jobs = conf.get("jobs") or {}
        pg = jobs.get("ping_grid") or {}
        self._pg_conf = pg
        if pg.get("root_window"):
            self._setup_dynamic_ping(pg)
        else:
            for i, expr in enumerate(pg.get("cron") or []):
                self.sched.add_job(pipeline.ping_grid_with_card,
                                   CronTrigger.from_crontab(expr, timezone=self._tz),
                                   id=f"ping_grid_{i}", name=f"ping 网格 {expr}",
                                   misfire_grace_time=300, coalesce=True, max_instances=1)

        sample = jobs.get("sample") or {}
        if sample.get("interval_minutes"):
            jitter = int(sample["jitter_s"]) if sample.get("jitter_s") else None
            self.sched.add_job(
                self._run_sample,
                IntervalTrigger(minutes=sample["interval_minutes"], jitter=jitter, timezone=self._tz),
                id="sample", name="静默采样", misfire_grace_time=300,
                coalesce=True, max_instances=1,
            )

        for i, expr in enumerate((jobs.get("model_watch") or {}).get("cron") or []):
            self.sched.add_job(pipeline.watch, CronTrigger.from_crontab(expr, timezone=self._tz),
                               id=f"model_watch_{i}", name=f"模型哨兵 {expr}",
                               misfire_grace_time=600, coalesce=True, max_instances=1)

        for i, expr in enumerate((jobs.get("checkin") or {}).get("cron") or []):
            self.sched.add_job(pipeline.checkin, CronTrigger.from_crontab(expr, timezone=self._tz),
                               id=f"checkin_{i}", name=f"每日签到 {expr}",
                               misfire_grace_time=1800, coalesce=True, max_instances=1)

        self.sched.add_job(lambda: store.prune(conf.get("snapshot_retention_days", 30)),
                           CronTrigger.from_crontab("30 4 * * *", timezone=self._tz),
                           id="prune", name="历史清理", misfire_grace_time=3600)

    # ---------- 动态链式 ping 调度 ----------

    def _now_dt(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self._now_fn(), tz=self._tz)

    def _ping_targets(self) -> list[tuple]:
        return [(p, a) for p in self.pipeline.providers if PING in p.capabilities for a in p.accounts()]

    def _run_sample(self):
        self.pipeline.sample()
        rw = self._pg_conf.get("root_window")
        if rw and len(rw) == 2:
            now_dt = self._now_dt()
            root_end_ts = _day_ts(now_dt.date(), rw[1], self._tz)
            if now_dt.timestamp() >= root_end_ts - 15:
                try:
                    self.recover_today(now_dt.date())
                except Exception as e:
                    _LOG.warning("recover_today after sample failed: %s", e)

    def _setup_dynamic_ping(self, pg: dict):
        rw = pg.get("root_window")
        h, m = _parse_hhmm(rw[0])
        # 在根窗口开始前 5 分钟规划当天首轮随机时刻
        plan_dt = datetime.datetime(2000, 1, 1, h, m) - datetime.timedelta(minutes=5)
        self.sched.add_job(
            self.plan_day,
            CronTrigger(hour=plan_dt.hour, minute=plan_dt.minute, timezone=self._tz),
            id="ping_plan_daily",
            name=f"每日 ping 规划 ({rw[0]}~{rw[1]})",
            misfire_grace_time=600, coalesce=True, max_instances=1,
        )
        self.bootstrap_today()

    def _load_plan(self, day_str: str) -> dict:
        plan = self.store.kv_get("ping_plan", {})
        if not isinstance(plan, dict) or plan.get("date") != day_str:
            plan = {"date": day_str, "accounts": {}, "card_sent_rounds": []}
        plan.setdefault("accounts", {})
        plan.setdefault("card_sent_rounds", [])
        return plan

    def _existing_provider_times(self, provider_name: str, day_str: str,
                                 exclude_id: str | None = None) -> list[float]:
        prefix = f"ping_{day_str}_"
        out = []
        for j in self.sched.get_jobs():
            if not j.id.startswith(prefix) or j.id == exclude_id:
                continue
            if f"_{_safe_id(provider_name)}_" not in j.id:
                continue
            dt = getattr(j, "next_run_time", None) or getattr(j.trigger, "run_date", None)
            if dt is not None:
                out.append(dt.timestamp())
        return out

    def _schedule_account_job(self, provider, account, day_str: str, round_no: int, run_ts: float):
        jid = f"ping_{day_str}_r{round_no}_{_safe_id(provider.name)}_{_safe_id(account.id)}"
        run_dt = datetime.datetime.fromtimestamp(run_ts, tz=self._tz)
        self.sched.add_job(
            self._run_account_ping,
            DateTrigger(run_date=run_dt, timezone=self._tz),
            args=[provider, account, day_str, round_no, jid],
            id=jid,
            name=f"ping {provider.name}/{account.id} 第{round_no}轮",
            misfire_grace_time=600,
            replace_existing=True,
            max_instances=1,
        )
        return jid

    def _latest_anchor_resets_at(self, provider, account) -> float | None:
        rows = self.store.latest(provider=provider.name, account=account.id, ok_only=True)
        windows = [
            Window(
                id=r["window_id"], label=r.get("label") or r["window_id"],
                used_percent=r.get("used_percent"), resets_at=r.get("resets_at"),
                span_seconds=r.get("span_seconds"),
            )
            for r in rows if r.get("window_id")
        ]
        if not windows:
            return None
        snap = QuotaSnapshot(provider=provider.name, account=account.id, windows=windows)
        w = provider.anchor_window(snap, account)
        return w.resets_at if (w and w.resets_at) else None

    def plan_day(self, day: datetime.date | None = None) -> dict[str, float]:
        """为指定日期规划所有 PING 账号的第 1 轮随机根时刻（同 provider 账号间满足 min_gap_s）。"""
        pg = self._pg_conf
        rw = pg.get("root_window")
        if not rw or len(rw) != 2:
            return {}
        now_dt = self._now_dt()
        target_day = day or now_dt.date()
        day_str = target_day.isoformat()
        start_ts = _day_ts(target_day, rw[0], self._tz)
        end_ts = _day_ts(target_day, rw[1], self._tz)
        if end_ts < start_ts:
            end_ts = start_ts
        min_gap_s = float(pg.get("min_gap_s", 180))

        targets = self._ping_targets()
        by_provider: dict[str, list[tuple]] = {}
        for p, a in targets:
            by_provider.setdefault(p.name, []).append((p, a))

        scheduled: dict[str, float] = {}
        with self._plan_lock:
            plan = self._load_plan(day_str)
            now_ts = self._now_fn()
            eff_start = max(start_ts, now_ts + 5.0) if target_day == now_dt.date() else start_ts
            eff_end = max(eff_start, end_ts)
            for pname, grp in by_provider.items():
                pending = [(p, a) for p, a in grp
                           if (plan["accounts"].get(f"{p.name}/{a.id}") or {}).get("round", 0) == 0]
                if not pending:
                    continue
                times = sample_root_times(len(pending), eff_start, eff_end, min_gap_s, rng=self._rng)
                for (p, a), ts in zip(pending, times):
                    self._schedule_account_job(p, a, day_str, 1, ts)
                    scheduled[f"{p.name}/{a.id}"] = ts
            self.store.kv_set("ping_plan", plan)
        return scheduled

    def bootstrap_today(self) -> dict[str, float]:
        """启动时初始化/恢复当天动态排班：
        - 早于根窗口结束：规划首轮随机根；
        - 白天重启：读库中最新 resets_at 为未跑满的账号自动补排下一轮，不丢链。"""
        pg = self._pg_conf
        rw = pg.get("root_window")
        if not rw or len(rw) != 2:
            return {}
        now_dt = self._now_dt()
        today = now_dt.date()
        now_ts = now_dt.timestamp()
        root_end_ts = _day_ts(today, rw[1], self._tz)
        if now_ts < root_end_ts - 15:
            return self.plan_day(today)
        return self.recover_today(today)

    def recover_today(self, day: datetime.date | None = None) -> dict[str, float]:
        """白天重启自恢复：根据库中各账号最新 resets_at 补排当天剩余轮次。"""
        pg = self._pg_conf
        now_dt = self._now_dt()
        today = day or now_dt.date()
        day_str = today.isoformat()
        now_ts = now_dt.timestamp()
        rounds_per_day = int(pg.get("rounds_per_day", 4))
        cutoff_ts = _day_ts(today, pg.get("cutoff_time") or "21:30", self._tz)
        if now_ts >= cutoff_ts:
            return {}
        delay_range = _parse_range(pg.get("followup_delay_s"), (20.0, 120.0))
        gap_range = _parse_range(pg.get("followup_min_gap_s"), (30.0, 90.0))

        scheduled: dict[str, float] = {}
        with self._plan_lock:
            plan = self._load_plan(day_str)
            for p, a in self._ping_targets():
                kid = f"{p.name}/{a.id}"
                done = int((plan["accounts"].get(kid) or {}).get("round", 0))
                if done >= rounds_per_day:
                    continue
                next_round = done + 1
                jid = f"ping_{day_str}_r{next_round}_{_safe_id(p.name)}_{_safe_id(a.id)}"
                if self.sched.get_job(jid) is not None:
                    continue
                resets_at = self._latest_anchor_resets_at(p, a)
                if resets_at and resets_at > now_ts:
                    base_ts = resets_at
                else:
                    # 窗口已过期或无记录：尽快在随机小延迟后补刷一次
                    base_ts = now_ts
                delay = self._rng.uniform(delay_range[0], delay_range[1]) if delay_range[1] > 0 else 0.0
                target_ts = base_ts + delay
                existing = self._existing_provider_times(p.name, day_str)
                target_ts = _avoid_collision(target_ts, existing, gap_range, rng=self._rng)
                if target_ts <= cutoff_ts:
                    self._schedule_account_job(p, a, day_str, next_round, target_ts)
                    scheduled[kid] = target_ts
            self.store.kv_set("ping_plan", plan)
        return scheduled

    def _run_account_ping(self, provider, account, day_str: str, round_no: int, job_id: str):
        pg = self._pg_conf
        skip_if_active = bool(pg.get("skip_if_active", True))
        wait_expire_max_s = float(pg.get("wait_expire_max_s", 180.0))
        delay_range = _parse_range(pg.get("followup_delay_s"), (20.0, 120.0))
        gap_range = _parse_range(pg.get("followup_min_gap_s"), (30.0, 90.0))
        rounds_per_day = int(pg.get("rounds_per_day", 4))
        day_obj = datetime.date.fromisoformat(day_str)
        cutoff_ts = _day_ts(day_obj, pg.get("cutoff_time") or "21:30", self._tz)

        targets = self._ping_targets()
        current = next((a for p, a in targets if p.name == provider.name and a.id == account.id), None)
        should_finish_round = False
        order = [(p.name, a.id) for p, a in targets]
        if current is None:
            with self._plan_lock:
                plan = self._load_plan(day_str)
                round_prefix = f"ping_{day_str}_r{round_no}_"
                others_pending = any(
                    j.id.startswith(round_prefix) and j.id != job_id
                    for j in self.sched.get_jobs()
                )
                if not others_pending and round_no not in plan["card_sent_rounds"]:
                    plan["card_sent_rounds"].append(round_no)
                    should_finish_round = True
                self.store.kv_set("ping_plan", plan)
            if should_finish_round:
                try:
                    self.pipeline.finish_round(order)
                except Exception as e:
                    _LOG.warning("finish_round failed: %s", e)
            return
        account = current

        res = self.pipeline.ping_account(
            provider, account,
            skip_if_active=skip_if_active,
            wait_expire_max_s=wait_expire_max_s,
            post_expire_delay_s=delay_range,
        )

        # 提取本轮后的真实 resets_at，用于预约下一轮
        snap = res.after if (res.after and res.after.ok) else (res.before if (res.before and res.before.ok) else None)
        aw = provider.anchor_window(snap, account) if snap else None
        resets_at = aw.resets_at if (aw and aw.resets_at) else None
        span_s = (aw.span_seconds if (aw and aw.span_seconds) else 18000)

        ignored = res.verdict == "已忽略(跳过)"
        order = [(p.name, a.id) for p, a in self._ping_targets()]
        with self._plan_lock:
            plan = self._load_plan(day_str)
            kid = f"{provider.name}/{account.id}"
            if not ignored:
                plan["accounts"][kid] = {
                    "round": round_no,
                    "ts": self._now_fn(),
                    "resets_at": resets_at,
                    "verdict": res.verdict,
                }

                if round_no < rounds_per_day:
                    now_ts = self._now_fn()
                    base_ts = resets_at if (resets_at and resets_at > now_ts) else (now_ts + span_s)
                    delay = self._rng.uniform(delay_range[0], delay_range[1]) if delay_range[1] > 0 else 0.0
                    next_ts = base_ts + delay
                    existing = self._existing_provider_times(provider.name, day_str, exclude_id=job_id)
                    next_ts = _avoid_collision(next_ts, existing, gap_range, rng=self._rng)
                    if next_ts <= cutoff_ts:
                        self._schedule_account_job(provider, account, day_str, round_no + 1, next_ts)

            # 同轮是否已无其他待执行账号 job：若是且未发图，则由最后一个收尾推飞书卡片
            round_prefix = f"ping_{day_str}_r{round_no}_"
            others_pending = any(
                j.id.startswith(round_prefix) and j.id != job_id
                for j in self.sched.get_jobs()
            )
            if not others_pending and round_no not in plan["card_sent_rounds"]:
                plan["card_sent_rounds"].append(round_no)
                should_finish_round = True
            self.store.kv_set("ping_plan", plan)

        if should_finish_round:
            try:
                self.pipeline.finish_round(order)
            except Exception as e:
                _LOG.warning("finish_round failed: %s", e)

    # ---------- 生命周期与状态 ----------

    def start(self):
        self.sched.start()

    def shutdown(self):
        if self.sched.running:
            self.sched.shutdown(wait=False)

    def next_runs(self) -> list[dict]:
        out = []
        now = datetime.datetime.now(self.sched.timezone)
        for j in self.sched.get_jobs():
            # 未 start 的调度器（CLI status）没有 next_run_time 属性，向 trigger 直接问
            nrt = getattr(j, "next_run_time", None) or j.trigger.get_next_fire_time(None, now)
            out.append({"id": j.id, "name": j.name,
                        "next": nrt.isoformat() if nrt else None})
        out.sort(key=lambda x: (x["next"] is None, x["next"] or ""))
        return out
