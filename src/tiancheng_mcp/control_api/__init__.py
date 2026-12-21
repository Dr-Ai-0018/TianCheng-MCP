"""Local web control plane API (``/api/v1``).

Phase A only freezes the wire contract: envelope, error codes, state enums,
ID relations, cursors and DTO shapes.  Nothing here reads configuration,
starts the service or touches runtime state.
"""
from .contract import API_BASE, SCHEMA_VERSION

__all__ = ["API_BASE", "SCHEMA_VERSION"]
