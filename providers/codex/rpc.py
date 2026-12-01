"""codex app-server 只读 JSON-RPC：account/rateLimits/read（零额度消耗）。"""
from __future__ import annotations

import json
import os
import subprocess
import time
from contextlib import suppress
from queue import Empty, SimpleQueue
from threading import Thread

from providers.base import NO_CONSOLE_WINDOW


def read_limits(exe: str, codex_home: str, timeout: int = 90):
    env = dict(os.environ)
    env["CODEX_HOME"] = codex_home
    deadline = time.monotonic() + timeout
    try:
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                             errors="replace", bufsize=1, env=env,
                             creationflags=NO_CONSOLE_WINDOW)
    except OSError as e:
        return None, f"app-server 启动失败: {e}"

    replies = SimpleQueue()

    def read_stdout():
        try:
            with p.stdout:
                for line in p.stdout:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and ("result" in msg or "error" in msg):
                        replies.put(msg)
        finally:
            replies.put(None)

    reader = Thread(target=read_stdout, name="codex-app-server-stdout", daemon=True)
    reader.start()

    def send(msg):
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    def request(method, request_id, params=None):
        msg = {"method": method, "id": request_id}
        if params is not None:
            msg["params"] = params
        send(msg)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, f"{method} 超时（{timeout}s）"
            try:
                reply = replies.get(timeout=remaining)
            except Empty:
                return None, f"{method} 超时（{timeout}s）"
            if reply is None:
                return None, f"{method} 未响应，app-server 已关闭输出"
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                detail = json.dumps(reply["error"], ensure_ascii=False)[:200]
                return None, f"{method} RPC 错误: {detail}"
            return reply["result"], None

    try:
        _, err = request("initialize", 1, {"clientInfo": {"name": "quota-hub", "version": "1.0"}})
        if err:
            return None, err
        send({"method": "initialized"})
        result, err = request("account/rateLimits/read", 2)
        if not err and not isinstance(result, dict):
            return None, "account/rateLimits/read 返回数据无效"
        return result, err
    except OSError as e:
        return None, f"app-server 通信失败: {e}"
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        with suppress(BrokenPipeError):
            p.stdin.close()
        reader.join(timeout=1)
