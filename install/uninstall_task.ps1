# 移除 quota-hub 计划任务（不停止正在运行的进程；停止用 taskkill 或重启）
Unregister-ScheduledTask -TaskName "QuotaHub" -Confirm:$false
Write-Host "已移除计划任务 QuotaHub"