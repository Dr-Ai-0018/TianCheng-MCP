"""GET /api/v1/settings/catalog: configured values with per-leaf sources; running values stay unknown."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from tiancheng_mcp import agents, command_discovery, command_policy, policy
from tiancheng_mcp.control_api import contract
from tiancheng_mcp.control_api.read_model import ReadModel
from tiancheng_mcp.runtime_config import launcher_config
from tiancheng_mcp.settings_admin import describe
from test_control_api_readonly import Clock, _call, _envelope, _model, _session, install, plane  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
PRESET = "execution.command_policy.preset"


def _write(path: Path, document: object) -> None:
    path.write_text(json.dumps(document), encoding="utf-8")


def _local(install: dict[str, Path], **extra: object) -> None:
    _write(install["local"], {"workspace": str(install["workspace"]), **extra})


def _defaults(install: dict[str, Path], **extra: object) -> None:
    document = json.loads((REPO / "config" / "launcher.defaults.json").read_text(encoding="utf-8-sig"))
    _write(install["root"] / "config" / "launcher.defaults.json", {**document, **extra})


def _catalog(plane, cookie=None) -> dict:
    status, _, raw = _call(plane, "GET", "/api/v1/settings/catalog", cookie or _session(plane))
    assert status == 200, raw
    return _envelope(raw, "SettingsCatalog")["data"]


def _by_id(data: dict) -> dict[str, dict]:
    return {s["id"]: s for s in data["settings"]}


# ------------------------------------------------------------ contract

def test_catalog_is_a_live_read_only_contract_response(plane, install) -> None:
    assert _call(plane, "GET", "/api/v1/settings/catalog")[0] == 401
    cookie = _session(plane)
    status, _, raw = _call(plane, "GET", "/api/v1/settings/catalog", cookie)
    doc = _envelope(raw, "SettingsCatalog")
    boot = _envelope(_call(plane, "GET", "/api/v1/bootstrap", cookie)[2])
    data = doc["data"]
    assert status == 200 and doc["data_source"] == "live"
    assert data["config_revision"] == boot["data"]["config_revision"] is not None
    assert boot["data"]["capabilities"]["settings"] == {"catalog": True, "prepare": False, "commit": False,
                                                         "reason": "read_only_phase"}
    for item in data["settings"]:
        assert item["id"] in contract.SETTING_IDS
        assert item["active_value"] is None and item["last_known_active_value"] is None
        assert item["value_state"] == "runtime_unknown" and item["next_start_value"] == item["configured_value"]
        assert item["platforms"] == ["windows"]
        assert item["commit"] == {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"}
        assert item["source"]["kind"] in item["precedence"]
    # The shared description plus the reserved preset; no Tunnel profile switch is invented.
    config = launcher_config(install["root"], install["local"], {})
    shared = describe(config, profile_summary=None)
    assert [s["id"] for s in data["settings"]] == [e["id"] for e in shared] + [PRESET]
    keep = ("category", "label", "scope", "risk", "explanation", "apply_mode")
    assert [{k: s[k] for k in keep} for s in data["settings"][:-1]] == [{k: e[k] for k in keep} for e in shared]
    assert _by_id(data)["execution.environment.mode"]["depends_on"] == [PRESET]


DEEP = "[" * 10000 + "]" * 10000
AGENT_URL = "http://SYNTHETIC_USER:SYNTHETIC_PASSWORD@synthetic.internal:1234"


@pytest.mark.parametrize("case", ["persistence", "proxy_text", "agent_url", "default_agent_url", "proxy_field", "deep"])
def test_invalid_launcher_config_fails_the_whole_read(plane, install, case) -> None:
    if case == "persistence":
        _local(install, persistence={"database_bytes": 1})
    elif case == "proxy_text":
        _local(install, proxy="bad")
    elif case == "agent_url":
        _local(install, proxy={"agent": AGENT_URL})
    elif case == "default_agent_url":  # Only the reset target would carry it.
        _defaults(install, proxy={"agent": AGENT_URL})
        _local(install, proxy={"agent": "off"})
    elif case == "proxy_field":
        _local(install, proxy={"http": 7})
    else:
        install["local"].write_text('{"workspace": "x", "deep": ' + DEEP + "}", encoding="utf-8")
    status, _, raw = _call(plane, "GET", "/api/v1/settings/catalog", _session(plane))
    assert status == 422 and _envelope(raw)["errors"][0]["code"] == "CONFIG_VALIDATION_FAILED"


# ------------------------------------------------------------- sources

def test_sources_follow_the_nested_merge(plane, install) -> None:
    _defaults(install, media={"images": True, "attachments": {"mode": "off"}}, persistence={"enabled": True},
              proxy={"http": "", "https": "http://default.example:2", "agent": "off"})
    _local(install, media={"exports": True}, executionEnvironment={"allow": ["FOO"]}, proxy={"http": "http://l:1"})
    items = _by_id(_catalog(plane))
    kinds = {key: items[key]["source"]["kind"] for key in items}
    assert kinds["media.images"] == "defaults" and kinds["media.exports"] == "local_config"
    assert kinds["execution.environment.mode"] == "defaults"
    assert kinds["execution.environment.allow"] == "local_config"
    assert kinds["records.persistence.enabled"] == "defaults"
    assert kinds["records.persistence.database_bytes"] == "builtin"
    assert kinds["instance.workspace"] == "local_config" and kinds["instance.healthBaseUrl"] == "defaults"
    assert items["records.persistence.enabled"]["precedence"] == ["local_config", "defaults", "builtin"]
    assert items["instance.workspace"]["precedence"] == ["environment", "local_config", "defaults"]
    # proxy is replaced whole: https comes from the local document, where it is absent.
    https = items["connection.proxy.https"]
    assert https["source"]["kind"] == "local_config" and https["configured_value"]["display"] == "未设置"
    assert https["reset_target"] == {"value": None, "display": "已设置（值隐藏）"}
    assert items["media.exports"]["reset_target"] == {"value": False, "display": "关闭"}


def test_workspace_override_is_an_environment_source(install, tmp_path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    model = ReadModel(install["root"], install["local"], platform="windows", state_dir=install["state"],
                      environ={"TIANCHENG_WORKSPACE": str(other)}, clock=Clock())
    workspace = _by_id(model.settings_catalog(model.snapshot()))["instance.workspace"]
    assert workspace["source"] == {"kind": "environment", "label": "环境变量 TIANCHENG_WORKSPACE"}
    assert workspace["configured_value"]["value"] == str(other)
    # Dropping the local file leaves the environment in charge of the next start.
    assert workspace["reset_target"]["value"] == str(other)


# ---------------------------------------------------------- redaction

def test_proxy_values_never_leave_the_server(plane, install) -> None:
    secret = "http://user:pass@internal.example:3128"
    _defaults(install, proxy={"http": "http://dflt-user:dflt-pass@default.internal:1", "https": "", "agent": "off"})
    _local(install, proxy={"http": secret, "https": secret, "agent": "inherit"})
    _, _, raw = _call(plane, "GET", "/api/v1/settings/catalog", _session(plane))
    text = raw.decode()
    for fragment in ("user", "pass", "internal.example", "3128", "default.internal"):
        assert fragment not in text, fragment
    items = _by_id(_envelope(raw, "SettingsCatalog")["data"])
    for key in ("connection.proxy.http", "connection.proxy.https"):
        assert items[key]["redacted"] is True and items[key]["value_type"] == "secret"
        assert items[key]["configured_value"] == {"value": None, "display": "已设置（值隐藏）"}
    assert items["agent.proxy.mode"]["configured_value"]["value"] == "inherit"


# ------------------------------------------------------ command preset

def _policy_defaults(tmp_path: Path, monkeypatch, **presets_extra: object) -> None:
    document = json.loads((REPO / "config" / "command-policy.defaults.json").read_text(encoding="utf-8"))
    document["presets"].update(presets_extra)
    path = tmp_path / "command-policy.defaults.json"
    _write(path, document)
    monkeypatch.setattr(command_policy, "defaults_path", lambda: path)


@pytest.mark.parametrize("content, value, kind", [
    ({"schema_version": 1, "preset": "Elevated"}, "elevated", "policy_file"),
    ({"schema_version": 1}, "balanced", "defaults"),
    (None, "balanced", "defaults"),
])
def test_preset_is_the_configured_selection(plane, install, tmp_path, monkeypatch, content, value, kind) -> None:
    # An unselected preset naming a missing executable: the rules are not validated here.
    _policy_defaults(tmp_path, monkeypatch, broken={"tool": {"executable": str(tmp_path / "missing.exe")}})
    target = install["root"] / "config" / "command-policy.local.json"
    if content is not None:
        _write(target, content)
    item = _by_id(_catalog(plane))[PRESET]
    assert item["configured_value"] == {"value": value, "display": value}
    assert item["source"]["kind"] == kind and item["validation_errors"] == []
    assert item["reset_target"] == {"value": "balanced", "display": "balanced"}
    assert "未校验整份命令策略" in item["explanation"]


@pytest.mark.parametrize("raw", [b"{not json", json.dumps({"preset": "nope"}).encode(), b"[]",
                                 json.dumps({"preset": 3}).encode(), b" " * (64 * 1024 + 1),
                                 b'{"schema_version": 1, "preset": "balanced", "preset": "elevated"}',
                                 ('{"schema_version": 1, "extra": ' + DEEP + "}").encode()],
                         ids=["broken", "unknown", "array", "not_text", "oversize", "duplicate", "deep"])
def test_unreadable_preset_is_reported_on_its_item_only(plane, install, raw) -> None:
    (install["root"] / "config" / "command-policy.local.json").write_bytes(raw)
    item = _by_id(_catalog(plane))[PRESET]
    assert item["configured_value"]["value"] is None
    assert [e["code"] for e in item["validation_errors"]] == ["command_policy_unreadable"]


# ------------------------------------------------------- agent profiles

def _profiles(install: dict[str, Path], document: object | bytes | None) -> dict:
    path = install["root"] / "config" / "agent-profiles.json"
    if isinstance(document, bytes):
        path.write_bytes(document)
    elif document is not None:
        _write(path, document)
    return _by_id(_model(install, Clock()).settings_catalog(_model(install, Clock()).snapshot()))["agent.profiles"]


def test_profile_summary_keeps_inheritance_and_hides_credentials(install) -> None:
    profile = {"name": "work", "provider": "codex", "provider_profile": "work", "enabled": False,
               "auth": {"mode": "env", "credential_env": "SECRET_AGENT_KEY_NAME"}}
    item = _profiles(install, {"version": 2, "inherit_defaults": False, "profiles": [profile]})
    assert item["configured_value"]["display"] == "文件定义 1 条，其中 0 条 enabled；继承内置定义：否"
    assert item["configured_value"]["value"] == {
        "status": "valid", "inherit_defaults": False, "defined": 1, "enabled": 0,
        "profiles": [{"name": "work", "provider": "codex", "enabled": False}]}
    assert "SECRET_AGENT_KEY_NAME" not in json.dumps(item)
    empty = [_profiles(install, {"version": 2, "inherit_defaults": flag, "profiles": []}) for flag in (True, False)]
    assert empty[0]["configured_value"] != empty[1]["configured_value"]
    assert all(e["validation_errors"] == [] for e in empty)


@pytest.mark.parametrize("document, code, display", [
    (None, "agent_profiles_missing", "Profile 文件不存在"),
    (b"{broken", "agent_profiles_invalid", "Profile 文件无效"),
    ({"version": 9, "profiles": []}, "agent_profiles_invalid", "Profile 文件无效"),
    (b" " * (1024 * 1024 + 1), "agent_profiles_invalid", "Profile 文件无效"),
    (('{"version": 2, "profiles": ' + DEEP + "}").encode(), "agent_profiles_invalid", "Profile 文件无效"),
], ids=["missing", "broken", "bad_version", "oversize", "deep"])
def test_profile_failures_are_told_apart(install, document, code, display) -> None:
    item = _profiles(install, document)
    assert item["configured_value"] == {"value": None, "display": display}
    assert [e["code"] for e in item["validation_errors"]] == [code]


def test_profile_path_not_configured(install) -> None:
    _local(install, agentProfilesPath="")
    item = _profiles(install, None)
    assert item["configured_value"]["value"] == {"status": "not_configured"} and item["validation_errors"] == []


# ------------------------------------------------------------ read-only

def test_full_request_resolves_nothing_and_shows_no_config_path(plane, install, monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("the settings catalogue must not resolve policies, profiles or processes")

    for owner, name in ((subprocess, "Popen"), (policy.AccessPolicy, "load"), (command_policy.CommandPolicy, "load"),
                        (command_policy.CommandPolicy, "resolve"), (command_discovery, "discover_exec_commands"),
                        (agents.AgentProfileRegistry, "__init__")):
        monkeypatch.setattr(owner, name, refuse)
    _write(install["root"] / "config" / "command-policy.local.json", {"schema_version": 1, "preset": "elevated"})
    _, _, raw = _call(plane, "GET", "/api/v1/settings/catalog", _session(plane))
    data = _envelope(raw, "SettingsCatalog")["data"]
    assert _by_id(data)[PRESET]["configured_value"]["value"] == "elevated"
    text = raw.decode()
    for path in (install["local"], install["root"] / "config" / "launcher.defaults.json",
                 install["root"] / "config" / "command-policy.local.json", command_policy.defaults_path()):
        assert json.dumps(str(path.resolve()))[1:-1] not in text, path
    assert all("label" in s["source"] and "\\" not in s["source"]["label"] for s in data["settings"])
