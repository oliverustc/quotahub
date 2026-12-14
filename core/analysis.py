"""通用分析：轮转判定、重置卡事件、阈值告警、燃烧速率预测。对任意 provider/window 生效。"""
from __future__ import annotations

import datetime
import time

from .models import QuotaSnapshot, Event
from .store import Store


def _tol(window, conf) -> int:
    a = conf.get("analysis") or {}
    if (window.span_seconds or 0) >= 86400:
        return a.get("rollover_tol_long_s", 900)
    return a.get("rollover_tol_short_s", 180)


def _fmt(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"


def after_snapshot(store: Store, snap: QuotaSnapshot, prev_rows: list[dict],
                   conf: dict, count_rollover: bool = True) -> list[Event]:
    """与快照入库共用写事务，返回应在提交后发布的事件。"""
    events = []
    if not snap.ok:
        return events
    prev = {r["window_id"]: r for r in prev_rows if r.get("window_id")}
    kid = f"{snap.provider}/{snap.account}"
    rolls = store.kv_get("rolls", {})
    now = time.time()

    for w in snap.windows:
        p = prev.get(w.id)
        if count_rollover and p and w.resets_at and p.get("resets_at"):
            # 空窗时后端会把 resetsAt 漂移成 now+窗口，那不是轮转；且两次读有 ±1~2s 抖动
            if (p.get("used_percent") or 0) > 0 and abs(w.resets_at - p["resets_at"]) > _tol(w, conf):
                r = rolls.setdefault(kid, {}).setdefault(w.id, {"n": 0, "last": None})
                r["n"] += 1
                r["last"] = now
                r["label"] = w.label
                events.append(Event("rollover", f"{snap.account} {w.label} 窗口轮转",
                                    provider=snap.provider, account=snap.account,
                                    data={"window": w.id}))
        alert = _threshold(store, snap, w, conf, now)
        if alert:
            events.append(alert)
        bal_alert = _balance_alert(store, snap, w, conf, now)
        if bal_alert:
            events.append(bal_alert)

    store.kv_set("rolls", rolls)
    _credit_events(store, snap, snap.fetched_at)
    return events


def _threshold(store: Store, snap: QuotaSnapshot, w, conf: dict, now: float):
    if w.used_percent is None:
        return
    a = conf.get("analysis") or {}
    stages = sorted(a.get("thresholds") or [80, 95])
    dedup_s = (a.get("alert_dedup_minutes") or 30) * 60
    hit = next((s for s in reversed(stages) if w.used_percent >= s), None)
    dedup = store.kv_get("thresh", {})
    key = f"{snap.provider}/{snap.account}:{w.id}"
    if hit is None:
        if key in dedup:
            dedup.pop(key)
            store.kv_set("thresh", dedup)
        return
    rec = dedup.get(key) or {}
    if rec.get("reset") != w.resets_at:
        rec = {}
    # 长窗口（月度/7d）与非周期余额桶（加购/组织资源包）越线后持续数天，按周期每档只报一次；短窗口保留 30min 重复提醒
    once_per_cycle = w.span_seconds is None or w.span_seconds >= 86400
    if rec.get("stage") == hit and (once_per_cycle or now - rec.get("ts", 0) < dedup_s):
        return
    dedup[key] = {"stage": hit, "ts": now, "reset": w.resets_at}
    store.kv_set("thresh", dedup)
    level = "alert" if hit >= max(stages) else "warn"
    rem = round(100 - w.used_percent)
    return Event(level, f"{snap.account} {w.label} 剩余 {rem}%（≤{100 - hit}%）",
                 level=level, provider=snap.provider, account=snap.account,
                 data={"window": w.id, "used": w.used_percent, "stage": hit})


def _balance_alert(store: Store, snap: QuotaSnapshot, w, conf: dict, now: float):
    """纯余额型窗口（无 total/used_percent）低于阈值报警，跌破期间只报一次，充值恢复后重置。"""
    if w.used_percent is not None or w.remaining is None or w.total is not None:
        return
    a = conf.get("analysis") or {}
    below = (w.extra or {}).get("alert_below")
    if below is None:
        below = a.get("balance_alert_below")
    if below is None:
        return
    dedup = store.kv_get("balance_thresh", {})
    key = f"{snap.provider}/{snap.account}:{w.id}"
    if w.remaining >= below:
        if key in dedup:
            dedup.pop(key)
            store.kv_set("balance_thresh", dedup)
        return
    rec = dedup.get(key) or {}
    if rec.get("below") == below:
        return
    dedup[key] = {"below": below, "ts": now}
    store.kv_set("balance_thresh", dedup)
    sym = "¥" if (w.unit or "").upper() == "CNY" else ("$" if (w.unit or "").upper() == "USD" else "")
    unit = f" {w.unit}" if w.unit else ""
    return Event("alert", f"{snap.account} {w.label} 剩余 {sym}{w.remaining:.2f}{unit}（<{sym}{below}）",
                 level="alert", provider=snap.provider, account=snap.account,
                 data={"window": w.id, "remaining": w.remaining, "unit": w.unit, "below": below})


def _credit_events(store: Store, snap: QuotaSnapshot, now: float):
    """重置卡：新卡 / 进入 3 天内 / 24 小时内（每档只记一次）。事件静默累积，由每日汇总取走。"""
    c = snap.credits or {}
    if c.get("kind") != "cards":
        return
    kid = f"{snap.provider}/{snap.account}"
    cards = c.get("cards")
    if cards is None:
        return
    base = store.kv_get("credit_base", {})
    events = store.kv_get("credit_events", [])
    flagged = store.kv_get("credit_alerted", {})
    snapshot = [{"id": x.get("id"), "expires_at": x.get("expires_at"), "title": x.get("title")} for x in cards]
    prev = base.get(kid)
    if prev is None:
        base[kid] = snapshot
        store.kv_set("credit_base", base)
        return
    prev_ids = {x.get("id") for x in prev or []}
    new_cards = [x for x in cards if x.get("id") not in prev_ids]
    if (c.get("available") or 0) > len(cards):
        # 明细可能被截断，保留暂时未列出的卡以便下次去重。
        visible_ids = {x.get("id") for x in cards}
        snapshot.extend(x for x in prev if x.get("id") not in visible_ids)
    if new_cards:
        events.append({"t": now, "acct": snap.account, "kind": "new", "n": len(new_cards),
                       "total": c.get("available"),
                       "exp": max((x.get("expires_at") or 0) for x in new_cards) or None})
    nowdt = datetime.datetime.fromtimestamp(now)
    for x in cards:
        exp = x.get("expires_at")
        if not exp:
            continue
        days = (datetime.datetime.fromtimestamp(exp) - nowdt).total_seconds() / 86400
        stage = "1d" if days <= 1 else ("3d" if days <= 3 else None)
        if stage and flagged.get(x.get("id")) != stage and flagged.get(x.get("id")) != "1d":
            events.append({"t": now, "acct": snap.account, "kind": "expiring",
                           "days": round(days, 1), "exp": exp, "stage": stage})
            flagged[x.get("id")] = stage
    base[kid] = snapshot
    store.kv_set("credit_base", base)
    store.kv_set("credit_events", events)
    store.kv_set("credit_alerted", flagged)


def drain_summary(store: Store, account_order: list[tuple[str, str]]) -> str | None:
    """取走并清零轮转计数与重置卡事件，压成每日汇总行。account_order 为 (provider, 邮箱) 列表。"""
    with store.transaction():
        rolls = store.kv_get("rolls", {})
        events = store.kv_get("credit_events", [])
        if not rolls and not events:
            return None
        summary = _format_summary(rolls, events, account_order)
        store.kv_set("rolls", {})
        store.kv_set("credit_events", [])
    return summary


def _format_summary(rolls, events, account_order) -> str:
    def _fmt_roll(acct: str, r: dict) -> str:
        segs = []
        for wid, v in r.items():
            s = f"{v.get('label') or wid}×{v.get('n', 0)}"
            if v.get("n") and v.get("last"):
                s += f"(最近 {datetime.datetime.fromtimestamp(v['last']):%m-%d %H:%M})"
            segs.append(s)
        return f"{acct} " + " ".join(segs) if segs else f"{acct} 无轮转"

    bits = []
    keys = set()
    for prov, acct in account_order:
        kid = f"{prov}/{acct}"
        keys.add(kid)
        bits.append(_fmt_roll(acct, rolls.get(kid) or {}))
    for kid, r in rolls.items():
        if kid not in keys and r:
            bits.append(_fmt_roll(kid.split("/", 1)[1], r))
    summary = "自上次汇报：" + "；".join(bits)
    card_parts = []
    for e in events:
        exp = _fmt(e.get("exp"))
        if e.get("kind") == "new":
            card_parts.append(f"{e['acct']} 🎁 新增 {e['n']} 张重置卡（{exp} 到期）")
        else:
            card_parts.append(f"{e['acct']} ⏰ 重置卡 {exp} 到期（剩 {e['days']} 天）")
    if card_parts:
        summary += "｜" + "｜".join(card_parts)
    return summary


def burn(store: Store, provider: str, account: str, window_id: str, now: float | None = None) -> dict | None:
    """同一窗口内快照差值测速：% / 小时。"""
    now = now or time.time()
    rows = store.history(provider, account, window_id, now - 24 * 3600)
    rows = [r for r in rows if r.get("used_percent") is not None and r.get("resets_at")]
    if len(rows) < 2:
        return None
    reset = rows[-1]["resets_at"]
    rows = [r for r in rows if r["resets_at"] == reset]
    if len(rows) < 2 or rows[-1]["ts"] <= rows[0]["ts"]:
        return None
    rate = (rows[-1]["used_percent"] - rows[0]["used_percent"]) / (rows[-1]["ts"] - rows[0]["ts"]) * 3600
    if rate <= 0:
        return None
    return {"rate_per_h": round(rate, 2)}
