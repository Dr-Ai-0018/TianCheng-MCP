from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tiancheng_mcp import agent_profile_admin as module
from tiancheng_mcp.agent_profile_admin import ProfileAdmin, ProfileAdminError
from tiancheng_mcp.agent_profile_form import interactive
from tiancheng_mcp.agents import load_agent_profile_definitions
from tiancheng_mcp.environment_admin import edit_routing
from tiancheng_mcp.environment_routing import RoutingPolicy, RoutingRuntime
from tiancheng_mcp.execution_paths import atomic_json, private_directory
from tiancheng_mcp.runtime_config import launcher_config


def row(name="codex-examplepool", key="SYNTHETIC_POOL_KEY"):
    return {"name": name, "provider": "codex", "provider_profile": "examplepool",
            "auth": {"mode": "env", "credential_env": key}}


@pytest.fixture
def admin(tmp_path):
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    directory = private_directory(tmp_path / "private")
    local, profiles, env = (directory / n for n in ("launcher.json", "profiles.json", "agent.env"))
    atomic_json(local, json.dumps({"workspace": str(workspace), "agentProfilesPath": str(profiles),
        "envFile": str(env), "unrelated": {"secret": "DO_NOT_ECHO_SYNTHETIC"},
        "environmentRouting": {"credential_sources": ["process"]}}).encode())
    return ProfileAdmin(root, local)


def change(admin, action, **kwargs):
    return admin.change(action, expected_revision=admin.status()["revision"], **kwargs)


def docs(admin):
    _, path, document, routing, _ = admin._state()
    return path, document, routing


def test_register_repairs_existing_dangling_route_and_injects_only_selected(admin, monkeypatch):
    local = json.loads(admin.local.read_bytes())
    local["environmentRouting"]["rules"] = [{"name": "SYNTHETIC_POOL_KEY", "sources": ["process"],
        "targets": {"mcp": False, "agent_profiles": ["codex-examplepool"]}}]
    atomic_json(admin.local, json.dumps(local).encode())
    monkeypatch.setenv("SYNTHETIC_POOL_KEY", "SYNTHETIC_SECRET_VALUE")
    assert admin.status()["unregistered_agent_profiles"] == ["codex-examplepool"]
    change(admin, "add", name="codex-examplepool", profile=row())
    status = admin.status()
    assert status["unregistered_agent_profiles"] == []
    registered = next(p for p in status["profiles"] if p["profile"]["name"] == "codex-examplepool")
    assert registered["credential_source"] == "process" and registered["credential_delivery"] == "selected"
    assert "SYNTHETIC_SECRET_VALUE" not in json.dumps(status)
    _, document, routing = docs(admin)
    assert len(document["profiles"]) == 1
    assert json.loads(admin.local.read_bytes())["unrelated"] == local["unrelated"]
    runtime = RoutingRuntime(RoutingPolicy.parse(routing))
    mcp, selected, other = {}, {}, {"SYNTHETIC_POOL_KEY": "old"}
    runtime.apply_mcp(mcp)
    runtime.apply_agent(selected, "codex-examplepool")
    runtime.apply_agent(other, "codex-default")
    assert not mcp and not other and selected == {"SYNTHETIC_POOL_KEY": "SYNTHETIC_SECRET_VALUE"}


@pytest.mark.parametrize("version", [1, 2, 3])
def test_edit_migrates_versions_and_preserves_advanced_fields(admin, version):
    path, _, _ = docs(admin)
    existing = row("codex-existing")
    existing.update(codex_home=str(admin.root / "native"), windows_home_preflight="require-existing")
    payload = {"version": version, "profiles": [existing, row("untouched", "OTHER_KEY")]}
    if version == 1:
        for p in payload["profiles"]:
            p["credential_env"] = p.pop("auth")["credential_env"]
    else:
        payload["inherit_defaults"] = False
    atomic_json(path, json.dumps(payload).encode())
    state = admin.status()
    updated = deepcopy(next(p["profile"] for p in state["profiles"] if p["profile"]["name"] == "codex-existing"))
    updated["provider_profile"] = "new-native"
    change(admin, "edit", name="codex-existing", profile=updated)
    saved = json.loads(path.read_bytes())
    assert saved["version"] == 3
    assert saved["inherit_defaults"] is (version == 1)
    assert saved["profiles"][0]["codex_home"] == existing["codex_home"]
    assert saved["profiles"][0]["windows_home_preflight"] == "require-existing"
    assert load_agent_profile_definitions(path).profiles[1]["name"] == "untouched"


def test_toggle_delete_and_shared_route_keep_other_targets_and_disabled_rule(admin):
    for name in ("first", "second"):
        change(admin, "add", name=name, profile=row(name),
               route={"sources": ["process"], "mcp": True, "agent": True})
    change(admin, "toggle", name="first")
    _, doc, routing = docs(admin)
    assert doc["profiles"][0]["enabled"] is False
    assert routing["rules"][0]["targets"] == {"mcp": True, "agent_profiles": ["first", "second"]}
    change(admin, "delete", name="first")
    assert docs(admin)[2]["rules"][0]["targets"]["agent_profiles"] == ["second"]
    change(admin, "edit", name="second", profile=row("second"),
           route={"sources": ["process"], "mcp": False, "agent": True})
    change(admin, "delete", name="second")
    assert docs(admin)[2]["rules"][0]["targets"] == {"mcp": False, "agent_profiles": []}


def test_changing_key_removes_only_own_old_key_membership(admin):
    for name in ("first", "second"):
        change(admin, "add", name=name, profile=row(name), route={"sources": ["process"], "mcp": False, "agent": True})
    change(admin, "edit", name="first", profile=row("first", "NEW_KEY"),
           route={"sources": ["process"], "mcp": False, "agent": True})
    rules = {r["name"]: r for r in docs(admin)[2]["rules"]}
    assert rules["SYNTHETIC_POOL_KEY"]["targets"]["agent_profiles"] == ["second"]
    assert rules["NEW_KEY"]["targets"]["agent_profiles"] == ["first"]


@pytest.mark.parametrize("auth", [None, {"mode": "existing-login"}])
def test_removing_an_extra_variable_revokes_only_this_profile(admin, auth):
    both = {"sources": ["process"], "mcp": True, "agent": True,
            "names": ["SYNTHETIC_POOL_KEY", "EXTRA_KEY"]}
    for name in ("first", "second"):
        change(admin, "add", name=name, profile=row(name), route=both,
               variables=["SYNTHETIC_POOL_KEY", "EXTRA_KEY"])
    edited = row("first")
    if auth:
        edited["auth"] = auth
    change(admin, "edit", name="first", profile=edited,
           variables=[] if auth else ["SYNTHETIC_POOL_KEY"])
    rules = {r["name"]: r for r in docs(admin)[2]["rules"]}
    assert rules["EXTRA_KEY"]["targets"] == {"mcp": True, "agent_profiles": ["second"]}
    expected = ["second"] if auth else ["first", "second"]
    assert rules["SYNTHETIC_POOL_KEY"]["targets"]["agent_profiles"] == expected


def test_builtin_toggle_delete_never_restores_implicit_enabled_default(admin):
    change(admin, "toggle", name="codex-default")
    change(admin, "delete", name="codex-default")
    state = next(p for p in admin.status()["profiles"] if p["profile"]["name"] == "codex-default")
    assert state["profile"]["enabled"] is False
    change(admin, "toggle", name="codex-default")
    assert docs(admin)[1]["profiles"][0]["enabled"] is True


@pytest.mark.parametrize("bad", [
    {"provider": "unknown"}, {"name": "rename"}, {"executable": "evil"},
    {"auth": {"mode": "env", "credential_env": "CONTROL_PLANE_API_KEY"}},
    {"enabled": "yes"}, {"provider_profile": "bad\nvalue"},
])
def test_bad_input_never_writes_config(admin, bad):
    before = admin.local.read_bytes()
    candidate = {**row(), **bad}
    with pytest.raises((ValueError, PermissionError)):
        change(admin, "add", name="codex-examplepool", profile=candidate)
    assert admin.local.read_bytes() == before and not docs(admin)[0].exists()


def test_stale_form_revision_does_not_overwrite_new_config(admin):
    revision = admin.status()["revision"]
    local = json.loads(admin.local.read_bytes())
    local["concurrent"] = True
    atomic_json(admin.local, json.dumps(local).encode())
    before = admin.local.read_bytes()
    with pytest.raises(ProfileAdminError, match="刷新"):
        admin.change("add", name="codex-examplepool", profile=row(), expected_revision=revision)
    assert admin.local.read_bytes() == before


def test_snapshot_refuses_revision_from_different_file_contents(admin,monkeypatch):
    original=module._document
    def external_edit(path):
        document=original(path)
        local=json.loads(admin.local.read_bytes())
        local['concurrent']=True
        atomic_json(admin.local,json.dumps(local).encode())
        return document
    monkeypatch.setattr(module,'_document',external_edit)
    with pytest.raises(ProfileAdminError,match='刷新'):
        admin.status()


def test_second_write_failure_rolls_back_both_files(admin, monkeypatch):
    path, _, _ = docs(admin)
    before = admin.local.read_bytes()
    original = module._atomic_write_bytes
    failed = False
    def fail_once(target, data):
        nonlocal failed
        if target == path and not failed:
            failed = True
            raise OSError("SYNTHETIC_FAILURE_SECRET")
        original(target, data)
    monkeypatch.setattr(module, "_atomic_write_bytes", fail_once)
    with pytest.raises(OSError):
        change(admin, "add", name="codex-examplepool", profile=row())
    assert admin.local.read_bytes() == before and not path.exists() and not admin.pending.exists()
    assert json.loads(next(admin.history.glob("*.receipt.json")).read_bytes())["state"] == "rolled_back"


def test_interrupted_save_blocks_startup_and_admin_until_explicit_recovery(admin, monkeypatch):
    before = admin.local.read_bytes()
    original = admin._recover_locked
    monkeypatch.setattr(admin, "_recover_locked", lambda: None)
    original_write = module._atomic_write_bytes
    count = 0
    def interrupt(target, data):
        nonlocal count
        count += 1
        if count == 2:
            raise KeyboardInterrupt
        original_write(target, data)
    monkeypatch.setattr(module, "_atomic_write_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        change(admin, "add", name="codex-examplepool", profile=row())
    assert admin.pending.exists()
    with pytest.raises(ValueError, match="unfinished"):
        launcher_config(admin.root, admin.local)
    with pytest.raises(ProfileAdminError, match="恢复"):
        admin.status()
    monkeypatch.setattr(module, "_atomic_write_bytes", original_write)
    monkeypatch.setattr(admin, "_recover_locked", original)
    admin.recover()
    assert admin.local.read_bytes() == before and not docs(admin)[0].exists()


def test_route_admin_rejects_unregistered_target_without_saving(admin):
    before = admin.local.read_bytes()
    with pytest.raises(ValueError, match="Register"):
        edit_routing(admin.root, admin.local, "route-set", name="SYNTHETIC_POOL_KEY",
                     sources=["process"], agent_profiles=["missing"])
    assert admin.local.read_bytes() == before


def test_recovery_preserves_external_changes_and_keeps_pending_record(admin, monkeypatch):
    original_write=module._atomic_write_bytes
    path,_,_=docs(admin)
    original_recover=admin._recover_locked
    monkeypatch.setattr(admin,'_recover_locked',lambda:None)
    def fail_profile(target,data):
        if target==path: raise OSError('interrupted')
        original_write(target,data)
    monkeypatch.setattr(module,'_atomic_write_bytes',fail_profile)
    with pytest.raises(OSError):
        change(admin,'add',name='codex-examplepool',profile=row())
    external=b'{"external_edit":true}'
    atomic_json(admin.local,external)
    monkeypatch.setattr(admin,'_recover_locked',original_recover)
    monkeypatch.setattr(module,'_atomic_write_bytes',original_write)
    with pytest.raises(ProfileAdminError,match='冲突'):
        admin.recover()
    assert admin.local.read_bytes()==external and admin.pending.exists() and not path.exists()


@pytest.mark.parametrize('provider', ['claude-code','pi'])
def test_other_providers_share_profile_management(admin,provider):
    candidate={'name':'other-provider','provider':provider,'auth':{'mode':'env','credential_env':'OTHER_KEY'}}
    if provider=='pi': candidate['pi']={'provider':'qwen','model':'qwen-3'}
    else: candidate.update(provider_profile='local-default',claude_command_mode='trusted-shell')
    change(admin,'add',name='other-provider',profile=candidate,
           route={'sources':['process'],'mcp':False,'agent':True})
    assert docs(admin)[1]['profiles'][0]['provider']==provider
    change(admin,'toggle',name='other-provider')
    assert docs(admin)[1]['profiles'][0]['enabled'] is False


def test_cli_errors_do_not_print_raw_payload(admin):
    atomic_json(admin.local, b'RAW_SYNTHETIC_SECRET malformed')
    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "tiancheng_mcp.agent_profile_admin",
        "--project-root", str(admin.root), "--local", str(admin.local), "status"],
        capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 1 and "RAW_SYNTHETIC_SECRET" not in result.stdout + result.stderr


def test_native_defaults_multiple_variables_and_manual_override(admin):
    home = admin.local.parent / 'native-home'
    home.mkdir()
    (home/'config.toml').write_text('model_provider="other"\n[model_providers.pool]\nenv_key="SYNTHETIC_POOL_KEY"\n')
    (home/'examplepool.config.toml').write_text('model_provider="pool"\n')
    prompts=[]
    inputs=iter(['codex-examplepool','codex',str(home),'examplepool','none','env','',
                 'configure','process','no','yes','保存'])
    def ask(prompt):
        prompts.append(prompt)
        return next(inputs)
    interactive(admin,'add',input_fn=ask,output=lambda _:None)
    assert any('[SYNTHETIC_POOL_KEY]' in p for p in prompts)
    assert docs(admin)[1]['profiles'][0]['auth']['credential_env']=='SYNTHETIC_POOL_KEY'
    inputs=iter(['codex-examplepool','codex','','','','env','OVERRIDE_KEY,SYNTHETIC_POOL_KEY,EXTRA_KEY',
                 'configure','process','no','yes','保存'])
    interactive(admin,'edit',input_fn=lambda _:next(inputs),output=lambda _:None)
    _, document, routing=docs(admin)
    assert document['profiles'][0]['auth']['credential_env']=='OVERRIDE_KEY'
    assert {r['name'] for r in routing['rules']}=={'OVERRIDE_KEY','SYNTHETIC_POOL_KEY','EXTRA_KEY'}
    assert all(r['targets']=={'mcp':False,'agent_profiles':['codex-examplepool']} for r in routing['rules'])


def test_shared_form_registers_examplepool_without_editing_json_and_cancel_is_read_only(admin, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: admin.root / "home")
    outputs = []
    inputs = ["codex-examplepool", "codex", "", "examplepool", "none", "env", "SYNTHETIC_POOL_KEY",
              "configure", "process", "no", "yes", "取消"]
    original = admin.local.read_bytes()
    interactive(admin, "add", input_fn=lambda _: inputs.pop(0), output=outputs.append)
    assert admin.local.read_bytes() == original and not admin.history.exists()
    inputs = ["codex-examplepool", "codex", "", "examplepool", "none", "env", "SYNTHETIC_POOL_KEY",
              "configure", "process", "no", "yes", "保存"]
    interactive(admin, "add", input_fn=lambda _: inputs.pop(0), output=outputs.append)
    path, document, routing = docs(admin)
    assert document["profiles"][0]["provider_profile"] == "examplepool"
    assert routing["rules"][0]["targets"] == {"mcp": False, "agent_profiles": ["codex-examplepool"]}
    assert "DO_NOT_ECHO_SYNTHETIC" not in "\n".join(outputs)
    assert path.exists()
