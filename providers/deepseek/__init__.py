"""DeepSeek API provider：零消耗查询开放平台账户余额（GET /user/balance）。
预付费余额制，无周期重置与 5h 锚定窗口，只声明 FREE_READ，自动跳过 ping 网格。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from core.models import QuotaSnapshot, Window
from providers.base import Provider, Account, FREE_READ

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BALANCE_URL = "https://api.deepseek.com/user/balance"
FALLBACK_KEY_ENVS = ("APK_KEY", "API_KEY", "DEEPSEEK_API_KEY")


def load_env(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                out[k] = v
    return out


def _fnum(v) -> float:
    try:
        return round(float(v), 4)
    except (TypeError, ValueError):
        return 0.0


def fetch_balance(api_key: str, timeout: float = 20, url: str = BALANCE_URL) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "quota-hub/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def normalize(payload: dict, account: str, alert_below: float | None = None) -> QuotaSnapshot:
    is_available = bool(payload.get("is_available"))
    infos = payload.get("balance_infos") or []
    windows: list[Window] = []
    items: list[dict] = []
    multi = len(infos) > 1
    for info in infos:
        cur = str(info.get("currency") or "CNY").upper()
        total = _fnum(info.get("total_balance"))
        topped_up = _fnum(info.get("topped_up_balance"))
        granted = _fnum(info.get("granted_balance"))
        label = f"账户余额 ({cur})" if multi else "账户余额"
        extra = {"topped_up": topped_up, "granted": granted, "is_available": is_available}
        if alert_below is not None:
            extra["alert_below"] = alert_below
        windows.append(Window(
            id=f"balance-{cur.lower()}",
            label=label,
            used_percent=None,
            resets_at=None,
            span_seconds=None,
            remaining=total,
            total=None,
            unit=cur,
            extra=extra,
        ))
        items.append({"currency": cur, "total": total, "topped_up": topped_up, "granted": granted})

    primary = next((x for x in items if x["currency"] == "CNY"), items[0] if items else None)
    credits = None
    if primary:
        credits = {
            "kind": "money",
            "currency": primary["currency"],
            "total": primary["total"],
            "topped_up": primary["topped_up"],
            "granted": primary["granted"],
            "is_available": is_available,
            "items": items,
        }
    plan = "API 预付费" if is_available else "API 余额不足"
    return QuotaSnapshot(
        provider="deepseek",
        account=account,
        windows=windows,
        credits=credits,
        plan=plan,
        source="api /user/balance",
    )


class DeepSeekProvider(Provider):
    capabilities = {FREE_READ}

    def accounts(self) -> list[Account]:
        return [Account(id=a["id"], label=a["id"], conf=a)
                for a in self.conf.get("accounts") or []]

    def _env_path(self) -> str:
        p = self.conf.get("env_file") or "secrets/deepseek.env"
        return p if os.path.isabs(p) else os.path.join(ROOT, p)

    def _resolve_key(self, env: dict[str, str], key_env: str | None) -> tuple[str | None, str]:
        candidates = ([key_env] if key_env else []) + [k for k in FALLBACK_KEY_ENVS if k != key_env]
        for k in candidates:
            if env.get(k):
                return env[k], k
        return None, key_env or FALLBACK_KEY_ENVS[0]

    def read(self, account: Account) -> QuotaSnapshot:
        timeout = self.conf.get("read_timeout_s", 20)
        url = self.conf.get("balance_url") or BALANCE_URL
        env_path = self._env_path()
        try:
            env = load_env(env_path)
            api_key, expected = self._resolve_key(env, account.conf.get("key_env"))
            if not api_key:
                return QuotaSnapshot(
                    provider=self.name, account=account.id, ok=False,
                    error=f"{os.path.basename(env_path)} 缺少 {expected}",
                    source="api /user/balance",
                )
            data = fetch_balance(api_key, timeout=timeout, url=url)
            alert_below = account.conf.get("alert_below")
            if alert_below is None:
                alert_below = self.conf.get("alert_below")
            snap = normalize(data, account.id, alert_below=alert_below)
            snap.provider = self.name
            return snap
        except urllib.error.HTTPError as e:
            detail = e.read(200).decode("utf-8", "replace")[:160]
            return QuotaSnapshot(
                provider=self.name, account=account.id, ok=False,
                error=f"HTTP {e.code} {detail}", source="api /user/balance",
            )
        except Exception as e:
            return QuotaSnapshot(
                provider=self.name, account=account.id, ok=False,
                error=f"{type(e).__name__}: {e}", source="api /user/balance",
            )


def create(conf: dict) -> Provider:
    return DeepSeekProvider(conf)
