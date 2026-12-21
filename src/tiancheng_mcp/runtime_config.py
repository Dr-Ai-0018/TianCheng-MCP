"""One launcher configuration model for UI, scripts and the runtime CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
from collections.abc import Mapping
from dataclasses import dataclass
from .execution_environment import EnvironmentPolicy
from .environment_routing import RoutingPolicy
from .media_config import MediaSettings
from .execution_config import CaptureSettings
from .runtime_state import PersistenceSettings

PROJECT_RELATIVE_KEYS = {
    "python", "mcpScript", "mcpExecScript", "mcpGrantsScript", "workspace",
    "accessPolicyPath", "agentSourcesPath", "agentCatalogPath", "envFile",
    "runtimeStateDirectory",
    "agentProfilesPath", "auditDir", "piCliEntry", "profileDir", "commandPolicyPath",
}
RUNTIME_OPTIONS = {
    "workspace": "--workspace", "accessPolicyPath": "--access-policy",
    "agentSourcesPath": "--agent-sources", "agentCatalogPath": "--agent-catalog",
    "agentProfilesPath": "--agent-profiles", "envFile": "--agent-env-file",
    "auditDir": "--audit-dir", "piCliEntry": "--pi-cli-entry",
    "commandPolicyPath": "--command-policy",
    "runtimeStateDirectory": "--runtime-state-directory",
}


# How deep each nested group is merged across layers; every other key is replaced whole.
MERGE_DEPTHS = {"executionEnvironment": 1, "environmentRouting": 1, "media": 3, "observability": 1, "persistence": 1}
LAYERS = ("defaults", "local_config")


def _leaves(value: object, depth: int, prefix: tuple[str, ...]) -> list[tuple[str, ...]]:
    if depth == 0 or not isinstance(value, dict):
        return [prefix]
    return [leaf for key, item in value.items() for leaf in _leaves(item, depth - 1, (*prefix, key))]


@dataclass(frozen=True)
class TracedConfig:
    """The merged launcher config, which layer each merged leaf came from, and the defaults-only result."""

    config: dict[str, object]
    leaves: Mapping[str, frozenset[tuple[str, ...]]]
    workspace_from_environment: bool
    baseline: dict[str, object] | None

    def source_of(self, path: tuple[str, ...]) -> str:
        """``environment``, ``local_config``, ``defaults`` or ``builtin`` for one setting path."""

        if path == ("workspace",) and self.workspace_from_environment:
            return "environment"
        for layer in reversed(LAYERS):
            if any(path[:len(leaf)] == leaf for leaf in self.leaves[layer]):
                return layer
        return "builtin"


def launcher_config(project_root: Path, local_path: Path | None = None,
                    environment: Mapping[str, str] | None = None) -> dict[str, object]:
    return launcher_config_traced(project_root, local_path, environment).config


def launcher_config_traced(project_root: Path, local_path: Path | None = None,
                           environment: Mapping[str, str] | None = None) -> TracedConfig:
    project_root = project_root.resolve()
    selected_local = local_path if local_path is not None else project_root / "config/launcher.local.json"
    pending = selected_local.parent / ".runtime-config-history/agent-profile.pending.json"
    if pending.exists():
        raise ValueError("Recover unfinished Agent profile configuration before startup")
    merged: dict[str, object] = {}
    leaves: dict[str, frozenset[tuple[str, ...]]] = {}
    baseline: dict[str, object] | None = None
    for layer, path in zip(LAYERS, (project_root / "config/launcher.defaults.json",
                                    local_path if local_path is not None else project_root / "config/launcher.local.json")):
        if layer == "local_config":
            baseline = json.loads(json.dumps(merged))
        leaves[layer] = frozenset()
        if path.is_file():
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError(f"Launcher config must be an object: {path}")
            leaves[layer] = frozenset(leaf for key, item in value.items()
                                      for leaf in _leaves(item, MERGE_DEPTHS.get(key, 0), (key,)))
            if "executionEnvironment" in value:
                environment_policy = value["executionEnvironment"]
                if not isinstance(environment_policy, dict):
                    raise ValueError("executionEnvironment must be an object")
                EnvironmentPolicy.parse(environment_policy)
                value["executionEnvironment"] = {
                    **merged.get("executionEnvironment", {}), **environment_policy,
                }
            if "environmentRouting" in value:
                if not isinstance(value["environmentRouting"], dict):
                    raise ValueError("environmentRouting must be an object")
                RoutingPolicy.parse(value["environmentRouting"])
                value["environmentRouting"] = {
                    **merged.get("environmentRouting", {}), **value["environmentRouting"],
                }
            if 'media' in value:
                media = value['media']
                if not isinstance(media, dict):
                    raise ValueError('media must be an object')
                previous = merged.get('media', {})
                combined = {**previous, **media}
                if 'attachments' in media and isinstance(media['attachments'], dict):
                    combined['attachments'] = {**previous.get('attachments', {}), **media['attachments']}
                if 'image_limits' in media and isinstance(media['image_limits'], dict):
                    prior_limits = previous.get('image_limits', {})
                    combined['image_limits'] = {**prior_limits, **media['image_limits']}
                    for group in ('defaults', 'maximum'):
                        if group in media['image_limits'] and isinstance(media['image_limits'][group], dict):
                            combined['image_limits'][group] = {
                                **prior_limits.get(group, {}), **media['image_limits'][group]}
                value['media'] = MediaSettings.parse(combined).document()
            if 'observability' in value:
                capture = value['observability']
                if not isinstance(capture, dict):
                    raise ValueError('observability must be an object')
                combined_capture = {**merged.get('observability', {}), **capture}
                value['observability'] = CaptureSettings.parse(combined_capture).document()
            if 'persistence' in value:
                if not isinstance(value['persistence'],dict):
                    raise ValueError('persistence must be an object')
                value['persistence'] = PersistenceSettings.parse({**merged.get('persistence',{}),
                                                               **value['persistence']}).document()
            merged.update(value)
    if pending.exists():
        raise ValueError("Agent profile configuration is being saved; retry after it completes")
    source = os.environ if environment is None else environment
    from_environment = bool(source.get("TIANCHENG_WORKSPACE"))
    if from_environment:
        merged["workspace"] = source["TIANCHENG_WORKSPACE"]
        if baseline is not None:
            baseline["workspace"] = source["TIANCHENG_WORKSPACE"]
    _normalize(merged, project_root)
    try:
        # What the next start would use without the local file (the environment still applies).
        baseline = _normalize(baseline, project_root) if baseline is not None else None
    except (ValueError, TypeError):
        baseline = None
    return TracedConfig(merged, leaves, from_environment, baseline)


def _normalize(merged: dict[str, object], project_root: Path) -> dict[str, object]:
    for key in PROJECT_RELATIVE_KEYS:
        value = merged.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"Launcher {key} must be a path string")
        if isinstance(value, str) and value:
            # Normalize lexically; the jail and source validators must still
            # see a configured link rather than an already dereferenced root.
            merged[key] = os.path.abspath(project_root / value)
    timeout = merged.get("interactiveTimeoutSeconds", 75)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 90:
        raise ValueError("interactiveTimeoutSeconds must be an integer from 1 to 90")
    merged["interactiveTimeoutSeconds"] = timeout
    merged["executionEnvironment"] = EnvironmentPolicy.parse(merged.get("executionEnvironment")).document()
    merged["environmentRouting"] = RoutingPolicy.parse(merged.get("environmentRouting")).document()
    merged['media'] = MediaSettings.parse(merged.get('media')).document()
    merged['observability'] = CaptureSettings.parse(merged.get('observability')).document()
    merged['persistence'] = PersistenceSettings.parse(merged.get('persistence')).document()
    return merged


def runtime_arguments(config: Mapping[str, object], local_path: Path) -> list[str]:
    arguments = ["--launcher-local-config", str(local_path)]
    arguments.extend(("--environment-routing", json.dumps(RoutingPolicy.parse(config.get("environmentRouting")).document())))
    arguments.extend(('--media-config', json.dumps(MediaSettings.parse(config.get('media')).document())))
    arguments.extend(('--persistence-config', json.dumps(PersistenceSettings.parse(config.get('persistence')).document())))
    arguments.extend(('--observability-config', json.dumps(CaptureSettings.parse(config.get('observability')).document())))
    for key, option in RUNTIME_OPTIONS.items():
        value = config.get(key)
        if value:
            arguments.extend((option, str(value)))
    arguments.extend(("--interactive-timeout-seconds", str(config["interactiveTimeoutSeconds"])))
    policy = EnvironmentPolicy.parse(config.get("executionEnvironment"))
    arguments.extend(("--exec-env-mode", policy.mode))
    for name in policy.allow:
        arguments.extend(("--pass-env", name))
    for name in policy.deny:
        arguments.extend(("--deny-env", name))
    return arguments
