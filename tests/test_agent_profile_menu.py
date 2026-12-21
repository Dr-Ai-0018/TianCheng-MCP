from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.local_runtime import powershell_path
from tiancheng_mcp.execution_paths import atomic_json, private_directory

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows tc entrypoint")
def test_windows_menu_dispatches_add_form_and_cancellation_keeps_files(tmp_path):
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    directory = private_directory(tmp_path / "private")
    local = directory / "launcher.json"
    profiles = directory / "profiles.json"
    atomic_json(local, json.dumps({"agentProfilesPath": str(profiles),
        "envFile": str(directory / "agent.env"), "unrelated": "NEVER_PRINT_SYNTHETIC"}).encode())
    script = tmp_path / "menu.ps1"
    script.write_text("""
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$script:ProjectRoot=$args[0]
$script:LocalConfigPath=$args[1]
$script:TuiStatusProbe=$false
. (Join-Path $args[2] 'scripts/tui/agent-profiles.ps1')
Invoke-AgentProfileAdmin -Config @{python=$args[3]} -Action add
""", encoding="utf-8")
    command = [powershell_path(ROOT), "-NoLogo", "-NoProfile", "-File", str(script),
               str(project), str(local), str(ROOT), sys.executable]
    answers = ["codex-examplepool", "codex", str(tmp_path / "native-home"), "examplepool", "none", "env",
               "SYNTHETIC_POOL_KEY", "configure", "process", "no", "yes"]
    before = local.read_bytes()
    canceled = subprocess.run(command, input="\n".join([*answers, "取消", ""]),
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert canceled.returncode == 0, canceled.stdout + canceled.stderr
    assert local.read_bytes() == before and not profiles.exists()
    saved = subprocess.run(command, input="\n".join([*answers, "保存", ""]),
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert saved.returncode == 0, saved.stdout + saved.stderr
    assert json.loads(profiles.read_bytes())["profiles"][0]["name"] == "codex-examplepool"
    route = json.loads(local.read_bytes())["environmentRouting"]["rules"][0]
    assert route["targets"] == {"mcp": False, "agent_profiles": ["codex-examplepool"]}
    assert "NEVER_PRINT_SYNTHETIC" not in canceled.stdout + saved.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows menu routing")
def test_windows_profile_menu_routes_choices_to_actions(tmp_path):
    script = tmp_path / "dispatch.ps1"
    script.write_text("""
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
. (Join-Path $args[0] 'scripts/tui/agent-profiles.ps1')
$script:choices=[Collections.Generic.Queue[string]]::new()
@('1','2','3','4','5','6','0') | ForEach-Object { $script:choices.Enqueue($_) }
$script:actions=[Collections.Generic.List[string]]::new()
function Get-TuiStatusLines { @('synthetic status') }
function Read-LauncherMenuChoice { @{Choice=$script:choices.Dequeue()} }
function Invoke-AgentProfileAdmin { param($Config,$Action); $script:actions.Add($Action) }
function Pause-Tc { }
Show-AgentProfileMenu -Config @{}
ConvertTo-Json -InputObject @($script:actions)
""", encoding="utf-8")
    result = subprocess.run([powershell_path(ROOT), "-NoLogo", "-NoProfile", "-File", str(script), str(ROOT)],
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == ["list", "add", "edit", "toggle", "delete", "recover"]
