"""Serve the control plane UI as static files for fixture mode (development only).

Open ``http://127.0.0.1:<port>/?source=fixture&s=running`` (scenarios:
firstrun, stopped, running, fault, unobserved).  Binds 127.0.0.1 only and serves nothing
but ``src/tiancheng_mcp/control_api/web``; the real control plane never serves
the fixture bundle.  Python's default MIME table maps ``.mjs`` to text/plain
on Windows, which browsers refuse for module scripts, hence this script.
"""
from __future__ import annotations

import argparse
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "src" / "tiancheng_mcp" / "control_api" / "web"


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".mjs": "text/javascript", ".css": "text/css",
                      ".html": "text/html"}

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8734)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), functools.partial(Handler, directory=str(WEB)))
    print(f"fixture UI: http://127.0.0.1:{args.port}/?source=fixture&s=running", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
