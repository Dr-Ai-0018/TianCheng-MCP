# Limits apply only to read-only UI probes, never to managed service operations.
$script:TuiStatusProbe = $false
$script:TuiProbeDeadline = 0L
$script:TuiStatusCache = @{}

function Start-TuiProbeProcess {
    param([string]$FilePath, [string[]]$Arguments,
        [ValidateRange(1,60000)][int]$TimeoutMilliseconds=8000,
        [ValidateRange(1024,1048576)][int]$MaxCharacters=1048576)
    $info=[Diagnostics.ProcessStartInfo]::new()
    $info.FileName=$FilePath; $info.UseShellExecute=$false; $info.CreateNoWindow=$true
    $info.RedirectStandardInput=$true
    $info.RedirectStandardOutput=$true; $info.RedirectStandardError=$true
    $info.StandardOutputEncoding=[Text.Encoding]::UTF8; $info.StandardErrorEncoding=[Text.Encoding]::UTF8
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    if ([IO.Path]::GetExtension($FilePath) -in @('.ps1','.cmd','.bat')) {
        $info.FileName=(Get-Command pwsh -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
        $info.ArgumentList.Clear()
        foreach ($argument in @('-NoLogo','-NoProfile','-NonInteractive','-File',
            (Join-Path $PSScriptRoot 'probe-command.ps1'),$FilePath) + $Arguments) { $info.ArgumentList.Add($argument) }
    }
    $process=[Diagnostics.Process]::new()
    $process.StartInfo=$info
    $probe=@{
        Process=$process; Started=$false; Closed=$false; Timeout=$TimeoutMilliseconds
        Clock=[Diagnostics.Stopwatch]::StartNew(); Count=0; Limit=$MaxCharacters
        Output=[Text.StringBuilder]::new(); Pipes=@()
    }
    try {
        $probe.Started=$process.Start()
        $process.StandardInput.Close()
        $probe.Pipes=@(
            @{Reader=$process.StandardOutput; Buffer=[char[]]::new(4096); Capture=$true; Task=$null}
            @{Reader=$process.StandardError; Buffer=[char[]]::new(4096); Capture=$false; Task=$null}
        )
        foreach ($pipe in $probe.Pipes) {
            $pipe.Task=$pipe.Reader.ReadAsync($pipe.Buffer,0,$pipe.Buffer.Length)
        }
        return $probe
    } catch {
        Stop-TuiProbeProcess $probe
        throw
    }
}

function Stop-TuiProbeProcess {
    param([hashtable]$Probe, [switch]$Wait)
    if ($null -eq $Probe -or $Probe.Closed) { return }
    $Probe.Closed=$true
    try {
        if ($Probe.Started -and -not $Probe.Process.HasExited) {
            $Probe.Process.Kill($true)
            if ($Wait) { [void]$Probe.Process.WaitForExit(500) }
        }
    } catch { }
    finally { $Probe.Process.Dispose() }
}

function Receive-TuiProbeProcess {
    param([hashtable]$Probe)
    if ($Probe.Clock.ElapsedMilliseconds -ge $Probe.Timeout) {
        throw [TimeoutException]::new('状态探测超时。')
    }
    $drained=$true
    foreach ($pipe in $Probe.Pipes) {
        # Limit work per UI tick and count both streams without surfacing stderr.
        for ($chunk=0; $chunk -lt 16 -and $null -ne $pipe.Task -and $pipe.Task.IsCompleted; $chunk++) {
            $length=$pipe.Task.GetAwaiter().GetResult()
            $Probe.Count+=$length
            if ($Probe.Count -gt $Probe.Limit) { throw [IO.InvalidDataException]::new('状态输出超过限制。') }
            if ($length -eq 0) { $pipe.Task=$null; break }
            if ($pipe.Capture) { [void]$Probe.Output.Append($pipe.Buffer,0,$length) }
            $pipe.Task=$pipe.Reader.ReadAsync($pipe.Buffer,0,$pipe.Buffer.Length)
        }
        if ($null -ne $pipe.Task) { $drained=$false }
    }
    if (-not $drained -or -not $Probe.Process.HasExited) { return }
    if ($Probe.Process.ExitCode -ne 0) {
        throw [InvalidOperationException]::new("状态探测失败（退出码 $($Probe.Process.ExitCode)）。")
    }
    return @{Text=$Probe.Output.ToString()}
}

function Invoke-TuiProbeProcess {
    param([string]$FilePath, [string[]]$Arguments,
        [ValidateRange(100,60000)][int]$TimeoutMilliseconds=8000,
        [ValidateRange(1024,1048576)][int]$MaxCharacters=1048576)
    if ($script:TuiProbeDeadline -gt 0) {
        $TimeoutMilliseconds=[int][Math]::Min($TimeoutMilliseconds, $script:TuiProbeDeadline - [Environment]::TickCount64)
        if ($TimeoutMilliseconds -lt 1) { throw [TimeoutException]::new('状态探测超时。') }
    }
    $probe=Start-TuiProbeProcess -FilePath $FilePath -Arguments $Arguments -TimeoutMilliseconds $TimeoutMilliseconds -MaxCharacters $MaxCharacters
    try {
        while ($null -eq ($result=Receive-TuiProbeProcess $probe)) {
            [Threading.Thread]::Sleep(10)
        }
        $global:LASTEXITCODE=0
        return @($result.Text -split '\r?\n' | Where-Object { $_ -ne '' })
    } finally {
        Stop-TuiProbeProcess $probe -Wait
    }
}

function Get-TuiProcessRecords {
    param([ValidateSet('tunnel','supervisor')][string]$Kind)
    $raw=Invoke-TuiProbeProcess -FilePath (Join-Path $PSScriptRoot 'probe-processes.ps1') -Arguments @($Kind)
    return @(($raw -join "`n") | ConvertFrom-Json)
}

function New-TuiSnapshot {
    return @{ Probe=$null; Requested=$true; Value=$null; ReadAt=$null; Failure='' }
}

function Test-TuiSnapshotPending {
    param([hashtable]$Snapshot)
    return ($Snapshot.Requested -or $null -ne $Snapshot.Probe)
}

function Close-TuiSnapshot {
    param([hashtable]$Snapshot)
    Stop-TuiProbeProcess $Snapshot.Probe
    $Snapshot.Probe=$null
    $Snapshot.Requested=$false
}

function Request-TuiSnapshot {
    param([hashtable]$Snapshot)
    if ($null -eq $Snapshot.Probe) { $Snapshot.Requested=$true }
}

function Suspend-TuiSnapshot {
    param([hashtable]$Snapshot)
    if ($null -ne $Snapshot.Probe) {
        Close-TuiSnapshot $Snapshot
        Request-TuiSnapshot $Snapshot
    }
}

function Update-TuiSnapshot {
    param([hashtable]$Snapshot, [string]$FilePath, [string[]]$Arguments, [scriptblock]$Decode,
        [int]$TimeoutMilliseconds=8000)
    try {
        if ($Snapshot.Requested) {
            $Snapshot.Requested=$false
            $Snapshot.Probe=Start-TuiProbeProcess -FilePath $FilePath -Arguments $Arguments -TimeoutMilliseconds $TimeoutMilliseconds
        }
        if ($null -eq $Snapshot.Probe) { return }
        $result=Receive-TuiProbeProcess $Snapshot.Probe
        if ($null -eq $result) { return }
        $Snapshot.Value=& $Decode $result.Text
        $Snapshot.ReadAt=[DateTime]::UtcNow
        $Snapshot.Failure=''
        Close-TuiSnapshot $Snapshot
    } catch {
        $Snapshot.Failure=if ($_.Exception -is [TimeoutException]) { '超时' } else { '失败' }
        Close-TuiSnapshot $Snapshot
    }
}

function Format-TuiSnapshotState {
    param([hashtable]$Snapshot, [string]$Label)
    $message=if (Test-TuiSnapshotPending $Snapshot) { '查询中' }
        elseif ($Snapshot.Failure) { "查询$($Snapshot.Failure) · R 重试" }
        else { '已读取' }
    if ($null -ne $Snapshot.ReadAt) {
        $message += " · $($Snapshot.ReadAt.ToLocalTime().ToString('HH:mm:ss'))"
        if ((Test-TuiSnapshotPending $Snapshot) -or $Snapshot.Failure) { $message += ' 上次结果' }
    } elseif ($Snapshot.Failure) { $message += ' · 状态未知' }
    return "$Label · $message"
}
