@echo off
rem 手动启动 quota-hub 常驻服务（调试用；正式自启见 install_task.ps1）
cd /d "%~dp0.."
start "" /min ".venv\Scripts\pythonw.exe" run.py