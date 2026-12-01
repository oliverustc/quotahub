param([switch]$StopOnly)
$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
$run = Join-Path $root "run.py"
$p = (Get-NetTCPConnection -LocalPort 8790 -State Listen).OwningProcess
if ($p) { Stop-Process -Id $p -Force }
if ($StopOnly) { exit 0 }
Start-Sleep 1
Start-Process -WindowStyle Hidden $pyw -ArgumentList "`"$run`"" -WorkingDirectory $root
Start-Sleep 4
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8790/api/summary).StatusCode