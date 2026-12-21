"""Map the shared settings description onto the API v1 ``SettingsCatalog``.

Inputs are already read: the traced launcher config (values, per-leaf sources,
defaults-only baseline), the command preset selection and the Agent Profile
summary.  Nothing here touches a file, a policy or a process.  Running values
are never guessed: every descriptor is ``runtime_unknown``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..runtime_config import MERGE_DEPTHS, TracedConfig
from ..settings_admin import CATEGORIES, describe

CATEGORY_DESCRIPTIONS = {
    "connection": "工作区、健康检查、代理与 Tunnel 客户端",
    "agent": "Agent Profile、网络模式",
    "execution": "命令规则、执行环境",
    "media": "图片、导出、附件导入",
    "records": "执行记录、持久化、保留期与容量",
    "diagnostics": "版本、诊断包",
}
SOURCE_LABELS = {
    "local_config": "本机配置", "defaults": "默认配置", "builtin": "程序内置默认",
    "environment": "环境变量 TIANCHENG_WORKSPACE", "policy_file": "命令策略本机文件",
}
VALUE_TYPES = {
    "instance.workspace": "path", "instance.defaultProfile": "string", "instance.healthBaseUrl": "url",
    "instance.interactiveTimeoutSeconds": "duration_seconds", "instance.doctorBeforeStart": "bool",
    "instance.openWebUiOnStart": "bool", "host.python": "path", "host.tunnelClient": "path",
    "host.profileDir": "path", "host.agentProfilesPath": "path", "execution.environment.mode": "enum",
    "execution.environment.allow": "list", "execution.environment.deny": "list", "media.images": "bool",
    "media.exports": "bool", "media.attachments.mode": "enum", "connection.proxy.http": "secret",
    "connection.proxy.https": "secret", "agent.proxy.mode": "enum", "records.persistence.enabled": "bool",
    "records.persistence.metadata_seconds": "duration_seconds",
    "records.persistence.result_seconds": "duration_seconds", "records.persistence.database_bytes": "bytes",
    "records.observability.mode": "enum", "agent.profiles": "summary",
    "execution.command_policy.preset": "enum",
}
# settings_admin names the command policy as a whole; the registered ID is its preset.
_DEPENDS = {"execution.command_policy": "execution.command_policy.preset"}
# Source mapping covers the Windows launcher chain only: on Linux the runtime JSON and a
# local-only merge supply these values, which this catalogue does not read yet.
PLATFORMS = ["windows"]
READ_ONLY = {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"}
UNSET = "未设置"


@dataclass(frozen=True)
class Item:
    """A value read outside the launcher config, or why it could not be read (fixed text only)."""

    value: Any
    display: str
    source: str | None = None
    reset: Any = None
    errors: list[tuple[str, str]] = field(default_factory=list)  # (code, message)


def _failure(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _display(kind: str, value: Any) -> str:
    if value is None or value == "" or value == []:
        return UNSET
    if kind == "bool":
        return "开启" if value else "关闭"
    if kind == "list":
        return f"{len(value)} 项"
    if kind == "duration_seconds":
        for unit, name in ((86400, " 天"), (3600, " 小时")):
            if value % unit == 0:
                return f"{value // unit}{name}"
        return f"{value} s"
    if kind == "bytes":
        for unit, name in ((1 << 30, " GiB"), (1 << 20, " MiB"), (1 << 10, " KiB")):
            if value % unit == 0:
                return f"{value // unit}{name}"
        return f"{value} B"
    return str(value)


def _value(kind: str, value: Any) -> dict[str, Any]:
    if kind == "secret":
        return {"value": None, "display": "已设置（值隐藏）" if value else UNSET}
    return {"value": value, "display": _display(kind, value)}


def _precedence(path: tuple[str, ...], kind: str) -> list[str]:
    order = ["local_config", "defaults"]
    if path[0] in MERGE_DEPTHS or path[0] == "interactiveTimeoutSeconds" or kind == "builtin":
        order.append("builtin")  # the loader fills these when neither file names them
    if path == ("workspace",):
        order.insert(0, "environment")
    return order


def _descriptor(entry: dict[str, Any], *, configured: dict[str, Any], source: str, precedence: list[str],
                reset: dict[str, Any] | None, errors: list[tuple[str, str]], prerequisites: list[str] | None = None,
                ) -> dict[str, Any]:
    value_type = VALUE_TYPES[entry["id"]]
    return {
        "id": entry["id"], "category": entry["category"], "label": entry["label"], "scope": entry["scope"],
        "value_type": value_type, "configured_value": configured, "active_value": None,
        "last_known_active_value": None, "next_start_value": configured, "value_state": "runtime_unknown",
        "source": {"kind": source, "label": SOURCE_LABELS[source]}, "precedence": precedence,
        "apply_mode": entry["apply_mode"], "restart_required": True, "affects_existing_runs": False,
        "risk": entry["risk"], "depends_on": [_DEPENDS.get(d, d) for d in entry["depends_on"]],
        "prerequisites": prerequisites or [], "affects": [], "reset_target": reset, "legacy_entry": None,
        "redacted": value_type == "secret", "validation_errors": [_failure(*e) for e in errors],
        "explanation": entry["explanation"], "platforms": list(PLATFORMS), "commit": dict(READ_ONLY),
    }


PRESET_ENTRY = {
    "id": "execution.command_policy.preset", "category": "execution", "label": "命令预设",
    "scope": "service_instance", "risk": "high", "apply_mode": "next_start", "depends_on": [],
    "explanation": "这是配置选择的预设名，未校验整份命令策略；不代表当前运行中的命令权限，"
                   "也不代表 Tunnel profile 允许执行。",
}


_PROXY_TEXT = ("http", "https", "noProxy")
_PROXY_AGENT = ("off", "selective", "always", "inherit")


def proxy_is_valid(config: dict[str, Any]) -> bool:
    """The proxy loader's shape rules, checked without reading files or the environment."""

    section = config.get("proxy", {})
    if not isinstance(section, dict) or set(section) - {*_PROXY_TEXT, "agent"}:
        return False
    if any(not isinstance(section.get(key, ""), str) for key in _PROXY_TEXT):
        return False
    return section.get("agent", "off") in _PROXY_AGENT


def catalog(traced: TracedConfig, *, preset: Item, profiles: Item, active_config: dict[str, Any],
            config_revision: str | None) -> dict[str, Any]:
    baseline = {}
    if traced.baseline is not None:
        baseline = {e["id"]: e["value"] for e in describe(traced.baseline, profile_summary=None)}
    settings: list[dict[str, Any]] = []
    for entry in describe(traced.config, profile_summary=profiles.value):
        kind = VALUE_TYPES[entry["id"]]
        source = traced.source_of(entry["path"])
        if entry["id"] == "agent.profiles":
            configured = {"value": profiles.value, "display": profiles.display}
            settings.append(_descriptor(entry, configured=configured, source=source, reset=None,
                                        precedence=_precedence(entry["path"], source), errors=profiles.errors))
            continue
        reset = _value(kind, baseline[entry["id"]]) if entry["id"] in baseline else None
        settings.append(_descriptor(entry, configured=_value(kind, entry["value"]), source=source,
                                    precedence=_precedence(entry["path"], source), reset=reset, errors=[]))
    settings.append(_descriptor(
        PRESET_ENTRY, configured={"value": preset.value, "display": preset.display},
        source=preset.source or "defaults", precedence=["policy_file", "defaults"],
        reset={"value": preset.reset, "display": _display("enum", preset.reset)} if preset.reset else None,
        errors=preset.errors, prerequisites=["需要服务以 DEV（allow_exec）启动"]))
    return {
        "categories": [{"category_id": key, "label": label, "description": CATEGORY_DESCRIPTIONS[key]}
                       for key, label in CATEGORIES.items()],
        "settings": settings,
        "active_config": active_config,
        "config_revision": config_revision,
    }
