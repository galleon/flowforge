"""MCP sign-in with OAuth (#20): metadata, client registration, authorize + consent, tokens,
connected apps (Account page) and clients (admin). The protocol is in app/oauth.py."""
from __future__ import annotations

import base64
import html
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import oauth
from ..db import get_db
from ..deps import current_user, require
from ..models import OAuthClient, OAuthCode, OAuthGrant, OAuthRequest, Role, User
from .chat import _client as _address, _limit

public = APIRouter(tags=["oauth"])  # at the root: /.well-known/…, /oauth/…
router = APIRouter(tags=["oauth"])  # under /api

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
REGISTRATIONS = (20, 3600)  # new clients per hour from one address (in memory, per API process)
METADATA_FETCHES = (60, 3600)  # client metadata documents fetched per hour for one address


async def _base(request: Request) -> str:
    base = await oauth.issuer(request)
    if base is None:
        raise HTTPException(404, "MCP sign-in is off: set FLOWFORGE_PUBLIC_URL to an HTTPS origin without a path, query or fragment")
    return base


# --------------------------------------------------------------------------- metadata
def _resource_metadata(base: str) -> dict:
    return {"resource": oauth.resource(base), "authorization_servers": [base], "scopes_supported": [oauth.SCOPE],
            "bearer_methods_supported": ["header"], "resource_name": "Flowforge"}


@public.get("/.well-known/oauth-protected-resource/api/mcp")
@public.get("/.well-known/oauth-protected-resource")
async def protected_resource(request: Request):
    return _resource_metadata(await _base(request))


@public.get("/.well-known/oauth-authorization-server")
async def authorization_server(request: Request):
    base = await _base(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": [oauth.SCOPE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


# --------------------------------------------------------------------------- registration
def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status, headers=NO_STORE)


_last_prune: datetime | None = None


async def _prune(db: AsyncSession, *, force: bool = False) -> None:
    """Forget what has run out: codes, grants, and registrations never connected within a day.

    A client that was connected once is kept: it still holds its client_id, to sign in again later."""
    global _last_prune
    now = oauth.utcnow()
    if not force and _last_prune and timedelta(0) <= now - _last_prune < timedelta(hours=1):
        return
    await db.execute(delete(OAuthRequest).where(OAuthRequest.expires_at <= now))
    await db.execute(delete(OAuthCode).where(OAuthCode.expires_at < now))
    await db.execute(delete(OAuthGrant).where(OAuthGrant.expires_at < now))
    await db.execute(delete(OAuthClient).where(OAuthClient.created_at < now - timedelta(days=1),
                                               OAuthClient.connected_at.is_(None), OAuthClient.blocked.is_(False),
                                               OAuthClient.id.not_in(select(OAuthCode.client_id)),
                                               OAuthClient.id.not_in(select(OAuthRequest.client_id))))
    await db.commit()
    _last_prune = now


@public.post("/oauth/register", status_code=201)
async def register(request: Request, db: AsyncSession = Depends(get_db)):
    """Dynamic client registration (RFC 7591)."""
    await _base(request)
    _limit(f"oauth-register:{await _address(request)}", REGISTRATIONS, "app registrations")
    try:
        body = await request.json()
    except ValueError:
        return _oauth_error("invalid_client_metadata", "the body is not JSON")
    if not isinstance(body, dict):
        return _oauth_error("invalid_client_metadata", "the body is not a JSON object")
    uris = body.get("redirect_uris")
    if not oauth.valid_redirects(uris):
        return _oauth_error("invalid_redirect_uri", "redirect_uris: 1 to 10 https URLs, http on localhost, or an app's own scheme")
    method = body.get("token_endpoint_auth_method", "client_secret_basic")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        return _oauth_error("invalid_client_metadata", f"token_endpoint_auth_method {method!r} is not supported")
    for field, allowed in (("grant_types", ("authorization_code", "refresh_token")), ("response_types", ("code",))):
        values = body.get(field, [allowed[0]])
        if not isinstance(values, list) or not values or not all(v in allowed for v in values):
            return _oauth_error("invalid_client_metadata", f"invalid {field}")
    name = body.get("client_name") if isinstance(body.get("client_name"), str) else ""
    name = " ".join(name.split())[:200] or urlparse(uris[0]).hostname or "An unnamed app"
    client_uri = body.get("client_uri") if isinstance(body.get("client_uri"), str) else None
    if client_uri and (not client_uri.startswith("https://") or not oauth.redirect_uri_ok(client_uri) or len(client_uri) > 500):
        client_uri = None

    await _prune(db, force=True)
    secret = oauth.new_secret("ffcs_") if method != "none" else None
    client = OAuthClient(id="ffc_" + uuid.uuid4().hex, name=name, client_uri=client_uri, redirect_uris=uris,
                         secret_hash=oauth.digest(secret) if secret else None, auth_method=method,
                         from_metadata=False, created_at=oauth.utcnow())
    db.add(client)
    await db.commit()
    out: dict[str, Any] = {
        "client_id": client.id, "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": name, "redirect_uris": uris, "token_endpoint_auth_method": method,
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "scope": oauth.SCOPE,
    }
    if client_uri:
        out["client_uri"] = client_uri
    if secret:
        out |= {"client_secret": secret, "client_secret_expires_at": 0}
    return JSONResponse(out, 201, headers=NO_STORE)


# --------------------------------------------------------------------------- authorize
def _error_page(message: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Flowforge sign-in</title><body style='font-family:system-ui;max-width:36rem;margin:4rem auto;padding:0 1rem'>"
        f"<h1>This app cannot sign in</h1><p>{html.escape(message)}</p>"
        "<p>Ask whoever runs the app, or connect it again from the start.</p></body>", status)


def _back(redirect_uri: str, params: dict) -> str:
    sep = "&" if urlparse(redirect_uri).query else "?"
    return redirect_uri + sep + urlencode({k: v for k, v in params.items() if v is not None})


async def _client(db: AsyncSession, client_id: str) -> OAuthClient | None:
    """A registered client, or one known by its metadata document (fetched again, then kept)."""
    existing = await db.get(OAuthClient, client_id)
    if existing and existing.blocked:
        raise oauth.MetadataError("this app was blocked by the administrator")
    if not oauth.is_metadata_client_id(client_id):
        return existing
    # Do not keep a database connection checked out during the network request.
    await db.rollback()
    doc = await oauth.fetch_client_metadata(client_id)
    existing = await db.get(OAuthClient, client_id)
    if existing and existing.blocked:
        return existing
    client = existing or OAuthClient(id=client_id, created_at=oauth.utcnow(),
                                     from_metadata=True, auth_method="none")
    name = doc.get("client_name") if isinstance(doc.get("client_name"), str) else ""
    client.name = " ".join(name.split())[:200] or urlparse(client_id).hostname
    uri = doc.get("client_uri")
    client.client_uri = uri if isinstance(uri, str) and uri.startswith("https://") and len(uri) <= 500 else None
    client.redirect_uris = doc["redirect_uris"]
    db.add(client)
    try:
        await db.commit()
    except IntegrityError:  # another request stored it at the same moment, from the same document
        await db.rollback()
        return await db.get(OAuthClient, client_id)
    return client


@public.get("/oauth/authorize")
async def authorize(request: Request, db: AsyncSession = Depends(get_db)):
    base = await _base(request)
    q = request.query_params
    client_id = q.get("client_id") or ""
    if len(client_id) > 500 or any("\x00" in value for value in q.values()):
        return _error_page("Invalid client_id")
    if oauth.is_metadata_client_id(client_id):
        _limit(f"oauth-metadata:{await _address(request)}", METADATA_FETCHES, "sign-in attempts")
    try:
        client = await _client(db, client_id) if client_id else None
    except oauth.MetadataError as e:
        return _error_page(f"Its client metadata document was refused: {e}.")
    if client is None or client.blocked:
        return _error_page("Flowforge does not know this app (no such client_id).")
    redirect_uri = q.get("redirect_uri") or (client.redirect_uris[0] if len(client.redirect_uris) == 1 else "")
    if not redirect_uri or not oauth.redirect_matches(client.redirect_uris, redirect_uri):
        return _error_page("The address it asked to return to is not one the app registered.")

    state = q.get("state")

    def fail(error: str, description: str):
        return RedirectResponse(_back(redirect_uri, {"error": error, "error_description": description,
                                                      "state": state, "iss": base}), 302)

    if q.get("response_type") != "code":
        return fail("unsupported_response_type", "response_type must be code")
    challenge = q.get("code_challenge") or ""
    if q.get("code_challenge_method") != "S256" or len(challenge) != 43 or not challenge.isascii():
        return fail("invalid_request", "PKCE is required: code_challenge with code_challenge_method S256")
    wanted = q.get("resource")
    if wanted is not None and wanted.rstrip("/") != oauth.resource(base):
        return fail("invalid_target", f"the only resource is {oauth.resource(base)}")
    _limit(f"oauth-consent:{await _address(request)}", (120, 3600), "sign-in requests")
    handle = oauth.new_secret("ffreq_")
    fields = {"redirect_uri": redirect_uri, "redirect_given": "redirect_uri" in q, "code_challenge": challenge,
              "state": state, "iss": base, "resource": oauth.resource(base)}
    db.add(OAuthRequest(token_hash=oauth.digest(handle), client_id=client.id, fields=fields,
                        expires_at=oauth.utcnow() + oauth.REQUEST_TTL))
    await db.commit()
    await _prune(db)
    return RedirectResponse(f"{base}/connect?{urlencode({'request': handle})}", 302)


class ConsentIn(BaseModel):
    approve: bool
    user_id: uuid.UUID  # the account the page showed: another tab may have switched since


# PostgreSQL FOR KEY SHARE allows concurrent users of the same app while
# ordering consent and token issuance against the administrator's FOR UPDATE.
_CLIENT_LOCK = {"read": True, "key_share": True}


async def _pending(db: AsyncSession, token: str) -> tuple[dict, OAuthClient]:
    pending = await db.get(OAuthRequest, oauth.digest(token))
    client = await db.get(OAuthClient, pending.client_id, with_for_update=_CLIENT_LOCK) if pending else None
    if not pending or not client or client.blocked or oauth.aware(pending.expires_at) <= oauth.utcnow():
        raise HTTPException(404, "this sign-in request has expired: start again from the app")
    return pending.fields, client


@router.get("/oauth/requests/{token}")
async def consent_details(token: str, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """What the consent page shows: which app, where it sends you back, as whom."""
    req, client = await _pending(db, token)
    u = urlparse(req["redirect_uri"])
    return {"client_name": client.name, "client_uri": client.client_uri, "client_id": client.id,
            "verified_by_url": client.from_metadata, "redirect_host": u.hostname or u.scheme,
            "user": user.email, "user_id": str(user.id), "role": user.role.value}


@router.post("/oauth/requests/{token}")
async def consent(token: str, body: ConsentIn, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    req, client = await _pending(db, token)
    if body.user_id != user.id:  # left unanswered: the page shows the account now signed in, to answer again
        raise HTTPException(409, f"you are now signed in as {user.email}: check the page and answer again")
    consumed = await db.execute(delete(OAuthRequest).where(OAuthRequest.token_hash == oauth.digest(token),
                                                           OAuthRequest.expires_at > oauth.utcnow()))
    if consumed.rowcount != 1:
        raise HTTPException(404, "sign-in request already answered")
    if not body.approve:
        await db.commit()
        return {"redirect": _back(req["redirect_uri"], {"error": "access_denied", "error_description": "the user said no",
                                                        "state": req.get("state"), "iss": req["iss"]})}
    code = oauth.new_secret("ffac_")
    db.add(OAuthCode(code_hash=oauth.digest(code), client_id=client.id, user_id=user.id,
                     redirect_uri=req["redirect_uri"] if req.get("redirect_given", True) else None,
                     code_challenge=req["code_challenge"], resource=req["resource"], scope=oauth.SCOPE,
                     expires_at=oauth.utcnow() + oauth.CODE_TTL))
    await db.commit()
    return {"redirect": _back(req["redirect_uri"], {"code": code, "state": req.get("state"), "iss": req["iss"]})}


# --------------------------------------------------------------------------- token
async def _authenticate(request: Request, form, db: AsyncSession) -> OAuthClient | JSONResponse:
    if any(not isinstance(value, str) for _, value in form.multi_items()):
        await form.close()
        return _oauth_error("invalid_request", "OAuth form fields must be text")
    client_id, secret = form.get("client_id"), form.get("client_secret")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            cid, _, sec = base64.b64decode(auth[6:]).decode().partition(":")
            client_id, secret = unquote(cid), unquote(sec)
        except (ValueError, UnicodeDecodeError):
            return _oauth_error("invalid_client", "malformed Basic credentials", 401)
    if not isinstance(client_id, str) or len(client_id) > 500 or "\x00" in client_id:
        return _oauth_error("invalid_client", "invalid client id", 401)
    client = await db.get(OAuthClient, client_id, with_for_update=_CLIENT_LOCK)
    if client is None or client.blocked:
        return _oauth_error("invalid_client", "unknown client", 401)
    if client.secret_hash and not (secret and secrets.compare_digest(oauth.digest(secret), client.secret_hash)):
        return _oauth_error("invalid_client", "wrong or missing client secret", 401)
    return client


def _tokens(grant: OAuthGrant, refresh: str, iss: str) -> JSONResponse:
    return JSONResponse({"access_token": oauth.access_token(grant, iss), "token_type": "Bearer",
                         "expires_in": int(oauth.ACCESS_TTL.total_seconds()), "refresh_token": refresh,
                         "scope": grant.scope}, headers=NO_STORE)


@public.post("/oauth/token")
async def token(request: Request, db: AsyncSession = Depends(get_db)):
    base = await _base(request)
    form = await request.form()
    client = await _authenticate(request, form, db)
    if isinstance(client, JSONResponse):
        return client
    wanted = form.get("resource")
    if wanted is not None and wanted.rstrip("/") != oauth.resource(base):
        return _oauth_error("invalid_target", f"the only resource is {oauth.resource(base)}")
    now = oauth.utcnow()
    grant_type = form.get("grant_type")

    if grant_type == "authorization_code":
        # Taken in one statement: of two requests with the same code, only one gets it.
        code_hash = oauth.digest(form.get("code") or "")
        code = (await db.execute(
            delete(OAuthCode).where(OAuthCode.code_hash == code_hash,
                                    OAuthCode.client_id == client.id)
            .returning(OAuthCode.user_id, OAuthCode.redirect_uri, OAuthCode.code_challenge, OAuthCode.resource,
                       OAuthCode.scope, OAuthCode.expires_at))).first()
        # Keep consumption and issuance in one transaction. A concurrent replay
        # waits for the grant to exist before revoking it.
        error = None
        if code is None:
            await db.execute(delete(OAuthGrant).where(OAuthGrant.client_id == client.id,
                                                       OAuthGrant.code_hash == code_hash))
            error = "the code is unknown, used or expired"
        elif oauth.aware(code.expires_at) <= now or code.resource != oauth.resource(base):
            error = "the code is expired or for another resource"
        elif code.redirect_uri is not None and form.get("redirect_uri") != code.redirect_uri:
            error = "redirect_uri differs from the authorization request"
        elif not oauth.pkce_ok(form.get("code_verifier") or "", code.code_challenge):
            error = "the code_verifier does not match the code_challenge"
        else:
            user = await db.get(User, code.user_id)
            if user is None or not user.is_active:
                error = "the user is disabled"
        if error:
            await db.commit()
            return _oauth_error("invalid_grant", error)
        refresh = oauth.new_secret("ffrt_")
        grant = OAuthGrant(code_hash=code_hash, client_id=client.id, user_id=user.id,
                           resource=code.resource, scope=code.scope,
                           refresh_hash=oauth.digest(refresh), created_at=now, last_used_at=now,
                           expires_at=now + oauth.REFRESH_TTL)
        db.add(grant)
        await db.execute(update(OAuthClient).where(OAuthClient.id == client.id, OAuthClient.connected_at.is_(None))
                         .values(connected_at=now))
        await db.commit()
        return _tokens(grant, refresh, base)

    if grant_type == "refresh_token":
        presented = oauth.digest(form.get("refresh_token") or "")
        grant = (await db.execute(select(OAuthGrant).where(OAuthGrant.refresh_hash == presented))).scalar_one_or_none()
        if grant is None:
            # An old refresh token used again: someone else may hold it. Sign the app out.
            reused = (await db.execute(select(OAuthGrant).where(OAuthGrant.previous_refresh_hash == presented))).scalar_one_or_none()
            if reused is not None:
                await db.delete(reused)
                await db.commit()
            return _oauth_error("invalid_grant", "the refresh token is unknown, used or revoked")
        if grant.client_id != client.id:
            # A different authenticated client has the secret. Revoke the whole grant.
            await db.execute(delete(OAuthGrant).where(OAuthGrant.id == grant.id))
            await db.commit()
            return _oauth_error("invalid_grant", "the refresh token is unknown, used or revoked")
        if grant.resource != oauth.resource(base) or oauth.aware(grant.expires_at) <= now or not grant.user.is_active:
            return _oauth_error("invalid_grant", "the refresh token is expired or not this client's")
        refresh = oauth.new_secret("ffrt_")
        # Rotated only if the token is still the current one: of two refreshes with it, one wins.
        rotated = await db.execute(
            update(OAuthGrant).where(OAuthGrant.id == grant.id, OAuthGrant.refresh_hash == presented)
            .values(previous_refresh_hash=presented, refresh_hash=oauth.digest(refresh),
                    expires_at=now + oauth.REFRESH_TTL, last_used_at=now)
            .execution_options(synchronize_session=False))
        if rotated.rowcount != 1:  # used again while being rotated: reuse, like any later use
            await db.execute(delete(OAuthGrant).where(OAuthGrant.id == grant.id))
            await db.commit()
            return _oauth_error("invalid_grant", "the refresh token is unknown, used or revoked")
        await db.commit()
        return _tokens(grant, refresh, base)

    return _oauth_error("unsupported_grant_type", "grant_type: authorization_code or refresh_token")


@public.post("/oauth/revoke")
async def revoke(request: Request, db: AsyncSession = Depends(get_db)):
    """Token revocation (RFC 7009): a refresh or access token signs its app out."""
    base = await _base(request)
    form = await request.form()
    client = await _authenticate(request, form, db)
    if isinstance(client, JSONResponse):
        return client
    value = form.get("token") or ""
    grant = (await db.execute(select(OAuthGrant).where(OAuthGrant.refresh_hash == oauth.digest(value)))).scalar_one_or_none()
    if grant is None and oauth.is_mcp_token(value):
        try:
            payload = oauth.jwt.decode(value, oauth.get_settings().secret_key, algorithms=[oauth.ALGO],
                                       audience=oauth.resource(base), options={"verify_exp": False})
            grant = await db.get(OAuthGrant, uuid.UUID(payload["gid"]))
        except (oauth.jwt.PyJWTError, KeyError, ValueError):
            grant = None
    if grant is not None and grant.client_id == client.id:
        await db.delete(grant)
        await db.commit()
    return JSONResponse({}, headers=NO_STORE)


# --------------------------------------------------------------------------- connected apps, clients
class ConnectedApp(BaseModel):
    client_id: str  # what disconnecting names: it stays the same whichever of the app's sign-ins come and go
    client_name: str
    client_uri: str | None
    created_at: datetime
    last_used_at: datetime | None


@router.get("/me/apps", response_model=list[ConnectedApp])
async def my_apps(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """One row per app, however many times it was connected (each sign-in from it is a grant)."""
    rows = (await db.execute(select(OAuthGrant).where(OAuthGrant.user_id == user.id,
                                                      OAuthGrant.expires_at > oauth.utcnow())
                             .order_by(OAuthGrant.created_at))).scalars()
    apps: dict[str, ConnectedApp] = {}
    for g in rows:
        a = apps.get(g.client_id)
        if a is None:
            apps[g.client_id] = ConnectedApp(client_id=g.client_id, client_name=g.client.name, client_uri=g.client.client_uri,
                                             created_at=g.created_at, last_used_at=g.last_used_at)
        elif g.last_used_at and (a.last_used_at is None or g.last_used_at > a.last_used_at):
            a.last_used_at = g.last_used_at
    return list(apps.values())


@router.delete("/me/apps", status_code=204)
async def disconnect(client_id: str, user_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                     user: User = Depends(current_user)):
    """Disconnect an app: every grant this user gave it, and every code approved but not yet exchanged.

    Codes go before grants: an exchange in progress holds its code's row, so the first delete waits
    for it and the second then sees its grant. The client row is locked as an admin's Block does it,
    for a consent in progress: it holds a key-share lock, so its new code exists before the delete
    runs, instead of being stored just after it.

    user_id is the account the page showed, as for consent: another tab may have signed in as
    someone else since, and the token sent is that account's."""
    if user_id != user.id:
        raise HTTPException(409, f"you are now signed in as {user.email}: check the page and try again")
    client = await db.get(OAuthClient, client_id, with_for_update=True)
    if client is None:
        raise HTTPException(404, "connected app not found")
    codes = await db.execute(delete(OAuthCode).where(OAuthCode.user_id == user.id, OAuthCode.client_id == client_id))
    grants = await db.execute(delete(OAuthGrant).where(OAuthGrant.user_id == user.id, OAuthGrant.client_id == client_id))
    await db.commit()
    if codes.rowcount == 0 and grants.rowcount == 0:
        raise HTTPException(404, "connected app not found")


class ClientOut(BaseModel):
    client_id: str
    name: str
    client_uri: str | None
    redirect_uris: list[str]
    verified_by_url: bool
    blocked: bool
    created_at: datetime
    users: int
    last_used_at: datetime | None


@router.get("/oauth/clients", response_model=list[ClientOut])
async def clients(db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.admin))):
    now = oauth.utcnow()
    stats = {cid: (n, last) for cid, n, last in (await db.execute(
        select(OAuthGrant.client_id, func.count(func.distinct(OAuthGrant.user_id)), func.max(OAuthGrant.last_used_at))
        .where(OAuthGrant.expires_at > now).group_by(OAuthGrant.client_id))).all()}
    rows = (await db.execute(select(OAuthClient).order_by(OAuthClient.created_at.desc()))).scalars()
    return [ClientOut(client_id=c.id, name=c.name, client_uri=c.client_uri, redirect_uris=c.redirect_uris,
                      verified_by_url=c.from_metadata, blocked=c.blocked, created_at=c.created_at, users=stats.get(c.id, (0, None))[0],
                      last_used_at=stats.get(c.id, (0, None))[1]) for c in rows]


@router.delete("/oauth/clients", status_code=204)
async def delete_client(client_id: str, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.admin))):
    """Remove a dynamic registration or block a metadata URL until explicitly allowed."""
    c = await db.get(OAuthClient, client_id, with_for_update=True)
    if c is None:
        raise HTTPException(404, "client not found")
    await db.execute(delete(OAuthGrant).where(OAuthGrant.client_id == client_id))
    await db.execute(delete(OAuthCode).where(OAuthCode.client_id == client_id))
    await db.execute(delete(OAuthRequest).where(OAuthRequest.client_id == client_id))
    if c.from_metadata:
        c.blocked = True
    else:
        await db.delete(c)
    await db.commit()


@router.post("/oauth/clients/unblock", status_code=204)
async def unblock_client(client_id: str, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.admin))):
    client = await db.get(OAuthClient, client_id)
    if not client or not client.blocked:
        raise HTTPException(404, "blocked client not found")
    client.blocked = False
    await db.commit()
