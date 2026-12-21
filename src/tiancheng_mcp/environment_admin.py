"""Local execution-environment explanation and transactional configuration edits."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

from .command_policy import trusted_path, _unique_pairs
from .execution_environment import EnvironmentPolicy, validate_names, normalize_name
from .policy import _atomic_write_bytes
from .providers import default_profile_names
from .execution_paths import FileLock, atomic_json, private_directory, private_open, checked_path
from .runtime_config import launcher_config
from .environment_routing import RoutingPolicy, RoutingRuntime, source_names

MAX_CONFIG_BYTES = 1024 * 1024
# A config commit includes durable backups and audit receipts; allow a short
# queue of admin edits to serialize even when disk I/O exceeds the generic
# FileLock context manager's 250 ms wait. A stuck writer must still time out.
_CONFIG_LOCK_TIMEOUT = 5.0


def read_local(path: Path, workspace: Path | None = None) -> dict:
    path = trusted_path(path, workspace, "Launcher config")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > MAX_CONFIG_BYTES:
        raise ValueError("Launcher config must be a bounded regular file")
    payload = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs)
    if not isinstance(payload, dict):
        raise ValueError("Launcher config must be an object")
    return payload


def update_local_transaction(
    path: Path,
    workspace: Path | None,
    transform,
    *,
    backup_suffix: str,
    action: str,
) -> tuple[dict, str]:
    """Apply one launcher patch under the shared cross-entrypoint lock.

    Every local admin entrypoint must use this helper.  The transform runs while
    the lock is held and therefore starts from the bytes committed by the last
    cooperating writer, rather than from a stale pre-read snapshot.
    """

    path = trusted_path(path, workspace, "Launcher config")
    history = private_directory(path.parent / ".runtime-config-history")
    receipt_id = uuid.uuid4().hex
    receipt = history / f"{receipt_id}.receipt.json"
    lock = FileLock(history / "config.lock").acquire(_CONFIG_LOCK_TIMEOUT)
    try:
        if (history / "agent-profile.pending.json").exists():
            raise ValueError("Recover the unfinished Agent profile transaction first")
        before = path.read_bytes() if path.exists() else None
        current = read_local(path, workspace)
        candidate = transform(dict(current))
        if not isinstance(candidate, dict):
            raise ValueError("Launcher transaction must return an object")
        payload = (json.dumps(candidate, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > MAX_CONFIG_BYTES:
            raise ValueError("Launcher config exceeds the size limit")
        if before is not None:
            backup = trusted_path(Path(str(path) + backup_suffix), workspace, "Launcher backup")
            _atomic_write_bytes(backup, before)
            with private_open(history / f"{receipt_id}.before.json") as stream:
                stream.write(before)
                stream.flush()
                os.fsync(stream.fileno())
        audit = {
            "state": "prepared",
            "action": action,
            "before_sha256": hashlib.sha256(before).hexdigest() if before is not None else None,
            "after_sha256": hashlib.sha256(payload).hexdigest(),
        }
        atomic_json(receipt, json.dumps(audit, separators=(",", ":")).encode())
        temporary = path.with_name(path.name + "." + receipt_id + ".tmp")
        try:
            _atomic_write_bytes(temporary, payload)
            checked_path(path)
            current_bytes = path.read_bytes() if path.exists() else None
            if current_bytes != before:
                raise RuntimeError("Configuration changed before commit")
            temporary.replace(path)
            audit["state"] = "committed"
            atomic_json(receipt, json.dumps(audit, separators=(",", ":")).encode())
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        lock.release()
    return candidate, receipt_id


def legacy_names(project_root: Path) -> tuple[str, ...]:
    path = trusted_path(project_root / "exec-env.allowlist", None, "Environment allowlist")
    if not path.exists():
        return ()
    if not path.is_file() or path.stat().st_size > 32768:
        raise ValueError("Environment allowlist must be a bounded regular file")
    return validate_names([line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
                           if line.strip() and not line.lstrip().startswith("#")])


def explain(project_root: Path, local: Path) -> dict:
    read_local(local)
    config = launcher_config(project_root, local)
    policy = EnvironmentPolicy.parse(config["executionEnvironment"])
    legacy = legacy_names(project_root)
    document = policy.document()
    document["allow"] = list(validate_names([*policy.allow, *legacy]))
    effective = EnvironmentPolicy.parse(document)
    result = effective.summary()
    result.update({"configuration_role": "next_start", "runtime_mode": "unknown",
                   "pending_restart": None, "configured": policy.document(),
                   "legacy_allow": list(legacy), "legacy_scope": "Windows non-safe launcher",
                   "value_source": "current_parent_environment", "dotenv_names": [],
                   "dotenv_status": "not_configured"})
    routing = RoutingPolicy.parse(config.get("environmentRouting"))
    result["routing"] = routing.document()
    try:
        env_file = Path(config["envFile"]) if config.get("envFile") else None
        if env_file is not None and routing.rules:
            env_file = trusted_path(env_file, Path(config["workspace"]) if config.get("workspace") else None,
                                    "Environment file")
        result["routing"] = RoutingRuntime(routing, env_file).summary()
        result["routing"]["status"] = "checked"
    except OSError:
        result["routing"].update({"status": "unavailable", "reason": "source_unreadable"})
    from .agents import load_agent_profile_definitions
    declared_profiles = set(default_profile_names())
    profiles_path = config.get("agentProfilesPath") or project_root / "config/agent-profiles.json"
    if profiles_path and Path(profiles_path).is_file():
        definitions = load_agent_profile_definitions(Path(profiles_path))
        declared_profiles = {p["name"] for p in definitions.profiles}
        if definitions.inherit_defaults:
            declared_profiles.update(default_profile_names())
    result["routing"]["unregistered_agent_profiles"] = sorted({
        p for r in routing.rules for p in r.agent_profiles} - declared_profiles)
    result["routing"]["registered_agent_profiles"] = sorted(declared_profiles)
    # Only inspect whether a missing selected name could be filled at launch;
    # values never enter the explanation or error output.
    env_path = config.get("envFile")
    if env_path:
        path = trusted_path(Path(env_path), None, "Environment file")
        if path.is_file():
            if path.stat().st_size > MAX_CONFIG_BYTES:
                raise ValueError("Environment file exceeds the diagnostic limit")
            selected = {normalize_name(name) for name in result["missing"]}
            names = {}
            try:
                lines = path.read_text(encoding="utf-8-sig").splitlines()
            except OSError:
                result["dotenv_status"] = "unavailable"
                return result
            result["dotenv_status"] = "names_checked"
            for line in lines:
                match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_()]*)\s*=", line)
                if match and normalize_name(match[1]) in selected:
                    names.setdefault(normalize_name(match[1]), match[1])
            result["dotenv_names"] = list(validate_names(list(names.values())))
        else:
            result["dotenv_status"] = "absent"
    return result


def edit(project_root: Path, local: Path, action: str, name: str | None = None) -> dict:
    config = launcher_config(project_root, local)
    workspace = Path(config["workspace"]) if config.get("workspace") else None

    def transform(current: dict) -> dict:
        merged = launcher_config(project_root, local)
        policy = EnvironmentPolicy.parse(merged["executionEnvironment"])
        document = policy.document()
        if action == "reset":
            document = {"mode": "basic", "allow": [], "deny": []}
        elif action == "mode":
            document["mode"] = name
        else:
            validated = validate_names([name])[0]
            field = "allow" if action in {"allow", "remove-allow"} else "deny"
            values = [n for n in document[field] if normalize_name(n) != normalize_name(validated)]
            if action in {"allow", "deny"}:
                values.append(validated)
            document[field] = values
        current["executionEnvironment"] = EnvironmentPolicy.parse(document).document()
        validate_names([*current["executionEnvironment"]["allow"], *legacy_names(project_root)])
        return current

    update_local_transaction(local, workspace, transform, backup_suffix=".environment.bak", action="environment")
    return explain(project_root, local)


def edit_routing(project_root: Path, local: Path, action: str, *, name: str | None = None,
                 sources: list[str] | None = None, mcp: bool = False,
                 agent_profiles: list[str] | None = None) -> dict:
    config = launcher_config(project_root, local)
    workspace = Path(config["workspace"]) if config.get("workspace") else None

    def transform(current: dict) -> dict:
        merged = launcher_config(project_root, local)
        document = RoutingPolicy.parse(merged.get("environmentRouting")).document()
        if action == "credential-sources":
            document["credential_sources"] = list(source_names(sources))
        else:
            validated = validate_names([name])[0]
            document["rules"] = [r for r in document["rules"]
                                 if normalize_name(r["name"]) != normalize_name(validated)]
            if action == "route-set":
                profiles_path = Path(merged.get("agentProfilesPath") or project_root / "config/agent-profiles.json")
                from .agent_profile_admin import _document, declared_names
                if set(agent_profiles or []) - declared_names(_document(profiles_path)):
                    raise ValueError("Register Agent profiles before adding routing targets")
                document["rules"].append({"name": validated, "sources": sources,
                    "targets": {"mcp": mcp, "agent_profiles": agent_profiles or []}})
        current["environmentRouting"] = RoutingPolicy.parse(document).document()
        return current

    update_local_transaction(local, workspace, transform, backup_suffix=".environment.bak", action=action)
    return explain(project_root, local)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--local", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status")
    commands.add_parser("reset")
    for action in ("mode", "allow", "deny", "remove-allow", "remove-deny"):
        commands.add_parser(action).add_argument("name")
    route = commands.add_parser("route-set")
    route.add_argument("name")
    route.add_argument("--sources", nargs="+", required=True)
    route.add_argument("--mcp", choices=("yes", "no"), required=True)
    route.add_argument("--agent-profile", action="append", default=[])
    commands.add_parser("route-remove").add_argument("name")
    commands.add_parser("credential-sources").add_argument("sources", nargs="+")
    args = parser.parse_args()
    args.project_root = args.project_root.absolute()
    args.local = args.local.absolute()
    try:
        if args.action in {"route-set", "route-remove", "credential-sources"}:
            result = edit_routing(args.project_root, args.local, args.action,
                name=getattr(args, "name", None), sources=getattr(args, "sources", None),
                mcp=getattr(args, "mcp", "no") == "yes", agent_profiles=getattr(args, "agent_profile", []))
        else:
            result = explain(args.project_root, args.local) if args.action == "status" else edit(
                args.project_root, args.local, args.action, getattr(args, "name", None))
        print(json.dumps(result, ensure_ascii=True))
    except Exception as exc:
        # JSON/path errors may contain local data; report only a safe type.
        print(json.dumps({"error": type(exc).__name__, "reason": "环境配置校验或操作失败；未输出变量值。"}, ensure_ascii=True))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
