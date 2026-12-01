"""Antigravity ping 模型退役巡检：各账号 `agy models` + 官方 models.md 下线公告。正常静默。"""
from __future__ import annotations

import os
import re
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from core.models import Event
from providers.base import NO_CONSOLE_WINDOW

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
_FAMILY_MAP = [
    ("gemini-3.8-flash", "Gemini 3.8 Flash"),
    ("gemini-3.7-flash", "Gemini 3.7 Flash"),
    ("gemini-3.6-flash", "Gemini 3.6 Flash"),
    ("gemini-3.1-pro", "Gemini 3.1 Pro"),
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
    ("gemini-4-argon", "Gemini 4 Argon"),
    ("gemini-4-carbon", "Gemini 4 Carbon"),
    ("gemini-4-neon", "Gemini 4 Neon"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
    ("claude-opus-4-6", "Claude Opus 4.6"),
    ("gpt-oss-120b", "GPT-OSS"),
]


def _family_label(slug):
    low = (slug or "").lower()
    for prefix, label in _FAMILY_MAP:
        if low.startswith(prefix):
            return label
    return None


def _fetch_docs(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "quota-hub-model-watch/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="replace"), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _find_retirement(docs_text, family_label):
    if not docs_text or not family_label:
        return None
    row_pat = re.compile(r"^\|[^\n]*" + re.escape(family_label) + r"[^\n]*?((?:\\?\*)+)", re.M | re.I)
    m = row_pat.search(docs_text)
    if m:
        stars = m.group(1).replace("\\", "")
        foot = re.search(r"^\\?" + re.escape(stars) + r"(?!\*)\s*Will be removed on[^\n]+", docs_text, re.M | re.I)
        if not foot:
            foot = re.search(r"^\\?\*\s*Will be removed on[^\n]+", docs_text, re.M | re.I)
        if foot:
            return foot.group(0).lstrip("\\* ").strip()
    aliases = [family_label]
    if "4.6" in family_label:
        aliases.append("Claude 4.6")
    plain = re.sub(r"\*\*", "", docs_text)
    for sent in re.split(r"(?<=[.!?])\s+|\n", plain):
        low = sent.lower()
        if ("will be removed on" in low or "leaving on" in low) and any(a.lower() in low for a in aliases):
            return sent.strip()
    return None


def _list_models(display, cmd_prefix):
    try:
        r = subprocess.run([*cmd_prefix, "models"], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=60,
                           cwd=os.path.expanduser("~"), creationflags=NO_CONSOLE_WINDOW)
    except Exception as e:
        return display, None, f"执行失败: {e}"
    if r.returncode != 0:
        return display, None, f"rc={r.returncode}: {(r.stderr or r.stdout or '').strip()[-120:]}"
    slugs = []
    for ln in _ANSI_RE.sub("\n", r.stdout or "").splitlines():
        m = re.match(r"^\s*([a-z0-9][a-z0-9._-]+)\s+\S+", ln)
        if m:
            slugs.append(m.group(1))
    if not slugs:
        return display, None, "输出为空或格式无法解析"
    return display, slugs, None


def watch_agy(conf: dict, override_model: str | None = None) -> list[Event]:
    accounts = conf.get("accounts") or []
    if not accounts:
        return []
    with ThreadPoolExecutor(max_workers=max(1, len(accounts))) as ex:
        futs = [ex.submit(_list_models, a["id"], a["cmd"]) for a in accounts]
        live_rows = [f.result() for f in futs]

    docs_url = conf.get("docs_url") or "https://antigravity.google/docs/models.md"
    docs_text, docs_err = _fetch_docs(docs_url)
    alerts, warns, avail_union, checked = [], [], set(), set()
    for a, (_, slugs, err) in zip(accounts, live_rows):
        target = override_model or a.get("ping_model") or conf.get("ping_model")
        checked.add(target)
        if err:
            warns.append(f"[{a['id']}] `agy models` 查询失败：{err}")
            continue
        if slugs:
            avail_union.update(slugs)
            if target not in slugs:
                alerts.append(f"[{a['id']}] 模型 `{target}` 已从当前账号可用列表消失。")
    if docs_err:
        warns.append(f"官方模型文档获取失败（{docs_err}），跳过下线公告检查。")
    else:
        for target in sorted(checked):
            fam = _family_label(target)
            notice = _find_retirement(docs_text, fam)
            if notice:
                alerts.append(f"模型 `{target}`（{fam}）在官方模型文档中被标记下线：{notice}")
    items = alerts + warns
    if not items:
        return []
    level = "alert" if alerts else "warn"
    head = "[agy 模型哨兵] ⚠️ ping 模型需要更换" if alerts else "[agy 模型哨兵] ⚠️ 巡检部分异常"
    avail = [f for f in conf.get("fallback_models") or [] if not avail_union or f in avail_union]
    text = (head + "\n"
            f"  检查目标：{', '.join(sorted(checked))}\n"
            + "\n".join(f"  · {a}" for a in items)
            + f"\n  可用备选：{', '.join(avail) if avail else '（请运行 agy models 检查）'}"
            + "\n  改法：编辑 config.yaml 的 providers.antigravity.ping_model。")
    return [Event("model_watch", text, level=level, provider="antigravity",
                  data={"models": sorted(checked), "alerts": items, "fallbacks": avail})]