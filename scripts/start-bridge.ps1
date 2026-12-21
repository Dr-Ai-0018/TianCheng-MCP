# Runner window for the web bridge: tc over HTTP (loopback) plus frpc to the public server.
# Started by tc menu W. Closing this window (or tc menu W -> 2) stops both.
param(
    [string]$ConfigPath,
    [switch]$AllowExec
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$projectRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'tui\bridge.ps1')

$settings = Get-BridgeSettings $projectRoot
$missing = Test-BridgeConfigured $settings
if ($missing) { throw "Bridge configuration incomplete: $($missing -join ', ')" }
if ($settings.mode -eq 'dev' -and -not $AllowExec) { throw 'DEV bridge requires -AllowExec (tc asks for confirmation).' }
if (-not (Import-BridgeFrpToken $projectRoot)) { throw 'FRP_AUTH_TOKEN is not configured.' }
$frpcConfig = Write-BridgeFrpcConfig -ProjectRoot $projectRoot -Settings $settings
$pwsh = (Get-Process -Id $PID).Path

function Start-BridgeMcp {
    $arguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $PSScriptRoot 'start-mcp.ps1'),
        '-Mode', $settings.mode, '-Transport', 'http',
        '-BridgePort', $settings.port, '-BridgeAdminPort', $settings.adminPort, '-BridgePublicHost', $settings.publicHost)
    if ($ConfigPath) { $arguments += @('-ConfigPath', $ConfigPath) }
    return Start-Process -FilePath $pwsh -ArgumentList $arguments -NoNewWindow -PassThru
}

function Start-BridgeFrpc {
    return Start-Process -FilePath $settings.frpc -ArgumentList @('-c', $frpcConfig) -NoNewWindow -PassThru
}

function Stop-Tree([System.Diagnostics.Process]$Process) {
    if ($Process -and -not $Process.HasExited) { & taskkill.exe /PID $Process.Id /T /F 2>$null | Out-Null }
}

$host.UI.RawUI.WindowTitle = "tc 网页桥接 ($($settings.mode.ToUpperInvariant()))"
Write-Host "tc 网页桥接：$($settings.mode.ToUpperInvariant()) 模式，公网 https://$($settings.publicHost)/" -ForegroundColor Cyan
$mcp = Start-BridgeMcp
$frpc = $null
try {
    $deadline = (Get-Date).AddSeconds(60)
    while (-not (Test-BridgeLocalPort $settings.adminPort)) {
        if ($mcp.HasExited) { throw "tc HTTP 启动失败（退出码 $($mcp.ExitCode)）。" }
        if ((Get-Date) -gt $deadline) { throw 'tc HTTP 60 秒内没有就绪。' }
        Start-Sleep -Milliseconds 500
    }
    Write-Host "tc HTTP 已就绪；授权页 http://127.0.0.1:$($settings.adminPort)/" -ForegroundColor Green
    $frpc = Start-BridgeFrpc
    Write-Host "frpc 已启动（日志：state\remote-bridge-frpc\frpc.log）。关闭本窗口即停止桥接。" -ForegroundColor Green
    $restarts = 0
    while ($true) {
        if ($mcp.HasExited) { Write-Warning "tc HTTP 已退出（退出码 $($mcp.ExitCode)），桥接停止。"; break }
        if ($frpc.HasExited) {
            $restarts++
            if ($restarts -gt 20) { Write-Warning 'frpc 反复退出，桥接停止；检查 frpc.log。'; break }
            Write-Warning "frpc 退出（退出码 $($frpc.ExitCode)），5 秒后重启（第 $restarts 次）。"
            Start-Sleep -Seconds 5
            $frpc = Start-BridgeFrpc
        }
        Start-Sleep -Seconds 2
    }
} finally {
    Stop-Tree $frpc
    Stop-Tree $mcp
    Write-Host '桥接已停止。' -ForegroundColor Yellow
}
