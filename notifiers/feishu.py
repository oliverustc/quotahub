"""飞书通知：运行时自读 env 文件中的 FEISHU_APP_ID / FEISHU_APP_SECRET（绝不打印/入库）。
tenant_access_token → im/v1/messages 发到指定会话。只推送 config.notify_types 里的事件类型。"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.client import HTTPException

from core.models import Event
from .base import Notifier

log = logging.getLogger(__name__)
_TOKEN_EXPIRED_CODES = {99991661, 99991663, 99991664, 99991668}


def _request_json(req, timeout: int, operation: str) -> tuple[dict | None, bool]:
    """返回 (data, token_expired)。报错仅记录状态码与错误类型，绝不输出令牌或正文。"""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        log.warning("飞书%s失败：HTTP %s", operation, e.code)
        expired = e.code == 401
        e.close()
        return None, expired
    except (OSError, ValueError, HTTPException) as e:
        log.warning("飞书%s失败：%s", operation, type(e).__name__)
        return None, False
    if not isinstance(data, dict) or not isinstance(data.get("code"), int):
        log.warning("飞书%s失败：响应格式无效", operation)
        return None, False
    if data["code"] != 0:
        log.warning("飞书%s失败：API code=%s", operation, data["code"])
        return None, data["code"] in _TOKEN_EXPIRED_CODES
    return data, False


def _read_env(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


class FeishuNotifier(Notifier):
    name = "feishu"

    def __init__(self, conf: dict, root: str):
        super().__init__(conf)
        self.env_file = os.path.join(root, conf.get("env_file") or "secrets/feishu.env")
        self.chat_id = conf.get("chat_id")
        self.domain = (conf.get("domain") or "https://open.feishu.cn").rstrip("/")
        self.types = set(conf.get("notify_types") or ["daily_summary", "alert", "model_watch"])
        self._token = None
        self._token_exp = 0.0
        self._token_lock = threading.Lock()

    def match(self, ev: Event) -> bool:
        return ev.type in self.types

    def _get_token(self, force_refresh: bool = False) -> str | None:
        with self._token_lock:
            if not force_refresh and self._token and time.time() < self._token_exp - 60:
                return self._token
            if force_refresh:
                self._token = None
                self._token_exp = 0.0
            env = _read_env(self.env_file)
            app_id, secret = env.get("FEISHU_APP_ID"), env.get("FEISHU_APP_SECRET")
            if not app_id or not secret:
                log.warning("飞书获取令牌失败：缺少应用凭据")
                return None
            body = json.dumps({"app_id": app_id, "app_secret": secret}).encode()
            req = urllib.request.Request(self.domain + "/open-apis/auth/v3/tenant_access_token/internal",
                                         data=body, headers={"Content-Type": "application/json"})
            data, _ = _request_json(req, 15, "获取令牌")
            if data is None:
                return None
            self._token = data.get("tenant_access_token")
            if not self._token:
                log.warning("飞书获取令牌失败：响应缺少令牌")
                return None
            self._token_exp = time.time() + (data.get("expire") or 7200)
            return self._token

    def _post_message(self, msg_type: str, content: dict) -> bool:
        if not self.chat_id:
            log.warning("飞书发送消息失败：缺少 chat_id")
            return False
        body = json.dumps({
            "receive_id": self.chat_id,
            "msg_type": msg_type,
            "content": json.dumps(content, ensure_ascii=False),
        }).encode()
        for attempt in range(2):
            token = self._get_token(force_refresh=(attempt == 1))
            if not token:
                return False
            req = urllib.request.Request(
                self.domain + "/open-apis/im/v1/messages?receive_id_type=chat_id",
                data=body, headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            data, expired = _request_json(req, 15, f"发送 {msg_type} 消息")
            if data is not None:
                return True
            if not expired:
                return False
        return False

    def handle(self, ev: Event):
        if ev.type == "card":
            self.send_image((ev.data or {}).get("path") or "")
            return
        self._post_message("text", {"text": ev.text})

    def upload_image(self, path: str) -> str | None:
        try:
            with open(path, "rb") as f:
                png = f.read()
        except OSError as e:
            log.warning("飞书上传图片失败：读取卡片时遇到 %s", type(e).__name__)
            return None
        boundary = f"----quotaHub{uuid.uuid4().hex}"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image_type\"\r\n\r\nmessage\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"card.png\"\r\n"
                f"Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{boundary}--\r\n".encode()
        data = None
        for attempt in range(2):
            token = self._get_token(force_refresh=(attempt == 1))
            if not token:
                return None
            req = urllib.request.Request(
                self.domain + "/open-apis/im/v1/images", data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                         "Authorization": f"Bearer {token}"})
            data, expired = _request_json(req, 30, "上传图片")
            if data is not None or not expired:
                break
        if data is None:
            return None
        payload = data.get("data")
        key = payload.get("image_key") if isinstance(payload, dict) else None
        if not key:
            log.warning("飞书上传图片失败：响应缺少 image_key")
        return key

    def send_image(self, path: str) -> bool:
        key = self.upload_image(path)
        return bool(key) and self._post_message("image", {"image_key": key})


def create(conf: dict, root: str) -> Notifier:
    return FeishuNotifier(conf, root)
