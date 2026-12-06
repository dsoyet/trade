$ErrorActionPreference = 'Stop'
Start-ScheduledTask -TaskName 'TradingServer-ReadOnly'
Write-Output 'Start requested. Use status.ps1 to verify gateway readiness.'
