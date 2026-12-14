"""面板/卡片共用的状态汇总：从 store 最新快照组装 accounts 视图（只读，零网络）。"""
from __future__ import annotations

import time


def build_summary(providers, store, scheduler=None) -> dict:
    accounts = []
    ci_state = store.kv_get("checkin", {})
    for p in providers:
        for a in p.accounts():
            meta = store.latest_meta(p.name, a.id) or {}
            ok_meta = meta if meta.get("ok") else (store.latest_meta(p.name, a.id, ok_only=True) or {})
            rows = [r for r in store.latest(provider=p.name, account=a.id, ok_only=True) if r.get("window_id")]
            ref_ts = ok_meta.get("ts") or meta.get("ts")
            windows = []
            for r in rows:
                w = {k: r[k] for k in ("window_id", "used_percent", "resets_at", "span_seconds")}
                w["id"] = w.pop("window_id")
                w["label"] = r.get("label") or w["id"]
                for k in ("remaining", "total", "unit"):
                    if r.get(k) is not None:
                        w[k] = r[k]
                snap_ts = ref_ts or r.get("ts")
                if r.get("resets_at") and r.get("used_percent") is not None and snap_ts:
                    prev = store.prev_window_snapshot(p.name, a.id, w["id"], r["resets_at"], snap_ts)
                    if prev:
                        w["prev_ts"] = prev["ts"]
                        w["prev_used_percent"] = prev["used_percent"]
                elif r.get("used_percent") is None and r.get("remaining") is not None and snap_ts:
                    prev = store.prev_balance_snapshot(p.name, a.id, w["id"], snap_ts)
                    if prev:
                        w["prev_ts"] = prev["ts"]
                        w["prev_remaining"] = prev["remaining"]
                    ab = a.conf.get("alert_below")
                    if ab is None:
                        ab = p.conf.get("alert_below")
                    if ab is not None:
                        w["alert_below"] = ab
                windows.append(w)
            acct = {
                "provider": p.name, "account": a.id,
                "tags": a.conf.get("tags") or [],
                "capabilities": sorted(p.capabilities),
                "ok": bool(meta.get("ok", 0)), "error": meta.get("error"),
                "plan": ok_meta.get("plan"), "credits": ok_meta.get("credits"),
                "fetched_at": ok_meta.get("ts") or meta.get("ts"), "windows": windows,
                "last_ping": store.last_ping(p.name, a.id),
            }
            ci = ci_state.get(f"{p.name}/{a.id}")
            if ci:
                acct["checkin"] = ci
            accounts.append(acct)
    return {"ts": time.time(), "accounts": accounts,
            "jobs": scheduler.next_runs() if scheduler else [],
            "schema_version": 1}