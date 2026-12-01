"""APScheduler 调度：任务全部来自 config，按能力派发到 pipeline。"""
from __future__ import annotations

import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger


class Scheduler:
    def __init__(self, pipeline, store, conf):
        self.pipeline = pipeline
        self.store = store
        self.conf = conf
        tz = datetime.datetime.now().astimezone().tzinfo
        self.sched = BackgroundScheduler(timezone=tz)
        jobs = conf.get("jobs") or {}
        for i, expr in enumerate((jobs.get("ping_grid") or {}).get("cron") or []):
            self.sched.add_job(pipeline.ping_grid_with_card, CronTrigger.from_crontab(expr, timezone=tz),
                               id=f"ping_grid_{i}", name=f"ping 网格 {expr}",
                               misfire_grace_time=300, coalesce=True, max_instances=1)
        sample = jobs.get("sample") or {}
        if sample.get("interval_minutes"):
            self.sched.add_job(pipeline.sample, IntervalTrigger(minutes=sample["interval_minutes"]),
                               id="sample", name="静默采样", misfire_grace_time=300,
                               coalesce=True, max_instances=1)
        for i, expr in enumerate((jobs.get("model_watch") or {}).get("cron") or []):
            self.sched.add_job(pipeline.watch, CronTrigger.from_crontab(expr, timezone=tz),
                               id=f"model_watch_{i}", name=f"模型哨兵 {expr}",
                               misfire_grace_time=600, coalesce=True, max_instances=1)
        for i, expr in enumerate((jobs.get("checkin") or {}).get("cron") or []):
            self.sched.add_job(pipeline.checkin, CronTrigger.from_crontab(expr, timezone=tz),
                               id=f"checkin_{i}", name=f"每日签到 {expr}",
                               misfire_grace_time=1800, coalesce=True, max_instances=1)
        self.sched.add_job(lambda: store.prune(conf.get("snapshot_retention_days", 30)),
                           CronTrigger.from_crontab("30 4 * * *", timezone=tz),
                           id="prune", name="历史清理", misfire_grace_time=3600)

    def start(self):
        self.sched.start()

    def shutdown(self):
        self.sched.shutdown(wait=False)

    def next_runs(self) -> list[dict]:
        out = []
        now = datetime.datetime.now(self.sched.timezone)
        for j in self.sched.get_jobs():
            # 未 start 的调度器（CLI status）没有 next_run_time 属性，向 trigger 直接问
            nrt = getattr(j, "next_run_time", None) or j.trigger.get_next_fire_time(None, now)
            out.append({"id": j.id, "name": j.name,
                        "next": nrt.isoformat() if nrt else None})
        return out