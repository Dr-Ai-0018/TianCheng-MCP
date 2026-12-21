"""Pi run options (model, provider, thinking level) and run actions (continue, fork).

The profile still names the default provider and model. These options only
replace what Pi receives as ``--provider``, ``--model`` and ``--thinking``;
credentials stay with Pi's own configuration and tc's environment routing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypedDict

from .agent_options import CONTINUE, AgentOptions
from .pi_profile import MODEL, PROVIDER

# Pi 1.5.2 --thinking levels; Pi clamps them to what the model supports.
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
FORK = "fork"
_KEYS = ("model", "model_provider", "reasoning_effort")


class PiOptionsInput(TypedDict, total=False):
    """Pi controls. Null on an ``agent_run`` override removes a session default."""

    model: str | None
    model_provider: str | None
    reasoning_effort: str | None


def _normalize_value(key: str, raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"Pi option {key} must be text")
    if key == "reasoning_effort":
        if raw not in THINKING_LEVELS:
            raise ValueError("reasoning_effort for Pi must be one of: " + ", ".join(THINKING_LEVELS))
        return raw
    pattern = MODEL if key == "model" else PROVIDER
    if not pattern.fullmatch(raw):
        raise ValueError(f"Pi option {key} is invalid")
    return raw


class PiRunOptions(AgentOptions):
    input_type = PiOptionsInput
    actions = frozenset({CONTINUE, FORK})

    def normalize(self, value: Mapping[str, Any] | None, *, allow_null: bool = False) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("agent options must be an object")
        unknown = sorted(set(value) - set(_KEYS))
        if unknown:
            raise ValueError("Unknown Pi option fields: " + ", ".join(unknown))
        normalized: dict[str, Any] = {}
        for key, raw in value.items():
            if raw is None:
                if not allow_null:
                    raise ValueError(f"Pi option {key} cannot be null")
                normalized[key] = None
            else:
                normalized[key] = _normalize_value(key, raw)
        return normalized

    def summarize(self, value: Mapping[str, Any] | None) -> dict[str, Any]:
        options = self.normalize(value)
        return {key: options[key] for key in _KEYS if key in options}


def routing_arguments(profile_provider: str, profile_model: str,
                      options: Mapping[str, Any] | None) -> list[str]:
    """``--provider`` / ``--model`` / ``--thinking`` for one Pi run.

    A ``provider/id`` model without ``model_provider`` goes to Pi alone: Pi
    resolves the provider itself, while an added ``--provider`` would make Pi
    treat the whole text as a custom id of that provider.
    """
    options = PiRunOptions().normalize(options)
    model = options.get("model")
    provider = options.get("model_provider")
    if provider is None and model is not None and "/" in model:
        arguments = ["--model", model]
    else:
        arguments = ["--provider", provider or profile_provider, "--model", model or profile_model]
    if "reasoning_effort" in options:
        arguments.extend(("--thinking", options["reasoning_effort"]))
    return arguments


RULES = PiRunOptions()
