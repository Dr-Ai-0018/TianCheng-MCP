"""Shared trusted executable discovery for the service and local console."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

from .agent_adapters import DiscoveryContext
from .security import WorkspaceSecurityError


def discover_shell_commands(workspace: Path) -> dict[str, list[str]]:
    names = ("pwsh", "powershell", "cmd") if os.name == "nt" else ("bash", "sh")
    result = {}
    for name in names:
        executable = shutil.which(name)
        if executable:
            target = Path(executable).resolve()
            if target.is_relative_to(workspace.resolve()):
                raise WorkspaceSecurityError("Refusing a Shell executable from inside the workspace")
            if os.name != "nt" or target.suffix.casefold() == ".exe":
                result[name] = [str(target)]
    return result


def discover_exec_commands(workspace: Path) -> dict[str, list[str]]:
    discovered: dict[str, list[str]] = {
        "python": [sys.executable],
        "pytest": [sys.executable, "-m", "pytest"],
    }
    for name in ("py", "uv", "git", "gh", "node", "rg"):
        executable = shutil.which(name)
        if executable:
            discovered[name] = [str(Path(executable).resolve())]
    node = discovered.get("node")
    if node:
        for name, script_name in (("npm", "npm-cli.js"), ("npx", "npx-cli.js")):
            command_file = shutil.which(name)
            if not command_file:
                continue
            candidate = Path(command_file).resolve().parent / "node_modules/npm/bin" / script_name
            if candidate.is_file():
                discovered[name] = [*node, str(candidate)]
    # Agent CLIs that ordinary run_command also exposes; each provider owns
    # how its launcher is found (see its adapter's ``discover_command``).
    from .providers import discover_commands

    discovered.update(discover_commands(DiscoveryContext(workspace, node=discovered.get("node")), exec_builtin=True))
    for command in discovered.values():
        executable = Path(command[0]).resolve()
        try:
            executable.relative_to(workspace)
        except ValueError:
            continue
        raise WorkspaceSecurityError("Refusing an allowlisted executable from inside the workspace")
    return discovered
