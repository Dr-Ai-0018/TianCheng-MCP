# Menu copy is shared by Windows and Linux selectors and context help.
function Get-TuiMenuDocument {
    if ($null -eq (Get-Variable -Name TuiMenuDocument -Scope Script -ErrorAction SilentlyContinue)) {
        $path=[IO.Path]::Combine($PSScriptRoot,'menus.json')
        $script:TuiMenuDocument = [IO.File]::ReadAllText($path) | ConvertFrom-Json -AsHashtable
    }
    return $script:TuiMenuDocument
}

function Get-TuiMenuItems {
    param([ValidateSet('main','settings','proxy','profile','key','commands','policy','agents','agent_profiles','environment','media','records','persistence','bridge')][string]$Page)
    foreach ($item in (Get-TuiMenuDocument)[$Page].items) { [pscustomobject]$item }
}

function Get-TuiPageInfo {
    param([string]$Page)
    return (Get-TuiMenuDocument)[$Page].info
}
