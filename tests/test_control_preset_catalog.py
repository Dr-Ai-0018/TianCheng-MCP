"""GET /api/v1/presets: the built-in catalogue, bound to the real tool registration and command policy."""
from __future__ import annotations

import asyncio
import builtins
import json
from pathlib import Path
import subprocess

import pytest

from tiancheng_mcp.command_policy import CommandPolicy
from tiancheng_mcp.control_api import contract, preset_catalog, schemas
from tiancheng_mcp.server import create_server
from tiancheng_mcp.service import TianChengService
from test_control_api_readonly import Clock, _call, _envelope, _model, _session, install, plane  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "web_api_v1" / "presets"
PARTS = ("capability_catalog", "presets", "overrides")
SHELLS = {"pwsh", "powershell", "cmd", "bash", "sh"}
# The tools a capability cell stands for; an "off" cell in safe means none of them is registered.
TOOLS = {
    "git_local": {"git_status", "git_diff", "git_add", "git_commit", "git_log"},
    "git_remote": {"git_fetch", "git_pull", "git_push", "git_clone", "git_remote_add"},
    "commands": {"run_command", "start_process"},
    "agent": {"agent_run", "agent_session"},
    "external_dirs": {"external_access_request", "external_read_text", "external_write_text"},
}


def _presets() -> dict[str, dict]:
    return {p["preset_id"]: p for p in preset_catalog.catalog()["presets"]}


def _tools(tmp_path: Path, allow_exec: bool, grants: bool) -> set[str]:
    workspace = tmp_path / f"workspace-{allow_exec}-{grants}"
    workspace.mkdir(exist_ok=True)
    server = create_server(TianChengService(workspace, None, allow_exec=allow_exec, allow_external_grants=grants))
    return {tool.name for tool in asyncio.run(server.list_tools())}


# ------------------------------------------------------------- binding

def test_off_cells_are_tools_that_are_not_registered(tmp_path: Path) -> None:
    # Each preset is served with its own switches, so external grants are exercised too.
    for preset_id, preset in _presets().items():
        exec_on, grants, _ = contract.PRESET_BACKENDS[preset_id]
        registered = _tools(tmp_path, exec_on, grants)
        for capability, names in TOOLS.items():
            level = preset["capabilities"][capability]["level"]
            assert (names <= registered) if level != "off" else not (names & registered), (preset_id, capability)
        external = preset["capabilities"]["external_dirs"]
        # "可含执行": an exec grant serves external_run_command, with or without workspace exec.
        assert ("external_run_command" in registered) == ("可含执行" in (external["detail"] or "")), preset_id
        assert TOOLS["git_local"] <= registered and "agent_catalog" in registered


# argv the catalogue's wording promises each command preset accepts; checked by the real policy, never run.
ANY_ARGS = {
    "codex": ["exec", "--sandbox", "danger-full-access", "synthetic"],   # agent cell: outside the templates
    "python": ["-c", "import subprocess"],                               # host_shell off: can still start one
    "node": ["-e", "require('child_process')"],
    "git": ["log", "--oneline", "-3"],                                    # commands: no argument templates
}
SHELL_ARGS = {"pwsh": ["-NoProfile", "-Command", "Get-Date"], "cmd": ["/c", "echo"], "bash": ["-c", "true"]}


def _policy(tmp_path: Path, command_preset: str) -> CommandPolicy:
    local = tmp_path / f"command-policy-{command_preset}.json"
    local.write_text(json.dumps({"schema_version": 1, "preset": command_preset}), encoding="utf-8")
    return CommandPolicy.load(local, defaults=REPO / "config" / "command-policy.defaults.json")


def _assert_unrestricted_rule(policy: CommandPolicy, name: str, where: str) -> None:
    # A sample argv cannot prove "any": an exact template that happens to hold it would pass.
    rule = policy.rules.get(name)
    assert rule is not None and not policy.is_disabled(name), (where, name)
    assert rule.builtin == name and rule.argv == () and rule.exact is None, (where, name, rule)


def test_command_wording_holds_under_the_real_command_policy(tmp_path: Path) -> None:
    for preset_id, preset in _presets().items():
        command_preset, cells = preset["backend"]["command_preset"], preset["capabilities"]
        if command_preset is None:
            continue
        policy = _policy(tmp_path, command_preset)
        # "不限定参数模板" covers the whole list: every rule is the program itself with any arguments.
        for name in policy.rules:
            _assert_unrestricted_rule(policy, name, preset_id)
        for name, argv in ANY_ARGS.items():
            _assert_unrestricted_rule(policy, name, preset_id)
            policy.check(name, argv)   # raises if removed, disabled or narrowed to a template
        assert "codex" in cells["agent"]["detail"] and "不受模板限制" in cells["agent"]["detail"], preset_id
        for name, argv in SHELL_ARGS.items():
            if cells["host_shell"]["level"] == "off":
                with pytest.raises(PermissionError, match="COMMAND_NOT_ALLOWED"):
                    policy.check(name, argv)
            else:
                _assert_unrestricted_rule(policy, name, preset_id)
                policy.check(name, argv)


def test_shell_override_names_the_exec_prerequisite() -> None:
    # SAFE plus elevated still refuses every command: the override needs exec opened first.
    override = {o["override_id"]: o for o in preset_catalog.catalog()["overrides"]}["host_shell"]
    assert "需先开放命令执行" in override["description"]


def test_host_shell_follows_the_command_policy_defaults() -> None:
    policy = json.loads((REPO / "config" / "command-policy.defaults.json").read_text(encoding="utf-8"))["presets"]
    for preset_id, preset in _presets().items():
        command_preset = preset["backend"]["command_preset"]
        cells = preset["capabilities"]
        if command_preset is None:
            assert cells["commands"]["level"] == cells["host_shell"]["level"] == "off"
            continue
        shells = SHELLS & set(policy[command_preset])
        assert cells["host_shell"]["level"] == ("high_risk" if shells else "off"), preset_id
        # Names are listed, argument templates are not; the service still blocks credential reads.
        assert cells["commands"]["detail"] == f"{command_preset} 名单，不限定参数模板"
        if not shells:
            # Off means not listed: python/node take any arguments and can still start a shell.
            assert {"python", "node"} <= set(policy[command_preset])
            assert cells["host_shell"]["detail"] == "未直接列入名单；已开放命令仍可启动 Shell"


def test_command_levels_follow_exec_and_never_claim_isolation() -> None:
    for preset_id, preset in _presets().items():
        exec_on = contract.PRESET_BACKENDS[preset_id][0]
        cells = preset["capabilities"]
        # A listed program runs with any arguments: open commands are limited, never plainly allowed.
        assert cells["commands"]["level"] == ("limited" if exec_on else "off"), preset_id
        # Nothing isolates a started command's network: off only without commands, else not enforceable.
        assert cells["command_network"]["level"] == ("not_enforceable" if exec_on else "off"), preset_id
        external = cells["external_dirs"]
        if exec_on and external["level"] == "off":
            assert external["detail"] == "无外部授权；已开放命令仍可访问", preset_id


def test_backends_match_the_preset_switches() -> None:
    backends = {pid: (p["backend"]["profile"] == "DEV", p["backend"]["grants"], p["backend"]["command_preset"])
                for pid, p in _presets().items()}
    assert backends == contract.PRESET_BACKENDS


def test_catalogue_claims_no_confirmation_the_backend_lacks() -> None:
    text = json.dumps(preset_catalog.catalog(), ensure_ascii=False)
    assert "需单独确认" not in text and "参数不限" not in text and "本机添加" not in text
    assert _presets()["expert"]["capabilities"]["host_shell"]["detail"] == "以 MCP 服务运行账户执行，无额外 Shell 确认"


# ------------------------------------------------------------ contract

@pytest.mark.parametrize("name", ["running", "stopped", "unobserved"])
def test_catalogue_is_the_fixture_catalogue(name: str) -> None:
    fixture = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["data"]
    catalog = preset_catalog.catalog()
    assert {k: catalog[k] for k in PARTS} == {k: fixture[k] for k in PARTS}


def test_every_preset_covers_every_capability_and_copies_are_fresh() -> None:
    catalog = preset_catalog.catalog()
    ids = {c["capability_id"] for c in catalog["capability_catalog"]}
    assert all(set(p["capabilities"]) == ids for p in catalog["presets"])
    catalog["presets"][0]["label"] = "changed"
    assert preset_catalog.catalog()["presets"][0]["label"] != "changed"


@pytest.mark.parametrize("platform, reason", [("windows", "profile_not_inspectable"),
                                              ("linux", "runtime_switches_not_located")])
def test_state_is_unknown_and_matches_the_dashboard(install, platform: str, reason: str, monkeypatch) -> None:
    model = _model(install, Clock(), platform=platform)
    snapshot = model.snapshot()

    def refuse(*args, **kwargs):
        raise AssertionError("the preset catalogue must not start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    data = model.presets(snapshot)
    assert schemas.validate("PresetCatalog", data) == []
    assert data["state"] == {"active_preset_id": None, "next_start_preset_id": None,
                             "value_state": "runtime_unknown", "reason_code": reason}
    assert data["config_revision"] == snapshot.config_revision


def test_full_request_only_digests_the_command_policy(plane, install, monkeypatch) -> None:
    """The shared config revision hashes the policy bytes; nothing parses it or starts a process."""

    def refuse(*args, **kwargs):
        raise AssertionError("GET /api/v1/presets must not parse the command policy or start a process")

    policy = install["root"] / "config" / "command-policy.local.json"
    opens: list[str] = []
    real_open = Path.open

    def guarded_open(self, mode="r", *args, **kwargs):
        # The digest path opens the file once as raw bytes; any text read or read_bytes() is a parse.
        if Path(self).resolve() == policy.resolve():
            opens.append(mode)
            if mode != "rb" or len(opens) > 1:
                raise AssertionError(f"the command policy may only be read once as raw bytes, got {opens}")
        return real_open(self, mode, *args, **kwargs)

    def guarded_bytes(self):
        if Path(self).resolve() == policy.resolve():
            raise AssertionError("the command policy must not be read outside the digest")
        return real_bytes(self)

    def guarded_builtin_open(file, *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).resolve() == policy.resolve():
            raise AssertionError("the command policy must not be opened outside the digest")
        return real_builtin_open(file, *args, **kwargs)

    real_bytes = Path.read_bytes
    real_builtin_open = builtins.open
    cookie = _session(plane)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(CommandPolicy, "load", refuse)
    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(Path, "read_bytes", guarded_bytes)
    monkeypatch.setattr(builtins, "open", guarded_builtin_open)
    # Valid JSON, the same with extra whitespace, then bytes that are neither JSON nor UTF-8.
    documents = [json.dumps({"schema_version": 1, "preset": p}).encode() for p in ("balanced", "elevated")]
    documents += [documents[1] + b"\n", b"\xff\xfe{not json"]
    responses = []
    for document in documents:
        with real_open(policy, "wb") as handle:
            handle.write(document)
        opens.clear()
        status, _, raw = _call(plane, "GET", "/api/v1/presets", cookie)
        assert status == 200 and opens == ["rb"], (document, opens)
        responses.append(_envelope(raw, "PresetCatalog")["data"])
    revisions = [r["config_revision"] for r in responses]
    assert None not in revisions and len(set(revisions)) == len(documents)
    rest = [{k: v for k, v in r.items() if k != "config_revision"} for r in responses]
    assert all(r == rest[0] for r in rest)


def test_presets_is_a_live_contract_response(plane, install) -> None:
    assert _call(plane, "GET", "/api/v1/presets")[0] == 401
    cookie = _session(plane)
    status, _, raw = _call(plane, "GET", "/api/v1/presets", cookie)
    assert status == 200
    doc = _envelope(raw, "PresetCatalog")
    boot = _envelope(_call(plane, "GET", "/api/v1/bootstrap", cookie)[2])
    dash = _envelope(_call(plane, "GET", "/api/v1/dashboard", cookie)[2])
    assert doc["data_source"] == "live" and doc["warnings"] == boot["warnings"]
    assert doc["data"]["state"] == dash["data"]["presets"]
    assert doc["data"]["config_revision"] == boot["data"]["config_revision"]
    assert boot["data"]["capabilities"]["presets"] == {"catalog": True, "prepare": False, "commit": False,
                                                        "reason": "read_only_phase"}
    assert all(o["commit"]["reason"] == "privilege_expansion_blocked" for o in doc["data"]["overrides"])
