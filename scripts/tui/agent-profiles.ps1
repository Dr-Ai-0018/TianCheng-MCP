function Invoke-AgentProfileAdmin {
    param([hashtable]$Config, [string]$Action = 'status')
    $arguments=@('-X','utf8','-m','tiancheng_mcp.agent_profile_admin',
        '--project-root',$script:ProjectRoot,'--local',$script:LocalConfigPath,$Action)
    if ($Action -eq 'status') {
        $raw=if ($script:TuiStatusProbe) {
            Invoke-TuiProbeProcess -FilePath ([string]$Config.python) -Arguments $arguments
        } else { & ([string]$Config.python) @arguments 2>$null }
        if ($LASTEXITCODE -ne 0) { throw 'Agent profile 配置检查失败；如有未完成保存，请先选择恢复。' }
        return (($raw -join "`n") | ConvertFrom-Json -AsHashtable)
    }
    & ([string]$Config.python) @arguments
    if ($LASTEXITCODE -ne 0) { throw 'Agent profile 操作未完成；请按上方检查结果处理。' }
}

function Show-AgentProfileState {
    param([hashtable]$Config)
    $state=Invoke-AgentProfileAdmin -Config $Config
    $enabled=@($state.profiles | Where-Object { $_.profile.enabled }).Count
    Write-Host "已注册 $(@($state.profiles).Count) 个 Agent profile，启用 $enabled 个；1 查看列表，2 新增。" -ForegroundColor Cyan
    if (@($state.unregistered_agent_profiles).Count) {
        Write-Host "尚未注册的路由目标：$($state.unregistered_agent_profiles -join ', ')；请选择新增 profile。" -ForegroundColor Yellow
    }
    Write-Host '保存后需重启 MCP/Tunnel；本页管理 Agent，主菜单 6 管理 Tunnel。'
}

function Show-AgentProfileMenu {
    param([hashtable]$Config)
    $textOnly=$false
    while ($true) {
        $status=@(Get-TuiStatusLines -CacheKey 'agent_profiles' { Show-AgentProfileState -Config $Config })
        $menu=Read-LauncherMenuChoice -Page agent_profiles -Status $status -TextOnly ([ref]$textOnly)
        if ($menu.Choice -eq '0') { return }
        if ($menu.Choice -eq 'r') { continue }
        $action=switch ($menu.Choice) {
            '1' {'list'}; '2' {'add'}; '3' {'edit'}; '4' {'toggle'}; '5' {'delete'}; '6' {'recover'}
        }
        if ($action) {
            try { Invoke-AgentProfileAdmin -Config $Config -Action $action }
            catch { Write-Host $_.Exception.Message -ForegroundColor Red }
            Pause-Tc
        }
    }
}
