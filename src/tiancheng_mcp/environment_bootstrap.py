"""Prepare variable routing before importing the MCP application.

This is an environment boundary, not a separate OS security principal: the
bootstrap necessarily reads Agent-only values into private process memory.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .environment_routing import RoutingPolicy, RoutingRuntime


def prepare(argv: list[str]) -> RoutingRuntime:
    from .command_policy import trusted_path
    from .runtime_config import launcher_config

    root = Path(__file__).resolve().parents[2]
    if "--help" in argv or "-h" in argv:
        return RoutingRuntime(RoutingPolicy())
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--runtime-config")
    parser.add_argument("--runtime-project-root", default=str(root))
    parser.add_argument("--launcher-local-config")
    parser.add_argument("--environment-routing")
    parser.add_argument("--agent-env-file")
    parser.add_argument("--workspace")
    args, _ = parser.parse_known_args(argv)
    config_dir = root / "config" if os.name == "nt" else Path(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "tiancheng-mcp"
    default_file = root / ".env" if os.name == "nt" else config_dir / "agent.env"
    config = {}
    if args.runtime_config:
        config = launcher_config(Path(args.runtime_project_root), Path(args.runtime_config))
    else:
        # Direct CLI and Linux runtime use the same routing fields, without
        # importing unrelated Windows launcher paths/capability defaults.
        routing = {}
        for path in (root / "config/launcher.defaults.json",
                     Path(args.launcher_local_config) if args.launcher_local_config else config_dir / "launcher.local.json"):
            if not path.is_file():
                continue
            if path.stat().st_size > 1024 * 1024:
                raise ValueError("Launcher config exceeds the size limit")
            document = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(document, dict):
                raise ValueError("Launcher config must be an object")
            if "environmentRouting" in document:
                section = document["environmentRouting"]
                if not isinstance(section, dict):
                    raise ValueError("environmentRouting must be an object")
                RoutingPolicy.parse(section)
                routing.update(section)
            if path != root / "config/launcher.defaults.json":
                config = document
        config["environmentRouting"] = routing
    policy = RoutingPolicy.parse(json.loads(args.environment_routing)
                                 if args.environment_routing is not None else config.get("environmentRouting"))
    # Match the platform's CLI default without importing cli/service yet.
    configured_file = config.get("envFile")
    if configured_file and not isinstance(configured_file, str):
        raise ValueError("envFile must be a path string")
    env_file = Path(args.agent_env_file) if args.agent_env_file else (
        root / configured_file if configured_file else default_file)
    env_file = Path(os.path.abspath(env_file))
    workspace = args.workspace or config.get("workspace") or os.environ.get("TIANCHENG_WORKSPACE")
    if policy.rules:
        env_file = trusted_path(env_file, Path(workspace) if workspace else None, "Environment file")
    runtime = RoutingRuntime(policy, env_file)
    runtime.apply_mcp()
    return runtime


def main() -> None:
    try:
        runtime = prepare(sys.argv[1:])
    except Exception as exc:
        print("Environment routing bootstrap failed: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(2)
    from .cli import main as run
    run(environment_runtime=runtime)
