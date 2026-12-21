"""Discover declared variable names in the selected native Codex provider only."""
from __future__ import annotations

from pathlib import Path
import re
import tomllib

from .execution_environment import validate_names
from .execution_paths import checked_path


def codex_env_names(home: Path, profile: str) -> tuple[list[str], str]:
    """Never inspect variable values, literal HTTP headers or other providers."""
    if profile and re.fullmatch(r"[A-Za-z0-9_.-]+", profile) is None:
        return [], "unsupported_name"

    def read(path):
        checked_path(path)
        if not path.exists():
            return {}
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("Native configuration must be a bounded file")
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))

    try:
        base = read(home / "config.toml")
        selected = home / f"{profile}.config.toml" if profile else None
        if selected is not None and not selected.is_file():
            return [], "profile_missing"
        overlay = read(selected) if selected else {}
        provider = overlay.get("model_provider", base.get("model_provider"))
        if not isinstance(provider, str):
            return [], "not_declared"
        settings = {}
        for document in (base, overlay):
            providers = document.get("model_providers", {})
            if not isinstance(providers, dict) or not isinstance(providers.get(provider, {}), dict):
                raise ValueError("Invalid provider configuration")
            settings.update(providers.get(provider, {}))
        names = []
        if settings.get("env_key"):
            names.append(settings["env_key"])
        headers = settings.get("env_http_headers", {})
        if not isinstance(headers, dict):
            raise ValueError("Invalid environment headers")
        names.extend(headers.values())
        if any(not isinstance(name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) is None
               for name in names):
            raise ValueError("Invalid variable declaration")
        names = list(validate_names(names))
        return names, "detected" if names else "not_declared"
    except (OSError, ValueError, TypeError):
        return [], "unavailable"
