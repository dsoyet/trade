# Run in a disposable directory. The service operations are mocked.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
$deployment="$root\deployment"
$releases="$root\app"
$runtime="$root\runtime"
$configDir="$root\config"
$xmlPath="$root\service.xml"
$current="$deployment\current.json"
$previous="$deployment\previous.json"
$service='Mock'
$a='a'*40
$b='b'*40
$e='e'*40
$exe="$runtime\$e\Scripts\python.exe"
$cfg="$configDir\active.json"
foreach ($dir in $deployment,$configDir,"$releases\$a\src\trading_server","$releases\$b\src\trading_server","$runtime\$e\Scripts") {
    New-Item -ItemType Directory -Path $dir | Out-Null
}
foreach ($f in $exe,$cfg,"$root\stop.py","$releases\$a\src\trading_server\cli.py","$releases\$b\src\trading_server\cli.py") {
    [IO.File]::WriteAllText($f,'{}')
}
[IO.File]::WriteAllText("$runtime\$e\pyvenv.cfg",'version_info = 3.13.18')
$xml = "<service><executable>$exe</executable><stopexecutable>$exe</stopexecutable><arguments>-m trading_server.cli run --config &quot;$cfg&quot;</arguments><stoparguments>&quot;$root\stop.py&quot; data</stoparguments><env name='PYTHONPATH' value='$releases\$a\src'/></service>"
[IO.File]::WriteAllText($xmlPath,$xml)
[IO.File]::WriteAllText("$root\candidate.xml",$xml.Replace("\$a\","\$b\"))
$source=[IO.File]::ReadAllText("$PSScriptRoot\..\scripts\windows\service.ps1")
$start=$source.IndexOf('function Write-JsonFile')
. ([scriptblock]::Create($source.Substring($start,$source.IndexOf('function Set-PrivateAcl')-$start)))
$start=$source.IndexOf('function Get-LaunchRecord')
. ([scriptblock]::Create($source.Substring($start,$source.IndexOf('function Wait-Ready')-$start)))
function Start-Service { if ($args[0] -ne 'Mock') { throw 'Unexpected service' } }
function Stop-Service { if ($args[0] -ne 'Mock') { throw 'Unexpected service' } }
function Wait-Ready {
    $live = Get-LaunchRecord $xmlPath
    if ($fail -and $live.revision -eq $b) { throw 'Simulated startup failure' }
    return $live
}
$old = Save-Launch $xmlPath
$fail=$true
try { Switch-Launch "$root\candidate.xml" $old; throw 'Missing failure' }
catch { if ($_.Exception.Message -ne 'Simulated startup failure') { throw } }
if ((Get-LaunchRecord $xmlPath).revision -ne $a) { throw 'Recovery failed' }
$fail=$false
Switch-Launch "$root\candidate.xml" $old | Out-Null
$live = Get-Content $current -Raw | ConvertFrom-Json
$prior = Get-Content $previous -Raw | ConvertFrom-Json
if ($live.source_commit -ne $b -or $live.environment_revision -ne $e -or $prior.revision -ne $a) { throw 'Wrong record' }
Assert-Archive $prior
Switch-Launch $prior.launch_path $live | Out-Null
if ((Get-LaunchRecord $xmlPath).revision -ne $a -or (Get-Content $previous -Raw|ConvertFrom-Json).revision -ne $b) { throw 'Rollback failed' }
[IO.File]::WriteAllText($cfg,'changed')
try { Assert-Archive $prior; throw 'Missed drift' }
catch { if ($_.Exception.Message -notmatch 'config_sha256') { throw } }
'PASS: activation, environment reuse, recovery, rollback, config drift'
