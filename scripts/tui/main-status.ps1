function New-TuiMainStatus {
    return @{
        Config=(New-TuiSnapshot); Profile=(New-TuiSnapshot); Runtime=(New-TuiSnapshot)
        AppliedAt=$null; Scope=''; KeyLabel='未知'; Notice=''; ConfigStamp=$null
        Agent=@{ Scope=$null; Status=$null; Discovery=$null }
    }
}

function Test-TuiMainPending {
    param([hashtable]$Context)
    return ((Test-TuiSnapshotPending $Context.Config) -or
        (-not $Context.Config.Failure -and
        ((Test-TuiSnapshotPending $Context.Profile) -or (Test-TuiSnapshotPending $Context.Runtime))))
}

function Request-TuiMainRefresh {
    param([hashtable]$Context, [switch]$AfterChange)
    if (-not $AfterChange -and (Test-TuiMainPending $Context)) { return }
    foreach ($snapshot in @($Context.Config,$Context.Profile,$Context.Runtime)) {
        Close-TuiSnapshot $snapshot
    }
    Request-TuiSnapshot $Context.Config
}

function Get-TuiConfigStamp {
    $pending=Join-Path (Split-Path -Parent $script:LocalConfigPath) '.runtime-config-history/agent-profile.pending.json'
    $files=foreach ($path in @($script:DefaultsPath,$script:LocalConfigPath,$pending)) {
        $item=Get-Item -LiteralPath $path -ErrorAction SilentlyContinue
        if ($item) { "$($item.LastWriteTimeUtc.Ticks)/$($item.Length)" } else { '-' }
    }
    return ((@($files) + @($env:TIANCHENG_WORKSPACE,$env:TIANCHENG_PYTHON)) -join '|')
}

function Get-TuiProfileScope {
    param([hashtable]$Config, [string]$Name)
    return (ConvertTo-Json -Compress -InputObject @($Name, $Config['workspace'], $Config['tunnelClient'],
        $Config['python'], $Config['powerShell'], $Config['profileDir'], $Config['healthBaseUrl'],
        $Config['mcpScript'], $Config['mcpExecScript'], $Config['mcpGrantsScript'], $Config['envFile'],
        (Test-SupervisorEnabled $Config)))
}

function Update-TuiMainStatus {
    param([hashtable]$Context)
    if (Test-TuiSnapshotPending $Context.Config) {
        if ($Context.Config.Requested) { $Context.ConfigStamp=Get-TuiConfigStamp }
        $resolver=Get-LauncherResolver
        Update-TuiSnapshot $Context.Config $resolver.FilePath $resolver.Arguments {
            param($text)
            $resolved=Resolve-LauncherConfig ($text | ConvertFrom-Json -AsHashtable)
            return @{ Settings=$resolved; Name=(Resolve-SelectedProfile $resolved $Profile) }
        }
    }
    if ($Context.Config.Failure -or $null -eq $Context.Config.Value -or $Context.Config.Probe) { return }

    $configState=$Context.Config.Value
    $config=$configState.Settings
    if ($Context.Config.ReadAt -ne $Context.AppliedAt) {
        $scope=Get-TuiProfileScope $config $configState.Name
        if ($scope -cne $Context.Scope) {
            Close-TuiSnapshot $Context.Profile
            Close-TuiSnapshot $Context.Runtime
            $Context.Profile=New-TuiSnapshot
            $Context.Runtime=New-TuiSnapshot
        }
        $Context.Scope=$scope
        $Context.AppliedAt=$Context.Config.ReadAt
        $Context.KeyLabel=Read-TuiKeyLabel $config
        Request-TuiSnapshot $Context.Profile
        Request-TuiSnapshot $Context.Runtime
    }

    if (Test-TuiSnapshotPending $Context.Profile) {
        $profileArguments=@('profiles','list','--json') + @(Get-ProfileDirectoryArguments $config)
        Update-TuiSnapshot $Context.Profile ([string]$config['tunnelClient']) $profileArguments {
            param($text)
            $record=ConvertFrom-LauncherProfileRecords $text |
                Where-Object Name -eq $configState.Name | Select-Object -First 1
            $path=if ($record) { [string]$record.Path } else { '' }
            return @{ Path=$path; Mode=(Get-ProfileFileMode $path) }
        }
    }
    if (Test-TuiSnapshotPending $Context.Runtime) {
        $uri=$null
        $address=$null
        $healthPort=0
        if ([Uri]::TryCreate([string]$config['healthBaseUrl'],[UriKind]::Absolute,[ref]$uri)) {
            $healthPort=$uri.Port
            if ($uri.Host -eq 'localhost') { $address=[Net.IPAddress]::Loopback }
            else { [void][Net.IPAddress]::TryParse($uri.DnsSafeHost,[ref]$address) }
        }
        $healthAddress=if ($address -and [Net.IPAddress]::IsLoopback($address)) { $address.ToString() } else { '' }
        $arguments=@('managed',[string]$config['tunnelClient'],[string]$config['python'],$healthAddress,[string]$healthPort)
        Update-TuiSnapshot $Context.Runtime (Join-Path $script:ProjectRoot 'scripts/tui/probe-processes.ps1') $arguments {
            param($text)
            return ($text | ConvertFrom-Json -AsHashtable)
        }
    }
}

function Read-TuiKeyLabel {
    param([hashtable]$Config)
    try {
        if ((Get-KeyRecord $Config).Configured) { return '已配置' }
        return '未配置'
    } catch { return '未知' }
}

function Get-TuiMainLines {
    param([hashtable]$Context)
    if ($Context.Notice) { $Context.Notice }
    if ($null -eq $Context.Config.Value) {
        if ($Context.Config.Failure) { '启动配置读取失败 · 操作不可用' }
        Format-TuiSnapshotState $Context.Config '启动配置'
        return
    }

    $mode=if ($Context.Profile.Value) { $Context.Profile.Value.Mode } else { '未知' }
    $modeSuffix=if ($Context.Profile.Failure -or (Test-TuiSnapshotPending $Context.Profile)) {
        " ($((Format-TuiSnapshotState $Context.Profile '模式') -replace '^模式 · ',''))"
    } else { '' }
    "Profile  $($Context.Config.Value.Name)    模式  $mode$modeSuffix    Key  $($Context.KeyLabel)"
    if ($Context.Runtime.Value) {
        $runtime=$Context.Runtime.Value
        $running=if ($runtime.profiles.Count -gt 0) { $runtime.profiles -join ', ' }
            elseif ($runtime.occupied -eq $true) { '未知（健康端口已占用）' }
            else { '未发现受管进程' }
        "受管运行  $running    云端连接  未检测"
    }
    Format-TuiSnapshotState $Context.Runtime '运行状态'
    if ($Context.Config.Failure -or (Test-TuiSnapshotPending $Context.Config)) {
        Format-TuiSnapshotState $Context.Config '启动配置'
    }
}

function Read-TuiMainStatus {
    param([hashtable]$Context, [bool]$Wait)
    do {
        Update-TuiMainStatus $Context
        Update-TuiAgentSnapshots $Context.Agent -ActiveOnly
        if (-not $Wait -or -not (Test-TuiMainPending $Context)) { break }
        [Threading.Thread]::Sleep(10)
    } while ($true)
    Get-TuiMainLines $Context
}

function Get-TuiActionTarget {
    param([hashtable]$Context)
    $config=Get-LauncherConfig
    $selected=Resolve-SelectedProfile $config $Profile
    $scope=Get-TuiProfileScope $config $selected
    $shown=$Context.Profile.Value
    $changed=$scope -cne $Context.Scope
    if (-not $changed -and $shown) {
        $record=Get-ProfileRecord $config $selected
        $path=if ($record) { [string]$record.Path } else { '' }
        $changed=$path -cne $shown.Path -or (Get-ProfileFileMode $path) -cne $shown.Mode
    }
    if ($changed) {
        Request-TuiMainRefresh $Context -AfterChange
        $Context.Notice='Profile 或启动配置已变化，请核对更新后的信息再执行。'
        return
    }
    return @{ Config=$config; Name=$selected }
}

function Read-TuiFullStatus {
    param([hashtable]$Context, [bool]$Wait)
    do {
        Update-TuiSnapshot $Context.Snapshot $Context.FilePath $Context.Arguments {
            param($text)
            return @{ Lines=@($text -split '\r?\n' | Where-Object { $_.Trim() }) }
        } -TimeoutMilliseconds 10000
        if (-not $Wait -or -not (Test-TuiSnapshotPending $Context.Snapshot)) { break }
        [Threading.Thread]::Sleep(10)
    } while ($true)
    Format-TuiSnapshotState $Context.Snapshot '完整状态'
    if ($Context.Snapshot.Value) { $Context.Snapshot.Value.Lines }
}

function Show-TuiFullStatus {
    param([hashtable]$Config, [string]$Name)
    $arguments=@('-NoLogo','-NoProfile','-NonInteractive','-File',(Join-Path $script:ProjectRoot 'tc.ps1'),
        '-Action','status','-Profile',$Name,'-ConfigPath',$script:LocalConfigPath,'-MenuStatusProbe')
    if ($NoUserEnvironment) { $arguments+='-NoUserEnvironment' }
    $context=@{ Snapshot=(New-TuiSnapshot); FilePath=[string]$Config.powerShell; Arguments=$arguments }
    $reader={ param($state,$wait) Read-TuiFullStatus $state $wait }
    try {
        Show-TuiResult -Title '完整状态' -Lines @('正在读取完整状态…') -StatusReader $reader -StatusContext $context
    } finally { Close-TuiSnapshot $context.Snapshot }
}
