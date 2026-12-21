"""Shared plain-terminal forms for Windows tc and Linux tc."""
from __future__ import annotations

from copy import deepcopy
import os
import unicodedata

from . import providers
from .agent_profile_admin import ProfileAdminError, builtin_rows
from .environment_routing import source_names
from .execution_environment import normalize_name, validate_names


def safe(value):
    return "".join(c for c in str(value) if not unicodedata.category(c).startswith("C"))


def _width(value):
    return sum(0 if unicodedata.combining(c) else
               2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in value)


def _pad(value, width):
    value = safe(value)
    return value + " " * max(0, width - _width(value))


def show_status(state, output=print):
    availability = {"not_required": "登录态", "available": "可用", "missing_or_empty": "缺失/为空",
                    "not_checked": "未读取", "unavailable": "来源不可读"}
    rows = []
    for entry in state["profiles"]:
        row = entry["profile"]
        key = row["auth"].get("credential_env")
        credential = f"{key} · {availability[entry['credential_status']]}" if key else "本机登录态"
        if entry["credential_delivery"] == "blocked":
            credential = f"{key} · 路由未选此 Agent"
        rows.append([row["name"], providers.short_label(row["provider"]),
                     "启用" if row.get("enabled", True) else "禁用", credential])
    headers = ["名称", "类型", "状态", "认证 / 凭据"]
    widths = [max(_width(safe(row[i])) for row in [headers, *rows]) for i in range(3)]
    output("\nAgent profile 列表")
    output("  " + "  ".join(_pad(v, w) for v, w in zip(headers, widths)) + "  " + headers[-1])
    output("  " + "─" * (sum(widths) + 6 + 20))
    for row in rows:
        output("  " + "  ".join(_pad(v, w) for v, w in zip(row, widths)) + "  " + safe(row[-1]))
    if not rows:
        output("  暂无注册的 Agent profile。")
    if state["unregistered_agent_profiles"]:
        output("\n待注册：" + safe(", ".join(state["unregistered_agent_profiles"])) + "（路由已保存，尚缺 profile）")
    output("\n以上为保存的配置；运行情况请在重启后检查。")


def _profile_fields(entry, name, field, output):
    output("\n1 / 3  基本信息")
    profile = deepcopy(entry["profile"]) if entry else {"name": name, "enabled": True}
    ids = providers.provider_ids()
    provider = field("类型 " + " / ".join(ids), profile.get("provider", ids[0]))
    if provider not in ids:
        raise ProfileAdminError("请选择 " + "、".join(ids[:-1]) + " 或 " + ids[-1] + "。")
    if entry and provider != profile["provider"]:
        raise ProfileAdminError("更换 provider 请新增另一 profile；编辑保留原 provider。")
    profile["provider"] = provider
    form_context = providers.profile_rules(provider).form(profile, field, lambda text: output(safe(text)))
    return profile, provider, form_context


def _authentication_fields(admin, name, profile, provider, form_context, field, yesno, output):
    keys, route = [], None
    output("\n2 / 3  认证与变量路由")
    rules = providers.profile_rules(provider)
    mode = field("认证 existing-login（登录态）/ env（Key）", profile.get("auth", {}).get(
        "mode", rules.form_auth_default))
    if mode not in rules.auth_modes:
        raise ProfileAdminError("认证方式无效；此类型可用：" + " / ".join(sorted(rules.auth_modes)) + "。")
    old_auth = profile.get("auth", {})
    profile["auth"] = {"mode": mode}
    if mode == "env":
        _, _, _, routing, _ = admin._state()
        defaults = []
        if old_auth.get("credential_env"):
            defaults = [old_auth["credential_env"], *[r["name"] for r in routing["rules"]
                if name in r["targets"]["agent_profiles"]]]
            defaults = list(validate_names(defaults))
        else:
            defaults, detection = rules.credential_names(form_context, profile)
            if defaults:
                output("  从原生配置识别：" + safe(", ".join(defaults)))
            elif detection == "unavailable":
                output("  原生配置无法解析或读取，请手动填写变量名。")
        raw = field("环境变量名（逗号分隔，首项为主 Key；不要输入值）", ",".join(defaults))
        parts = [p.strip() for p in raw.split(",")]
        if not all(parts):
            raise ProfileAdminError("请填写环境变量名；逗号之间不能留空。")
        keys = list(validate_names(parts))
        key = keys[0]
        profile["auth"]["credential_env"] = key
        existing = next((r for r in routing["rules"] if normalize_name(r["name"]) == normalize_name(key)), None)
        if existing:
            output("\n  已有变量路由")
            output(safe(f"    来源：{' → '.join(existing['sources'])}"))
            output(safe(f"    MCP：{'进入' if existing['targets']['mcp'] else '不进入'}；"
                        f"Agent：{', '.join(existing['targets']['agent_profiles']) or '不注入'}"))
        selected_routes = [r for r in routing["rules"]
                           if normalize_name(r["name"]) in {normalize_name(k) for k in keys}]
        all_exist = len(selected_routes) == len(keys)
        choice = field("变量路由 keep 保留 / configure 配置", "keep" if all_exist else "configure")
        if choice not in {"keep", "configure"}:
            raise ProfileAdminError("变量路由请选择 keep 或 configure。")
        if choice == "configure":
            if any(p != name for r in selected_routes for p in r["targets"]["agent_profiles"]):
                output("此变量还被其他 profile 使用；更改来源和 MCP 目标也会影响它们，其他 Agent 目标会保留。")
            if len(keys) > 1:
                output("  下列来源与目标将用于这 " + str(len(keys)) + " 个变量；其他 profile 的目标会保留。")
            sources = field("来源顺序，逗号分隔 process,dotenv,windows_user",
                ",".join(existing["sources"]) if existing else
                ("windows_user,dotenv,process" if os.name == "nt" else "dotenv,process"))
            route = {"sources": list(source_names([s.strip() for s in sources.split(",")])),
                     "mcp": yesno("进入 MCP 环境", existing["targets"]["mcp"] if existing else False),
                     "agent": yesno("注入当前 Agent profile", True)}
            if len(keys) > 1:
                route["names"] = keys
        elif len(keys) > 1 and not all_exist:
            raise ProfileAdminError("部分变量尚无路由；请选择 configure 配置这些变量。")
        elif any(name not in r["targets"]["agent_profiles"] for r in selected_routes):
            output("注意：已有路由中有变量未选择此 profile。可选 configure 修改目标。")
    return keys, route, mode


def _confirm_profile(name, profile, provider, mode, keys, route, output):
    output("\n3 / 3  确认保存")
    native = providers.profile_rules(provider).native_label(profile) or "原生默认"
    output(safe(f"  {name}  →  {provider} / {native}"))
    output(safe("  认证：" + ("环境变量 " + profile["auth"]["credential_env"] if mode == "env" else "本机登录态")))
    if len(keys) > 1:
        output(safe("  附加变量：" + ", ".join(keys[1:])))
    if route:
        output(safe(f"  路由：{' → '.join(route['sources'])}；"
                    f"MCP {'进入' if route['mcp'] else '不进入'}；"
                    f"当前 Agent {'注入' if route['agent'] else '不注入'}"))


def interactive(admin, action, *, input_fn=None, output=print):
    ask = input if input_fn is None else input_fn
    if action == "recover":
        if ask("恢复未完成的联合保存到原状态？输入 恢复，其他取消：").strip() == "恢复":
            admin.recover()
            output("已恢复；请重新检查配置。")
        return
    state = admin.status()
    if action == "list":
        show_status(state, output)
        return
    title = {"add": "新增 Agent profile", "edit": "编辑 Agent profile",
             "toggle": "启用 / 禁用 Agent profile", "delete": "删除 Agent profile"}[action]
    output("\n" + title)
    if action != "add":
        show_status(state, output)
    elif state["unregistered_agent_profiles"]:
        output("待注册：" + safe(", ".join(state["unregistered_agent_profiles"])))
    if action in {"add", "edit"}:
        output("回车采用默认值；- 清空；Ctrl+C 取消。\n")

    def field(label, default=""):
        hint = f" [{safe(default)}]" if default else ""
        value = ask(f"  {label}{hint}：").strip()
        return default if not value else "" if value == "-" else value

    def yesno(label, default):
        value = field(label + " yes/no", "yes" if default else "no")
        if value not in {"yes", "no"}:
            raise ProfileAdminError("目标选择必须为 yes 或 no。")
        return value == "yes"

    name = ask("  tc 名称（留空取消）：").strip()
    if not name:
        output("已取消，未保存。")
        return
    entry = next((e for e in state["profiles"] if e["profile"]["name"] == name), None)
    if action == "add" and entry:
        raise ProfileAdminError("同名 profile 已存在；请使用编辑。")
    if action != "add" and entry is None:
        raise ProfileAdminError("Profile 不存在；请刷新列表。")
    profile, route = None, None
    keys = []
    if action in {"add", "edit"}:
        profile, provider, form_context = _profile_fields(entry, name, field, output)
        keys, route, mode = _authentication_fields(
            admin, name, profile, provider, form_context, field, yesno, output)
        _confirm_profile(name, profile, provider, mode, keys, route, output)
    elif action == "toggle":
        output("将" + ("禁用" if entry["profile"].get("enabled", True) else "启用") + "此 profile；保留变量路由。")
    elif action == "delete":
        output("删除此本机注册并移除它的路由引用；变量规则、其他 Agent 目标及原生配置会保留。")
        if name in builtin_rows():
            output("内置 profile 将以本机禁用覆盖保留，避免删除后自动恢复启用。")
    if ask("输入 保存 确认，其他取消：").strip() != "保存":
        output("已取消，未保存。")
        return
    admin.change(action, name=name, profile=profile, route=route, variables=keys,
                 expected_revision=state["revision"])
    output(safe(f"\n已保存：{name}。重启 MCP/Tunnel 后生效。"))
