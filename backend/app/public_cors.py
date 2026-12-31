"""CORS for the MCP endpoints, so MCP clients running in a web page can sign in and call tools (#39).

Two rules:
- The sign-in endpoints (the /.well-known/… metadata, /oauth/register, /oauth/token,
  /oauth/revoke) answer any origin, without credentials. They never read cookies: a client proves
  itself with a PKCE verifier, a refresh token or its client secret.
- /api/mcp checks Origin, as the MCP Streamable HTTP transport requires against DNS rebinding.
  A request with no Origin (a native client) passes. One from Flowforge's own public origin, from
  FLOWFORGE_MCP_ORIGINS or, when no public address is set, from a page on this computer (localhost)
  passes too and may read the answer. Any other origin gets 403 before the MCP handler runs.

Every other route keeps the credentialed CORS rule for FLOWFORGE_CORS_ORIGINS (main.py). The
Origin header is hidden from it on these paths, so they never answer with credentials.
/oauth/authorize and /connect are page navigations, not fetches, and need no CORS.
"""
from __future__ import annotations

import idna
import ipaddress
import json
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import get_settings
from .oauth import LOCAL_HOSTS

# path -> methods a page may call
OPEN = {
    "/.well-known/oauth-protected-resource": "GET",
    "/.well-known/oauth-protected-resource/api/mcp": "GET",
    "/.well-known/oauth-authorization-server": "GET",
    "/oauth/register": "POST",
    "/oauth/token": "POST",
    "/oauth/revoke": "POST",
}
MCP = "/api/mcp"
MCP_METHODS = "GET, POST, DELETE"  # GET and DELETE answer 405: the server is stateless
ALLOW_HEADERS = "Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id, Last-Event-ID"
# WWW-Authenticate: a client reads where to sign in from the 401 of /api/mcp.
EXPOSE_HEADERS = "WWW-Authenticate, Mcp-Session-Id, MCP-Protocol-Version"
MAX_AGE = "86400"


def _origin(value: str) -> str | None:
    """scheme://host[:port], lower case, default port left out; None if it is not one."""
    try:
        u = urlsplit(value.strip().rstrip("/"))
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query or u.fragment or u.username:
        return None
    raw_host = u.hostname
    if ":" in raw_host:
        try:
            host = f"[{ipaddress.IPv6Address(raw_host).compressed}]"
        except ValueError:
            return None
    else:
        try:
            host = idna.encode(raw_host, uts46=True, transitional=False).decode("ascii")
        except idna.IDNAError:
            return None
    default = {"http": 80, "https": 443}[u.scheme]
    return f"{u.scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def mcp_origin_allowed(origin: str) -> bool:
    """Whether a page at this origin may call /api/mcp. Never decided from Host: a page reaching
    Flowforge through DNS rebinding sends its own name there as well."""
    o = _origin(origin)
    if o is None:
        return False
    settings = get_settings()
    configured = settings.public_url.strip()
    if (configured and o == _origin(configured)) or o in {_origin(x) for x in settings.mcp_origins}:
        return True
    # Without a public address Flowforge is reached on this computer (oauth.issuer): pages there may.
    return not configured and urlsplit(o).hostname in LOCAL_HOSTS


class PublicCORS:
    """Outermost middleware: answers preflights for these paths itself and marks their answers
    readable, then hides Origin from the credentialed CORS middleware further in."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"] if scope["type"] == "http" else None
        if path not in OPEN and path != MCP:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is None:  # not from a web page: nothing to allow or refuse
            return await self.app(scope, receive, send)

        if path == MCP:
            if not mcp_origin_allowed(origin):
                body = json.dumps({"error": "origin_not_allowed",
                                   "error_description": "this web page may not call Flowforge's MCP server "
                                                        "(an administrator can add it to FLOWFORGE_MCP_ORIGINS)"}).encode()
                await send({"type": "http.response.start", "status": 403, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"vary", b"Origin")]})
                await send({"type": "http.response.body", "body": body})
                return
            allow_origin, methods, vary = origin, MCP_METHODS, True
        else:
            allow_origin, methods, vary = "*", OPEN[path], False

        if scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            answer = [(b"access-control-allow-origin", allow_origin.encode()),
                      (b"access-control-allow-methods", f"{methods}, OPTIONS".encode()),
                      (b"access-control-allow-headers", ALLOW_HEADERS.encode()),
                      (b"access-control-max-age", MAX_AGE.encode())]
            if vary:
                answer.append((b"vary", b"Origin"))
            await send({"type": "http.response.start", "status": 204, "headers": answer})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_marked(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["Access-Control-Allow-Origin"] = allow_origin
                h["Access-Control-Expose-Headers"] = EXPOSE_HEADERS
                if vary:
                    h.add_vary_header("Origin")
            await send(message)

        inner = dict(scope, headers=[(k, v) for k, v in scope["headers"] if k != b"origin"])
        await self.app(inner, receive, send_marked)
