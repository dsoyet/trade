$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$config = Join-Path $root 'config/server.windows.local.json'
$cfg = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
if ($cfg.allow_trading -ne $false -or @($cfg.gateways | Where-Object enable_trading -eq $true).Count) { throw 'This task runs read-only configurations only.' }
$python = Join-Path $root '.venv/Scripts/python.exe'
$logs = Join-Path $root 'runtime/service'
New-Item -ItemType Directory -Path $logs -Force | Out-Null
Set-Location -LiteralPath $root
& $python -m trading_server.cli run --config $config 1>> (Join-Path $logs 'stdout.log') 2>> (Join-Path $logs 'stderr.log')
exit $LASTEXITCODE
