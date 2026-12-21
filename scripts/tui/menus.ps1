# Menu copy is shared by Windows and Linux selectors and context help.
function Get-TuiMenuDocument {
    if ($null -eq (Get-Variable -Name TuiMenuDocument -Scope Script -ErrorAction SilentlyContinue)) {
        $script:TuiMenuDocument = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'menus.json') -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
    }
    return $script:TuiMenuDocument
}

function Get-TuiMenuItems {
    param([ValidateSet('main','proxy','profile','key','commands','policy','agents','environment','media','records')][string]$Page)
    foreach ($item in (Get-TuiMenuDocument)[$Page].items) { [pscustomobject]$item }
}

function Get-TuiPageInfo {
    param([string]$Page)
    return (Get-TuiMenuDocument)[$Page].info
}
