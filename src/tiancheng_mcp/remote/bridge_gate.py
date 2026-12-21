"""ASGI gate in front of the MCP app: secret path, then client IP grant, then Bearer token.

The client IP comes only from a header set by the reverse proxy (nginx
``proxy_set_header X-Real-IP $remote_addr``), which overwrites anything the
caller sent. Every TCP peer is the local tunnel client, so the peer address
itself carries no information.
"""
from __future__ import annotations

import json
import logging

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .bridge_state import TOKEN_OK, BridgeState, parse_client_ip

logger = logging.getLogger(__name__)

INNER_PATH = "/mcp"


async def _reply(send: Send, status: int, body: dict, extra: list[tuple[bytes, bytes]] = ()) -> None:
    payload = json.dumps(body, ensure_ascii=True).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        (b"cache-control", b"no-store"),
        *extra,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


class BridgeGate:
    def __init__(self, app: ASGIApp, state: BridgeState, *, client_ip_header: str = "x-real-ip") -> None:
        self.app = app
        self.state = state
        self.client_ip_header = client_ip_header.lower()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # Lifespan must reach the MCP app so its session manager starts.
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        if scope["path"].rstrip("/") != f"/{self.state.secret_path}{INNER_PATH}":
            await _reply(send, 404, {"error": "not_found"})
            return
        headers = Headers(scope=scope)
        ip = parse_client_ip(headers.get(self.client_ip_header))
        if ip is None:
            await _reply(send, 403, {"error": "client_ip_unavailable"})
            return
        token = self.state.check_token(headers.get("authorization"))
        if not self.state.ip_allowed(ip):
            self.state.note_denied(ip, token)
            logger.warning("bridge: denied unauthorized client ip %s (token %s)", ip, token)
            await _reply(send, 403, {
                "error": "ip_not_authorized",
                "ip": ip,
                "hint": "Ask the owner to approve this IP on the local bridge admin page, then retry.",
            })
            return
        if token != TOKEN_OK:
            await _reply(send, 401, {"error": f"token_{token}"}, [(b"www-authenticate", b"Bearer")])
            return
        inner = dict(scope, path=INNER_PATH, raw_path=INNER_PATH.encode())
        await self.app(inner, receive, send)
