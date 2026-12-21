"""Model and reasoning effort as run options, for CLIs that take ``--model`` / ``--effort``.

Claude Code and agy both accept a model name and an effort level per run.
Session defaults and per-run overrides (null removes a default) use the
shared :class:`AgentOptions` merge; each provider names its own effort
levels, model-name rule and run actions.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, TypedDict

from .agent_options import AgentOptions

_KEYS = ("model", "reasoning_effort")


class ModelEffortInput(TypedDict, total=False):
    """Model and effort. Null on an ``agent_run`` override removes a session default."""

    model: str | None
    reasoning_effort: str | None


class ModelEffortOptions(AgentOptions):
    input_type = ModelEffortInput

    def __init__(self, label: str, levels: tuple[str, ...], model: re.Pattern[str],
                 actions: frozenset[str]) -> None:
        self.label = label
        self.levels = levels
        self.model = model
        self.actions = actions

    def _value(self, key: str, raw: object) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"{self.label} option {key} must be text")
        if key == "reasoning_effort":
            if raw not in self.levels:
                raise ValueError(f"reasoning_effort for {self.label} must be one of: "
                                 + ", ".join(self.levels))
        elif not self.model.fullmatch(raw):
            raise ValueError(f"{self.label} option model is invalid")
        return raw

    def normalize(self, value: Mapping[str, Any] | None, *, allow_null: bool = False) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("agent options must be an object")
        unknown = sorted(set(value) - set(_KEYS))
        if unknown:
            raise ValueError(f"Unknown {self.label} option fields: " + ", ".join(unknown))
        normalized: dict[str, Any] = {}
        for key, raw in value.items():
            if raw is None:
                if not allow_null:
                    raise ValueError(f"{self.label} option {key} cannot be null")
                normalized[key] = None
            else:
                normalized[key] = self._value(key, raw)
        return normalized

    def summarize(self, value: Mapping[str, Any] | None) -> dict[str, Any]:
        options = self.normalize(value)
        return {key: options[key] for key in _KEYS if key in options}

    def arguments(self, options: Mapping[str, Any] | None, *, default_model: str | None = None) -> list[str]:
        """``--model`` / ``--effort`` for one run; each only when set."""
        options = self.normalize(options)
        arguments: list[str] = []
        model = options.get("model") or default_model
        if model:
            arguments.extend(("--model", model))
        if "reasoning_effort" in options:
            arguments.extend(("--effort", options["reasoning_effort"]))
        return arguments
