"""飞书发送链路自测：一条文本 + 一张卡片图片消息。凭据运行时自读，只打印发送结果。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import yaml

from notifiers.feishu import FeishuNotifier

with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
    conf = yaml.safe_load(f)
n = FeishuNotifier((conf.get("notifiers") or {}).get("feishu") or {}, ROOT)

ok_text = n._post_message("text", {"text": "quota-hub 链路自测：文本消息通道正常。"})
ok_img = n.send_image(os.path.join(ROOT, "data", "cards", "sample-card.png"))
print(f"text={ok_text} image={ok_img}")
sys.exit(0 if ok_text and ok_img else 1)