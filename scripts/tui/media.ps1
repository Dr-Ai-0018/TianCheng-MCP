function Invoke-MediaAdmin {
    param([hashtable]$Config, [string[]]$Arguments)
    $base=@('-m','tiancheng_mcp.media_admin','--project-root',$script:ProjectRoot,'--local',$script:LocalConfigPath)
    $raw=& ([string]$Config.python) @base @Arguments 2>$null
    if ($LASTEXITCODE -ne 0) { throw '媒体配置操作失败；检查开关、精确主机及不含凭据的回环 HTTP 代理。配置未放宽。' }
    return (($raw -join "`n") | ConvertFrom-Json -AsHashtable)
}

function Show-MediaMenu {
    param([hashtable]$Config)
    $textOnly=$false
    while ($true) {
        $state=Invoke-MediaAdmin -Config $Config -Arguments @('status')
        $proxyLabel=[string]$state.attachments['proxy_url']
        if (-not $proxyLabel) { $proxyLabel='未配置' }
        $status=@(
            "下次启动：图片 $($state.images) · 导出 $($state.exports) · 附件 $($state.attachments.mode)",
            "附件允许主机：$($state.attachments.hosts -join ', ')",
            "专用代理（仅 clash_proxy）：$proxyLabel · 不修改系统 DNS",
            '导出/附件为实验能力；当前运行配置请核对 workspace_info.media。',
            "图片默认 $($state.image_limits.defaults.seconds) 秒 · 源 $($state.image_limits.defaults.source_bytes) bytes · 上限 $($state.image_limits.maximum.seconds) 秒",
            '图片预算可按次覆盖；部署上限在本机管理。导出 4 MiB，附件 32 MiB。'
        )
        $menu=Read-LauncherMenuChoice -Page media -Status $status -TextOnly ([ref]$textOnly)
        $choice=$menu.Choice
        if ($choice -eq '0') { return }
        if ($choice -eq 'r') { continue }
        try {
            $arguments=$null
            switch ($choice) {
                '4' {
                    $group=(Read-Host 'defaults 默认值 / maximum 部署上限').Trim()
                    if ($group -notin @('defaults','maximum')) { throw '请选择 defaults 或 maximum。' }
                    $field=(Read-Host 'seconds 秒 / source_bytes 源字节 / pixels 像素 / preview_bytes 预览字节 / original_bytes 原图字节 / edge 最长边').Trim()
                    if ($field -notin @('seconds','source_bytes','pixels','preview_bytes','original_bytes','edge')) { throw '未知预算项。' }
                    $number=(Read-Host '新的正数值（字节单位为 bytes）').Trim() | ConvertFrom-Json
                    $patch=@{}; $patch[$group]=@{}; $patch[$group][$field]=$number
                    $arguments=@('image-limits', ($patch | ConvertTo-Json -Compress -Depth 5))
                }
                '1' { $arguments=@('images', (Read-Host '图片工具 on / off').Trim().ToLowerInvariant()) }
                '2' {
                    Write-Host '实验导出：准备链接不代表用户已下载；每次读取重新核对权限与 hash。' -ForegroundColor DarkGray
                    $arguments=@('exports', (Read-Host '原文件导出 on / off').Trim().ToLowerInvariant())
                }
                '3' {
                    Write-Host 'direct 直连；clash_proxy 使用 Windows Clash Verge 的本机代理与只读 DNS 查询。不继承 P 菜单，不改系统 DNS。' -ForegroundColor Yellow
                    $mode=(Read-Host '附件下载 off / direct / clash_proxy').Trim().ToLowerInvariant()
                    $arguments=@('attachments', $mode)
                    if ($mode -in @('direct','clash_proxy')) {
                        $hosts=(Read-Host '允许主机（逗号分隔；不要输入 URL、签名或 API Key）') -split ','
                        if (-not ($hosts | Where-Object { $_.Trim() })) { $hosts=@($state.attachments.hosts) }
                        foreach ($hostName in $hosts) { if ($hostName.Trim()) { $arguments+=@('--host',$hostName.Trim()) } }
                    }
                    if ($mode -eq 'clash_proxy') {
                        $proxy=(Read-Host '附件专用代理 URL（如 http://127.0.0.1:7897；不要输入密码）').Trim()
                        $arguments+=@('--proxy-url',$proxy)
                    }
                }
            }
            if ($null -ne $arguments) {
                [void](Invoke-MediaAdmin -Config $Config -Arguments $arguments)
                Write-Host '已校验并保存 next_start 配置；已有实例未改变，重启后生效。' -ForegroundColor Green
            }
        } catch { Write-Host $_.Exception.Message -ForegroundColor Red }
        Pause-Tc
    }
}
