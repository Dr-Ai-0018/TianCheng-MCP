from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from scripts.local_runtime import launcher_config, powershell_path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher tests")
POWERSHELL = Path(powershell_path(PROJECT_ROOT)) if os.name == "nt" else None
_LOCAL_CONFIG = launcher_config(PROJECT_ROOT)
_CONFIGURED_TUNNEL = _LOCAL_CONFIG.get("tunnelClient")
REAL_TUNNEL_CLIENT = (
    str(_CONFIGURED_TUNNEL)
    if isinstance(_CONFIGURED_TUNNEL, str)
    and _CONFIGURED_TUNNEL
    and Path(_CONFIGURED_TUNNEL).is_file()
    else shutil.which("tunnel-client")
)
requires_tunnel_client = pytest.mark.skipif(
    REAL_TUNNEL_CLIENT is None,
    reason="tunnel-client is unavailable; profile creation cannot be exercised",
)


def fake_tunnel_client(directory: Path) -> Path:
    if REAL_TUNNEL_CLIENT:
        return Path(REAL_TUNNEL_CLIENT)
    path = directory / "tunnel-client.cmd"
    path.write_text(
        '@echo off\r\nif "%~1"=="profiles" (echo [])\r\nexit /b 0\r\n',
        encoding="ascii",
    )
    return path


def run_powershell(
    script: Path,
    *arguments: str,
    input_text: str | None = None,
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(POWERSHELL),
            "-NoLogo",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *arguments,
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        input=input_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        timeout=30,
        check=False,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )


def without_proxy_environment() -> dict[str, str]:
    excluded = {"http_proxy", "https_proxy", "no_proxy"}
    return {key: value for key, value in os.environ.items() if key.casefold() not in excluded}


def test_removed_totp_setup_is_not_a_launcher_action() -> None:
    result = run_powershell(PROJECT_ROOT / "tc.ps1", "-Action", "totp-setup")
    assert result.returncode != 0
    assert "totp-setup" in result.stderr
    assert "ValidateSet" in result.stderr


def test_menu_bad_config_remains_exitable_and_does_not_echo_secret(tmp_path: Path) -> None:
    config = tmp_path / "broken.json"
    config.write_text('{"SECRET-config": broken}', encoding="utf-8")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-ConfigPath", str(config), "-NoPause",
        "-NoUserEnvironment", input_text="5\n0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "操作不可用" in result.stdout
    assert "SECRET-config" not in result.stdout + result.stderr


def test_custom_configuration_rejects_unmigrated_profile_before_doctor(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    profile = tmp_path / "legacy.yaml"
    profile.write_text("run-mcp.ps1\n", encoding="utf-8")
    (tmp_path / "profiles.json").write_text(json.dumps([{"name": "legacy", "path": str(profile)}]), encoding="utf-8")
    stub = tmp_path / "tunnel-stub.ps1"
    stub.write_text("if ($args[0] -eq 'profiles') { Get-Content (Join-Path $PSScriptRoot 'profiles.json') -Raw; exit 0 }\nWrite-Output 'UNEXPECTED_DOCTOR_CALL'; exit 2\n", encoding="utf-8")
    payload = json.loads(config.read_text(encoding="utf-8"))
    payload.update(tunnelClient=str(stub), defaultProfile="legacy")
    config.write_text(json.dumps(payload), encoding="utf-8")
    result = run_powershell(PROJECT_ROOT / "tc.ps1", "-Action", "doctor", "-ConfigPath", str(config))
    assert result.returncode != 0
    assert "different launcher configuration" in result.stdout + result.stderr
    assert "UNEXPECTED_DOCTOR_CALL" not in result.stdout + result.stderr


def write_test_config(path: Path, *, env_file: Path, profile_dir: Path) -> None:
    workspace = path.parent / "workspace"
    workspace.mkdir(exist_ok=True)
    tunnel_client = fake_tunnel_client(path.parent)
    path.write_text(
        json.dumps(
            {
                "tunnelClient": str(tunnel_client),
                "profileDir": str(profile_dir),
                "envFile": str(env_file),
                "defaultProfile": "tiancheng-local",
                "workspace": str(workspace),
                "agentSourcesPath": str(path.with_name("agent-sources.json")),
                "agentCatalogPath": str(path.with_name("agent-catalog.sqlite3")),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_launcher_reports_busy_health_port_before_starting(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    profile = tmp_path / "test-profile.yaml"
    profile.write_text("run-mcp.ps1\n", encoding="utf-8")
    (tmp_path / "profiles.json").write_text(
        json.dumps([{"name": "test-profile", "path": str(profile)}]), encoding="utf-8"
    )
    tunnel_stub = tmp_path / "tunnel-client.ps1"
    tunnel_stub.write_text(
        "if ($args[0] -eq 'profiles' -and $args[1] -eq 'list') {\n"
        "    Get-Content -LiteralPath (Join-Path $PSScriptRoot 'profiles.json') -Raw\n"
        "    exit 0\n"
        "}\n"
        "Write-Output 'UNEXPECTED_TUNNEL_CALL'\nexit 2\n",
        encoding="utf-8",
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        payload = json.loads(config.read_text(encoding="utf-8"))
        payload.update(
            tunnelClient=str(tunnel_stub),
            defaultProfile="test-profile",
            healthBaseUrl=f"http://127.0.0.1:{port}",
        )
        config.write_text(json.dumps(payload), encoding="utf-8")

        for action in ("start", "start-new"):
            result = run_powershell(
                PROJECT_ROOT / "tc.ps1", "-Action", action, "-ConfigPath", str(config)
            )
            output = result.stdout + result.stderr
            assert result.returncode != 0, output
            assert f"127.0.0.1:{port}" in output
            assert "请检查冲突进程" in output
            assert "UNEXPECTED_TUNNEL_CALL" not in output
            assert "已在新窗口启动" not in output


def test_launcher_info_and_process_key_status_never_print_secret(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")

    info = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "info", "-Json", "-ConfigPath", str(config)
    )
    assert info.returncode == 0, info.stderr
    payload = json.loads(info.stdout)
    assert payload["tunnelClientExists"] is True
    assert payload["mcpScriptExists"] is True

    secret = "mock-control-plane-key-never-print"
    environment = os.environ.copy()
    environment["CONTROL_PLANE_API_KEY"] = secret
    status = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "key-status",
        "-Json",
        "-ConfigPath",
        str(config),
        environment=environment,
    )
    assert status.returncode == 0, status.stderr
    assert secret not in status.stdout + status.stderr
    assert json.loads(status.stdout) == {
        "configured": True,
        "source": "process environment",
    }


def test_launcher_loads_dotenv_without_printing_value(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    env_file = tmp_path / ".env"
    secret = "mock-dotenv-key-never-print"
    env_file.write_text(f"CONTROL_PLANE_API_KEY={secret}\n", encoding="utf-8")
    write_test_config(config, env_file=env_file, profile_dir=tmp_path / "profiles")
    environment = os.environ.copy()
    environment.pop("CONTROL_PLANE_API_KEY", None)

    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "key-status",
        "-Json",
        "-NoUserEnvironment",
        "-ConfigPath",
        str(config),
        environment=environment,
    )
    assert result.returncode == 0, result.stderr
    assert secret not in result.stdout + result.stderr
    assert json.loads(result.stdout) == {"configured": True, "source": ".env file"}


@requires_tunnel_client
def test_launcher_creates_safe_stdio_profile_in_isolated_directory(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    profile_dir = tmp_path / "profiles"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=profile_dir)

    created = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "configure-profile",
        "-ConfigPath",
        str(config),
        input_text=f"test-profile\ntunnel_{'a' * 32}\n\nn\n",
    )
    assert created.returncode == 0, created.stdout + created.stderr

    listed = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "profiles",
        "-Json",
        "-ConfigPath",
        str(config),
    )
    assert listed.returncode == 0, listed.stderr
    payload = json.loads(listed.stdout)
    assert payload["profiles"] == ["test-profile"]
    assert payload["defaultProfile"] == "test-profile"

    profile_text = "\n".join(
        path.read_text(encoding="utf-8") for path in profile_dir.rglob("*.yaml")
    )
    assert "run-mcp.ps1" in profile_text
    assert "-ConfigPath" in profile_text
    assert config.as_posix() in profile_text
    assert "run-mcp-exec.ps1" not in profile_text
    assert "env:CONTROL_PLANE_API_KEY" in profile_text

    modes = payload["profileModes"]
    assert modes["test-profile"] == "SAFE"

    dev = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "set-mode",
        "-Mode",
        "dev",
        "-Profile",
        "test-profile",
        "-AllowExecProfile",
        "-ConfigPath",
        str(config),
    )
    assert dev.returncode == 0, dev.stdout + dev.stderr
    profile_text = "\n".join(
        path.read_text(encoding="utf-8") for path in profile_dir.rglob("*.yaml")
    )
    assert "run-mcp-exec.ps1" in profile_text

    status = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "status",
        "-Json",
        "-Profile",
        "test-profile",
        "-ConfigPath",
        str(config),
    )
    assert status.returncode == 0, status.stdout + status.stderr
    status_payload = json.loads(status.stdout)
    assert status_payload["selectedMode"] == "DEV"
    assert status_payload["mcpTransport"] == "unverified"
    assert status_payload["mcpProbeMode"] == "none"
    assert status_payload["mcpInferred"] == "unverified"
    assert status_payload["mcpVerified"] == "not-available"
    assert "CONTROL_PLANE_API_KEY" not in status.stdout

    safe = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "set-mode",
        "-Mode",
        "safe",
        "-Profile",
        "test-profile",
        "-ConfigPath",
        str(config),
    )
    assert safe.returncode == 0, safe.stdout + safe.stderr
    profile_text = "\n".join(
        path.read_text(encoding="utf-8") for path in profile_dir.rglob("*.yaml")
    )
    assert "run-mcp.ps1" in profile_text
    assert "run-mcp-exec.ps1" not in profile_text


def test_alias_installer_is_idempotent_and_preserves_profile(tmp_path: Path) -> None:
    profile = tmp_path / "Microsoft.PowerShell_profile.ps1"
    profile.write_text("# existing profile content\n", encoding="utf-8")
    for _ in range(2):
        result = run_powershell(
            PROJECT_ROOT / "install-tc.ps1",
            "-ProfilePath",
            str(profile),
            "-PassThru",
        )
        assert result.returncode == 0, result.stderr

    text = profile.read_text(encoding="utf-8")
    assert "# existing profile content" in text
    assert text.count("# >>> tiancheng-mcp tc >>>") == 1
    assert "function global:tc" in text
    assert str(PROJECT_ROOT / "tc.ps1") in text

    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    runner = tmp_path / "invoke-shortcut.ps1"
    runner.write_text(
        "param($ProfileFile, $ConfigFile, $OtherDirectory)\n"
        ". $ProfileFile\nSet-Location -LiteralPath $OtherDirectory\n"
        "tc -Action info -Json -ConfigPath $ConfigFile -NoUserEnvironment\n",
        encoding="utf-8",
    )
    invoked = run_powershell(runner, str(profile), str(config), str(tmp_path))
    assert invoked.returncode == 0, invoked.stdout + invoked.stderr
    assert Path(json.loads(invoked.stdout)["workspace"]) == tmp_path / "workspace"


@pytest.mark.parametrize(
    ("route", "explanation"),
    [
        ("H\n0\n", "1：先 Doctor"),
        ("6\nH\n0\n0\n", "4：SAFE"),
        ("7\nH\n0\n0\n", "整个 .env 被删除"),
        ("P\nH\n0\n0\n", "主动访问 api.ipify.org"),
        ("C\nH\n0\n0\n", "next_start"),
        ("D\nH\n0\n0\n", "不读取文件或授予新权限"),
        ("E\nH\n0\n0\n", "不删除原始 Agent 会话文件"),
    ],
)
def test_menu_help_is_read_only(tmp_path: Path, route: str, explanation: str) -> None:
    config = tmp_path / "launcher.json"
    env_file = tmp_path / ".env"
    write_test_config(config, env_file=env_file, profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    for field in ("commandPolicyPath", "accessPolicyPath", "agentProfilesPath"):
        payload[field] = str(tmp_path / f"{field}.json")
    config.write_text(json.dumps(payload), encoding="utf-8")
    env_file.write_text("CONTROL_PLANE_API_KEY=help-must-not-expose-secret\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-ConfigPath", str(config), "-NoPause",
        "-NoUserEnvironment", input_text=route,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert explanation in result.stdout
    assert "H. 查看每个选项的作用" in result.stdout
    assert "无效选择" not in result.stdout
    assert "help-must-not-expose-secret" not in result.stdout + result.stderr
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert after == before


def test_settings_menu_persists_interactive_timeout_without_cli_flags(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "settings",
        "-ConfigPath",
        str(config),
        "-NoPause",
        input_text="\n\n\n\n82\n\n\n\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["interactiveTimeoutSeconds"] == 82


def test_rich_proxy_invalid_mode_waits_once_and_does_not_save(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    before = config.read_bytes()
    runner = tmp_path / "proxy-feedback.ps1"
    runner.write_text(
        "param($Root,$ConfigFile)\n"
        ". (Join-Path $Root 'tc.ps1') -Action info -Json -ConfigPath $ConfigFile -NoUserEnvironment | Out-Null\n"
        "$script:Selections=0; $script:Pauses=0\n"
        "function Test-TuiConsole { return $true }\n"
        "function Read-TuiChoice { $script:Selections++; if ($script:Selections -eq 1) { return '4' }; return '0' }\n"
        "function Read-Host { return 'invalid' }\n"
        "function Pause-Tc { $script:Pauses++ }\n"
        "function Test-ConfiguredProxy { throw 'Unexpected network check' }\n"
        "Edit-ProxySettingsInteractive 6>$null\n"
        "@{pauses=$script:Pauses; selections=$script:Selections} | ConvertTo-Json\n",
        encoding="utf-8",
    )
    result = run_powershell(runner, str(PROJECT_ROOT), str(config))
    assert result.returncode == 0, result.stdout + result.stderr
    state = json.loads(result.stdout)
    assert state == {"pauses": 1, "selections": 2}
    assert config.read_bytes() == before


def test_settings_menu_persists_supervisor_and_transport_ttl(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "settings",
        "-ConfigPath",
        str(config),
        "-NoPause",
        input_text="\n\n\n\n\n\nn\n2h\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["supervisor"]["enabled"] is False
    assert saved["supervisor"]["mcpConnectionMaxTtl"] == "2h"
    assert saved["supervisor"]["restartBudget"]["maxAttempts"] == 5


def test_settings_menu_edits_proxy_without_printing_credentials(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    payload["proxy"] = {
        "http": "http://old-user:old-pass@127.0.0.1:8000",
        "noProxy": "old.internal",
        "agent": "off",
    }
    config.write_text(json.dumps(payload), encoding="utf-8")
    new_url = "socks5h://new-user:p%40ss@127.0.0.1:7891"
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action", "settings", "-ConfigPath", str(config), "-NoPause",
        input_text="\n" * 8 + f"y\n2\n{new_url}\n3\nnew.internal\n4\nselective\n0\n",
        environment=without_proxy_environment(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "old-user" not in result.stdout + result.stderr
    assert "old-pass" not in result.stdout + result.stderr
    assert "new-user" not in result.stdout + result.stderr
    assert "p%40ss" not in result.stdout + result.stderr
    assert "http://127.0.0.1:8000" in result.stdout
    assert "socks5h://127.0.0.1:7891" in result.stdout
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["proxy"] == {
        "http": "http://old-user:old-pass@127.0.0.1:8000",
        "https": new_url,
        "noProxy": "new.internal",
        "agent": "selective",
    }


def test_settings_menu_can_clear_one_proxy_without_touching_other(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    payload["proxy"] = {
        "http": "http://user:password@127.0.0.1:8000",
        "https": "socks5h://127.0.0.1:7891",
        "agent": "off",
    }
    config.write_text(json.dumps(payload), encoding="utf-8")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action", "settings", "-ConfigPath", str(config), "-NoPause",
        input_text="\n" * 8 + "y\n5\n0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "password" not in result.stdout + result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["proxy"]["http"] == ""
    assert saved["proxy"]["https"] == "socks5h://127.0.0.1:7891"
    assert saved["proxy"]["agent"] == "off"


def test_proxy_action_opens_direct_menu_without_general_settings(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action", "proxy", "-ConfigPath", str(config), "-NoPause",
        input_text="4\nalways\n0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["proxy"]["agent"] == "always"
    assert "tunnel-client [" not in result.stdout


def test_proxy_menu_probe_reports_failure_without_credentials(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        unused_port = listener.getsockname()[1]
    payload["proxy"] = {
        "http": f"http://user:secret@127.0.0.1:{unused_port}",
        "agent": "selective",
    }
    config.write_text(json.dumps(payload), encoding="utf-8")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "proxy", "-ConfigPath", str(config),
        "-NoPause", input_text="8\n0\n",
        environment=without_proxy_environment(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ConnectError" in result.stdout
    assert "127.0.0.1" in result.stdout
    assert "user" not in result.stdout + result.stderr
    assert "secret" not in result.stdout + result.stderr


def test_proxy_menu_invalid_input_returns_to_menu_without_saving(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    before = config.read_bytes()
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "proxy", "-ConfigPath", str(config),
        "-NoPause", input_text="1\ninvalid-proxy\n4\ninvalid-mode\n0\n",
        environment=without_proxy_environment(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_bytes() == before
    assert "invalid-proxy" not in result.stdout + result.stderr


def test_command_policy_menu_round_trip_and_effective_json(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    policy = tmp_path / "commands.json"
    payload["commandPolicyPath"] = str(policy)
    config.write_text(json.dumps(payload), encoding="utf-8")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "commands", "-ConfigPath", str(config), "-NoPause",
        input_text="1\nminimal\n2\npython\npython\n4\npython\n0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "命令策略已保存" in result.stdout
    assert "已禁用 / 本机添加" in result.stdout
    saved = json.loads(policy.read_text(encoding="utf-8"))
    assert saved["preset"] == "minimal"
    assert saved["disable"] == ["python"]
    status = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "commands", "-ConfigPath", str(config), "-Json",
    )
    assert status.returncode == 0, status.stdout + status.stderr
    state = json.loads(status.stdout)
    assert state["preset"] == "minimal"
    assert state["scope"] == "ordinary_commands_only"
    assert next(row for row in state["commands"] if row["name"] == "python")["status"] == "disabled"


def test_command_policy_menu_invalid_rule_never_echoes_or_overwrites(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    policy = tmp_path / "commands.json"
    policy.write_text('{"schema_version":1,"preset":"minimal"}', encoding="utf-8")
    payload["commandPolicyPath"] = str(policy)
    config.write_text(json.dumps(payload), encoding="utf-8")
    before = policy.read_bytes()
    rule = json.dumps({"argv": ["relative.exe", "secret-fixed-argument"]})
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "commands", "-ConfigPath", str(config), "-NoPause",
        input_text=f"3\nhelper\n{rule}\n0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "secret-fixed-argument" not in result.stdout + result.stderr
    assert "relative.exe" not in result.stdout + result.stderr
    assert "must be an absolute path" in result.stdout
    assert policy.read_bytes() == before


def test_proxy_menu_saved_settings_override_inherited_environment(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    environment = without_proxy_environment()
    environment.update(HTTP_PROXY="http://127.0.0.1:7897", HTTPS_PROXY="http://127.0.0.1:7897")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        unused_port = listener.getsockname()[1]
    new_url = f"http://menu-user:menu-secret@127.0.0.1:{unused_port}"
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "proxy", "-ConfigPath", str(config),
        "-NoPause", input_text=f"1\n{new_url}\n6\n8\n0\n", environment=environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[进程环境]" in result.stdout
    assert "HTTP 代理已设置" in result.stdout
    assert "HTTPS 代理已清除" in result.stdout
    assert "当前显示待保存配置" in result.stdout
    assert "无需重开 PowerShell" in result.stdout
    assert "http 检测: 失败（ConnectError）" in result.stdout
    assert "https 检测: 未配置" in result.stdout
    assert "先选 0 保存" not in result.stdout
    assert "menu-user" not in result.stdout + result.stderr
    assert "menu-secret" not in result.stdout + result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["proxy"] == {"http": new_url, "https": ""}

    reopened = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "proxy", "-ConfigPath", str(config),
        "-NoPause", input_text="0\n", environment=environment,
    )
    assert reopened.returncode == 0, reopened.stdout + reopened.stderr
    assert f"http : 已配置 http://127.0.0.1:{unused_port}，含认证 [本机配置]" in reopened.stdout
    assert "https : 未配置 [本机配置]" in reopened.stdout
    assert "[进程环境]" not in reopened.stdout
    assert "没有更改" in reopened.stdout


def test_supervisor_disabled_selects_legacy_direct_launch_mode(tmp_path: Path) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    payload["python"] = str(tmp_path / "missing-python.exe")
    payload["supervisor"] = {"enabled": False}
    config.write_text(json.dumps(payload), encoding="utf-8")

    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "info",
        "-Json",
        "-ConfigPath",
        str(config),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    info = json.loads(result.stdout)
    assert info["supervisorEnabled"] is False
    assert info["tunnelLaunchMode"] == "direct"
    assert info["supervisorPythonExists"] is False


def test_launcher_agent_status_is_local_only_and_does_not_create_policy(
    tmp_path: Path,
) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    source_policy = tmp_path / "agent-sources.json"

    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "agents",
        "-Json",
        "-ConfigPath",
        str(config),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert {item["provider"] for item in payload["providers"]} == {
        "codex",
        "claude-code",
        "agy",
        "pi",
    }
    assert payload["sources"] == []
    assert not source_policy.exists()
    lowered = (result.stdout + result.stderr).casefold()
    assert "control_plane_api_key" not in lowered
    assert "example-provider_key" not in lowered


def test_launcher_agent_menu_adds_only_confirmed_catalog_source(
    tmp_path: Path,
) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    source_root = tmp_path / ".codex" / "sessions"
    source_root.mkdir(parents=True)
    source_policy = tmp_path / "agent-sources.json"

    result = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "agents",
        "-NoPause",
        "-ConfigPath",
        str(config),
        input_text=f"1\n1\nsrc_codex_test\n{source_root}\nADD\n0\n",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(source_policy.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["sources"] == [
        {
            "source_id": "src_codex_test",
            "provider": "codex",
            "root": str(source_root.resolve()),
            "enabled": True,
            "mode": "catalog-read",
            "max_files": 10_000,
            "max_file_bytes": 2 * 1024 * 1024,
            "max_scan_bytes": 64 * 1024 * 1024,
            "max_refresh_seconds": 60,
        }
    ]
    assert "不会把目录变成普通文件工具白名单" in result.stdout


@requires_tunnel_client
def test_launcher_reports_policy_hot_reload_mode(tmp_path: Path) -> None:
    """The status line must distinguish hot reload from a plain grants profile.

    Hot reload lets an approved chat request widen the access policy without a
    restart, so an operator has to be able to see it is on before walking away
    from the machine.
    """

    config = tmp_path / "launcher.json"
    profile_dir = tmp_path / "profiles"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=profile_dir)

    created = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "configure-profile",
        "-ConfigPath",
        str(config),
        input_text=f"hot-profile\ntunnel_{'b' * 32}\n\nn\n",
    )
    assert created.returncode == 0, created.stdout + created.stderr

    yaml_paths = list(profile_dir.rglob("*.yaml"))
    assert yaml_paths, "profile yaml was not created"
    for path in yaml_paths:
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace(
                "run-mcp.ps1",
                "run-mcp-grants.ps1 -AllowExec -AllowPolicyHotReload",
            ),
            encoding="utf-8",
        )

    listed = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "profiles",
        "-Json",
        "-ConfigPath",
        str(config),
    )
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout)["profileModes"]["hot-profile"] == "GRANTS+EXEC+HOT"

    for path in yaml_paths:
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace(" -AllowPolicyHotReload", ""), encoding="utf-8")

    cold = run_powershell(
        PROJECT_ROOT / "tc.ps1",
        "-Action",
        "profiles",
        "-Json",
        "-ConfigPath",
        str(config),
    )
    assert cold.returncode == 0, cold.stderr
    assert json.loads(cold.stdout)["profileModes"]["hot-profile"] == "GRANTS+EXEC"

@pytest.mark.parametrize('preset', ['elevated', 'unrestricted'])
def test_command_policy_high_preset_menu_and_mode(tmp_path: Path, preset: str) -> None:
    config = tmp_path / 'launcher.json'
    write_test_config(config, env_file=tmp_path / '.env', profile_dir=tmp_path / 'profiles')
    payload = json.loads(config.read_text(encoding='utf-8'))
    policy = tmp_path / 'commands.json'
    payload['commandPolicyPath'] = str(policy)
    config.write_text(json.dumps(payload), encoding='utf-8')
    result = run_powershell(PROJECT_ROOT / 'tc.ps1', '-Action', 'commands', '-ConfigPath', str(config), '-NoPause', input_text=f'1\n{preset}\n4\npython\n0\n')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'elevated 不提权' in result.stdout
    assert json.loads(policy.read_text(encoding='utf-8'))['preset'] == preset
    status = run_powershell(PROJECT_ROOT / 'tc.ps1', '-Action', 'commands', '-ConfigPath', str(config), '-Json')
    state = json.loads(status.stdout)
    assert state['mode'] == ('unrestricted' if preset == 'unrestricted' else 'allowlist')
    assert state['disabled'] == ['python']
    assert state['available_presets'] == ['minimal', 'balanced', 'elevated', 'unrestricted']

def test_command_policy_menu_marks_saved_config_revision_not_running_state(tmp_path: Path) -> None:
    config = tmp_path / 'launcher.json'
    write_test_config(config, env_file=tmp_path / '.env', profile_dir=tmp_path / 'profiles')
    payload = json.loads(config.read_text(encoding='utf-8'))
    payload['commandPolicyPath'] = str(tmp_path / 'commands.json')
    config.write_text(json.dumps(payload), encoding='utf-8')
    result = run_powershell(PROJECT_ROOT / 'tc.ps1', '-Action', 'commands', '-ConfigPath', str(config), '-NoPause', input_text='0\n')
    assert result.returncode == 0, result.stdout + result.stderr
    assert '不代表当前运行值' in result.stdout
    assert '配置版本' in result.stdout and 'policy_revision' in result.stdout
    status = run_powershell(PROJECT_ROOT / 'tc.ps1', '-Action', 'commands', '-ConfigPath', str(config), '-Json')
    state = json.loads(status.stdout)
    assert state['configuration_role'] == 'next_start' and state['execution_enabled'] is None
    assert len(state['policy_revision']) == 64


@pytest.mark.parametrize("input_text", ["8\nCANCEL\n0\n", "invalid\n0\n"])
def test_command_menu_cancel_does_not_report_saved(tmp_path: Path, input_text: str) -> None:
    config = tmp_path / "launcher.json"
    write_test_config(config, env_file=tmp_path / ".env", profile_dir=tmp_path / "profiles")
    payload = json.loads(config.read_text(encoding="utf-8"))
    policy = tmp_path / "commands.json"
    payload["commandPolicyPath"] = str(policy)
    config.write_text(json.dumps(payload), encoding="utf-8")
    result = run_powershell(
        PROJECT_ROOT / "tc.ps1", "-Action", "commands", "-ConfigPath", str(config),
        "-NoPause", input_text=input_text,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "命令策略已保存" not in result.stdout
    assert not policy.exists()
