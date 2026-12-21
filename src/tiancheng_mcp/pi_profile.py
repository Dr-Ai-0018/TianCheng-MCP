"""Pi profile settings: model routing fixed by the server-owned profile."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .agent_profile_rules import NO_DEFAULT, Field, Output, ProfileRules

PROVIDER = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")


class PiProfileRules(ProfileRules):
    sandboxes = frozenset({"read-only", "workspace-write"})
    # workspace-write keeps Pi's own tools, which run commands as the host user.
    writable_host_shell = True
    auth_modes = frozenset({"env"})
    auth_error = "Pi profile {name} requires env authentication"
    form_auth_default = "env"

    def file_fields(self, version: int) -> Mapping[str, object]:
        return {"pi": NO_DEFAULT} if version >= 3 else {}

    def native_profile(self, version: int) -> str:
        return "forbidden" if version >= 3 else "optional"

    def option_defaults(self) -> Mapping[str, Any]:
        return {"pi_provider": None, "pi_model": None}

    def signature_defaults(self) -> Mapping[str, Any]:
        return {"pi_provider": None, "pi_model": None}

    def parse(self, raw: Mapping[str, Any], name: str, version: int) -> dict[str, Any]:
        if version < 3:
            # No routing before v3; building the profile rejects it.
            return {"pi_provider": None, "pi_model": None}
        pi = raw.get("pi")
        if not isinstance(pi, dict) or set(pi) != {"provider", "model"}:
            raise ValueError(f"Pi profile {name} requires provider and model")
        provider, model = pi["provider"], pi["model"]
        if not (isinstance(provider, str) and PROVIDER.fullmatch(provider)
                and isinstance(model, str) and MODEL.fullmatch(model)):
            raise ValueError(f"Invalid Pi provider or model for {name}")
        return {"pi_provider": provider, "pi_model": model}

    def check_profile(self, profile: Any) -> None:
        if not profile.pi_provider or not profile.pi_model:
            raise ValueError("Pi profiles require a provider and model")

    def row(self, definition: Mapping[str, Any]) -> dict[str, Any]:
        return {"pi": {"provider": definition["pi_provider"], "model": definition["pi_model"]}}

    def form(self, profile: dict[str, Any], field: Field, output: Output) -> None:
        pi = profile.get("pi", {})
        profile["pi"] = {"provider": field("Pi provider", pi.get("provider", "")),
                         "model": field("Pi model", pi.get("model", ""))}

    def native_label(self, row: Mapping[str, Any]) -> str | None:
        return row.get("pi", {}).get("model") or None


RULES = PiProfileRules()
