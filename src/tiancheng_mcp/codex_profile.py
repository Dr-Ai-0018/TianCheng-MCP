"""Codex profile settings: an optional isolated home, its Windows check and launch facts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from . import codex_home_check
from .agent_diagnostics import file_identity
from .agent_profile_rules import Field, Output, ProfileRules
from .codex_native_env import codex_env_names


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


class CodexProfileRules(ProfileRules):
    form_auth_default = "env"
    home_env_name = "CODEX_HOME"
    home_field = "codex_home"
    home_label = "Codex home"
    native_profile_label = "原生 profile 名称（Codex 可清空使用默认）"

    def file_fields(self, version: int) -> Mapping[str, object]:
        return {"codex_home": None}

    def native_profile(self, version: int) -> str:
        return "optional"

    def option_defaults(self) -> Mapping[str, Any]:
        return {"codex_home": None}

    def signature_defaults(self) -> Mapping[str, Any]:
        return {"codex_home": None}

    def parse(self, raw: Mapping[str, Any], name: str, version: int) -> dict[str, Any]:
        home = raw.get("codex_home")
        if home is not None and (not isinstance(home, str) or not home.strip()):
            raise ValueError(f"Invalid codex_home for agent profile {name}")
        return {"codex_home": home}

    def runtime_home(self, options: Mapping[str, Any]) -> str | None:
        return options.get("codex_home")

    def inspect_home(self, home: Path) -> str:
        return codex_home_check.inspect_windows_codex_home(home)

    def launch_details(self, prefix: list[str], environment: Mapping[str, str], *,
                       cwd: Path, profile_home: str | None) -> dict[str, Any]:
        """Which home the child sees, and the npm launcher's package identity."""
        result: dict[str, Any] = {}
        raw_home = environment.get(self.home_env_name)
        if raw_home:
            home = Path(raw_home)
            result["home"] = str(home if home.is_absolute() else cwd / home)
            result["home_source"] = "profile" if profile_home is not None else "parent_environment"
        else:
            user_home = environment.get("USERPROFILE") or environment.get("HOME")
            result["home"] = str(Path(user_home) / ".codex") if user_home else None
            result["home_source"] = "user_default_candidate" if user_home else "unknown"
        # Only the known npm entry point is treated as a launcher, never arbitrary
        # prefix arguments (which may include output paths or sensitive values).
        if len(prefix) > 1 and Path(prefix[1]).name == "codex.js":
            launcher = Path(prefix[1])
            result["launcher"] = file_identity(launcher)
            manifest = launcher.parent.parent / "package.json"
            try:
                if manifest.stat().st_size <= 64 * 1024:
                    package = json.loads(manifest.read_text(encoding="utf-8"))
                    version = package.get("version") if isinstance(package, dict) else None
                    if package.get("name") == "@openai/codex" and isinstance(version, str):
                        result["launcher_package_version"] = version[:128]
            except (OSError, ValueError, AttributeError):
                pass
        return result

    def signature_home(self, profile: Any) -> str:
        return profile.codex_home or str(default_codex_home())

    def row(self, definition: Mapping[str, Any]) -> dict[str, Any]:
        home = definition.get("codex_home")
        return {} if home is None else {"codex_home": home}

    def form(self, profile: dict[str, Any], field: Field, output: Output) -> Path:
        home = field("Codex home（留空使用原生默认 home）", profile.get("codex_home", ""))
        if home:
            profile["codex_home"] = home
        else:
            profile.pop("codex_home", None)
        root = Path(home) if home else default_codex_home()
        try:
            names = sorted(p.name.removesuffix(".config.toml")
                           for p in root.glob("*.config.toml") if p.is_file())
            if names:
                output("此 home 中的原生配置名称：" + ", ".join(names))
        except OSError:
            output("原生配置名称：无法读取；仍可手动填写名称。")
        profile["provider_profile"] = field(
            self.native_profile_label, profile.get("provider_profile", ""))
        profile["windows_home_preflight"] = field(
            "Windows home 检查 none / require-existing",
            profile.get("windows_home_preflight", "none"))
        return root

    def credential_names(self, context: Any, profile: Mapping[str, Any]) -> tuple[list[str], str | None]:
        return codex_env_names(context, profile["provider_profile"])


RULES = CodexProfileRules()
