"""CORS for the MCP endpoints, so MCP clients running in a web page can sign in and call tools (#39).

The MCP sign-in endpoints and /api/mcp answer any origin, without credentials. They never read
cookies: a client proves itself with a bearer token, a PKCE verifier or its client secret, so
another site's page gains nothing from calling them that it does not already hold. Every other
route keeps the credentialed CORS rule for FLOWFORGE_CORS_ORIGINS (main.py).

/oauth/authorize and /connect are page navigations, not fetches, and need no CORS.
"""
from __future__ import annotations

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# path -> methods a page may call. /api/mcp also answers GET and DELETE (405: stateless server).
PUBLIC = {
    "/.well-known/oauth-protected-resource": "GET",
    "/.well-known/oauth-protected-resource/api/mcp": "GET",
    "/.well-known/oauth-authorization-server": "GET",
    "/oauth/register": "POST",
    "/oauth/token": "POST",
    "/oauth/revoke": "POST",
    "/api/mcp": "GET, POST, DELETE",
}
ALLOW_HEADERS = "Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id, Last-Event-ID"
# WWW-Authenticate: a client reads where to sign in from the 401 of /api/mcp.
EXPOSE_HEADERS = "WWW-Authenticate, Mcp-Session-Id, MCP-Protocol-Version"
MAX_AGE = "86400"


class PublicCORS:
    """Outermost middleware: answers preflights for PUBLIC itself, and marks their answers
    `Access-Control-Allow-Origin: *`. It hides the Origin header from the credentialed CORS
    middleware further in, so a listed origin never gets `Allow-Credentials` on these paths."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        methods = PUBLIC.get(scope["path"]) if scope["type"] == "http" else None
        if methods is None or "origin" not in (headers := Headers(scope=scope)):
            return await self.app(scope, receive, send)

        if scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            await send({"type": "http.response.start", "status": 204, "headers": [
                (b"access-control-allow-origin", b"*"),
                (b"access-control-allow-methods", f"{methods}, OPTIONS".encode()),
                (b"access-control-allow-headers", ALLOW_HEADERS.encode()),
                (b"access-control-max-age", MAX_AGE.encode()),
            ]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_marked(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["Access-Control-Allow-Origin"] = "*"
                h["Access-Control-Expose-Headers"] = EXPOSE_HEADERS
            await send(message)

        inner = dict(scope, headers=[(k, v) for k, v in scope["headers"] if k != b"origin"])
        await self.app(inner, receive, send_marked)
