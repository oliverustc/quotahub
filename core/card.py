"""手机额度卡片：Pillow 纯代码渲染，输入与 /api/summary 同构的 dict。
零网络零额度消耗；单列宽卡 + 进度条，深色配色沿用 web 面板。
每个 provider 一个低饱和主体色（组标题/卡片色条/标签底），进度条颜色仍按额度语义绿/橙/红。"""
from __future__ import annotations

import datetime

from PIL import Image, ImageDraw, ImageFont

BG = (15, 20, 32)
GROUP_BG = (18, 24, 38)
CARD_BG = (23, 30, 46)
LINE = (38, 48, 74)
BAR_BG = (11, 15, 24)
TEXT = (219, 228, 245)
MUTED = (125, 138, 165)
OK = (63, 185, 111)
WARN = (224, 166, 58)
ALERT = (224, 90, 90)

TITLES = {"codex": "Codex", "antigravity": "Antigravity", "qodercn": "Qoder CN", "deepseek": "DeepSeek"}
PROVIDER_COLORS = {
    "codex": (111, 155, 216),      # 雾蓝
    "antigravity": (95, 179, 161),  # 灰青
    "qodercn": (154, 143, 208),    # 灰紫
    "deepseek": (216, 155, 111),   # 琥珀橙
}
DEFAULT_COLOR = (91, 141, 239)
_FONT_DIR = "C:/Windows/Fonts/"
_fonts: dict = {}


def _mix(a, b, t: float):
    return tuple(round(x * t + y * (1 - t)) for x, y in zip(a, b))


def _f(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _fonts:
        _fonts[key] = ImageFont.truetype(_FONT_DIR + ("msyhbd.ttc" if bold else "msyh.ttc"), size)
    return _fonts[key]


def _tw(text: str, size: int, bold: bool = False) -> int:
    return _f(size, bold).getlength(text)


def _clean(s: str) -> str:
    # 雅黑缺 ✔/⚠ 等字形，替换为可渲染字符
    return s.replace("✔", "√").replace("⚠", "!")


def _fmt_num(n) -> str:
    return str(int(n)) if float(n).is_integer() else str(round(n, 1))


def _fmt_time(ts) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"


def _reset_text(ts, now: float):
    if not ts:
        return None
    d = ts - now
    if d <= 0:
        return "已过期·待锚定"
    t = datetime.datetime.fromtimestamp(ts)
    dd = int(d // 86400)
    hh = int(d % 86400 // 3600)
    mm = int(d % 3600 // 60)
    rel = (f"{dd}天" if dd else "") + (f"{hh}时" if (dd or hh) else "") + f"{mm}分后"
    abs_ = t.strftime("%m-%d %H:%M") if dd else t.strftime("%H:%M")
    return f"{abs_} 重置 · {rel}"


def _rem_color(rem):
    if rem is None:
        return MUTED
    return ALERT if rem <= 5 else WARN if rem <= 20 else OK


def _rem_pct(w: dict) -> int | None:
    if w.get("used_percent") is None:
        return None
    return max(0, min(100, round(100 - w["used_percent"])))


def _fmt_money(amount, unit: str | None) -> str:
    u = (unit or "").upper()
    sym = "¥" if u == "CNY" else ("$" if u == "USD" else "")
    return f"{sym}{float(amount):.2f}" + (f" {u}" if u else "")


def _is_balance_window(w: dict) -> bool:
    return w.get("used_percent") is None and w.get("remaining") is not None and w.get("total") is None


def _rem_text(w: dict) -> str:
    if _is_balance_window(w):
        return _fmt_money(w["remaining"], w.get("unit"))
    if w.get("remaining") is not None and w.get("total") is not None:
        return f"剩 {_fmt_num(w['remaining'])} / {_fmt_num(w['total'])}"
    rem = _rem_pct(w)
    if rem is None:
        return "未激活"
    return f"剩 {rem}%"


def _wrap(text: str, size: int, maxw: int) -> list[str]:
    lines, cur = [], ""
    for ch in text:
        if _tw(cur + ch, size) > maxw and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


class _Card:
    """一张账号卡的绘制原语（相对坐标）+ 高度，布局只算一次。"""

    def __init__(self, cw: int):
        self.cw = cw
        self.prims: list = []
        self.y = 0

    def text(self, s, x, size, color=TEXT, bold=False, right=False, dy=0):
        s = _clean(s)
        if right:
            x = self.cw - x - _tw(s, size, bold)
        self.prims.append(("text", s, x, self.y + dy, size, color, bold))

    def rect(self, x, y, w, h, color, r=0):
        self.prims.append(("rect", x, y, w, h, color, r))

    def advance(self, dy):
        self.y += dy


def _window_block(c: _Card, w: dict, now: float, pad: int, credits: dict | None = None):
    if _is_balance_window(w):
        ab = w.get("alert_below")
        low = ab is not None and w["remaining"] < ab
        c.text(w.get("label") or w.get("id") or "", pad, 24, MUTED)
        c.text(_rem_text(w), pad, 28, ALERT if low else TEXT, bold=True, right=True)
        c.advance(42)
        sub_parts = []
        if credits and credits.get("kind") == "money":
            tu, gr = credits.get("topped_up"), credits.get("granted")
            cur = credits.get("currency")
            if tu is not None:
                sub_parts.append(f"充值 {_fmt_money(tu, cur).split(' ')[0]}")
            if gr:
                sub_parts.append(f"赠金 {_fmt_money(gr, cur).split(' ')[0]}")
        if low:
            sub_parts.append(f"低于警戒线 {ab}")
        c.text(" · ".join(sub_parts) if sub_parts else "预付费余额", pad, 22, ALERT if low else MUTED)
        c.advance(40)
        return
    rem = _rem_pct(w)
    c.text(w.get("label") or w.get("id") or "", pad, 24, MUTED)
    c.text(_rem_text(w), pad, 26, TEXT, bold=True, right=True)
    c.advance(40)
    bw = c.cw - pad * 2
    c.rect(pad, c.y, bw, 12, BAR_BG, r=6)
    if rem:
        c.rect(pad, c.y, max(12, int(bw * rem / 100)), 12, _rem_color(rem), r=6)
    c.advance(24)
    rt = _reset_text(w.get("resets_at"), now)
    c.text(rt if rt else ("未激活" if w.get("used_percent") is None else "—"), pad, 22, MUTED)
    if w.get("remaining") is not None and rem is not None:
        c.text(f"{rem}%", pad, 22, MUTED, right=True)
    c.advance(42)


def _meta_lines(a: dict) -> list:
    out = []
    c = a.get("credits") or {}
    if c.get("kind") == "cards":
        exps = sorted(x.get("expires_at") for x in c.get("cards") or [] if x.get("expires_at"))
        n = c.get("available")
        label = f"重置卡 {n} 张" if n is not None else "重置卡数量未知"
        out.append((label + (f" · 最近 {_fmt_time(exps[0])} 到期" if exps else ""), MUTED))
    elif c.get("kind") == "balance":
        out.append((f"AI Credits 剩余 {c.get('remaining')}", MUTED))
    ci = a.get("checkin") or {}
    if ci.get("status") in ("claimed", "already"):
        amt = f" +{ci['amount']}" if ci.get("amount") is not None else ""
        nr = f" · 下一窗 {_fmt_time(ci['next_refresh'])}" if ci.get("next_refresh") else ""
        out.append((f"签到 已领{amt}{nr}", OK))
    elif ci.get("status") == "error":
        out.append((f"签到 失败：{ci.get('message') or ''}", ALERT))
    lp = a.get("last_ping")
    if lp:
        head = "ping OK" if lp.get("ok") else "ping FAIL"
        out.append((f"{head} {lp.get('verdict') or ''} · {_fmt_time(lp.get('ts'))}",
                    OK if lp.get("ok") else ALERT))
    if a.get("fetched_at"):
        out.append((f"读数 {_fmt_time(a['fetched_at'])}", MUTED))
    return out


def _build_card(a: dict, cw: int, now: float, pc: tuple) -> _Card:
    pad = 28
    c = _Card(cw)
    c.rect(0, 0, cw, 0, CARD_BG)  # 占位，高度最后回填
    c.rect(0, 0, 5, 0, _mix(pc, CARD_BG, 0.75), r=2)  # 左侧主体色条
    c.advance(22)
    c.text(a["account"], pad, 26, TEXT, bold=True)
    c.advance(42)
    tags = a.get("tags") or []
    plan = a.get("plan")
    if tags or plan:
        x = pad
        for t in tags:
            tw = _tw(t, 20) + 18
            c.rect(x, c.y - 3, tw, 30, _mix(pc, CARD_BG, 0.18), r=15)
            c.text(t, x + 9, 20, _mix(pc, MUTED, 0.55), dy=2)
            x += tw + 10
        if plan:
            c.text(plan, pad, 22, MUTED, right=True)
        c.advance(42)
    if not a.get("ok", True):
        for ln in _wrap("! " + (a.get("error") or "读取失败"), 22, cw - pad * 2):
            c.text(ln, pad, 22, ALERT)
            c.advance(32)
    wins = sorted(a.get("windows") or [], key=lambda w: 0 if w.get("id") == "plan" else 1)
    for w in wins:
        _window_block(c, w, now, pad, credits=a.get("credits"))
    metas = _meta_lines(a)
    if metas:
        c.rect(pad, c.y, cw - pad * 2, 1, LINE)
        c.advance(16)
        for txt, color in metas:
            for ln in _wrap(txt, 22, cw - pad * 2):
                c.text(ln, pad, 22, color)
                c.advance(32)
    c.advance(16)
    c.prims[0] = ("rect", 0, 0, cw, c.y, CARD_BG, 16)
    c.prims[1] = ("rect", 0, 10, 5, c.y - 20, _mix(pc, CARD_BG, 0.75), 2)
    return c


def render(summary: dict, now: float | None = None) -> Image.Image:
    now = now or summary.get("ts") or datetime.datetime.now().timestamp()
    W, pad, gap = 750, 36, 22
    cw = W - pad * 2

    groups: list = []
    for a in summary.get("accounts") or []:
        if not groups or groups[-1][0] != a["provider"]:
            groups.append((a["provider"], []))
        groups[-1][1].append(a)

    layout, y = [], 104
    for prov, accts in groups:
        pc = PROVIDER_COLORS.get(prov, DEFAULT_COLOR)
        gy = y
        y += 50
        for a in accts:
            c = _build_card(a, cw, now, pc)
            layout.append(("card", pad, y, c))
            y += c.y + gap
        layout.append(("group", prov, pad, gy, cw, y - gy - gap + 22, pc))
        y += 30
    H = y + 44
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((pad, 30), "AI 额度总览", font=_f(38, True), fill=TEXT)
    ts = datetime.datetime.fromtimestamp(now).strftime("%m-%d %H:%M")
    d.text((W - pad - _tw(ts, 26), 44), ts, font=_f(26), fill=MUTED)
    for item in layout:
        if item[0] == "group":
            _, prov, gx, gy, gw, gh, pc = item
            d.rounded_rectangle([gx, gy, gx + gw, gy + gh], 20,
                                fill=_mix(pc, GROUP_BG, 0.05), outline=_mix(pc, LINE, 0.4))
            d.text((gx + 22, gy + 14), TITLES.get(prov, prov), font=_f(24, True), fill=pc)
    for item in layout:
        if item[0] != "card":
            continue
        _, x0, y0, c = item
        for p in c.prims:
            if p[0] == "rect":
                _, x, yy, w, h, color, r = p
                d.rounded_rectangle([x0 + x, y0 + yy, x0 + x + w, y0 + yy + h], r, fill=color)
            else:
                _, s, x, yy, size, color, bold = p
                d.text((x0 + x, y0 + yy), s, font=_f(size, bold), fill=color)
    d.text((pad, H - 40), "quota-hub · 免费只读采样", font=_f(20), fill=MUTED)
    return img
