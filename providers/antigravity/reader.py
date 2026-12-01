"""agy 无头只读 slash 命令：/usage 与 /credits（CLI 本地拦截，零 token、不写对话库）。"""
from __future__ import annotations

import datetime
import json
import os
import subprocess

from providers.base import NO_CONSOLE_WINDOW


def _parse_json_envelope(stdout):
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if s.startswith("{"):
            return json.loads(s)
    return None


def run_slash_json(cmd_prefix, slash_cmd, timeout=45):
    try:
        r = subprocess.run(
            [*cmd_prefix, "-p", slash_cmd, "--output-format", "json", "--print-timeout", "30s"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, cwd=os.path.expanduser("~"),
            creationflags=NO_CONSOLE_WINDOW)
    except Exception as e:
        return None, f"执行异常: {e}"
    try:
        data = _parse_json_envelope(r.stdout)
    except Exception as e:
        return None, f"JSON 解析失败: {e}"
    if r.returncode != 0 or not data:
        err = (data or {}).get("error") or (r.stderr or r.stdout or "").strip()[-160:]
        return None, f"rc={r.returncode}: {err}"
    if data.get("status") != "SUCCESS":
        return None, f"status={data.get('status')}: {data.get('error') or ''}"
    return data, None


def read_usage(cmd_prefix, timeout=45):
    data, err = run_slash_json(cmd_prefix, "/usage", timeout=timeout)
    if err:
        return None, err
    groups = ((data.get("command") or {}).get("data") or {}).get("groups")
    if not isinstance(groups, list):
        return None, "返回中缺少 command.data.groups"
    return groups, None


def read_credits(cmd_prefix, timeout=45):
    data, err = run_slash_json(cmd_prefix, "/credits", timeout=timeout)
    if err:
        return None, err
    cdata = (data.get("command") or {}).get("data") or {}
    if "remaining_credits" not in cdata:
        return None, "返回中缺少 remaining_credits"
    return cdata.get("remaining_credits"), None


def parse_iso(s):
    """ISO-8601 UTC → 本地 epoch 秒；空值/1970 附近视为未激活(0)。"""
    if not s:
        return 0
    try:
        ts = int(datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
        return 0 if ts <= 86400 else ts
    except Exception:
        return 0
