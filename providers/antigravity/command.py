"""Run Antigravity CLI commands from the background service."""
from __future__ import annotations

import ntpath
import os
import subprocess

from providers.base import NO_CONSOLE_WINDOW


def run_agy(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    env = None
    if os.name == "nt" and ntpath.basename(cmd[0]).lower() not in {"wsl", "wsl.exe"}:
        # The native updater can open a console from a descendant of this process.
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    return subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        cwd=os.path.expanduser("~"), creationflags=NO_CONSOLE_WINDOW, env=env,
    )
