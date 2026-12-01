# 注册 Windows 计划任务：登录时自启 quota-hub（pythonw 无窗口），崩溃后 60s 重启。
# 以当前用户运行：schtasks /create /tn "QuotaHub" /tr "\"%~dp0..\.venv\Scripts\pythonw.exe\" \"%~dp0..\run.py\"" /sc onlogon /rl limited /f
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
$run = Join-Path $root "run.py"
$action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$run`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartInterval (New-TimeSpan -Minutes 1) -RestartCount 999 `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "QuotaHub" -Action $action -Trigger $trigger -Settings $settings `
    -Description "quota-hub 额度锚定常驻服务 + web 面板 (127.0.0.1:8790)" -Force
Write-Host "已注册计划任务 QuotaHub（登录自启）。立即启动：Start-ScheduledTask -TaskName QuotaHub"