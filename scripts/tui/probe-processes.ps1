param([ValidateSet('tunnel','supervisor','managed')][string]$Kind,
    [string]$TunnelClient, [string]$Python, [string]$HealthAddress, [int]$HealthPort)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
if ($Kind -eq 'managed') {
    . (Join-Path $PSScriptRoot 'process-matching.ps1')
    $profiles=@(Get-TcManagedProcesses $TunnelClient $Python | ForEach-Object Profile | Sort-Object -Unique)
    $occupied=$null
    if (-not $profiles.Count -and $HealthAddress -and $HealthPort -gt 0) {
        try {
            $address=[Net.IPAddress]::Parse($HealthAddress)
            $occupied=$false
            $listeners=[Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            foreach ($listener in $listeners) {
                if ($listener.Port -eq $HealthPort -and
                    $listener.Address -in @($address,[Net.IPAddress]::Any,[Net.IPAddress]::IPv6Any)) {
                    $occupied=$true
                    break
                }
            }
        } catch { $occupied=$null }
    }
    ConvertTo-Json -InputObject @{profiles=$profiles; occupied=$occupied} -Compress
    return
}
$filter=if ($Kind -eq 'tunnel') { "Name = 'tunnel-client.exe'" } else { "Name = 'python.exe' OR Name = 'pythonw.exe'" }
$records=@(if ($IsWindows) {
    Get-CimInstance Win32_Process -Filter $filter -Property Name,ExecutablePath,CommandLine,ProcessId |
        Select-Object Name,ExecutablePath,CommandLine,ProcessId
})
ConvertTo-Json -InputObject $records -Depth 3 -Compress
