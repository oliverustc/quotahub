"""常驻入口：调度器 + 通知 + Web 面板。单实例由 web 端口绑定保证（重复启动会绑定失败退出）。"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# pythonw 无控制台时 stdout/stderr 为 None，uvicorn/logging 会崩；兜底到 devnull
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

from core.app import App, ROOT


def main():
    app = App()
    log_dir = os.path.join(app.data_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[RotatingFileHandler(os.path.join(log_dir, "quota-hub.log"),
                                      maxBytes=2_000_000, backupCount=5, encoding="utf-8"),
                  logging.StreamHandler()])
    log = logging.getLogger("quota-hub")
    app.start()
    log.info("quota-hub 启动：%d 个 provider，%d 个 notifier", len(app.providers), len(app.notifiers))

    import uvicorn
    from web.api import create_app
    web = app.conf.get("web") or {}
    try:
        uvicorn.run(create_app(app), host=web.get("host", "127.0.0.1"),
                    port=web.get("port", 8790), log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
        log.info("quota-hub 退出")


if __name__ == "__main__":
    main()