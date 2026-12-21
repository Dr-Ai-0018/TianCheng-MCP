"""Optional HTTP bridge: serve the MCP tools over Streamable HTTP behind a public reverse proxy.

Every request must come from a temporarily authorized client IP and carry the
bridge Bearer token. Both are managed on a loopback-only admin page.
"""
