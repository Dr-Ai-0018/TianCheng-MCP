"""Local Agent profile management. Never exposed as an MCP configuration tool."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import re
import uuid

from . import providers
from .agents import AgentProfileRegistry, parse_agent_profile_definitions
from .command_policy import trusted_path
from .environment_admin import read_local, MAX_CONFIG_BYTES, _CONFIG_LOCK_TIMEOUT
from .environment_routing import RoutingPolicy, RoutingRuntime
from .execution_environment import normalize_name, validate_names
from .execution_paths import FileLock, atomic_json, checked_path, private_directory
from .policy import _atomic_write_bytes
from .runtime_config import launcher_config

PENDING = "agent-profile.pending.json"


@contextmanager
def _locked(history):
    private_directory(history)
    lock = FileLock(history / "config.lock").acquire(_CONFIG_LOCK_TIMEOUT)
    try:
        yield
    finally:
        lock.release()


class ProfileAdminError(ValueError):
    """Messages contain fixed guidance, never raw input or credential values."""


def _bytes(path):
    checked_path(path)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_CONFIG_BYTES:
        raise ProfileAdminError("配置文件类型或大小不符合要求。")
    return path.read_bytes()


def _encode(document):
    data = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(data) > MAX_CONFIG_BYTES:
        raise ProfileAdminError("配置文件超出大小限制。")
    return data


def _revision(*values):
    return hashlib.sha256(b"".join(b"absent\0" if v is None else
        str(len(v)).encode() + b":" + v for v in values)).hexdigest()


def _row(definition):
    """Write a parsed definition back as a current-version file entry."""
    rules = providers.profile_rules(definition["provider"])
    row = {k: definition[k] for k in ("name", "provider", "enabled")}
    if rules.native_profile(3) != "forbidden":
        row["provider_profile"] = definition["provider_profile"]
    row["auth"] = {"mode": definition["auth_mode"]}
    if definition["credential_env"] is not None:
        row["auth"]["credential_env"] = definition["credential_env"]
    row.update(rules.row(definition))
    if definition["windows_home_preflight"] != "none":
        row["windows_home_preflight"] = definition["windows_home_preflight"]
    return row


def _document(path):
    raw = read_local(path)
    if not raw and not path.exists():
        raw = {"version": 3, "inherit_defaults": True, "profiles": []}
    definitions = parse_agent_profile_definitions(raw)
    # Registry checks provider names and built-in provider ownership without launching CLIs.
    AgentProfileRegistry({}, profile_definitions=definitions.profiles,
                         inherit_default_profiles=definitions.inherit_defaults)
    return {"version": 3, "inherit_defaults": definitions.inherit_defaults,
            "profiles": [_row(p) for p in definitions.profiles]}


def builtin_rows():
    return {p.name: {"name": p.name, "provider": p.provider,
                    "provider_profile": p.provider_profile, "enabled": True,
                    "auth": {"mode": "existing-login"}}
            for adapter in providers.builtin_adapters() for p in adapter.profiles()}


def declared_names(document):
    names = {p["name"] for p in document["profiles"]}
    if document["inherit_defaults"]:
        names.update(builtin_rows())
    return names


class ProfileAdmin:
    def __init__(self, project_root: Path, local: Path, *, profiles: Path | None = None,
                 env_file: Path | None = None, workspace: Path | None = None):
        self.root = project_root.absolute()
        self.local = trusted_path(local.absolute(), workspace, "Launcher config")
        self.history = self.local.parent / ".runtime-config-history"
        self.pending = self.history / PENDING
        self._profiles = profiles
        self._env_file = env_file
        self.workspace = workspace

    def _state(self, *, snapshot=None):
        if self.pending.exists():
            raise ProfileAdminError("上次联合保存未结束；请先选择恢复未完成保存。")
        local_before = _bytes(self.local)
        config = launcher_config(self.root, self.local)
        workspace = self.workspace or (Path(config["workspace"]) if config.get("workspace") else None)
        trusted_path(self.local, workspace, "Launcher config")
        profiles = trusted_path(self._profiles or Path(str(config.get("agentProfilesPath") or
            self.root / "config/agent-profiles.json")), workspace, "Agent profiles")
        if profiles == self.local or profiles.parent == self.history or self.history in profiles.parents:
            raise ProfileAdminError("Profile 文件不能与启动配置或事务目录重叠。")
        profiles_before = _bytes(profiles)
        document = _document(profiles)
        routing = RoutingPolicy.parse(config.get("environmentRouting")).document()
        env_file = self._env_file or (Path(config["envFile"]) if config.get("envFile") else None)
        if env_file is not None:
            env_file = trusted_path(env_file, workspace, "Agent environment file")
            if env_file in {self.local, profiles}:
                raise ProfileAdminError("环境文件不能与 profile 或启动配置重叠。")
        if [local_before, profiles_before] != [_bytes(self.local), _bytes(profiles)]:
            raise ProfileAdminError("读取期间配置已变化；请刷新后重新编辑。")
        if snapshot is not None:
            snapshot.extend((local_before, profiles_before))
        return config, profiles, document, routing, env_file

    def status(self):
        snapshot = []
        _, profiles, document, routing, env_file = self._state(snapshot=snapshot)
        rows = builtin_rows() if document["inherit_defaults"] else {}
        local_names = {p["name"] for p in document["profiles"]}
        rows.update({p["name"]: p for p in document["profiles"]})
        result = []
        for name, row in sorted(rows.items()):
            key = row["auth"].get("credential_env")
            route = next((r for r in routing["rules"] if key and
                          normalize_name(r["name"]) == normalize_name(key)), None)
            availability, source, delivery = "not_required", None, "existing-login"
            if key and route is not None and name not in route["targets"]["agent_profiles"]:
                availability, delivery = "not_checked", "blocked"
            elif key:
                try:
                    policy = RoutingPolicy.parse({"credential_sources": routing["credential_sources"],
                                                   "rules": [route] if route else []})
                    runtime = RoutingRuntime(policy, env_file)
                    value, source = runtime.resolve(key, tuple(route["sources"] if route else
                                                              routing["credential_sources"]))
                    availability = "available" if value else "missing_or_empty"
                    delivery = "selected" if route is None or name in route["targets"]["agent_profiles"] else "blocked"
                except (OSError, ValueError):
                    availability, delivery = "unavailable", "unknown"
            command = providers.command_name(row["provider"])
            result.append({"profile": row, "origin": "local" if name in local_names else "builtin",
                           "cli_on_path": bool(shutil.which(command)),
                           "credential_status": availability, "credential_source": source,
                           "credential_delivery": delivery, "route": route})
        if snapshot != [_bytes(self.local), _bytes(profiles)]:
            raise ProfileAdminError("检查期间配置已变化；请刷新后重新编辑。")
        return {"configuration_role": "next_start", "runtime_mode": "unknown", "profiles": result,
                "revision": _revision(*snapshot),
                "unregistered_agent_profiles": sorted({p for r in routing["rules"]
                    for p in r["targets"]["agent_profiles"]} - declared_names(document))}

    def change(self, action, *, name=None, profile=None, route=None, variables=None, expected_revision=None):
        with _locked(self.history):
            before = []
            _, path, document, routing, _ = self._state(snapshot=before)
            if expected_revision is None or expected_revision != _revision(*before):
                raise ProfileAdminError("配置已变化；请刷新后重新编辑。")
            launcher = read_local(self.local)
            rows = document["profiles"]
            index = next((i for i, p in enumerate(rows) if p["name"] == name), None)
            effective = next((p for p in rows if p["name"] == name),
                             builtin_rows().get(name) if document["inherit_defaults"] else None)
            if action in {"add", "edit"}:
                if not isinstance(profile, dict) or profile.get("name") != name:
                    raise ProfileAdminError("编辑不能改名；请新增后再删除旧 profile。")
                if action == "add" and effective is not None:
                    raise ProfileAdminError("同名 profile 已存在；请使用编辑。")
                if action == "edit" and effective is None:
                    raise ProfileAdminError("Profile 不存在；请刷新列表。")
                if action == "edit" and profile.get("provider") != effective["provider"]:
                    raise ProfileAdminError("更换 provider 请新增另一 profile。")
                if index is None:
                    rows.append(deepcopy(profile))
                else:
                    rows[index] = deepcopy(profile)
                if route is not None:
                    # Modify only this profile's membership; preserve other profiles and MCP choice
                    # unless the form explicitly changes MCP. Source/MCP changes affect all users.
                    key = profile.get("auth", {}).get("credential_env")
                    if (not key or set(route) not in ({"sources", "mcp", "agent"}, {"sources", "mcp", "agent", "names"})
                            or type(route["agent"]) is not bool):
                        raise ProfileAdminError("变量路由需要凭据变量名及明确的目标选择。")
                    keys = validate_names(route.get("names", [key]))
                    if normalize_name(key) not in {normalize_name(k) for k in keys}:
                        raise ProfileAdminError("变量列表必须包含主 Key 变量。")
                    for variable in keys:
                        old = next((r for r in routing["rules"] if normalize_name(r["name"]) == normalize_name(variable)), None)
                        targets = [p for p in old["targets"]["agent_profiles"] if p != name] if old else []
                        if route["agent"]:
                            targets.append(name)
                        routing["rules"] = [r for r in routing["rules"] if r is not old]
                        routing["rules"].append({"name": variable, "sources": route["sources"],
                            "targets": {"mcp": route["mcp"], "agent_profiles": targets}})
                old_key = effective.get("auth", {}).get("credential_env") if effective else None
                new_key = profile.get("auth", {}).get("credential_env")
                retained = {normalize_name(k) for k in validate_names(variables or [])}
                if new_key:
                    retained.add(normalize_name(new_key))
                # An env profile's variable list is its key plus every rule
                # targeting it (what the form shows); drop the ones removed.
                previous = {normalize_name(old_key)} if old_key else set()
                if old_key and variables is not None:
                    previous |= {normalize_name(r["name"]) for r in routing["rules"]
                                 if name in r["targets"]["agent_profiles"]}
                for r in routing["rules"]:
                    if normalize_name(r["name"]) in previous - retained:
                        r["targets"]["agent_profiles"] = [p for p in r["targets"]["agent_profiles"] if p != name]
            elif action in {"toggle", "delete"}:
                if effective is None:
                    raise ProfileAdminError("Profile 不存在；请刷新列表。")
                if action == "toggle":
                    updated = deepcopy(effective)
                    updated["enabled"] = not effective.get("enabled", True)
                    if index is None:
                        rows.append(updated)
                    else:
                        rows[index] = updated
                else:
                    if name in builtin_rows() and document["inherit_defaults"]:
                        # Deleting an overlay must not silently resurrect a built-in Agent.
                        updated = deepcopy(effective)
                        updated["enabled"] = False
                        if index is None:
                            rows.append(updated)
                        else:
                            rows[index] = updated
                    elif index is not None:
                        rows.pop(index)
                    for r in routing["rules"]:
                        r["targets"]["agent_profiles"] = [p for p in r["targets"]["agent_profiles"] if p != name]
            else:
                raise ProfileAdminError("未知 profile 操作。")
            definitions = parse_agent_profile_definitions(document)
            AgentProfileRegistry({}, profile_definitions=definitions.profiles,
                                 inherit_default_profiles=definitions.inherit_defaults)
            for p in definitions.profiles:
                if p["credential_env"]:
                    validate_names([p["credential_env"]])
            policy = RoutingPolicy.parse(routing)
            # Existing dangling references remain diagnosable, but no edit may add new ones.
            old_unknown = {p for r in RoutingPolicy.parse(launcher_config(self.root, self.local).get(
                "environmentRouting")).rules for p in r.agent_profiles} - declared_names(_document(path))
            unknown = {p for r in policy.rules for p in r.agent_profiles} - declared_names(document)
            if unknown - old_unknown:
                raise ProfileAdminError("路由目标尚未注册。请先新增 Agent profile。")
            launcher["environmentRouting"] = policy.document()
            self._commit([self.local, path], before, [_encode(launcher), _encode(document)])
        return {"saved": True, "configuration_role": "next_start", "restart_required": True}

    def _commit(self, paths, before, after):
        receipt_id = uuid.uuid4().hex
        records = []
        for i, (path, previous, candidate) in enumerate(zip(paths, before, after)):
            if not path.parent.exists():
                private_directory(path.parent)
            backup = f"{receipt_id}.{i}.before.json"
            if previous is not None:
                atomic_json(self.history / backup, previous)
            records.append({"path": str(path), "backup": backup, "existed": previous is not None,
                            "before": _revision(previous), "after": _revision(candidate)})
        journal = {"records": records, "id": receipt_id}
        atomic_json(self.pending, _encode(journal))
        try:
            for path, previous, candidate in zip(paths, before, after):
                if _bytes(path) != previous:
                    raise ProfileAdminError("保存前检测到并发修改；未覆盖外部变更。")
                _atomic_write_bytes(path, candidate)
            atomic_json(self.history / f"{receipt_id}.receipt.json", _encode({"state": "committed",
                "records": records}))
            self.pending.unlink()
        except BaseException:
            self._recover_locked()
            raise

    def _recover_locked(self):
        if not self.pending.exists():
            return
        journal = read_local(self.pending)
        records = journal["records"]
        if (not re.fullmatch(r"[0-9a-f]{32}", journal.get("id", "")) or len(records) != 2
                or Path(records[0]["path"]) != self.local):
            raise ProfileAdminError("未完成保存记录格式不正确；未覆盖配置。")
        # Preflight every path before restoring any; never overwrite an external edit.
        restore = []
        for record in records:
            path = trusted_path(Path(record["path"]), self.workspace, "Profile transaction")
            if _revision(_bytes(path)) not in {record["before"], record["after"]}:
                raise ProfileAdminError("未完成保存与外部修改冲突；保留备份，需人工核对。")
            backup = checked_path(self.history / record["backup"], self.history)
            previous = _bytes(backup) if record["existed"] else None
            if _revision(previous) != record["before"]:
                raise ProfileAdminError("恢复备份校验失败；未覆盖配置。")
            restore.append((path, previous))
        for path, previous in restore:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write_bytes(path, previous)
        atomic_json(self.history / f"{journal['id']}.receipt.json", _encode({"state": "rolled_back"}))
        self.pending.unlink()

    def recover(self):
        with _locked(self.history):
            self._recover_locked()
        return {"recovered": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--local", type=Path, required=True)
    parser.add_argument("--profiles", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("action", choices=("status", "list", "add", "edit", "toggle", "delete", "recover"))
    args = parser.parse_args()
    try:
        admin = ProfileAdmin(args.project_root, args.local, profiles=args.profiles, env_file=args.env_file)
        if args.action == "status":
            print(json.dumps(admin.status(), ensure_ascii=True))
        else:
            from .agent_profile_form import interactive
            interactive(admin, args.action)
    except (EOFError, KeyboardInterrupt):
        print("操作已中断；请检查配置状态，若有未完成保存请先恢复。")
    except Exception as exc:
        print(str(exc) if isinstance(exc, ProfileAdminError) else "配置检查或保存失败；未输出原始异常或变量值。")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
