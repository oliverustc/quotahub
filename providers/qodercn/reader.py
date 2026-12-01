"""Qoder CN _wire 协议：PAT -> jobToken 交换 -> openapi quota/usage（+ gateway user/status）。
契约复刻自 EchoPing07/Qoder-2API-Go（auth.go / bridge.go / session.go）：
机器身份为自生成 UUID，无需提取本地客户端；COSY 签名为协议公开常量。
凭据只在运行时从 env 文件自读，绝不入库入日志。"""
from __future__ import annotations

import base64
import hashlib
import json
import urllib.request
import uuid
from email.utils import formatdate

GATEWAY = "https://gateway.qoder.com.cn"
OPENAPI = "https://openapi.qoder.com.cn"
_SECRET = "d2FyLCB3YXIgbmV2ZXIgY2hhbmdlcw=="
_STD = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_CUSTOM = "_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!"


def load_env(path: str) -> dict:
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _encode(plain: bytes) -> str:
    """Qoder 自定义 base64 变体：三段重排 + 字母表替换（'=' -> '$'）。"""
    std = base64.b64encode(plain).decode()
    n, a = len(std), len(std) // 3
    rearranged = std[n - a:] + std[a:n - a] + std[:a]
    table = {s: c for s, c in zip(_STD, _CUSTOM)}
    table["="] = "$"
    return "".join(table[ch] for ch in rearranged)


def machine_identity() -> tuple[str, str, str]:
    return (str(uuid.uuid4()),
            (str(uuid.uuid4()) + str(uuid.uuid4()))[:50],
            str(uuid.uuid4())[:18])


def _cosy_post(path: str, inner: dict, machine, timeout: float) -> dict:
    mid, mtoken, mtype = machine
    date = formatdate(usegmt=True)
    sig = hashlib.md5(f"cosy&{_SECRET}&{date}".encode()).hexdigest()
    inner_json = json.dumps(inner, separators=(",", ":"), ensure_ascii=False)
    body = _encode(json.dumps({"payload": inner_json, "encodeVersion": "1"},
                              separators=(",", ":")).encode())
    req = urllib.request.Request(GATEWAY + path, data=body.encode(), headers={
        "cosy-machinetoken": mtoken, "cosy-machinetype": mtype,
        "login-version": "v2", "appcode": "cosy", "accept": "application/json",
        "accept-encoding": "identity", "cosy-version": "0.1.43",
        "cosy-clienttype": "5", "date": date, "signature": sig,
        "content-type": "application/json", "cosy-machineid": mid,
        "user-agent": "Go-http-client/2.0",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(1 << 20))


def exchange(pat: str, machine, timeout: float) -> dict:
    return _cosy_post("/algo/api/v3/user/jobToken?Encode=1", {
        "personalToken": pat, "securityOauthToken": "", "refreshToken": "",
        "needRefresh": False, "authInfo": {}}, machine, timeout)


def refresh(pat: str, sot: str, rt: str, machine, timeout: float) -> dict:
    return _cosy_post("/algo/api/v3/user/jobToken?Encode=1", {
        "personalToken": pat, "securityOauthToken": sot, "refreshToken": rt,
        "needRefresh": True, "authInfo": {}}, machine, timeout)


def quota_usage(sot: str, timeout: float) -> dict:
    req = urllib.request.Request(OPENAPI + "/api/v2/quota/usage", headers={
        "Accept": "application/json", "Authorization": "Bearer " + sot})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(1 << 20))


def user_status(user_id: str, machine, timeout: float) -> dict:
    return _cosy_post("/algo/api/v3/user/status?Encode=1", {
        "userId": user_id, "personalToken": "", "securityOauthToken": "",
        "refreshToken": "", "needRefresh": False, "authInfo": {}}, machine, timeout)


# --- sash 面（每日签到活动）---
# 与 quota/usage 不同：签到走 /sash/api/v1/me/campaigns，认证复用同一枚 securityOauthToken
# （CN 区实测两族等价），但请求头是 sash 自己的客户端标识，不带 cosy 协议签名头。
# 协议参考 dingminhua/dsh-connect-qoder（upstream.ts），已本机 CN 账号只读实测。
_CAMPAIGNS = "/sash/api/v1/me/campaigns"


def _sash(method: str, path: str, sot: str, timeout: float, body: dict | None = None) -> dict:
    headers = {
        "authorization": "Bearer " + sot,
        "cosy-clienttype": "10",
        "accept": "application/json",
        "accept-language": "zh-CN",
        "user-agent": "Qoder",
    }
    data = None
    if method == "POST":
        headers["content-type"] = "application/json"
        headers["origin"] = OPENAPI
        data = json.dumps(body or {}).encode()
    req = urllib.request.Request(OPENAPI + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(1 << 20))


def campaigns(sot: str, timeout: float) -> dict:
    return _sash("GET", _CAMPAIGNS + "?forceRefresh=true", sot, timeout)


def claim(sot: str, campaign_id: str, timeout: float) -> dict:
    from urllib.parse import quote
    return _sash("POST", f"{_CAMPAIGNS}/{quote(str(campaign_id))}/claim", sot, timeout, {})