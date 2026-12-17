[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('install','deploy','update','start','stop','restart','status','verify','rollback','reconcile')]
    [string]$Action,
    [ValidatePattern('^[0-9a-f]{40}$')][string]$Revision,
    [string]$EncryptedSettings,
    [string]$WheelHouse,
    [string]$QmtLaunchConfig,
    [string]$QmtWheelHouse,
    [string]$QmtTradingPolicy,
    [string]$QmtTradingWheelHouse,
    [switch]$ReuseEnvironment,
    [switch]$Offline,
    [string]$ProjectGitConfig,
    [string]$ListenAddress = '127.0.0.1',
    [string]$AllowedPeer,
    [switch]$VpcSecurityGroupConfirmed,
    [switch]$PreserveFirewall
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$app = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'TradingServer'
$base = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'TradingServer'
$deployment = Join-Path $base 'deployment'
$releases = Join-Path $app 'app'
$runtime = Join-Path $app 'runtime'
$scripts = Join-Path $app 'scripts'
$logs = Join-Path $base 'logs'
$data = Join-Path $base 'data'
$state = Join-Path $base 'state'
$secrets = Join-Path $base 'secrets'
$encrypted = Join-Path $secrets 'ctp.sops.json'
$cache = Join-Path $base 'cache'
$configDir = Join-Path $base 'config'
$config = Join-Path $configDir 'server.json'
$key = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'sops\age\keys.txt'
$current = Join-Path $deployment 'current.json'
$previous = Join-Path $deployment 'previous.json'
$wrapper = Join-Path $scripts 'TradingServer.exe'
$xmlPath = Join-Path $scripts 'TradingServer.xml'
$uv = Join-Path $scripts 'uv.exe'
$sops = Join-Path $scripts 'sops.exe'
$service = 'TradingServer'
$identity = "NT SERVICE\$service"
$gitUrl = 'https://github.com/dsoyet/trade.git'
$pythonVersion = '3.13.18'

function Invoke-Native {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path -Leaf $Program) failed (exit $LASTEXITCODE)" }
}

function Write-JsonFile($Path, $Object) {
    $temp = "$Path.$PID.tmp"
    [IO.File]::WriteAllText($temp, ($Object | ConvertTo-Json -Depth 10), [Text.UTF8Encoding]::new($false))
    if (Test-Path -LiteralPath $Path) { [IO.File]::Replace($temp, $Path, [NullString]::Value) }
    else { [IO.File]::Move($temp, $Path) }
}

function Set-PrivateAcl($Path, $ServiceRights, [switch]$Directory) {
    $acl = if ($Directory) { [Security.AccessControl.DirectorySecurity]::new() }
           else { [Security.AccessControl.FileSecurity]::new() }
    $admin = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    $system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $acl.SetOwner($admin)
    $acl.SetAccessRuleProtection($true, $false)
    $inherit = if ($Directory) { 'ContainerInherit, ObjectInherit' } else { 'None' }
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($admin, 'FullControl', $inherit, 'None', 'Allow'))
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($system, 'FullControl', $inherit, 'None', 'Allow'))
    if ($ServiceRights) {
        $sid = ([Security.Principal.NTAccount]::new($identity)).Translate([Security.Principal.SecurityIdentifier])
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid, $ServiceRights, $inherit, 'None', 'Allow'))
    }
    $sections = [Security.AccessControl.AccessControlSections]'Access,Owner'
    if ((Get-Acl -LiteralPath $Path).GetSecurityDescriptorSddlForm($sections) -ne $acl.GetSecurityDescriptorSddlForm($sections)) {
        Set-Acl -LiteralPath $Path -AclObject $acl
    }
}

function Get-PinnedAsset($Url, $Digest, $Destination) {
    if ((Test-Path -LiteralPath $Destination) -and (Get-FileHash -LiteralPath $Destination).Hash -eq $Digest) { return }
    $temp = "$Destination.$PID.download"
    try {
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 120 -Uri $Url -OutFile $temp
        if ((Get-FileHash -LiteralPath $temp).Hash -ne $Digest) { throw 'Pinned tool digest mismatch' }
        Move-Item -LiteralPath $temp -Destination $Destination -Force
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
    }
}

function Prepare-Release {
    if (!$Revision -or !$ProjectGitConfig) { throw 'Revision and ProjectGitConfig are required' }
    $env:GIT_CONFIG_GLOBAL = (Resolve-Path -LiteralPath $ProjectGitConfig).Path
    $env:GIT_CONFIG_NOSYSTEM = '1'
    $env:GIT_TERMINAL_PROMPT = '0'
    $git = (Get-Command git.exe -ErrorAction Stop).Source
    $repo = Join-Path $deployment 'source.git'
    $source = Join-Path $releases $Revision
    $venv = Join-Path $runtime $Revision
    if (!(Test-Path -LiteralPath (Join-Path $source 'pyproject.toml'))) {
        if (!(Test-Path -LiteralPath $repo)) { Invoke-Native $git @('init','--bare','--initial-branch=main',$repo) | Out-Null }
        $remotes = @(Invoke-Native $git @('-C',$repo,'remote'))
        if ('origin' -notin $remotes) { Invoke-Native $git @('-C',$repo,'remote','add','origin',$gitUrl) | Out-Null }
        if ((Invoke-Native $git @('-C',$repo,'remote','get-url','origin')) -ne $gitUrl) { throw 'Unexpected deployment remote' }
        Invoke-Native $git @('-C',$repo,'fetch','--no-tags','--depth=1','origin',$Revision) | Out-Null
        $resolved = Invoke-Native $git @('-C',$repo,'rev-parse','FETCH_HEAD')
        if ($resolved -ne $Revision) { throw 'Fetched source does not match the requested revision' }
        $archive = Join-Path $deployment "$Revision.tar"
        $unpacked = Join-Path $releases "$Revision.$PID.source"
        New-Item -ItemType Directory -Path $unpacked | Out-Null
        try {
            Invoke-Native $git @('-C',$repo,'archive','--format=tar','-o',$archive,$Revision)
            Invoke-Native 'tar.exe' @('-xf',$archive,'-C',$unpacked)
            Move-Item -LiteralPath $unpacked -Destination $source
        } finally {
            if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive }
        }
    }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime 'python'
    $env:UV_CACHE_DIR = Join-Path $cache 'uv'
    $env:UV_PROJECT_ENVIRONMENT = $venv
    $python = Join-Path $venv 'Scripts\python.exe'
    if (!(Test-Path -LiteralPath (Join-Path $venv '.ready'))) {
        Invoke-Native $uv @('python','install','--no-bin','--no-registry',$pythonVersion) | Out-Null
        if ($WheelHouse) {
            $req = Join-Path $deployment "$Revision.requirements.txt"
            Invoke-Native $uv @('export','--project',$source,'--locked','--no-dev','--extra','ctp','--no-emit-project','--output-file',$req) | Out-Null
            if (!(Test-Path -LiteralPath $python)) {
                Invoke-Native $uv @('venv','--python',$pythonVersion,$venv) | Out-Null
            }
            Invoke-Native $uv @('pip','sync','--offline','--no-index','--no-build','--require-hashes',
                                '--find-links',$WheelHouse,'--python',$python,$req) | Out-Null
        } else {
            $sync = @('sync','--project',$source,'--python',$pythonVersion,'--locked','--no-dev','--extra','ctp','--no-install-project','--no-build')
            if ($Offline) { $sync += '--offline' }
            Invoke-Native $uv $sync | Out-Null
        }
    }
    if ($QmtLaunchConfig) {
        if (!(Test-Path -LiteralPath $QmtLaunchConfig -PathType Leaf) -or !$QmtWheelHouse) { throw 'QMT launch configuration and verified wheelhouse are required' }
        $manifest = Get-Content -LiteralPath (Join-Path $QmtWheelHouse 'sha256.json') -Raw | ConvertFrom-Json
        $wheels = @(foreach ($pattern in 'cfquant-0.2.91-*.whl','psutil-*.whl','pycryptodome-*.whl') {
            $matches = @($manifest | Where-Object { $_.Name -like $pattern -and $_.Name -match '^[a-zA-Z0-9_.-]+$' })
            if ($matches.Count -ne 1) { throw 'Expected one pinned QMT dependency wheel' }
            $wheel = Join-Path $QmtWheelHouse $matches[0].Name
            if ((Get-FileHash -LiteralPath $wheel).Hash -ne $matches[0].SHA256) { throw 'QMT wheel SHA-256 mismatch' }
            $wheel
        })
        Invoke-Native $uv (@('pip','install','--python',$python,'--offline','--no-index','--no-deps') + $wheels) | Out-Null
    }
    if ($QmtTradingPolicy) {
        if (!$QmtLaunchConfig -or !$QmtTradingWheelHouse) { throw 'QMT bridge and verified signing guard wheels are required' }
        $manifest = Get-Content -LiteralPath (Join-Path $QmtTradingWheelHouse 'sha256.json') -Raw | ConvertFrom-Json
        if (@($manifest | Where-Object { $_.Name -like 'trading_mcp-*.whl' }).Count -ne 1) {
            throw 'Expected one pinned Trading MCP wheel'
        }
        $wheels = @(foreach ($entry in $manifest) {
            if ($entry.Name -notmatch '^[a-zA-Z0-9_.-]+\.whl$') { throw 'Invalid signed guard wheel' }
            $wheel = Join-Path $QmtTradingWheelHouse $entry.Name
            if ((Get-FileHash -LiteralPath $wheel).Hash -ne $entry.SHA256) { throw 'Signed guard wheel hash mismatch' }
            $wheel
        })
        Invoke-Native $uv (@('pip','install','--python',$python,'--offline','--no-index','--no-deps') + $wheels) | Out-Null
        Invoke-Native $python @('-c','import trading_mcp.phase1_guard') | Out-Null
    }
    New-Item -ItemType Directory -Path (Join-Path $data '.vntrader') -Force | Out-Null
    Push-Location -LiteralPath $data
    try {
        $versions = Invoke-Native $python @('-c',"import json, platform, importlib.metadata as m; from vnpy_ctp import CtpGateway; print(json.dumps(dict(python=platform.python_version(),vnpy=m.version('vnpy'),ctp=m.version('vnpy-ctp'))))")
        if ($QmtLaunchConfig) { Invoke-Native $python @('-c','import cfquant, psutil, Crypto; assert tuple(map(int, cfquant.__version__.split(chr(46)))) == (0, 2, 91)') | Out-Null }
    } finally {
        Pop-Location
    }
    New-Item -ItemType File -Path (Join-Path $venv '.ready') -Force | Out-Null
    $versions | ConvertFrom-Json
}

function Write-ServiceXml($Rev) {
    $source = Join-Path (Join-Path $releases $Rev) 'src'
    $python = Join-Path (Join-Path $runtime $Rev) 'Scripts\python.exe'
    $stopScript = Join-Path (Join-Path $releases $Rev) 'scripts\windows\request-stop.py'
    $escaped = @{}
    foreach ($name in 'data','logs','config','sops','key','source','python','stopScript') {
        $escaped[$name] = [Security.SecurityElement]::Escape((Get-Variable $name -ValueOnly))
    }
    $argsRun = "-m trading_server.cli run --config &quot;$($escaped.config)&quot;"
    $argsStop = "&quot;$($escaped.stopScript)&quot; &quot;$($escaped.data)&quot;"
    $text = @"
<service>
  <id>TradingServer</id><name>TradingServer</name>
  <description>CS89 Trading Server</description>
  <executable>$($escaped.python)</executable><arguments>$argsRun</arguments>
  <stopexecutable>$($escaped.python)</stopexecutable><stoparguments>$argsStop</stoparguments>
  <workingdirectory>$($escaped.data)</workingdirectory>
  <logpath>$($escaped.logs)</logpath>
  <log mode="roll-by-size"><sizeThreshold>10240</sizeThreshold><keepFiles>5</keepFiles></log>
  <env name="PYTHONPATH" value="$($escaped.source)"/>
  <env name="SOPS_EXECUTABLE" value="$($escaped.sops)"/>
  <env name="SOPS_AGE_KEY_FILE" value="$($escaped.key)"/>
  <env name="PYTHONDONTWRITEBYTECODE" value="1"/>
  <env name="PYTHONUTF8" value="1"/>
  <env name="LANGUAGE" value="en_US"/>
  <startmode>Automatic</startmode><delayedAutoStart>true</delayedAutoStart>
  <stoptimeout>30 sec</stoptimeout><resetfailure>1 hour</resetfailure>
  <onfailure action="restart" delay="20 sec"/>
  <onfailure action="restart" delay="60 sec"/>
  <onfailure action="none"/>
</service>
"@
    [IO.File]::WriteAllText($xmlPath, $text, [Text.UTF8Encoding]::new($false))
}

function Get-LaunchRecord([string]$Path) {
    $file = Get-Item -LiteralPath $Path
    $launch = ([xml][IO.File]::ReadAllText($file.FullName)).service
    $src = [string]($launch.env | Where-Object name -eq 'PYTHONPATH').value
    $rev = Split-Path (Split-Path $src) -Leaf
    $exe = [string]$launch.executable
    $envDir = Split-Path (Split-Path $exe)
    $envId = Split-Path $envDir -Leaf
    if ($rev -notmatch '^[a-f0-9]{40}$' -or $envId -notmatch '^[a-f0-9]{40}$' -or
        $src -ne "$releases\$rev\src" -or $exe -ne "$runtime\$envId\Scripts\python.exe" -or
        $launch.arguments -notmatch '^(-m trading_server.cli run --config )"([^"]+)"$') { throw 'Invalid service launch paths' }
    $cfgPath = $Matches[2]
    if ((Split-Path $cfgPath) -ne $configDir -or $launch.stoparguments -notmatch '^"([^"]+)" ') { throw 'Invalid launch configuration' }
    $stopPath = $Matches[1]
    foreach ($f in @("$src\trading_server\cli.py",$exe,$cfgPath,$stopPath,$launch.stopexecutable)) {
        if (!(Test-Path -LiteralPath $f -PathType Leaf)) { throw 'Incomplete launch resources' }
    }
    $version = [IO.File]::ReadAllText("$envDir\pyvenv.cfg")
    if ($version -notmatch '(?m)^version(_info)?\s*=\s*([0-9.]+)') { throw 'Unknown interpreter' }
    $pyVersion = $Matches[2]
    $hash = (Get-FileHash -LiteralPath $file.FullName).Hash
    return [ordered]@{
        revision=$rev; source_commit=$rev; environment_revision=$envId
        environment_version="python-$pyVersion/$envId"; executable=$exe; config_path=$cfgPath
        config_sha256=(Get-FileHash -LiteralPath $cfgPath).Hash
        deployed_at=$file.LastWriteTimeUtc.ToString('o'); launch_sha256=$hash
        launch_path=(Join-Path $deployment "launch-$hash.xml")
    }
}

function Save-Launch([string]$Path) {
    $record = Get-LaunchRecord $Path
    if (!(Test-Path -LiteralPath $record.launch_path)) { Copy-Item -LiteralPath $Path -Destination $record.launch_path }
    if ((Get-FileHash -LiteralPath $record.launch_path).Hash -ne $record.launch_sha256) { throw 'Launch archive mismatch' }
    return $record
}

function Assert-Running($Record) {
    $live = Wait-Ready
    if ($live.source_commit -and ($live.source_commit -ne $Record.source_commit -or
        $live.environment_version -ne $Record.environment_version -or !$live.deployed_at -or
        [Math]::Abs(([DateTimeOffset]$live.deployed_at - [DateTimeOffset]$Record.deployed_at).TotalMilliseconds) -gt 1)) {
        throw 'Runtime release mismatch'
    }
    if (!$live.source_commit -and (Test-Path "$releases\$($Record.revision)\src\trading_server\release.py")) {
        throw 'Missing release stamp'
    }
}

function Assert-Archive($Record) {
    $saved = Get-LaunchRecord $Record.launch_path
    foreach ($keyName in 'source_commit','environment_version','launch_sha256','config_sha256','config_path','executable') {
        if ($saved[$keyName] -ne $Record.$keyName) { throw "Rollback resource mismatch: $keyName" }
    }
}

function Switch-Launch([string]$Target, $Before) {
    $after = Get-LaunchRecord $Target
    Assert-Archive $Before
    if ($after.launch_sha256 -eq $Before.launch_sha256) { throw 'Already active' }
    $backupXml = Join-Path $deployment "before-$($after.revision).xml"
    Copy-Item -LiteralPath $xmlPath -Destination $backupXml -Force
    $prior = if (Test-Path $previous) { [IO.File]::ReadAllText($previous) | ConvertFrom-Json }
    Stop-Service $service
    try {
        [IO.File]::WriteAllBytes($xmlPath,[IO.File]::ReadAllBytes($Target))
        Start-Service $service
        $record = Save-Launch $xmlPath
        Assert-Running $record
        Write-JsonFile $previous $Before
        Write-JsonFile $current $record
    } catch {
        Stop-Service $service
        Copy-Item -LiteralPath $Before.launch_path -Destination $xmlPath -Force
        (Get-Item $xmlPath).LastWriteTimeUtc = ([DateTimeOffset]$Before.deployed_at).UtcDateTime
        Start-Service $service
        Assert-Running $Before
        if ($prior) { Write-JsonFile $previous $prior }
        Write-JsonFile $current $Before
        throw
    }
    $record | ConvertTo-Json
}

function Wait-Ready {
    $statusPath = Join-Path $data 'status.json'
    for ($i=0; $i -lt 40; $i++) {
        if ((Get-Service $service).Status -eq 'Running' -and (Test-Path -LiteralPath $statusPath)) {
            try {
                $snap = Get-Content -LiteralPath $statusPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $launch = ([xml](Get-Content -LiteralPath $xmlPath -Raw -Encoding UTF8)).service
                if ($launch.arguments -notmatch '--config "([^"]+)"$') { throw 'Missing active config' }
                $configured = Get-Content -LiteralPath $Matches[1] -Raw -Encoding UTF8 | ConvertFrom-Json
                $address = ([Uri]$configured.rpc.rep).Host
                $listeners = @(Get-NetTCPConnection -State Listen -LocalPort 4101,4102 -ErrorAction SilentlyContinue)
                $expectedReadOnly = !$configured.allow_trading
                if ($snap.rpc_active -and $snap.readonly -eq $expectedReadOnly -and !$snap.stopping -and
                    @($listeners | Where-Object { $_.LocalAddress -eq $address -and $_.OwningProcess -eq $snap.pid }).Count -eq 2) {
                    return [ordered]@{ service='Running'; address=$address; rpc=$true; readonly=$snap.readonly; gateway=$snap.gateways.CTP_LIVE
                        source_commit=$snap.source_commit; environment_version=$snap.environment_version
                        deployed_at=$snap.deployed_at }
                }
            } catch { }
        }
        Start-Sleep -Seconds 1
    }
    throw 'TradingServer did not start its configured RPC listeners'
}

if ($Action -in 'start','stop','restart','status','verify') {
    switch ($Action) {
        'start' { Start-Service $service; Wait-Ready | ConvertTo-Json -Depth 8 }
        'stop' { Stop-Service $service; (Get-Service $service).Status }
        'restart' { Restart-Service $service; Wait-Ready | ConvertTo-Json -Depth 8 }
        'status' {
            $state = Get-Service $service
            if ($state.Status -eq 'Running') {
                $actual = Get-LaunchRecord $xmlPath
                Assert-Running $actual
                $actual | ConvertTo-Json
            }
            else { $state }
        }
        'verify' { Wait-Ready | ConvertTo-Json -Depth 8 }
    }
    return
}

$guard = [Threading.Mutex]::new($false, 'Global\TradingServerDeployment')
if (!$guard.WaitOne(0)) { $guard.Dispose(); throw 'Another deployment is in progress' }
try {
    if ($Action -eq 'reconcile' -or $ReuseEnvironment -or ($Action -eq 'rollback' -and (Test-Path $previous))) {
        $before = Save-Launch $xmlPath
        Assert-Running $before
        if ($Action -eq 'reconcile') {
            $prior = Save-Launch (Join-Path $deployment "before-$($before.revision).xml")
            if ($prior.launch_sha256 -eq $before.launch_sha256 -or
                [DateTimeOffset]$prior.deployed_at -ge [DateTimeOffset]$before.deployed_at) { throw 'Invalid predecessor' }
            foreach ($path in $current,$previous) {
                if ((Test-Path $path) -and !(Test-Path "$path.pre-reconcile")) { Copy-Item $path "$path.pre-reconcile" }
            }
            Write-JsonFile $previous $prior
            Write-JsonFile $current $before
            $before | ConvertTo-Json
            return
        }
        $recorded = [IO.File]::ReadAllText($current) | ConvertFrom-Json
        Assert-Archive $recorded
        if ($recorded.launch_sha256 -ne $before.launch_sha256) { throw 'Reconcile running deployment first' }
        if ($Action -eq 'rollback') {
            $prior = [IO.File]::ReadAllText($previous) | ConvertFrom-Json
            Assert-Archive $prior
            Switch-Launch $prior.launch_path $before
            return
        }
        if ($Action -ne 'update' -or !$Revision) { throw 'Use update with a staged Revision' }
        foreach ($name in 'uv.lock','pyproject.toml') {
            if ((Get-FileHash "$releases\$Revision\$name").Hash -ne
                (Get-FileHash "$releases\$($before.revision)\$name").Hash) { throw "Changed dependency input: $name" }
        }
        $candidate = Join-Path $deployment "candidate-$Revision.xml"
        $text = [IO.File]::ReadAllText($xmlPath).Replace("$releases\$($before.revision)\src","$releases\$Revision\src")
        [IO.File]::WriteAllText($candidate,$text,[Text.UTF8Encoding]::new($false))
        if ((Get-LaunchRecord $candidate).revision -ne $Revision) { throw 'Incorrect staged revision' }
        Switch-Launch $candidate $before
        return
    }
    if ($Action -eq 'rollback') { throw 'No validated previous release' } else {
        if (!(Test-Path -LiteralPath $key)) { throw 'Expected an existing host age key' }
        if ($ListenAddress -ne '127.0.0.1') {
            $localIp = [Net.IPAddress]::Parse($ListenAddress)
            $peerIp = [Net.IPAddress]::Parse($AllowedPeer)
            $private = '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.)'
            if (!$VpcSecurityGroupConfirmed -or "$localIp" -notmatch $private -or "$peerIp" -notmatch $private -or
                !(Get-NetIPAddress -IPAddress $ListenAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue)) {
                throw 'Private binding requires an assigned private IPv4 address, one private peer and confirmed security group'
            }
            if ($PreserveFirewall) {
                $rule = Get-NetFirewallRule -Name 'TradingServer-VPC-RPC' -ErrorAction Stop
                $addresses = $rule | Get-NetFirewallAddressFilter
                $ports = $rule | Get-NetFirewallPortFilter
                if ($rule.Enabled -ne 'True' -or $rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow' -or
                    ($addresses.LocalAddress -join ',') -ne $ListenAddress -or
                    ($addresses.RemoteAddress -join ',') -ne $AllowedPeer -or
                    $ports.Protocol -ne 'TCP' -or (($ports.LocalPort | Sort-Object) -join ',') -ne '4101,4102') {
                    throw 'Existing CTP RPC firewall rule differs from the deployment'
                }
            }
        }
        foreach ($directory in $app,$base,$deployment,$releases,$runtime,$scripts,$logs,$data,$state,$secrets,$cache,$configDir) {
            New-Item -ItemType Directory -Path $directory -Force | Out-Null
        }
        Set-PrivateAcl $deployment $null -Directory
        Get-PinnedAsset 'https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe' '05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da' $wrapper
        Get-PinnedAsset 'https://github.com/getsops/sops/releases/download/v3.13.3/sops-v3.13.3.amd64.exe' 'a4a9a398858fe8b2ef72d9686d930bf7c5cece9be74ad83ac3b53cfdd70e6b1c' $sops
        if (!(Test-Path -LiteralPath $uv)) {
            $zip = Join-Path $deployment 'uv-0.13.13.zip'
            Get-PinnedAsset 'https://github.com/astral-sh/uv/releases/download/0.13.13/uv-x86_64-pc-windows-msvc.zip' 'b656d0fee47bfac6d2656743c74131b248aaadcfa7359fa0b0c05b07d8ed576a' $zip
            Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $deployment 'uv-0.13.13') -Force
            $uvSource = Get-ChildItem -LiteralPath (Join-Path $deployment 'uv-0.13.13') -Recurse -Filter uv.exe | Select-Object -First 1
            Copy-Item -LiteralPath $uvSource.FullName -Destination $uv
        }
        $versions = Prepare-Release
        if ($EncryptedSettings) {
            $envelope = Get-Content -LiteralPath $EncryptedSettings -Raw | ConvertFrom-Json
            if ($envelope.data -notmatch '^ENC\[' -or !$envelope.sops.age) { throw 'Expected a SOPS binary JSON envelope' }
            $env:SOPS_AGE_KEY_FILE = $key
            & $sops decrypt --input-type json --output-type binary $EncryptedSettings 1>$null 2>$null
            if ($LASTEXITCODE -ne 0) { throw 'CS89 age key cannot decrypt this CTP settings file' }
            Copy-Item -LiteralPath $EncryptedSettings -Destination $encrypted -Force
        }
        if (!(Test-Path -LiteralPath $encrypted)) { throw 'CTP settings must be supplied as an encrypted SOPS file' }
        $plan = [ordered]@{ node='trading-cn'; revision=$Revision; versions=$versions; config_version=1; listen=$ListenAddress; peer=$AllowedPeer; qmt_launch_config=$QmtLaunchConfig; qmt_trading_policy=$QmtTradingPolicy }
    }

    $tradingPolicy = $null
    if ($plan.qmt_trading_policy) {
        $tradingPolicy = Get-Content -LiteralPath $plan.qmt_trading_policy -Raw | ConvertFrom-Json
        $transactionCredential = $tradingPolicy.transaction_key_file
        if (!$tradingPolicy.trading_subject -or !$tradingPolicy.stop_file -or
            !$transactionCredential -or !(Test-Path -LiteralPath $transactionCredential -PathType Leaf)) {
            throw 'Trading policy requires one OAuth subject, a stop file path and the existing service credential'
        }
    }
    $old = if (Test-Path -LiteralPath $xmlPath) { Save-Launch $xmlPath }
    $oldPrevious = if (Test-Path $previous) { [IO.File]::ReadAllText($previous) | ConvertFrom-Json }
    $config = Join-Path $configDir ("server-$Revision-" + [guid]::NewGuid().ToString('N') + '.json')
    if (Get-Service $service -ErrorAction SilentlyContinue) { Stop-Service $service }
    try {
        $cfg = [ordered]@{
            mode='headless'; runtime=$data; allow_connections=$true; allow_trading=[bool]$tradingPolicy
            trusted_network=($plan.listen -ne '127.0.0.1')
            logging=@{level='INFO';console=$false;directory=$logs}
            rpc=@{ rep="tcp://$($plan.listen):4101"; pub="tcp://$($plan.listen):4102" }
            gateways=@(@{name='CTP_LIVE';kind='ctp';enabled=$true;auto_connect=$true;setting_file=$encrypted;setting_sops=$true})
        }
        if ($plan.qmt_launch_config) {
            $qmtFile = "$config.qmt.json"
            Write-JsonFile $qmtFile @{
                launch_config=$plan.qmt_launch_config
            }
            $cfg.gateways += @{name='QMT_JUNZHI_LIVE';kind='qmt';enabled=$true;auto_connect=$true;setting_file=$qmtFile}
        }
        if ($tradingPolicy) {
            $cfg.transactional_rpc = $tradingPolicy
            Set-PrivateAcl $transactionCredential 'Read'
        }
        Write-JsonFile $config $cfg
        Write-ServiceXml $Revision
        if (!(Get-Service $service -ErrorAction SilentlyContinue)) {
            Invoke-Native $wrapper @('install')
            Invoke-Native 'sc.exe' @('config',$service,'obj=',$identity)
        }
        if ((Get-CimInstance Win32_Service -Filter "Name='$service'").StartName -ne $identity) { throw 'Unexpected service identity' }
        foreach ($path in $app,$base,$configDir,$secrets) { Set-PrivateAcl $path 'ReadAndExecute' -Directory }
        foreach ($path in $logs,$data,$state) { Set-PrivateAcl $path 'Modify' -Directory }
        Set-PrivateAcl $key 'Read'
        Set-PrivateAcl $encrypted 'Read'
        if ($plan.listen -ne '127.0.0.1' -and !$PreserveFirewall) {
            $rule = 'TradingServer-VPC-RPC'
            $existing = Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue
            if ($existing) {
                $existing | Set-NetFirewallRule -Enabled True -Direction Inbound -Action Allow | Out-Null
                $existing | Get-NetFirewallAddressFilter | Set-NetFirewallAddressFilter -LocalAddress $plan.listen -RemoteAddress $plan.peer | Out-Null
                $existing | Get-NetFirewallPortFilter | Set-NetFirewallPortFilter -Protocol TCP -LocalPort 4101,4102 | Out-Null
            } else {
                New-NetFirewallRule -Name $rule -DisplayName 'TradingServer RPC from Shanghai NixOS only' -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 4101,4102 -LocalAddress $plan.listen -RemoteAddress $plan.peer | Out-Null
            }
        }
        Start-Service $service
        $record = Save-Launch $xmlPath
        Assert-Running $record
        if ($record.source_commit -ne $Revision) { throw 'Incorrect active source' }
        if ($old) { Write-JsonFile $previous $old }
        Write-JsonFile $current $record
        Write-JsonFile (Join-Path $deployment 'last-attempt.json') $record
        $management = Join-Path (Join-Path $releases $Revision) 'scripts\windows\service.ps1'
        Copy-Item -LiteralPath $management -Destination (Join-Path $scripts 'service.ps1') -Force
        $record | ConvertTo-Json -Depth 8
    } catch {
        Write-JsonFile (Join-Path $deployment 'last-attempt.json') @{revision=$Revision;deployed_at=[DateTime]::UtcNow.ToString('o');result='failed'}
        if ($old) {
            Stop-Service $service
            Copy-Item -LiteralPath $old.launch_path -Destination $xmlPath -Force
            (Get-Item $xmlPath).LastWriteTimeUtc = ([DateTimeOffset]$old.deployed_at).UtcDateTime
            Start-Service $service
            Assert-Running $old
            if ($oldPrevious) { Write-JsonFile $previous $oldPrevious }
            Write-JsonFile $current $old
        }
        throw
    }
} finally {
    $guard.ReleaseMutex()
    $guard.Dispose()
}
