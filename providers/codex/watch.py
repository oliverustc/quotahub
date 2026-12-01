"""Codex ping 模型退役巡检：debug models 目录 + upgrade/retirement_at 标记。正常静默。"""
from __future__ import annotations

import json
import os
import subprocess

from core.models import Event
from providers.base import NO_CONSOLE_WINDOW


def watch_codex(conf: dict, override_model: str | None = None) -> list[Event]:
    model = override_model or conf.get("ping_model")
    if not model:
        return [Event("model_watch", "[codex 模型哨兵] ⚠️ 配置中找不到 ping_model", level="warn", provider="codex")]
    try:
        r = subprocess.run([conf["exe"], "debug", "models"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=180, cwd=os.path.expanduser("~"),
                           creationflags=NO_CONSOLE_WINDOW)
        if r.returncode != 0:
            return [Event("model_watch", f"[codex 模型哨兵] ⚠️ `codex debug models` 失败 rc={r.returncode}: {(r.stderr or '')[-150:]}",
                          level="warn", provider="codex")]
        models = json.loads(r.stdout)["models"]
    except Exception as e:
        return [Event("model_watch", f"[codex 模型哨兵] ⚠️ 模型目录获取/解析失败: {e}", level="warn", provider="codex")]

    by_slug = {m.get("slug"): m for m in models}
    me = by_slug.get(model)
    alerts = []
    if me is None:
        alerts.append(f"ping 模型 `{model}` 已从 Codex 模型目录中消失（不再可选）。")
    else:
        up = me.get("upgrade") or {}
        if up.get("retirement_at") or up.get("model"):
            alerts.append(f"ping 模型 `{model}` 被标记退役/降级：{up.get('migration_markdown') or '官方标记了替代模型。'}")
            if up.get("model"):
                alerts.append(f"官方指定替代：`{up['model']}`")
            if up.get("retirement_at"):
                alerts.append(f"退役时间：{up['retirement_at']}")
    if not alerts:
        return []

    avail = [f for f in conf.get("fallback_models") or []
             if f in by_slug and not (by_slug[f].get("upgrade") or {}).get("model")]
    text = ("[codex 模型哨兵] ⚠️ ping 模型需要更换\n"
            f"  当前 ping_model = {model}\n"
            + "\n".join(f"  · {a}" for a in alerts)
            + f"\n  可用备选：{', '.join(avail) if avail else '（无，需人工检查）'}"
            + "\n  改法：编辑 config.yaml 的 providers.codex.ping_model。")
    return [Event("model_watch", text, level="alert", provider="codex",
                  data={"model": model, "alerts": alerts, "fallbacks": avail})]