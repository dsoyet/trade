[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('install','deploy','update','start','stop','restart','status','verify','rollback')]
    [string]$Action,
    [ValidatePattern('^[0-9a-f]{40}$')][string]$Revision,
    [string]$EncryptedSettings,
    [string]$WheelHouse,
    [string]$QmtLaunchConfig,
    [string]$QmtWheelHouse,
    [string]$QmtTradingPolicy,
    [string]$QmtTradingWheelHouse,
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
        $manifest = @(Get-Content -LiteralPath (Join-Path $QmtTradingWheelHouse 'sha256.json') -Raw | ConvertFrom-Json)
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

function Wait-Ready {
    $statusPath = Join-Path $data 'status.json'
    for ($i=0; $i -lt 40; $i++) {
        if ((Get-Service $service).Status -eq 'Running' -and (Test-Path -LiteralPath $statusPath)) {
            try {
                $snap = Get-Content -LiteralPath $statusPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $configured = Get-Content -LiteralPath $config -Raw -Encoding UTF8 | ConvertFrom-Json
                $address = ([Uri]$configured.rpc.rep).Host
                $listeners = @(Get-NetTCPConnection -State Listen -LocalPort 4101,4102 -ErrorAction SilentlyContinue)
                $expectedReadOnly = !$configured.allow_trading
                if ($snap.rpc_active -and $snap.readonly -eq $expectedReadOnly -and !$snap.stopping -and
                    @($listeners | Where-Object LocalAddress -eq $address).Count -eq 2) {
                    return [ordered]@{ service='Running'; address=$address; rpc=$true; readonly=$snap.readonly; gateway=$snap.gateways.CTP_LIVE }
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
        'status' { Get-Service $service; Get-Content -LiteralPath $current -Raw }
        'verify' { Wait-Ready | ConvertTo-Json -Depth 8 }
    }
    return
}

$guard = [Threading.Mutex]::new($false, 'Global\TradingServerDeployment')
if (!$guard.WaitOne(0)) { $guard.Dispose(); throw 'Another deployment is in progress' }
try {
    if ($Action -eq 'rollback') {
        $plan = Get-Content -LiteralPath $previous -Raw | ConvertFrom-Json
        $Revision = $plan.revision
        if ($Revision -notmatch '^[0-9a-f]{40}$') { throw 'Invalid rollback revision' }
    } else {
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
        $binding = Get-Content -LiteralPath $plan.qmt_launch_config -Raw | ConvertFrom-Json
        $venues = @($tradingPolicy.accounts.PSObject.Properties.Name)
        $transactionCredential = if ($tradingPolicy.transaction_key_file) {
            $tradingPolicy.transaction_key_file
        } else { $tradingPolicy.public_key_file }
        if ($venues.Count -ne 1 -or $venues[0] -cne 'QMT_JUNZHI_LIVE' -or
            [string]$tradingPolicy.accounts.QMT_JUNZHI_LIVE.account -cne [string]$binding.identity.account_id -or
            !$tradingPolicy.accounts.QMT_JUNZHI_LIVE.actors -or
            !$transactionCredential -or !(Test-Path -LiteralPath $transactionCredential -PathType Leaf)) {
            throw 'QMT transaction policy does not match the bound venue, account, actors and service credential'
        }
    }
    $old = if (Test-Path -LiteralPath $current) { Get-Content -LiteralPath $current -Raw | ConvertFrom-Json }
    if (Get-Service $service -ErrorAction SilentlyContinue) { Stop-Service $service }
    try {
        $cfg = [ordered]@{
            mode='headless'; runtime=$data; allow_connections=$true; allow_trading=$false
            trusted_network=($plan.listen -ne '127.0.0.1')
            logging=@{level='INFO';console=$false;directory=$logs}
            rpc=@{ rep="tcp://$($plan.listen):4101"; pub="tcp://$($plan.listen):4102" }
            gateways=@(@{name='CTP_LIVE';kind='ctp';enabled=$true;auto_connect=$true;enable_trading=$false;setting_file=$encrypted;setting_sops=$true})
        }
        if ($plan.qmt_launch_config) {
            $qmtFile = Join-Path $configDir 'qmt-junzhi.json'
            Write-JsonFile $qmtFile @{
                launch_config=$plan.qmt_launch_config
                symbols=@('600000.SH','511360.SH','000001.SZ')
                order_lots=@{'600000.SH'=100;'511360.SH'=100;'000001.SZ'=100}
            }
            $cfg.gateways += @{name='QMT_JUNZHI_LIVE';kind='qmt';enabled=$true;auto_connect=$true;enable_trading=[bool]$tradingPolicy;setting_file=$qmtFile}
            if ($tradingPolicy) {
                $cfg.allow_trading = $true
                $cfg.trading_gateways = @('QMT_JUNZHI_LIVE')
                $cfg.transactional_rpc = $tradingPolicy
                Set-PrivateAcl $transactionCredential 'Read'
            }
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
        $evidence = Wait-Ready
        if ($old -and ($old.revision -ne $Revision -or $old.listen -ne $plan.listen -or $old.peer -ne $plan.peer -or
                      $old.qmt_trading_policy -ne $plan.qmt_trading_policy)) {
            Write-JsonFile $previous $old
        }
        $record = [ordered]@{node=$plan.node;revision=$Revision;versions=$plan.versions;config_version=$plan.config_version;listen=$plan.listen;peer=$plan.peer;qmt_launch_config=$plan.qmt_launch_config;qmt_trading_policy=$plan.qmt_trading_policy;deployed_at=[DateTime]::UtcNow.ToString('o');service='Running';result='success'}
        Write-JsonFile $current $record
        Write-JsonFile (Join-Path $deployment 'last-attempt.json') $record
        $management = Join-Path (Join-Path $releases $Revision) 'scripts\windows\service.ps1'
        Copy-Item -LiteralPath $management -Destination (Join-Path $scripts 'service.ps1') -Force
        $evidence | ConvertTo-Json -Depth 8
    } catch {
        Write-JsonFile (Join-Path $deployment 'last-attempt.json') @{revision=$Revision;deployed_at=[DateTime]::UtcNow.ToString('o');result='failed'}
        if ($old -and $Action -ne 'rollback') {
            Write-JsonFile $previous $old
            $guard.ReleaseMutex()
            try { & $PSCommandPath -Action rollback -PreserveFirewall:$PreserveFirewall }
            finally { [void]$guard.WaitOne() }
        }
        throw
    }
} finally {
    $guard.ReleaseMutex()
    $guard.Dispose()
}
