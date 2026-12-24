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
from sqlalchemy import select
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
        u = urlparse(configured)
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


async def user_for(db: AsyncSession, token: str, expected_resource: str) -> User | None:
    """The user an MCP access token signs in, if it is valid for this resource and its grant stands."""
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=[ALGO], audience=expected_resource)
        gid = uuid.UUID(payload["gid"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None
    if payload.get("typ") != "mcp":
        return None
    grant = await db.get(OAuthGrant, gid)
    if grant is None or aware(grant.expires_at) <= utcnow() or grant.user is None or not grant.user.is_active:
        return None
    now = utcnow()
    if grant.last_used_at is None or now - aware(grant.last_used_at) > TOUCH_EVERY:
        grant.last_used_at = now
        await db.commit()
    return grant.user


# --------------------------------------------------------------------------- authorization requests
def sign_request(fields: dict) -> str:
    """The pending authorization request, carried by the consent page (signed, short-lived)."""
    payload = fields | {"typ": "oauth_request", "exp": utcnow() + REQUEST_TTL}
    return jwt.encode(payload, get_settings().secret_key, algorithm=ALGO)


def read_request(token: str) -> dict | None:
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=[ALGO])
    except jwt.PyJWTError:
        return None
    return payload if payload.get("typ") == "oauth_request" else None


# --------------------------------------------------------------------------- redirect URIs
def redirect_uri_ok(uri: str) -> bool:
    """HTTPS, http on this computer (native apps), or an app's own scheme; never a fragment."""
    try:
        u = urlparse(uri)
    except ValueError:
        return False
    if u.fragment or not u.scheme or len(uri) > 2000:
        return False
    if u.scheme == "https":
        return bool(u.hostname)
    if u.scheme == "http":
        return u.hostname in LOCAL_HOSTS
    return u.scheme.lower() not in {"javascript", "data", "file", "vbscript", "about", "blob"} and "." in u.scheme


def redirect_matches(registered: list[str], uri: str) -> bool:
    """Exact match; on loopback, any port (RFC 8252 §7.3: native apps pick theirs at run time)."""
    if uri in registered:
        return True
    u = urlparse(uri)
    if u.scheme != "http" or u.hostname not in LOCAL_HOSTS:
        return False
    for r in registered:
        v = urlparse(r)
        if (v.scheme, v.hostname, v.path, v.query) == (u.scheme, u.hostname, u.path, u.query):
            return True
    return False


# --------------------------------------------------------------------------- client metadata documents
class MetadataError(Exception):
    pass


def is_metadata_client_id(client_id: str) -> bool:
    u = urlparse(client_id)
    return u.scheme == "https" and bool(u.hostname) and u.path not in ("", "/")


def _public_address(host: str, port: int) -> None:
    """Refuse hosts that resolve to this network (the document is fetched from the server)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise MetadataError("cannot resolve the client's host") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise MetadataError("the client's host is not a public address")


async def fetch_client_metadata(client_id: str) -> dict:
    """The client metadata document whose URL is the client_id (checked, at most 64 kB)."""
    mount = next((t for p, t in METADATA_MOUNTS.items() if client_id.startswith(p)), None)
    u = urlparse(client_id)
    if mount is None:
        import anyio.to_thread
        await anyio.to_thread.run_sync(_public_address, u.hostname, u.port or 443)
    try:
        async with httpx.AsyncClient(transport=mount, timeout=5, follow_redirects=False, trust_env=False) as http:
            async with http.stream("GET", client_id, headers={"Accept": "application/json"}) as r:
                if mount is None:  # the address actually reached (the name may have changed since)
                    stream = r.extensions.get("network_stream")
                    peer = stream.get_extra_info("server_addr") if stream is not None else None
                    if not peer or not ipaddress.ip_address(peer[0]).is_global:
                        raise MetadataError("the client's host is not a public address")
                if r.status_code != 200:
                    raise MetadataError(f"the client metadata document answered {r.status_code}")
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > 64 * 1024:
                        raise MetadataError("the client metadata document is too large")
    except httpx.HTTPError as e:
        raise MetadataError("cannot fetch the client metadata document") from e
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise MetadataError("the client metadata document is not JSON") from e
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise MetadataError("the client metadata document names another client_id")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(x, str) and redirect_uri_ok(x) for x in uris):
        raise MetadataError("the client metadata document has no valid redirect_uris")
    if doc.get("token_endpoint_auth_method", "none") != "none":
        raise MetadataError("only public clients (token_endpoint_auth_method none) may use a metadata document")
    return doc
