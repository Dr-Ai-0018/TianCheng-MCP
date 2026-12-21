"""Read-only settings catalog for the local ``tc``/``tc`` entry points.

The catalog deliberately does not become a second configuration store.  It
normalizes the existing stores into descriptors so a caller can answer where a
setting lives, when it applies, and what boundary it affects without reading
or editing JSON by hand.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .agents import load_agent_profile_definitions
from .command_policy import CommandPolicy
from .command_discovery import discover_exec_commands
from .execution_config import CaptureSettings
from .policy import AccessPolicy
from .runtime_config import launcher_config
from .runtime_state import PersistenceSettings


CATEGORIES = {
    "connection": "连接与实例",
    "agent": "Agent 与模型",
    "execution": "权限与执行",
    "media": "文件与媒体",
    "records": "记录与恢复",
    "diagnostics": "高级与诊断",
}


def _local_document(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("launcher config must be an object")
    return value


def _source(local: dict[str, Any], key: str, *, default: str, local_path: Path) -> str:
    return str(local_path) if key in local else default


def _mask_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.hostname:
            return "<configured>"
        host = parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        return "<configured>"


def _descriptor(
    *, id: str, category: str, label: str, scope: str, value: Any,
    source: str, apply_mode: str = "next_start", restart_required: bool = True,
    risk: str = "low", explanation: str, effective_value: Any = None,
    depends_on: list[str] | None = None, actions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": id,
        "category": category,
        "category_label": CATEGORIES[category],
        "label": label,
        "scope": scope,
        "value": value,
        "effective_value": value if effective_value is None else effective_value,
        "active": {"status": "runtime_unknown", "value": None},
        "next_start": value,
        "source": source,
        "apply_mode": apply_mode,
        "restart_required": restart_required,
        "pending_restart": None,
        "risk": risk,
        "depends_on": depends_on or [],
        "explanation": explanation,
        "actions": actions or ["view", "explain"],
    }


def _safe_policy_status(config: dict[str, Any], local: Path, workspace: Path | None) -> dict[str, Any]:
    path_value = config.get("accessPolicyPath")
    if not path_value or workspace is None:
        return {"status": "unavailable", "reason": "workspace_or_policy_not_configured"}
    try:
        policy = AccessPolicy.load(Path(path_value), workspace)
        summary = policy.summary()
        return {"status": "valid", "rule_count": len(summary.get("rules", [])), "revision": summary.get("revision")}
    except Exception as exc:
        return {"status": "invalid", "error_type": type(exc).__name__}


def _safe_command_status(config: dict[str, Any], workspace: Path | None) -> dict[str, Any]:
    path_value = config.get("commandPolicyPath")
    if not path_value or workspace is None:
        return {"status": "unavailable", "reason": "workspace_or_policy_not_configured"}
    try:
        policy = CommandPolicy.load(Path(path_value), workspace)
        resolved = policy.resolve(discover_exec_commands(workspace), workspace)
        summary = policy.summary(resolved, enabled=None, configuration_role="next_start")
        return {"status": "valid", "preset": summary.get("preset"), "revision": summary.get("policy_revision")}
    except Exception as exc:
        return {"status": "invalid", "error_type": type(exc).__name__}


def _entry(*, id: str, category: str, label: str, scope: str, value: Any, path: tuple[str, ...],
           explanation: str, risk: str = "low", apply_mode: str = "next_start",
           depends_on: list[str] | None = None) -> dict[str, Any]:
    # ``path`` is the merged-config leaf the value comes from; ``path[0]`` is the old CLI's source key.
    return {"id": id, "category": category, "label": label, "scope": scope, "value": value, "path": path,
            "explanation": explanation, "risk": risk, "apply_mode": apply_mode, "depends_on": depends_on or []}


def describe(config: dict[str, Any], *, profile_summary: Any) -> list[dict[str, Any]]:
    """The catalog entries for one merged launcher config: metadata and normalized values only.

    Reads no file, judges no source and masks nothing: callers decide where each value came from,
    how much of it to show, and supply the Agent Profile summary they read themselves.
    """

    entries: list[dict[str, Any]] = []
    for key, label, explanation, risk in (
        ("workspace", "工作区", "服务实例允许触达的主工作区；不会扩大外部目录授权。", "high"),
        ("defaultProfile", "默认连接 Profile", "Tunnel 客户端使用的连接入口；它不等于 Agent Profile。", "medium"),
        ("healthBaseUrl", "健康检查地址", "启动器用于探测本机服务的地址，不代表远程服务已通过业务验收。", "low"),
        ("interactiveTimeoutSeconds", "交互等待上限", "只控制控制面等待多久转为后台句柄，不是 Agent 或图片处理的执行上限。", "medium"),
        ("doctorBeforeStart", "启动前 Doctor", "启动前运行本地准备检查；通过不等于真实 provider 链路已验收。", "low"),
        ("openWebUiOnStart", "启动后打开 Web UI", "仅影响本机启动器行为。", "low"),
    ):
        if key in config:
            entries.append(_entry(id=f"instance.{key}", category="connection", label=label, scope="service_instance",
                                  value=config[key], path=(key,), explanation=explanation, risk=risk))

    for key, label, explanation, risk in (
        ("python", "Python 运行时", "服务启动使用的 Python 可执行文件；只显示路径，不执行探测。", "medium"),
        ("tunnelClient", "Tunnel 客户端", "连接 profile 使用的本机客户端路径。", "medium"),
        ("profileDir", "Tunnel Profile 目录", "连接客户端自己的 profile/key 状态目录。", "high"),
        ("agentProfilesPath", "Agent Profile 定义", "服务端允许选择的 Agent Profile 文件；不接受请求方任意 executable 或 home。", "high"),
    ):
        if key in config:
            entries.append(_entry(
                id=f"host.{key}", category="connection" if key != "agentProfilesPath" else "agent",
                label=label, scope="host" if key != "agentProfilesPath" else "agent_profile",
                value=config[key], path=(key,), explanation=explanation, risk=risk))

    execution = config.get("executionEnvironment", {})
    entries += [
        _entry(id="execution.environment.mode", category="execution", label="普通命令环境等级",
               scope="service_instance", value=execution.get("mode", "basic"), path=("executionEnvironment", "mode"),
               explanation="只影响普通命令子进程环境；不改变 SAFE/DEV、Agent 凭据或 OS 隔离。", risk="high",
               depends_on=["execution.command_policy"]),
        _entry(id="execution.environment.allow", category="execution", label="允许透传变量名",
               scope="service_instance", value=list(execution.get("allow", [])), path=("executionEnvironment", "allow"),
               explanation="只保存变量名，不保存变量值；禁止项优先于允许项。", risk="high"),
        _entry(id="execution.environment.deny", category="execution", label="禁止透传变量名",
               scope="service_instance", value=list(execution.get("deny", [])), path=("executionEnvironment", "deny"),
               explanation="禁止项覆盖允许项和兼容继承。", risk="high"),
    ]

    media = config.get("media", {})
    entries += [
        _entry(id="media.images", category="media", label="图片读取", scope="service_instance",
               value=bool(media.get("images", True)), path=("media", "images"),
               explanation="是否注册图片读取能力；预算和取消机制仍单独生效。", risk="medium"),
        _entry(id="media.exports", category="media", label="原文件导出", scope="service_instance",
               value=bool(media.get("exports", False)), path=("media", "exports"),
               explanation="实验性文件导出能力；开启不代表真实客户端已完成下载验收。", risk="high"),
        _entry(id="media.attachments.mode", category="media", label="附件下载模式", scope="service_instance",
               value=(media.get("attachments") or {}).get("mode", "off"), path=("media", "attachments", "mode"),
               explanation="附件导入的传输方式；默认关闭，主机白名单和客户端链路另行校验。", risk="high"),
    ]
    proxy = config.get("proxy", {}) or {}
    for key in ("http", "https"):
        entries.append(_entry(
            id=f"connection.proxy.{key}", category="connection", label=f"{key.upper()} 出站代理",
            scope="host", value=proxy.get(key, ""), path=("proxy", key),
            explanation="凭据不会进入设置目录；运行实例需重启后读取新的代理。", risk="high"))
    entries.append(_entry(
        id="agent.proxy.mode", category="agent", label="Agent 网络模式", scope="agent_profile",
        value=proxy.get("agent", "off"), path=("proxy", "agent"),
        explanation="控制是否把已配置的出站代理注入新 Agent session；不显示代理凭据。", risk="high"))

    pdoc = PersistenceSettings.parse(config.get("persistence")).document()
    for key, label, risk in (("enabled", "任务持久化", "medium"), ("metadata_seconds", "元数据保留期", "low"),
                             ("result_seconds", "结果保留期", "medium"), ("database_bytes", "数据库容量上限", "medium")):
        entries.append(_entry(
            id=f"records.persistence.{key}", category="records", label=label, scope="service_instance",
            value=pdoc[key], path=("persistence", key),
            explanation="持久化设置只影响下次启动；不会自动恢复旧进程、审批或未确认请求。", risk=risk,
            depends_on=["records.observability.mode"] if key == "enabled" else []))
    entries.append(_entry(
        id="records.observability.mode", category="records", label="执行记录捕获模式", scope="service_instance",
        value=CaptureSettings.parse(config.get("observability")).mode, path=("observability", "mode"),
        explanation="决定持久记录捕获的详细程度；记录存在不等于防篡改或零丢失。", risk="medium"))
    entries.append(_entry(
        id="agent.profiles", category="agent", label="TianCheng Agent Profiles", scope="agent_profile",
        value=profile_summary, path=("agentProfilesPath",),
        explanation="服务端固定允许的 provider/profile 集合；不等于 provider 原生 profile。", risk="high"))
    return entries


def _legacy_profile_summary(profile_path: Path | None) -> dict[str, Any]:
    if not (profile_path and profile_path.is_file()):
        return {"status": "unavailable", "count": 0}
    try:
        definitions = load_agent_profile_definitions(profile_path)
        return {"status": "valid", "count": len(definitions.profiles),
                "profiles": [{"name": p["name"], "provider": p["provider"], "enabled": p["enabled"]}
                             for p in definitions.profiles]}
    except Exception as exc:
        return {"status": "invalid", "error_type": type(exc).__name__}


def build_catalog(project_root: Path, local_path: Path) -> dict[str, Any]:
    project_root = project_root.resolve()
    local_path = local_path.resolve()
    local = _local_document(local_path)
    config = launcher_config(project_root, local_path)
    workspace = Path(config["workspace"]) if config.get("workspace") else None
    defaults_path = project_root / "config" / "launcher.defaults.json"
    profile_path = Path(config["agentProfilesPath"]) if config.get("agentProfilesPath") else None
    descriptors: list[dict[str, Any]] = []
    for entry in describe(config, profile_summary=_legacy_profile_summary(profile_path)):
        value = entry["value"]
        if entry["id"].startswith("connection.proxy."):
            value = _mask_url(value) if value else "<unset>"
        if entry["id"] == "agent.profiles":
            source = str(profile_path) if profile_path else str(defaults_path)
        else:
            source = _source(local, entry["path"][0], default=str(defaults_path), local_path=local_path)
        descriptors.append(_descriptor(
            id=entry["id"], category=entry["category"], label=entry["label"], scope=entry["scope"],
            value=value, source=source, apply_mode=entry["apply_mode"], explanation=entry["explanation"],
            risk=entry["risk"], depends_on=entry["depends_on"]))

    return {
        "schema_version": 1,
        "generated_from": {"project_root": str(project_root), "local_config": str(local_path)},
        "runtime": {"status": "runtime_unknown", "active_configuration": "unknown"},
        "categories": CATEGORIES,
        "settings": descriptors,
        "status": {
            "workspace": str(workspace) if workspace else None,
            "access_policy": _safe_policy_status(config, local_path, workspace),
            "command_policy": _safe_command_status(config, workspace),
            "descriptor_count": len(descriptors),
        },
    }


def query_catalog(catalog: dict[str, Any], action: str, argument: str | None = None) -> dict[str, Any]:
    settings = catalog["settings"]
    if action == "list":
        return catalog
    if action == "find":
        query = (argument or "").casefold().strip()
        return {**catalog, "settings": [item for item in settings if query in json.dumps(item, ensure_ascii=False).casefold()]}
    if action == "explain":
        found = next((item for item in settings if item["id"] == argument), None)
        if found is None:
            raise KeyError("Unknown setting id")
        return found
    if action == "diff":
        return {"runtime": catalog["runtime"], "pending_restart": None,
                "diff": [], "reason": "active runtime values are not queryable from the offline settings reader"}
    if action == "validate":
        invalid = [item for item in (catalog.get("status", {}).get("access_policy"), catalog.get("status", {}).get("command_policy"))
                   if item and item.get("status") == "invalid"]
        return {"valid": not invalid, "checks": catalog.get("status", {}), "settings_checked": len(settings)}
    raise ValueError("Unknown settings action")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Read-only TianCheng settings catalog")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--local", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    find = commands.add_parser("find"); find.add_argument("query")
    explain = commands.add_parser("explain"); explain.add_argument("id")
    commands.add_parser("diff")
    commands.add_parser("validate")
    args = parser.parse_args(argv)
    try:
        result = query_catalog(build_catalog(args.project_root, args.local), args.action,
                               getattr(args, "query", None) or getattr(args, "id", None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "reason": "设置目录读取或校验失败；未输出敏感配置值。"}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
