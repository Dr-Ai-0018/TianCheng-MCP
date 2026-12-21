"""The Windows home preflight of a profile: validate the choice, run it at launch.

The check itself belongs to the provider that owns the home (its profile
rules' ``inspect_home``); this module never names a provider.
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
from typing import Any


def validate_windows_home_preflight(policy: object, *, runtime_home: object) -> str:
    """Validate a server-owned choice, including disabled/unavailable profiles.

    ``runtime_home`` is the profile's explicit isolated home; only providers
    whose profile rules own such a home can return one.
    """
    if not isinstance(policy, str) or policy not in {"none", "require-existing"}:
        raise ValueError("windows_home_preflight must be none or require-existing")
    if policy == "require-existing" and (
        not isinstance(runtime_home, str) or not runtime_home.strip()
    ):
        raise ValueError("windows_home_preflight=require-existing requires provider=codex and explicit codex_home")
    return policy


def runtime_home_preflight(
    runtime_context: dict[str, Any], policy: str, runtime_home: str | None,
    rules: Any, record_launch: Callable[..., None],
) -> None:
    """Run the provider's read-only home check before an agent launch, if chosen."""
    runtime_context["windows_home_preflight_policy"] = policy
    if policy == "none":
        preflight = "not_requested"
    elif os.name != "nt":
        preflight = "not_applicable"
    else:
        # The policy comes from the registered profile, never run options.
        assert runtime_home is not None
        preflight = rules.inspect_home(Path(runtime_home))
    runtime_context["windows_home_preflight"] = preflight
    if preflight not in {"not_requested", "not_applicable", "not_verified"}:
        record_launch("preflight_blocked", "PermissionError")
        raise PermissionError(
            f"Independent {rules.home_label} launch blocked: {preflight}. "
            "Host review is required; automatic sandbox setup was not started."
        )
