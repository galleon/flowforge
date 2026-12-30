"""MCP sign-in with OAuth (#20): Flowforge is its own authorization server for its MCP server.

Follows the MCP authorization specification (2025-11-25): protected resource metadata (RFC 9728),
authorization server metadata (RFC 8414), OAuth 2.1 authorization code with PKCE (S256 only),
resource indicators (RFC 8707), dynamic client registration (RFC 7591) and client ID metadata
documents. Access tokens are short JWTs for the MCP resource only; refresh tokens are rotated and
belong to a grant (a "connected app") that the user or an admin can delete.

The issuer is FLOWFORGE_PUBLIC_URL; with none set, only a Flowforge reached on this computer
(localhost) offers OAuth. A public address must be HTTPS.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import secrets
import socket
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
import jwt
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import OAuthGrant, User
from .security import ALGO

SCOPE = "mcp"
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)  # since the last refresh
CODE_TTL = timedelta(minutes=5)
REQUEST_TTL = timedelta(minutes=15)  # to sign in and consent
TOUCH_EVERY = timedelta(minutes=5)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Tests serve client metadata documents in-process: {url prefix: httpx transport}.
METADATA_MOUNTS: dict[str, httpx.AsyncBaseTransport] = {}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


async def issuer(request: Request) -> str | None:
    """Flowforge's public address, the OAuth issuer; None when OAuth is not offered.

    FLOWFORGE_PUBLIC_URL (https, or http on localhost). Without it, only someone on this computer
    or its private network opening Flowforge as localhost: forwarded headers count only from a
    trusted proxy (FLOWFORGE_FORWARDED_FROM), and the caller's address decides, not its Host."""
    from .routers.chat import _client, _trusted_peers

    configured = get_settings().public_url.strip().rstrip("/")
    if configured:
        try:
            u = urlparse(configured)
            if (not u.hostname or u.username is not None or u.port == 0 or u.path or u.params
                    or "?" in configured or "#" in configured):
                return None
        except ValueError:
            return None
        return configured if u.scheme == "https" or (u.scheme == "http" and u.hostname in LOCAL_HOSTS) else None
    peer = request.client.host if request.client else ""
    try:
        trusted = any(ipaddress.ip_address(peer) in n for n in await _trusted_peers())
    except ValueError:
        trusted = False
    proto = (request.headers.get("x-forwarded-proto") if trusted else None) or request.url.scheme
    host = (request.headers.get("x-forwarded-host") if trusted else None) or request.headers.get("host") or request.url.netloc
    base = f"{proto}://{host}"
    if proto != "http" or urlparse(base).hostname not in LOCAL_HOSTS:
        return None
    try:
        caller = ipaddress.ip_address(await _client(request))
    except ValueError:
        return None
    return base if caller.is_loopback or caller.is_private else None


def resource(base: str) -> str:
    return f"{base}/api/mcp"


def resource_metadata_url(base: str) -> str:
    return f"{base}/.well-known/oauth-protected-resource/api/mcp"


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return secrets.compare_digest(computed, challenge)


# --------------------------------------------------------------------------- tokens
def access_token(grant: OAuthGrant, iss: str) -> str:
    now = utcnow()
    payload = {"typ": "mcp", "sub": str(grant.user_id), "gid": str(grant.id), "aud": grant.resource,
               "iss": iss, "scope": grant.scope, "iat": now, "exp": now + ACCESS_TTL}
    return jwt.encode(payload, get_settings().secret_key, algorithm=ALGO)


def is_mcp_token(token: str) -> bool:
    try:
        return jwt.decode(token, options={"verify_signature": False}).get("typ") == "mcp"
    except jwt.PyJWTError:
        return False


async def user_for(db: AsyncSession, token: str, base: str) -> User | None:
    """The user an MCP access token signs in, if it is valid for this resource and its grant stands."""
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=[ALGO], audience=resource(base),
                             issuer=base, options={"require": ["iss", "exp", "sub"]})
        gid = uuid.UUID(payload["gid"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None
    if payload.get("typ") != "mcp" or payload.get("scope") != SCOPE:
        return None
    grant = await db.get(OAuthGrant, gid)
    if (grant is None or grant.resource != resource(base) or grant.scope != SCOPE
            or str(grant.user_id) != payload["sub"] or grant.client.blocked
            or aware(grant.expires_at) <= utcnow() or grant.user is None or not grant.user.is_active):
        return None
    now = utcnow()
    if grant.last_used_at is None or now - aware(grant.last_used_at) > TOUCH_EVERY:
        grant.last_used_at = now
        await db.commit()
    return grant.user


# --------------------------------------------------------------------------- redirect URIs
def redirect_uri_ok(uri: str) -> bool:
    """HTTPS, http on this computer (native apps), or an app's own scheme; never a fragment."""
    try:
        u = urlparse(uri)
        _ = u.port
    except ValueError:
        return False
    if "#" in uri or "\x00" in uri or u.username is not None or not u.scheme or len(uri) > 2000:
        return False
    if u.scheme == "https":
        return bool(u.hostname)
    if u.scheme == "http":
        return u.hostname in LOCAL_HOSTS
    # Native callbacks include both reverse-domain schemes and cursor://… .
    if u.scheme in {"javascript", "data", "file", "vbscript", "about", "blob", "intent", "view-source"}:
        return False
    return "." in u.scheme or bool(u.hostname or u.path.startswith("/"))


def valid_redirects(uris: object) -> bool:
    return (isinstance(uris, list) and 1 <= len(uris) <= 10
            and all(isinstance(uri, str) and redirect_uri_ok(uri) for uri in uris))


def redirect_matches(registered: list[str], uri: str) -> bool:
    """Exact match; on loopback, any port (RFC 8252 §7.3: native apps pick theirs at run time)."""
    if not redirect_uri_ok(uri):
        return False
    if uri in registered:
        return True
    u = urlparse(uri)
    if u.scheme != "http" or u.hostname not in LOCAL_HOSTS:
        return False
    for r in registered:
        v = urlparse(r)
        if (v.scheme, v.hostname, v.path, v.params, v.query) == (u.scheme, u.hostname, u.path, u.params, u.query):
            return True
    return False


# --------------------------------------------------------------------------- client metadata documents
class MetadataError(Exception):
    pass


def is_metadata_client_id(client_id: str) -> bool:
    try:
        u = urlparse(client_id)
        return (u.scheme == "https" and bool(u.hostname) and u.username is None and u.port != 0
                and u.path not in ("", "/") and "#" not in client_id and len(client_id) <= 500)
    except ValueError:
        return False


def _public_addresses(host: str, port: int) -> list[str]:
    """Resolve once and validate every result before making any connections."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise MetadataError("cannot resolve the client's host") from e
    if not infos:
        raise MetadataError("cannot resolve the client's host")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise MetadataError("the client's host is not a public address")
    return list(dict.fromkeys(info[4][0] for info in infos))


async def _metadata_body(http: httpx.AsyncClient, url: httpx.URL, addresses: list[str]) -> bytes:
    headers = {"Accept": "application/json", "Host": url.netloc.decode("ascii")}
    extensions = {"sni_hostname": url.raw_host.decode("ascii")}
    for address in addresses:
        try:
            async with http.stream("GET", url.copy_with(host=address), headers=headers, extensions=extensions) as r:
                if r.status_code != 200:
                    raise MetadataError(f"the client metadata document answered {r.status_code}")
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    if len(body) + len(chunk) > 64 * 1024:
                        raise MetadataError("the client metadata document is too large")
                    body.extend(chunk)
                return bytes(body)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue  # e.g. this deployment has no IPv6 route
    raise MetadataError("cannot fetch the client metadata document")


async def fetch_client_metadata(client_id: str) -> dict:
    """Pin each connection to a checked address and retain the original TLS identity."""
    import anyio.to_thread

    mount = next((t for p, t in METADATA_MOUNTS.items() if client_id.startswith(p)), None)
    try:
        url = httpx.URL(client_id)
        hostname = url.raw_host.decode("ascii")
        addresses = [hostname] if mount else await anyio.to_thread.run_sync(_public_addresses, hostname, url.port or 443)
        # Bound total connection and download time even for hosts with many records.
        async with asyncio.timeout(10), httpx.AsyncClient(transport=mount, timeout=5, follow_redirects=False,
                                                          trust_env=False) as http:
            body = await _metadata_body(http, url, addresses)
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise MetadataError("cannot fetch the client metadata document") from e
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise MetadataError("the client metadata document is not JSON") from e
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise MetadataError("the client metadata document names another client_id")
    uris = doc.get("redirect_uris")
    if not valid_redirects(uris):
        raise MetadataError("the client metadata document must list 1 to 10 valid redirect_uris")
    if doc.get("token_endpoint_auth_method", "none") != "none":
        raise MetadataError("only public clients (token_endpoint_auth_method none) may use a metadata document")
    return doc
