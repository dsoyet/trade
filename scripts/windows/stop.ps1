$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
& (Join-Path $root '.venv/Scripts/python.exe') -m trading_server.cli stop --config (Join-Path $root 'config/server.windows.local.json')
if ($LASTEXITCODE -ne 0) { throw 'Stop request failed.' }
$deadline = (Get-Date).AddSeconds(45)
do {
    $task = Get-ScheduledTask -TaskName 'TradingServer-ReadOnly'
    if ($task.State -ne 'Running') { Write-Output 'Stopped.'; exit 0 }
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $deadline)
throw 'Shutdown still pending; inspect logs. No forced process termination was attempted.'
