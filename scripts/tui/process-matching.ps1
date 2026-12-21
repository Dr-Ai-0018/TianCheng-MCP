function Select-TcManagedProcesses {
    param([object[]]$Records, [string]$TunnelClient, [string]$Python)

    $tunnelPath=if ($TunnelClient) { [IO.Path]::GetFullPath($TunnelClient) }
    $supervisorPrefix=if ($Python) {
        '^\s*"?'+[regex]::Escape([IO.Path]::GetFullPath($Python))+'"?\s+-m\s+tiancheng_mcp\.tunnel_supervisor(?:\s|$)'
    }
    $profilePattern='(?:^|\s)--profile(?:=|\s+)["'']?([A-Za-z0-9._-]+)'
    foreach ($record in $Records) {
        $command=[string]$record.CommandLine
        if ($record.Name -eq 'tunnel-client.exe' -and $tunnelPath -and $record.ExecutablePath -and
            [IO.Path]::GetFullPath([string]$record.ExecutablePath).Equals($tunnelPath,[StringComparison]::OrdinalIgnoreCase)) {
            $kind='tunnel'
            $pattern='(?i)(?:^|\s)run(?=\s|$).*?'+$profilePattern
        } elseif ($record.Name -in @('python.exe','pythonw.exe') -and $supervisorPrefix -and $command -match $supervisorPrefix) {
            # A Windows venv process may report the base interpreter as ExecutablePath.
            $kind='supervisor'
            $pattern='(?i)'+$profilePattern
        } else { continue }
        $match=[regex]::Match($command,$pattern)
        if ($match.Success) {
            [pscustomobject]@{ Kind=$kind; Profile=$match.Groups[1].Value; ProcessId=[int]$record.ProcessId }
        }
    }
}

function Get-TcManagedProcesses {
    param([string]$TunnelClient, [string]$Python)
    if (-not $IsWindows) { return }
    $query=@{
        Filter="Name = 'tunnel-client.exe' OR Name = 'python.exe' OR Name = 'pythonw.exe'"
        Property=@('Name','ExecutablePath','CommandLine','ProcessId')
        ErrorAction='Stop'
    }
    $records=@(Get-CimInstance Win32_Process @query)
    Select-TcManagedProcesses -Records $records -TunnelClient $TunnelClient -Python $Python
}
