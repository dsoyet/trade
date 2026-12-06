$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
Get-ScheduledTask -TaskName 'TradingServer-ReadOnly' | Select-Object TaskName,State
& (Join-Path $root '.venv/Scripts/python.exe') -m trading_server.cli status --config (Join-Path $root 'config/server.windows.local.json')
