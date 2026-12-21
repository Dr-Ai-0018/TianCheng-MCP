function Invoke-PersistenceAdmin {
    param([hashtable]$Config, [string[]]$Arguments)
    $base=@('-m','tiancheng_mcp.runtime_admin','--project-root',$script:ProjectRoot,'--local',$script:LocalConfigPath)
    $raw=& ([string]$Config.python) @base @Arguments 2>$null
    if ($LASTEXITCODE -ne 0) { throw '任务历史或配置操作失败；检查私有存储、参数及工作区身份。运行实例未切换。' }
    return (($raw -join "`n") | ConvertFrom-Json -AsHashtable)
}

function Show-PersistenceMenu {
    param([hashtable]$Config)
    $textOnly=$false; $page=$null; $kind='job'
    while ($true) {
        $menu=Read-LauncherMenuChoice -Page persistence -Status @(
            '查询只读；显示最后提交状态，不据此判断服务在线。',
            '配置保存后下次启动生效；旧历史、审批和进程不会自动恢复执行。'
        ) -TextOnly ([ref]$textOnly)
        $choice=$menu.Choice
        if ($choice -eq '0') { return }
        if ($choice -eq 'r') { continue }
        try {
            $query=$null
            switch ($choice) {
                '1' { $query=@('status') }
                '2' {
                    $kind=(Read-Host '种类 session/run/job/process/media/artifact [job]').Trim()
                    if (-not $kind) { $kind='job' }
                    $query=@('recent',$kind,'--limit','50')
                }
                '3' {
                    $type=(Read-Host '对象种类').Trim()
                    $identity=(Read-Host '原 ID').Trim()
                    $query=@('show',$type,$identity)
                }
                '4' {
                    if ($null -eq $page -or $null -eq $page.next_offset) { throw '当前没有下一页。' }
                    $query=@('recent',$kind,'--limit','50','--offset',[string]$page.next_offset)
                }
                '5' {
                    $value=(Read-Host '持久化 on/off（不会重启）').Trim()
                    if ($value -notin @('on','off')) { throw '请输入 on 或 off。' }
                    if ((Read-Host '输入 SAVE 保存下次启动配置，否则取消') -ceq 'SAVE') {
                        $query=@('configure',(@{enabled=($value -eq 'on')} | ConvertTo-Json -Compress))
                    }
                }
                '6' {
                    $field=(Read-Host 'metadata_seconds/result_seconds/idempotency_seconds/tombstone_seconds/max_records/result_bytes/database_bytes').Trim()
                    if ($field -notin @('metadata_seconds','result_seconds','idempotency_seconds','tombstone_seconds','max_records','result_bytes','database_bytes')) { throw '未知预算项。' }
                    $value=(Read-Host '新的正整数').Trim() | ConvertFrom-Json
                    $patch=@{}; $patch[$field]=$value
                    if ((Read-Host '输入 SAVE 保存，否则取消') -ceq 'SAVE') { $query=@('configure',($patch | ConvertTo-Json -Compress)) }
                }
                '7' {
                    $destination=(Read-Host '备份文件绝对路径（父目录须私有；不覆盖）').Trim()
                    if (-not [IO.Path]::IsPathFullyQualified($destination)) { throw '需要绝对路径。' }
                    if ((Read-Host '输入 BACKUP 保存一致性副本，否则取消') -ceq 'BACKUP') { $query=@('backup',$destination) }
                }
            }
            if ($null -ne $query) {
                $report=Invoke-PersistenceAdmin -Config $Config -Arguments ($query+@('--view'))
                if ($choice -in @('2','4')) { $page=$report } else { $page=$null }
                Show-TuiResult -Title '任务持久化' -Lines @($report.display_lines)
            }
        } catch { Write-Host '任务历史操作未完成；运行任务未切换。' -ForegroundColor Red; Pause-Tc }
    }
}
