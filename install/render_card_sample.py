"""从常驻服务 /api/summary 取当前数据，渲染两种风格的手机卡片样图（只读，零额度消耗）。"""
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.card import render

with urllib.request.urlopen("http://127.0.0.1:8790/api/summary", timeout=10) as r:
    summary = json.loads(r.read())

out_dir = os.path.join(ROOT, "data", "cards")
os.makedirs(out_dir, exist_ok=True)
img = render(summary)
path = os.path.join(out_dir, "sample-card.png")
img.save(path)
print(f"{path}  {img.width}x{img.height}")