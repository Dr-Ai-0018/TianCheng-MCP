# Web bridge: tc HTTP transport + frpc, managed from the tc console (menu W).
# Shared by tc.ps1 (menu) and scripts/start-bridge.ps1 (runner window).

$script:BridgeDefaults = [ordered]@{
    mode       = 'safe'
    port       = 18765
    adminPort  = 18766
    publicHost = ''
    frpc       = ''
    serverAddr = ''
    serverPort = 7000
    remotePort = 18082
    proxyName  = ''
}

function Get-BridgeConfigPath { param([string]$ProjectRoot) Join-Path $ProjectRoot 'config\remote-bridge.json' }
# state\remote-bridge is private (token hash, grants) and created by tc itself; never create it here.
function Get-BridgeStateDirectory { param([string]$ProjectRoot) Join-Path $ProjectRoot 'state\remote-bridge' }
# frpc config (no secrets) and log.
function Get-BridgeFrpcDirectory { param([string]$ProjectRoot) Join-Path $ProjectRoot 'state\remote-bridge-frpc' }

function Get-BridgeSettings {
    param([string]$ProjectRoot)
    $settings = [ordered]@{} + $script:BridgeDefaults
    $path = Get-BridgeConfigPath $ProjectRoot
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $doc = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json -AsHashtable
        foreach ($key in $doc.Keys) {
            if (-not $settings.Contains($key)) { throw "remote-bridge.json: unknown field '$key'" }
            $settings[$key] = $doc[$key]
        }
    }
    if ($settings.mode -notin @('safe', 'dev')) { throw "remote-bridge.json: mode must be safe or dev" }
    if (-not $settings.proxyName) { $settings.proxyName = 'tc-bridge' }
    if ($settings.proxyName -notmatch '^[A-Za-z0-9_.-]{1,64}$') { throw 'remote-bridge.json: proxyName must be ASCII letters, digits, _ . -' }
    return $settings
}

function Save-BridgeSettings {
    param([string]$ProjectRoot, [System.Collections.IDictionary]$Settings)
    $doc = [ordered]@{}
    foreach ($key in $script:BridgeDefaults.Keys) { $doc[$key] = $Settings[$key] }
    $doc | ConvertTo-Json | Set-Content -LiteralPath (Get-BridgeConfigPath $ProjectRoot) -Encoding UTF8
}

function Test-BridgeConfigured {
    param([System.Collections.IDictionary]$Settings)
    $missing = @()
    foreach ($key in 'publicHost', 'frpc', 'serverAddr') { if (-not $Settings[$key]) { $missing += $key } }
    if ($Settings.frpc -and -not (Test-Path -LiteralPath $Settings.frpc -PathType Leaf)) { $missing += 'frpc(file)' }
    return $missing
}

# The frps token lives in the process, the Windows user environment, or .env (same order as the Tunnel key).
function Import-BridgeFrpToken {
    param([string]$ProjectRoot)
    if ($env:FRP_AUTH_TOKEN) { return 'process' }
    $user = [Environment]::GetEnvironmentVariable('FRP_AUTH_TOKEN', 'User')
    if ($user) { $env:FRP_AUTH_TOKEN = $user; return 'user' }
    $envFile = Join-Path $ProjectRoot '.env'
    if (Test-Path -LiteralPath $envFile -PathType Leaf) {
        foreach ($line in Get-Content -LiteralPath $envFile -Encoding UTF8) {
            if ($line -match '^\s*FRP_AUTH_TOKEN\s*=\s*(.+?)\s*$') {
                $env:FRP_AUTH_TOKEN = $Matches[1].Trim('"').Trim("'")
                return '.env'
            }
        }
    }
    return $null
}

function Set-BridgeFrpTokenInDotEnv {
    param([string]$ProjectRoot, [string]$Token)
    if ($Token -notmatch '^[\x21-\x7e]{8,256}$') { throw 'frp token looks wrong (8-256 visible ASCII characters).' }
    $envFile = Join-Path $ProjectRoot '.env'
    $lines = if (Test-Path -LiteralPath $envFile) { @(Get-Content -LiteralPath $envFile -Encoding UTF8) } else { @() }
    $lines = @($lines | Where-Object { $_ -notmatch '^\s*FRP_AUTH_TOKEN\s*=' }) + "FRP_AUTH_TOKEN=$Token"
    Set-Content -LiteralPath $envFile -Value $lines -Encoding UTF8
}

function Write-BridgeFrpcConfig {
    param([string]$ProjectRoot, [System.Collections.IDictionary]$Settings)
    $dir = Get-BridgeFrpcDirectory $ProjectRoot
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $log = (Join-Path $dir 'frpc.log').Replace('\', '/')
    # The token is read by frpc from its environment; it is never written to disk here.
    $toml = @"
serverAddr = "$($Settings.serverAddr)"
serverPort = $([int]$Settings.serverPort)
loginFailExit = false
auth.method = "token"
auth.token = "{{ .Envs.FRP_AUTH_TOKEN }}"
transport.tls.enable = true
log.to = "$log"
log.level = "info"
log.maxDays = 3

[[proxies]]
name = "$($Settings.proxyName)"
type = "tcp"
localIP = "127.0.0.1"
localPort = $([int]$Settings.port)
remotePort = $([int]$Settings.remotePort)
"@
    $path = Join-Path $dir 'frpc.toml'
    Set-Content -LiteralPath $path -Value $toml -Encoding UTF8
    return $path
}

function Get-BridgeProcesses {
    param([string]$ProjectRoot, [System.Collections.IDictionary]$Settings)
    $all = @(Get-CimInstance Win32_Process -Filter "Name = 'pwsh.exe' OR Name = 'python.exe' OR Name = 'frpc.exe'" -ErrorAction SilentlyContinue)
    $frpcConfig = (Join-Path (Get-BridgeFrpcDirectory $ProjectRoot) 'frpc.toml')
    return [pscustomobject]@{
        Runner = @($all | Where-Object { $_.Name -eq 'pwsh.exe' -and $_.CommandLine -match 'start-bridge\.ps1' })
        Mcp    = @($all | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match '--transport http' -and
                                         $_.CommandLine -match "--bridge-port $([int]$Settings.port)\b" })
        Frpc   = @($all | Where-Object { $_.Name -eq 'frpc.exe' -and $_.CommandLine -and
                                         $_.CommandLine.Contains($frpcConfig) })
    }
}

function Stop-BridgeProcesses {
    param([string]$ProjectRoot, [System.Collections.IDictionary]$Settings)
    $found = Get-BridgeProcesses -ProjectRoot $ProjectRoot -Settings $Settings
    $ids = @($found.Runner + $found.Mcp + $found.Frpc | ForEach-Object { $_.ProcessId })
    foreach ($id in $ids) { & taskkill.exe /PID $id /T /F 2>$null | Out-Null }
    return $ids.Count
}

function Test-BridgeLocalPort {
    param([int]$Port)
    try {
        $client = [System.Net.Sockets.TcpClient]::new()
        $ok = $client.ConnectAsync('127.0.0.1', $Port).Wait(800)
        $client.Dispose()
        return $ok
    } catch { return $false }
}

# Probe the public chain without touching the pending list: a wrong sub-path is
# answered by tc's gate itself with {"error":"not_found"}, nginx would answer HTML.
function Test-BridgePublic {
    param([string]$ProjectRoot, [System.Collections.IDictionary]$Settings)
    $statePath = Join-Path (Get-BridgeStateDirectory $ProjectRoot) 'bridge.json'
    if (-not $Settings.publicHost -or -not (Test-Path -LiteralPath $statePath)) { return 'unknown' }
    $secret = (Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json).path
    try {
        $response = Invoke-WebRequest -Uri "https://$($Settings.publicHost)/$secret/probe" -TimeoutSec 8 -SkipHttpErrorCheck -UseBasicParsing
        if ($response.StatusCode -eq 404 -and $response.Content -match '"not_found"') { return 'ok' }
        return "http-$($response.StatusCode)"
    } catch { return 'unreachable' }
}

function Get-BridgeStatusLines {
    param([string]$ProjectRoot)
    $settings = Get-BridgeSettings $ProjectRoot
    $procs = Get-BridgeProcesses -ProjectRoot $ProjectRoot -Settings $settings
    $missing = Test-BridgeConfigured $settings
    $token = Import-BridgeFrpToken $ProjectRoot
    $mark = { param($ok) if ($ok) { '正常' } else { '未运行' } }
    return @(
        "模式：$($settings.mode.ToUpperInvariant())    公网域名：$(if ($settings.publicHost) { $settings.publicHost } else { '未设置' })",
        "配置：$(if ($missing) { '缺少 ' + ($missing -join ', ') } else { '完整' })    frp 令牌：$(if ($token) { "已配置（$token）" } else { '未配置' })",
        "tc HTTP：$(& $mark ($procs.Mcp.Count -gt 0 -and (Test-BridgeLocalPort $settings.port)))    授权页：$(& $mark (Test-BridgeLocalPort $settings.adminPort))    frpc：$(& $mark ($procs.Frpc.Count -gt 0))"
    )
}

function Show-BridgeMenu {
    param([hashtable]$Config)
    $root = $script:ProjectRoot
    $textOnly = $false
    while ($true) {
        $status = try { @(Get-BridgeStatusLines $root) } catch { @("配置错误：$($_.Exception.Message)") }
        $menu = Read-LauncherMenuChoice -Page bridge -Status $status -TextOnly ([ref]$textOnly)
        $choice = $menu.Choice
        if ($choice -eq '0') { return }
        if ($choice -eq 'r') { continue }
        try {
            switch ($choice) {
                '1' { Start-BridgeWindow -Config $Config; Pause-Tc }
                '2' { $n = Stop-BridgeProcesses -ProjectRoot $root -Settings (Get-BridgeSettings $root); Write-Host "已停止 $n 个桥接进程。" -ForegroundColor Green; Pause-Tc }
                '3' { $s = Get-BridgeSettings $root; Start-Process "http://127.0.0.1:$($s.adminPort)/" }
                '4' {
                    $s = Get-BridgeSettings $root
                    Write-Host '正在检查公网链路（不会进入待批准列表）…' -ForegroundColor DarkGray
                    $result = Test-BridgePublic -ProjectRoot $root -Settings $s
                    $text = @{ ok = '通了：公网 → nginx → frp → tc'; unknown = '缺少公网域名，或桥接从未启动过'; unreachable = '连不上公网域名' }[$result]
                    Write-Host "公网链路：$(if ($text) { $text } else { "异常（$result）：nginx 或 frp 未接到 tc" })"
                    Pause-Tc
                }
                '5' { Edit-BridgeSettingsInteractive -ProjectRoot $root; Pause-Tc }
                '6' {
                    $secure = Read-Host 'frps 的 token（输入不显示）' -AsSecureString
                    $plain = [System.Net.NetworkCredential]::new('', $secure).Password
                    Set-BridgeFrpTokenInDotEnv -ProjectRoot $root -Token $plain
                    Write-Host '已保存到 .env（FRP_AUTH_TOKEN）。' -ForegroundColor Green
                    Pause-Tc
                }
            }
        } catch {
            Write-Host "操作失败：$($_.Exception.Message)" -ForegroundColor Red
            Pause-Tc
        }
    }
}

function Edit-BridgeSettingsInteractive {
    param([string]$ProjectRoot)
    $settings = Get-BridgeSettings $ProjectRoot
    $labels = [ordered]@{
        publicHost = '公网域名'; serverAddr = 'frps 服务器地址'; serverPort = 'frps 端口'; remotePort = '服务器上的转发端口'
        frpc = 'frpc.exe 完整路径'; port = '本机 MCP 端口'; adminPort = '本机授权页端口'; mode = '模式 safe/dev'
    }
    foreach ($key in $labels.Keys) {
        $value = Read-Host "$($labels[$key]) [$($settings[$key])]"
        if ($value.Trim()) {
            $settings[$key] = if ($key -in @('serverPort', 'remotePort', 'port', 'adminPort')) { [int]$value.Trim() } else { $value.Trim() }
        }
    }
    if ($settings.mode -notin @('safe', 'dev')) { throw 'mode must be safe or dev' }
    Save-BridgeSettings -ProjectRoot $ProjectRoot -Settings $settings
    Write-Host '已保存。正在运行的桥接需要停止后重新启动。' -ForegroundColor Green
}

function Start-BridgeWindow {
    param([hashtable]$Config)
    $root = $script:ProjectRoot
    $settings = Get-BridgeSettings $root
    $missing = Test-BridgeConfigured $settings
    if ($missing) { throw "桥接配置不完整：$($missing -join ', ')。先用菜单 5 填写。" }
    if (-not (Import-BridgeFrpToken $root)) { throw '还没有 frp 令牌。先用菜单 6 设置。' }
    $procs = Get-BridgeProcesses -ProjectRoot $root -Settings $settings
    if ($procs.Runner.Count -or $procs.Mcp.Count -or $procs.Frpc.Count) { throw '桥接已经在运行；要重启先用菜单 2 停止。' }
    $arguments = @('-NoLogo', '-NoProfile', '-NoExit', '-File',
        (Quote-CommandPart -Value (Join-Path $root 'scripts\start-bridge.ps1').Replace('\', '/')),
        '-ConfigPath', (Quote-CommandPart -Value $script:LocalConfigPath.Replace('\', '/')))
    if ($settings.mode -eq 'dev') {
        Write-Warning 'DEV 模式会把命令执行开放到公网桥接上。拿到密钥并且 IP 被批准的人可以在这台电脑上执行命令。'
        if ((Read-Host '请输入 ENABLE EXEC 确认') -cne 'ENABLE EXEC') { throw '已取消。' }
        $arguments += '-AllowExec'
    }
    Start-Process -FilePath ([string]$Config.powerShell) -ArgumentList $arguments -WindowStyle Normal
    Write-Host "已在新窗口启动网页桥接。授权页：http://127.0.0.1:$($settings.adminPort)/" -ForegroundColor Green
}
