"""Run the MCP tools over stateless Streamable HTTP plus the local bridge admin page.

Both listeners bind 127.0.0.1 only. The MCP listener is what the tunnel
forwards; the admin listener is never forwarded.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
from pathlib import Path
import signal

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from .bridge_admin import build_admin_app
from .bridge_gate import INNER_PATH, BridgeGate
from .bridge_state import BridgeState

logger = logging.getLogger(__name__)
LOOPBACK = "127.0.0.1"


@dataclass(frozen=True)
class BridgeSettings:
    state_directory: Path
    port: int = 18765
    admin_port: int = 18766
    public_hosts: tuple[str, ...] = field(default_factory=tuple)
    client_ip_header: str = "x-real-ip"

    def __post_init__(self) -> None:
        for port in (self.port, self.admin_port):
            if not 1024 <= port <= 65535:
                raise ValueError("Bridge ports must be between 1024 and 65535")
        if self.port == self.admin_port:
            raise ValueError("Bridge and admin ports must differ")
        for host in self.public_hosts:
            if not host or any(c in host for c in "/:* \t"):
                raise ValueError(f"Public host must be a bare domain name: {host!r}")


def transport_security(settings: BridgeSettings) -> TransportSecuritySettings:
    loopback = [f"{LOOPBACK}:{settings.port}", f"localhost:{settings.port}"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[*settings.public_hosts, *loopback],
        allowed_origins=[f"https://{host}" for host in settings.public_hosts],
    )


def build_bridge_app(server: MCPServer, state: BridgeState, settings: BridgeSettings) -> ASGIApp:
    app = server.streamable_http_app(
        streamable_http_path=INNER_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=transport_security(settings),
        host=LOOPBACK,
    )
    return BridgeGate(app, state, client_ip_header=settings.client_ip_header)


def _quiet_server(app: ASGIApp, port: int):
    import uvicorn

    class _Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):  # one handler below stops both listeners
            yield

    config = uvicorn.Config(
        app, host=LOOPBACK, port=port, log_config=None, access_log=False,
        server_header=False, proxy_headers=False, lifespan="auto",
    )
    return _Server(config)


def run_bridge(server: MCPServer, settings: BridgeSettings) -> None:
    state = BridgeState(settings.state_directory)
    public_host = settings.public_hosts[0] if settings.public_hosts else None
    servers = [
        _quiet_server(build_bridge_app(server, state, settings), settings.port),
        _quiet_server(build_admin_app(state, admin_port=settings.admin_port, public_host=public_host),
                      settings.admin_port),
    ]

    def stop(*_):
        for item in servers:
            item.should_exit = True

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    logger.warning(
        "bridge: MCP on http://%s:%d/<secret>/mcp, admin page on http://%s:%d/",
        LOOPBACK, settings.port, LOOPBACK, settings.admin_port,
    )

    async def serve_all() -> None:
        tasks = [asyncio.create_task(item.serve()) for item in servers]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        stop()  # one listener failed to bind or stopped: take the other down too
        await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            if task.exception() is not None:
                raise task.exception()

    asyncio.run(serve_all())
    if any(not item.started for item in servers):
        raise SystemExit("bridge: a listener failed to start (port in use?)")
