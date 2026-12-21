function Format-TuiAgentStatus {
    param([hashtable]$Session)
    $sources=@(); $providers=@()
    if ($Session.Status.Value) {
        $sources=@($Session.Status.Value.sources)
        $enabled=@($sources | Where-Object enabled).Count
        "会话来源  $($sources.Count) 个 · 已启用 $enabled 个"
    }
    Format-TuiSnapshotState $Session.Status '来源统计'
    if ($Session.Discovery.Value) {
        $providers=@($Session.Discovery.Value.providers)
        $available=@($providers | Where-Object cli_available).Count
        "Agent CLI  $available/$($providers.Count) 可用"
    }
    Format-TuiSnapshotState $Session.Discovery 'CLI 发现'
    "Source policy：$($Session.PolicyPath)"
    "Catalog：$($Session.CatalogPath)"
    foreach ($provider in $providers) {
        $version=if ($provider.cli_available) { $provider.cli_version } else { '未找到' }
        "$($provider.provider) · CLI $version · 默认目录 $($provider.suggested_root) · 存在 $($provider.source_exists)"
    }
    foreach ($source in $sources) {
        "$($source.source_id) · $($source.provider) · 启用 $($source.enabled) · $($source.root)"
        if ($source['last_refresh']) {
            $last=$source['last_refresh']
            "  上次扫描 $($last.refreshed_at) · 解析 $($last.parsed_files) · 错误 $($last.error_files)"
        }
        if ($source['record_status_counts']) {
            $counts=$source['record_status_counts'].GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }
            "  记录：$($counts -join ', ')"
        }
    }
}

function Update-TuiAgentSnapshots {
    param([hashtable]$Session, [switch]$ActiveOnly)
    $decode={ param($text) $text | ConvertFrom-Json -AsHashtable }
    foreach ($name in @('Status','Discovery')) {
        $snapshot=$Session[$name]
        if ($null -eq $snapshot -or ($ActiveOnly -and $null -eq $snapshot.Probe)) { continue }
        $command=if ($name -eq 'Status') { 'status' } else { 'discover' }
        Update-TuiSnapshot $snapshot $Session.Admin.FilePath ($Session.Admin.Arguments + $command) $decode
    }
}

function Close-TuiAgentSnapshots {
    param([hashtable]$Session)
    foreach ($snapshot in @($Session.Status,$Session.Discovery)) {
        if ($snapshot) { Close-TuiSnapshot $snapshot }
    }
}

function Read-TuiAgentStatus {
    param([hashtable]$Session, [bool]$Wait)
    do {
        Update-TuiAgentSnapshots $Session
        if (-not $Wait -or (-not (Test-TuiSnapshotPending $Session.Status) -and
            -not (Test-TuiSnapshotPending $Session.Discovery))) { break }
        [Threading.Thread]::Sleep(10)
    } while ($true)
    Format-TuiAgentStatus $Session
}
