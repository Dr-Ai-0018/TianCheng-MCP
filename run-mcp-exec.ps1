param(
    [string]$ConfigPath,
    [switch]$AllowPolicyHotReload,
    [string[]]$PassEnv = @(),
    [string]$AgentSources,
    [string]$AgentCatalog,
    [string]$RuntimeStateDirectory
)

& (Join-Path $PSScriptRoot 'scripts/start-mcp.ps1') -Mode dev -ConfigPath $ConfigPath -AllowPolicyHotReload:$AllowPolicyHotReload -PassEnv $PassEnv -AgentSources $AgentSources -AgentCatalog $AgentCatalog -RuntimeStateDirectory $RuntimeStateDirectory
exit $LASTEXITCODE
