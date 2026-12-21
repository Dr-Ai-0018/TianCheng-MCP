"""agy profile settings: signed in through agy itself."""

from __future__ import annotations

from .agent_profile_rules import ProfileRules


class AgyProfileRules(ProfileRules):
    auth_modes = frozenset({"existing-login"})
    auth_error = "agy profile {name} uses its own sign-in (existing-login)"
    native_profile_label = "agy 模型（local-default 使用 agy 默认）"


RULES = AgyProfileRules()
