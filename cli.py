"""quota-hub CLI：read / status / sample / watch / ping（带窗口存活护栏）/ checkin。"""
from __future__ import annotations

import argparse
import datetime
import sys
import time

from core.app import App
from providers.base import PING


def _fmt(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"


def cmd_read(app, args):
    snaps = app.pipeline.read_all()
    rc = 0
    for s in snaps:
        now = datetime.datetime.now().strftime("%m-%d %H:%M:%S")
        if not s.ok:
            print(f"[{now}] {s.account:<28} ⚠️ 读取失败: {s.error}")
            rc = 1
            continue
        wins = " | ".join(
            (f"{w.label} {w.remaining:.2f} {w.unit or ''}".strip()
             if (w.used_percent is None and w.remaining is not None and w.total is None)
             else f"{w.label} 剩{'-' if w.used_percent is None else str(round(100 - w.used_percent)) + '%'}→{_fmt(w.resets_at)}")
            for w in s.windows
        )
        c = s.credits or {}
        ctxt = ""
        if c.get("kind") == "cards":
            n = c.get("available")
            ctxt = f"重置卡 {n} 张" if n is not None else "重置卡数量未知"
        elif c.get("kind") == "balance":
            ctxt = f"Credits={c.get('remaining')}"
        print(f"[{now}] {s.account:<28} {wins}" + (f" | {ctxt}" if ctxt else "") + (f" | {s.plan}" if s.plan else ""))
    return rc


def cmd_status(app, args):
    by_acct = {}
    for r in app.store.latest(ok_only=True):
        by_acct.setdefault((r["provider"], r["account"]), []).append(r)
    for r in app.store.latest():
        by_acct.setdefault((r["provider"], r["account"]), [])
    for (prov, acct), ws in by_acct.items():
        meta = app.store.latest_meta(prov, acct) or {}
        lp = app.store.last_ping(prov, acct)
        wins = " | ".join(f"{w['label'] or w['window_id']} 剩{'-' if w['used_percent'] is None else str(round(100 - w['used_percent'])) + '%'}→{_fmt(w['resets_at'])}"
                          for w in ws if w["window_id"])
        line = f"{acct:<28} {wins}"
        if lp:
            line += f" | 上次ping {'OK' if lp['ok'] else 'FAIL'} {lp['verdict'] or ''} ({_fmt(lp['ts'])})"
        if not meta.get("ok", 1):
            line += f" | ⚠️ {meta.get('error')}"
        print(line)
    if app.scheduler:
        print("\n调度（启动常驻服务后生效）：")
        for j in app.scheduler.next_runs():
            print(f"  {j['name']}: {j['next'] or '未启动'}")
    return 0


def cmd_sample(app, args):
    app.pipeline.sample()
    return 0


def cmd_watch(app, args):
    app.pipeline.watch()
    return 0


def cmd_checkin(app, args):
    app.pipeline.checkin()
    state = app.store.kv_get("checkin", {})
    if not state:
        print("没有开启 checkin 的账号（config 账号段加 checkin: true）")
        return 0
    rc = 0
    for kid, r in state.items():
        amt = f" +{r['amount']}" if r.get("amount") is not None else ""
        nr = f" 下一窗 {_fmt(r['next_refresh'])}" if r.get("next_refresh") else ""
        msg = f" {r.get('message')}" if r.get("message") else ""
        print(f"{kid}: {r.get('status')}{amt}{nr}{msg}")
        if r.get("status") == "error":
            rc = 1
    return rc


def cmd_card(app, args):
    path = app.pipeline.push_card(publish=False)
    if not path:
        print("卡片渲染失败，见事件流")
        return 1
    print(path)
    if args.send:
        ok = False
        for n in app.notifiers:
            if getattr(n, "name", "") == "feishu" and callable(getattr(n, "send_image", None)):
                ok = n.send_image(path) or ok
        print(f"飞书图片推送 {'OK' if ok else 'FAIL'}")
        return 0 if ok else 1
    return 0


def cmd_ping(app, args):
    targets = [(p, a) for p in app.providers if PING in p.capabilities for a in p.accounts()]
    if args.account:
        targets = [(p, a) for p, a in targets if a.id in args.account or f"{p.name}/{a.id}" in args.account]
    if not targets:
        print("没有匹配的 ping 目标")
        return 1
    # 整批预检成功后才发送模型请求。
    preflight = {}
    failed = False
    for p, a in targets:
        try:
            s = p.read(a)
        except Exception as e:
            print(f"⚠️ {p.name}/{a.id} 窗口读取失败: {e}")
            failed = True
            continue
        if not s.ok:
            print(f"⚠️ {p.name}/{a.id} 窗口读取失败: {s.error}")
            failed = True
            continue
        preflight[p.name, a.id] = s
    if failed:
        return 1

    expired = []
    now = time.time()
    for p, a in targets:
        w = p.anchor_window(preflight[p.name, a.id], a)
        if not w or not w.resets_at or w.resets_at <= now:
            expired.append(f"{p.name}/{a.id}")
    if expired and not args.force:
        print(f"⛔ 以下账号窗口已过期/未激活，ping 会重锚 5h 网格：{', '.join(expired)}")
        print("   确需重锚请加 --force；否则等下一个定时点自动处理。")
        return 2
    results = app.pipeline.ping_grid(preflight=preflight, allow_reanchor=args.force)
    for r in results:
        print(f"[{datetime.datetime.now():%m-%d %H:%M:%S}] {r.message}")
    return 0 if len(results) == len(targets) and all(r.ok for r in results) else 1


def main():
    ap = argparse.ArgumentParser(prog="quota-hub")
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("read", help="零消耗读取全部账号额度")
    sub.add_parser("status", help="查看库中最新状态与调度")
    sub.add_parser("sample", help="静默采样一次")
    sub.add_parser("watch", help="模型退役巡检")
    sub.add_parser("checkin", help="每日签到（幂等，只处理 config 开启的账号）")
    pc = sub.add_parser("card", help="渲染手机额度卡片（--send 直推飞书图片）")
    pc.add_argument("--send", action="store_true", help="渲染后同步推送飞书图片消息")
    pp = sub.add_parser("ping", help="手动 ping（带窗口存活护栏）")
    pp.add_argument("--account", nargs="*", help="只 ping 指定账号（支持邮箱或 provider/邮箱）")
    pp.add_argument("--force", action="store_true", help="窗口已过期时仍强制重锚")
    args = ap.parse_args()
    app = App(args.config, with_scheduler=(args.cmd == "status"))
    fn = {"read": cmd_read, "status": cmd_status, "sample": cmd_sample,
          "watch": cmd_watch, "ping": cmd_ping, "checkin": cmd_checkin, "card": cmd_card}[args.cmd]
    try:
        rc = fn(app, args)
    finally:
        app.shutdown()
    sys.exit(rc)


if __name__ == "__main__":
    main()
