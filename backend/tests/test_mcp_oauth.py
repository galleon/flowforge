"""MCP sign-in with OAuth (#20): the standard flow, driven by the official MCP client, and its refusals."""
import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata

from .conftest import login, reset_settings
from .test_api import make_user
from .test_mcp_server import GRAPH
from .test_runs import publish, services

BASE = "https://ff.test"
MCP = f"{BASE}/api/mcp"
CALLBACK = "http://localhost:3333/callback"


@pytest.fixture(autouse=True)
def public_url(monkeypatch):
    from app.routers import chat

    monkeypatch.setattr(chat, "_recent", chat.defaultdict(chat.deque))  # registrations per address
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", BASE)
    reset_settings()
    yield
    monkeypatch.undo()
    reset_settings()


class Memory:
    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


async def consent(api, user, authorize_url: str, approve=True) -> dict:
    """What the browser does: open the authorize URL, land on /connect, the user agrees."""
    r = await api.get(authorize_url.removeprefix(BASE))
    assert r.status_code == 302, r.text
    to = urlparse(r.headers["location"])
    if f"{to.scheme}://{to.netloc}" != BASE:  # an error straight back to the app
        return {k: v[0] for k, v in parse_qs(to.query).items()}
    assert to.path == "/connect"
    req = parse_qs(to.query)["request"][0]
    details = (await api.get(f"/api/oauth/requests/{req}", headers=user)).json()
    answer = {"approve": approve, "user_id": details["user_id"]}
    back = (await api.post(f"/api/oauth/requests/{req}", headers=user, json=answer)).json()["redirect"]
    return {k: v[0] for k, v in parse_qs(urlparse(back).query).items()} | {"_details": details}


async def code_for(api, user, client_id, verifier_challenge, redirect=CALLBACK, approve=True, **extra):
    _, challenge = verifier_challenge
    q = httpx.QueryParams({"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
                           "code_challenge": challenge, "code_challenge_method": "S256", "state": "st8"} | extra)
    return await consent(api, user, f"{BASE}/oauth/authorize?{q}", approve)


async def register(api, **body):
    return await api.post("/oauth/register", json={"client_name": "Test client", "redirect_uris": [CALLBACK],
                                                   "token_endpoint_auth_method": "none"} | body)


async def disconnect(api, user, client_id, as_user=None):
    """What the Account page sends: the app, and the account the page shows (by default the signed-in one)."""
    shown = (await api.get("/api/auth/me", headers=as_user or user)).json()["id"]
    return await api.delete("/api/me/apps", params={"client_id": client_id, "user_id": shown}, headers=user)


async def exchange(api, client_id, code, verifier, redirect=CALLBACK, **extra):
    return await api.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": client_id, "code": code,
                                                "code_verifier": verifier, "redirect_uri": redirect} | extra)


async def test_an_mcp_client_signs_in_by_url_alone(api, engine, s3):
    admin = await login(api)
    (stats,) = await services(api, admin, "text-stats")
    GRAPH["nodes"][0]["service_id"] = stats
    wid = await publish(api, admin, GRAPH, name="counter")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=admin, json={
        "name": "prod", "params": {"text": "saved default text"}})).json()
    await api.put(f"/api/instances/{inst['id']}", headers=admin, json={"mcp_enabled": True})
    ann = await make_user(api, admin, "ann@test.io", "editor")

    # No token: the 401 says where to sign in.
    r = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/api/mcp"' in r.headers["www-authenticate"]

    # The official client: discovery, registration, PKCE, consent (as Ann), token, tools.
    storage, pending = Memory(), {}

    async def redirect_handler(url: str):
        pending["result"] = await consent(api, ann, url)

    async def callback_handler():
        res = pending.pop("result")
        assert res["_details"]["client_name"] == "Test client" and res["_details"]["user"] == "ann@test.io"
        assert res["_details"]["redirect_host"] == "localhost" and res["iss"] == BASE
        return AuthorizationCodeResult(code=res["code"], state=res["state"], iss=res.get("iss"))

    auth = OAuthClientProvider(
        server_url=MCP, storage=storage, redirect_handler=redirect_handler, callback_handler=callback_handler,
        client_metadata=OAuthClientMetadata(client_name="Test client", redirect_uris=[CALLBACK],
                                            grant_types=["authorization_code", "refresh_token"],
                                            response_types=["code"], token_endpoint_auth_method="none"))
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=api._transport.app), base_url=BASE, auth=auth, timeout=60)
    async with http, streamable_http_client(MCP, http_client=http) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            assert "counter__prod" in [t.name for t in (await session.list_tools()).tools]
            res = await session.call_tool("counter__prod", {})
            assert not res.is_error and res.structured_content["outputs"]["words"] == 3
    run = (await api.get(f"/api/runs/{res.structured_content['run_id']}", headers=admin)).json()
    assert run["trigger"] == "mcp" and run["created_by_email"] == "ann@test.io"

    access, refresh, client_id = storage.tokens.access_token, storage.tokens.refresh_token, storage.client.client_id
    bearer = {"Authorization": f"Bearer {access}"}
    assert (await api.get("/api/auth/me", headers=bearer)).status_code == 401  # for the MCP server only
    (app,) = (await api.get("/api/me/apps", headers=ann)).json()
    assert app["client_name"] == "Test client" and app["last_used_at"]
    assert (await api.get("/api/me/apps", headers=admin)).json() == []

    # Refresh: rotated; the old refresh token used again signs the app out.
    new = (await api.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh,
                                                 "client_id": client_id})).json()
    assert new["refresh_token"] != refresh and new["token_type"] == "Bearer" and new["expires_in"] == 3600
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert (await api.post("/api/mcp", json=ping, headers={"Authorization": f"Bearer {new['access_token']}"})).status_code == 200
    again = await api.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    stopped = await api.post("/api/mcp", json=ping, headers={"Authorization": f"Bearer {new['access_token']}"})
    assert stopped.status_code == 401 and 'error="invalid_token"' in stopped.headers["www-authenticate"]
    assert (await api.get("/api/me/apps", headers=ann)).json() == []

    # Signing in again, then disconnecting on the Account page.
    v = pkce()
    code = (await code_for(api, ann, client_id, v))["code"]
    tokens = (await exchange(api, client_id, code, v[0])).json()
    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await api.post("/api/mcp", json=ping, headers=h)).status_code == 200
    # get_run answers for any run Ann can see, also one she started outside the app (as the consent page says).
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=ann, json={"params": {"text": "a b"}})).json()["id"]
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_run", "arguments": {"run_id": rid}}}
    seen = (await api.post("/api/mcp", json=call, headers=h)).json()
    assert seen["result"]["structuredContent"]["run_id"] == rid, seen
    (app,) = (await api.get("/api/me/apps", headers=ann)).json()
    assert (await disconnect(api, admin, app["client_id"])).status_code == 404  # not his
    assert (await disconnect(api, ann, app["client_id"])).status_code == 204
    assert (await api.post("/api/mcp", json=ping, headers=h)).status_code == 401

    # API tokens keep working.
    tok = (await api.post("/api/me/tokens", headers=ann, json={"name": "cli"})).json()["token"]
    assert (await api.post("/api/mcp", json=ping, headers={"Authorization": f"Bearer {tok}"})).status_code == 200


async def test_metadata(api):
    pr = (await api.get("/.well-known/oauth-protected-resource/api/mcp")).json()
    assert pr["resource"] == MCP and pr["authorization_servers"] == [BASE]
    assert (await api.get("/.well-known/oauth-protected-resource")).json() == pr
    md = (await api.get("/.well-known/oauth-authorization-server")).json()
    assert md["issuer"] == BASE and md["code_challenge_methods_supported"] == ["S256"]
    assert md["token_endpoint"] == f"{BASE}/oauth/token" and md["client_id_metadata_document_supported"] is True


@pytest.mark.parametrize("url", ["", "http://flowforge.example.com"])
async def test_off_without_an_https_address(api, monkeypatch, url):
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", url)
    reset_settings()
    assert (await api.get("/.well-known/oauth-authorization-server")).status_code == 404
    assert (await register(api)).status_code == 404
    r = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    # On this computer, no public address is needed.
    local = await api.get("/.well-known/oauth-authorization-server", headers={"host": "localhost:3000"})
    assert local.status_code == 200 if not url else local.status_code == 404
    if not url:
        assert local.json()["issuer"] == "http://localhost:3000"


async def test_what_is_refused(api):
    admin = await login(api)
    bad = await register(api, redirect_uris=["http://evil.example/cb"])
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_redirect_uri"
    assert (await register(api, redirect_uris=["javascript:alert(1)"])).status_code == 400
    assert (await register(api, token_endpoint_auth_method="private_key_jwt")).status_code == 400
    cid = (await register(api)).json()["client_id"]
    v = pkce()

    page = await api.get("/oauth/authorize", params={"client_id": cid, "redirect_uri": "https://evil.example/cb",
                                                     "response_type": "code", "code_challenge": v[1],
                                                     "code_challenge_method": "S256"})
    assert page.status_code == 400 and "not one the app registered" in page.text  # never sent there
    assert (await api.get("/oauth/authorize", params={"client_id": "nobody"})).status_code == 400
    no_pkce = await code_for(api, admin, cid, v, code_challenge_method="plain")
    assert no_pkce["error"] == "invalid_request" and no_pkce["state"] == "st8"
    elsewhere = await code_for(api, admin, cid, v, resource="https://other.example/mcp")
    assert elsewhere["error"] == "invalid_target"

    # A native app may come back on any loopback port.
    assert "code" in await code_for(api, admin, cid, v, redirect="http://localhost:49152/callback")

    code = (await code_for(api, admin, cid, v))["code"]
    wrong = await exchange(api, cid, code, pkce()[0])
    assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_grant"
    reused = await exchange(api, cid, code, v[0])  # the failed attempt used it up
    assert reused.json()["error"] == "invalid_grant"
    code = (await code_for(api, admin, cid, v))["code"]
    other = (await register(api, client_name="Other")).json()["client_id"]
    assert (await exchange(api, other, code, v[0])).json()["error"] == "invalid_grant"  # not its code
    code = (await code_for(api, admin, cid, v))["code"]
    assert (await exchange(api, cid, code, v[0], redirect="http://localhost:1/x")).json()["error"] == "invalid_grant"
    code = (await code_for(api, admin, cid, v))["code"]
    assert (await exchange(api, cid, code, v[0], resource="https://other.example/mcp")).json()["error"] == "invalid_target"
    assert (await api.post("/oauth/token", data={"grant_type": "password", "client_id": cid})).json()["error"] == \
        "unsupported_grant_type"
    expired = await api.get("/api/oauth/requests/not-a-request", headers=admin)
    assert expired.status_code == 404


async def test_registrations_are_limited(api, monkeypatch):
    from app.routers import oauth as routes

    monkeypatch.setattr(routes, "REGISTRATIONS", (2, 3600))
    assert [(await register(api)).status_code for _ in range(3)] == [201, 201, 429]


async def test_saying_no(api):
    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    out = await code_for(api, admin, cid, pkce(), approve=False)
    assert out["error"] == "access_denied" and out["state"] == "st8" and "code" not in out


async def test_a_confidential_client_and_revocation(api):
    admin = await login(api)
    reg = (await register(api, token_endpoint_auth_method="client_secret_basic")).json()
    cid, secret = reg["client_id"], reg["client_secret"]
    v = pkce()
    code = (await code_for(api, admin, cid, v))["code"]
    assert (await exchange(api, cid, code, v[0])).status_code == 401  # no secret
    code = (await code_for(api, admin, cid, v))["code"]
    basic = {"Authorization": "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()}
    r = await api.post("/oauth/token", headers=basic, data={"grant_type": "authorization_code", "code": code,
                                                            "code_verifier": v[0], "redirect_uri": CALLBACK})
    assert r.status_code == 200, r.text
    tokens = r.json()
    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert (await api.post("/api/mcp", json=ping, headers=h)).status_code == 200
    assert (await api.post("/oauth/revoke", headers=basic, data={"token": tokens["access_token"]})).status_code == 200
    assert (await api.post("/api/mcp", json=ping, headers=h)).status_code == 401
    refresh = await api.post("/oauth/token", headers=basic, data={"grant_type": "refresh_token",
                                                                  "refresh_token": tokens["refresh_token"]})
    assert refresh.json()["error"] == "invalid_grant"


async def test_a_client_known_by_its_metadata_document(api, monkeypatch):
    from app import oauth

    admin = await login(api)
    cid = "https://app.example/oauth/client.json"
    doc = {"client_id": cid, "client_name": "Example App", "redirect_uris": ["https://app.example/callback"],
           "token_endpoint_auth_method": "none"}

    def serve(request):
        if request.url.path == "/oauth/client.json":
            return httpx.Response(200, json=doc)
        return httpx.Response(200, json=doc | {"client_id": "https://app.example/other.json"})

    monkeypatch.setitem(oauth.METADATA_MOUNTS, "https://app.example/", httpx.MockTransport(serve))
    v = pkce()
    got = await code_for(api, admin, cid, v, redirect="https://app.example/callback")
    assert got["_details"]["client_name"] == "Example App" and got["_details"]["verified_by_url"] is True
    tokens = (await exchange(api, cid, got["code"], v[0], redirect="https://app.example/callback")).json()
    assert tokens["access_token"]

    lying = await api.get("/oauth/authorize", params={"client_id": "https://app.example/lie.json"})
    assert lying.status_code == 400 and "names another client_id" in lying.text
    local = await api.get("/oauth/authorize", params={"client_id": "https://127.0.0.1/client.json"})
    assert local.status_code == 400 and "not a public address" in local.text

    # The admin sees it, with its user, and can revoke it.
    (c,) = [c for c in (await api.get("/api/oauth/clients", headers=admin)).json() if c["client_id"] == cid]
    assert c["name"] == "Example App" and c["users"] == 1 and c["verified_by_url"]
    viewer = await make_user(api, admin, "viv@test.io", "viewer")
    assert (await api.get("/api/oauth/clients", headers=viewer)).status_code == 403
    assert (await api.delete("/api/oauth/clients", headers=admin, params={"client_id": cid})).status_code == 204
    r = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert r.status_code == 401
    clients = (await api.get("/api/oauth/clients", headers=admin)).json()
    assert next(c for c in clients if c["client_id"] == cid)["blocked"]
    blocked = await api.get("/oauth/authorize", params={"client_id": cid})
    assert blocked.status_code == 400 and "blocked" in blocked.text
    unblock = "/api/oauth/clients/unblock"
    assert (await api.post(unblock, headers=viewer, params={"client_id": cid})).status_code == 403
    assert (await api.post(unblock, headers=admin, params={"client_id": cid})).status_code == 204
    assert "code" in await code_for(api, admin, cid, pkce(), redirect="https://app.example/callback")


async def test_a_client_may_leave_out_its_only_redirect_uri(api):
    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    v = pkce()
    q = httpx.QueryParams({"response_type": "code", "client_id": cid, "code_challenge": v[1],
                           "code_challenge_method": "S256", "state": "st8"})
    code = (await consent(api, admin, f"{BASE}/oauth/authorize?{q}"))["code"]
    r = await api.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": cid, "code": code,
                                             "code_verifier": v[0]})
    assert r.status_code == 200, r.text


async def test_a_code_and_a_refresh_token_are_used_once_even_at_the_same_time(api):
    import asyncio

    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    v = pkce()
    code = (await code_for(api, admin, cid, v))["code"]
    both = await asyncio.gather(*(exchange(api, cid, code, v[0]) for _ in range(2)))
    assert sorted(r.status_code for r in both) == [200, 400]
    # The second exchange also revokes the first grant. Use a fresh code for the refresh race.
    assert (await api.get("/api/me/apps", headers=admin)).json() == []
    code = (await code_for(api, admin, cid, v))["code"]
    refresh = (await exchange(api, cid, code, v[0])).json()["refresh_token"]
    data = {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid}
    both = await asyncio.gather(*(api.post("/oauth/token", data=data) for _ in range(2)))
    assert sorted(r.status_code for r in both) == [200, 400]
    # The second use is reuse, during the rotation or after it: the app is signed out.
    winner = next(r for r in both if r.status_code == 200).json()["refresh_token"]
    assert (await api.post("/oauth/token", data=data | {"refresh_token": winner})).status_code == 400
    assert (await api.get("/api/me/apps", headers=admin)).json() == []


async def test_a_disconnected_app_can_sign_in_again_later(api, monkeypatch):
    from datetime import timedelta

    from app import oauth

    admin = await login(api)
    connected = (await register(api, client_name="Was connected")).json()["client_id"]
    never = (await register(api, client_name="Never connected")).json()["client_id"]
    v = pkce()
    tokens = (await exchange(api, connected, (await code_for(api, admin, connected, v))["code"], v[0])).json()
    (app,) = (await api.get("/api/me/apps", headers=admin)).json()
    assert (await disconnect(api, admin, app["client_id"])).status_code == 204
    assert tokens["access_token"]

    later = oauth.utcnow() + timedelta(days=2)
    monkeypatch.setattr(oauth, "utcnow", lambda: later)
    await register(api, client_name="Someone else")  # registering prunes
    names = {c["name"] for c in (await api.get("/api/oauth/clients", headers=admin)).json()}
    assert "Was connected" in names and "Never connected" not in names
    assert "code" in await code_for(api, admin, connected, pkce())
    assert never


async def test_the_host_header_does_not_turn_the_sign_in_on(api, monkeypatch):
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", "")
    reset_settings()
    app = api._transport.app

    async def get(client, headers):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(client, 4321)),
                                     base_url="http://api") as c:
            return await c.get("/.well-known/oauth-authorization-server", headers=headers)

    assert (await get("93.184.216.34", {"host": "localhost:3000"})).status_code == 404  # from the internet
    lan = await get("192.168.1.20", {"host": "localhost:3000"})
    assert lan.status_code == 200 and lan.json()["issuer"] == "http://localhost:3000"
    # Forwarded headers count only from a trusted proxy (here: none).
    spoofed = await get("127.0.0.1", {"host": "localhost:3000", "x-forwarded-host": "evil.example",
                                      "x-forwarded-proto": "https"})
    assert spoofed.json()["issuer"] == "http://localhost:3000"


async def test_invalid_registration_and_authorization_inputs(api):
    for field in ("grant_types", "response_types"):
        for bad in (5, [[1]], "code", None, []):
            assert (await register(api, **{field: bad})).status_code == 400
    for cid in ("https://example.org:99999/client", "https://[bad", "https://example.org/" + "x" * 500):
        assert (await api.get("/oauth/authorize", params={"client_id": cid})).status_code == 400
    cid = (await register(api)).json()["client_id"]
    for suffix in ("#part", "#", ";extra"):
        params = {"client_id": cid, "redirect_uri": "http://localhost:9000/callback" + suffix}
        assert (await api.get("/oauth/authorize", params=params)).status_code == 400


@pytest.mark.parametrize("approve", [True, False])
async def test_consent_is_single_use(api, approve):
    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    params = {"client_id": cid, "response_type": "code", "code_challenge": pkce()[1], "code_challenge_method": "S256"}
    redirect = await api.get("/oauth/authorize", params=params)
    handle = parse_qs(urlparse(redirect.headers["location"]).query)["request"][0]
    path = "/api/oauth/requests/" + handle
    me = (await api.get(path, headers=admin)).json()["user_id"]
    assert (await api.post(path, headers=admin, json={"approve": approve, "user_id": me})).status_code == 200
    assert (await api.post(path, headers=admin, json={"approve": True, "user_id": me})).status_code == 404
    assert (await api.get(path, headers=admin)).status_code == 404


async def test_cleanup_keeps_outstanding_codes(api, monkeypatch):
    from datetime import timedelta
    from app import oauth

    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    later = oauth.utcnow() + timedelta(days=2)
    monkeypatch.setattr(oauth, "utcnow", lambda: later)
    v = pkce()
    code = (await code_for(api, admin, cid, v))["code"]
    await register(api)
    assert (await exchange(api, cid, code, v[0])).status_code == 200


async def test_metadata_only_cleanup(api, monkeypatch):
    from datetime import timedelta
    from app import db, oauth
    from app.models import OAuthCode, OAuthGrant

    admin = await login(api)
    cid = "https://app.example/client.json"
    doc = {"client_id": cid, "redirect_uris": [CALLBACK]}
    monkeypatch.setitem(oauth.METADATA_MOUNTS, cid, httpx.MockTransport(lambda r: httpx.Response(200, json=doc)))
    v = pkce()
    code = (await code_for(api, admin, cid, v))["code"]
    assert (await exchange(api, cid, code, v[0])).status_code == 200
    stale = (await code_for(api, admin, cid, v))["code"]
    later = oauth.utcnow() + timedelta(days=32)
    monkeypatch.setattr(oauth, "utcnow", lambda: later)
    assert "code" in await code_for(api, admin, cid, v)
    async with db.SessionLocal() as session:
        assert await session.get(OAuthCode, oauth.digest(stale)) is None
        assert not (await session.execute(OAuthGrant.__table__.select())).first()


@pytest.mark.parametrize("ip", ["93.184.216.34", "2606:4700:4700::1111"])
async def test_metadata_connects_to_checked_address_with_original_tls_name(monkeypatch, ip):
    from app import oauth

    cid = "https://app.example:8443/client.json"
    def serve(request):
        assert request.url.host == ip
        assert request.url.port == 8443
        assert request.headers["host"] == "app.example:8443"
        assert request.extensions["sni_hostname"] == "app.example"
        return httpx.Response(200, json={"client_id": cid, "redirect_uris": [CALLBACK]})

    client = httpx.AsyncClient
    monkeypatch.setattr(oauth.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", (ip, 8443))])
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**(kw | {"transport": httpx.MockTransport(serve)})))
    assert (await oauth.fetch_client_metadata(cid))["client_id"] == cid


async def test_access_token_requires_current_issuer_and_scope(api):
    from app import oauth

    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    v = pkce()
    code = (await code_for(api, admin, cid, v))["code"]
    token = (await exchange(api, cid, code, v[0])).json()["access_token"]
    claims = oauth.jwt.decode(token, options={"verify_signature": False})
    for change in ({"iss": "https://old.example"}, {"scope": "other"}):
        signed = oauth.jwt.encode(claims | change, oauth.get_settings().secret_key, algorithm=oauth.ALGO)
        result = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                headers={"Authorization": f"Bearer {signed}"})
        assert result.status_code == 401


async def test_cursor_native_callback(api):
    admin = await login(api)
    callback = "cursor://anysphere.cursor-retrieval/oauth/example/callback"
    registered = await register(api, redirect_uris=[callback])
    assert registered.status_code == 201
    cid = registered.json()["client_id"]
    v = pkce()
    code = (await code_for(api, admin, cid, v, redirect=callback))["code"]
    assert (await exchange(api, cid, code, v[0], redirect=callback)).status_code == 200
    for bad in ("javascript://example/cb", "data://example/cb", "file:///callback", callback + "#fragment"):
        assert (await register(api, redirect_uris=[bad])).status_code == 400


@pytest.mark.parametrize("endpoint,field", [
    ("token", "resource"), ("token", "code"), ("token", "refresh_token"),
    ("token", "code_verifier"), ("revoke", "token"),
])
async def test_oauth_forms_require_text(api, endpoint, field):
    cid = (await register(api)).json()["client_id"]
    response = await api.post(f"/oauth/{endpoint}", data={"client_id": cid}, files={field: ("field", b"test")})
    assert response.status_code == 400 and response.json()["error"] == "invalid_request"


async def test_metadata_falls_back_to_another_checked_address(monkeypatch):
    from app import oauth

    cid = "https://app.example/client.json"
    addresses = ["2606:4700:4700::1111", "93.184.216.34"]
    attempts = []

    def serve(request):
        attempts.append(request.url.host)
        assert request.extensions["sni_hostname"] == "app.example"
        assert request.headers["host"] == "app.example"
        if len(attempts) == 1:
            raise httpx.ConnectError("unreachable")
        return httpx.Response(200, json={"client_id": cid, "redirect_uris": [CALLBACK]})

    client = httpx.AsyncClient
    monkeypatch.setattr(oauth.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", (ip, 443)) for ip in addresses])
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**(kw | {"transport": httpx.MockTransport(serve)})))
    assert (await oauth.fetch_client_metadata(cid))["client_id"] == cid
    assert attempts == addresses
    addresses.append("127.0.0.1")
    attempts.clear()
    with pytest.raises(oauth.MetadataError, match="not a public address"):
        await oauth.fetch_client_metadata(cid)
    assert not attempts


async def test_metadata_redirect_count_matches_registration(api, monkeypatch):
    from app import oauth

    cid = "https://app.example/client.json"
    uris = [f"https://app.example/callback/{i}" for i in range(10)]
    doc = {"client_id": cid, "redirect_uris": uris}
    monkeypatch.setitem(oauth.METADATA_MOUNTS, cid, httpx.MockTransport(lambda r: httpx.Response(200, json=doc)))
    assert (await oauth.fetch_client_metadata(cid))["redirect_uris"] == uris
    uris.append(CALLBACK)
    with pytest.raises(oauth.MetadataError, match="1 to 10"):
        await oauth.fetch_client_metadata(cid)
    assert (await register(api, redirect_uris=uris)).status_code == 400


async def test_refresh_presented_by_another_client_revokes_grant(api):
    admin = await login(api)
    owner = (await register(api)).json()["client_id"]
    other = (await register(api)).json()["client_id"]
    v = pkce()
    code = (await code_for(api, admin, owner, v))["code"]
    tokens = (await exchange(api, owner, code, v[0])).json()
    for client_id in (other, owner):
        data = {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        assert (await api.post("/oauth/token", data=data)).json()["error"] == "invalid_grant"
    assert (await api.get("/api/me/apps", headers=admin)).json() == []


async def test_discovery_requires_a_root_origin(api, monkeypatch):
    for suffix in ("/flowforge/", "?query=1", "#fragment"):
        monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", BASE + suffix)
        reset_settings()
        response = await api.get("/.well-known/oauth-authorization-server")
        assert response.status_code == 404 and "without a path" in response.json()["detail"]
        mcp = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert mcp.headers["www-authenticate"] == "Bearer"
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", BASE + "/")
    reset_settings()
    assert (await api.get("/.well-known/oauth-authorization-server")).json()["issuer"] == BASE


async def test_consent_is_for_the_account_the_page_showed(api):
    """Another tab switched accounts after the page loaded: the answer is refused, the request kept."""
    admin = await login(api)
    bob = await make_user(api, admin, "bob@test.io", "editor")
    cid = (await register(api)).json()["client_id"]
    params = {"client_id": cid, "response_type": "code", "code_challenge": pkce()[1], "code_challenge_method": "S256"}
    redirect = await api.get("/oauth/authorize", params=params)
    path = "/api/oauth/requests/" + parse_qs(urlparse(redirect.headers["location"]).query)["request"][0]
    shown = (await api.get(path, headers=admin)).json()
    assert shown["user"] == "admin@test.io"

    switched = await api.post(path, headers=bob, json={"approve": True, "user_id": shown["user_id"]})
    assert switched.status_code == 409 and "bob@test.io" in switched.json()["detail"]
    assert (await api.post(path, headers=bob, json={"approve": True})).status_code == 422  # whom it is for is required
    assert (await api.get("/api/me/apps", headers=admin)).json() == []

    now = (await api.get(path, headers=bob)).json()  # the page reloads it, then Bob answers for himself
    assert now["user"] == "bob@test.io"
    assert "code=" in (await api.post(path, headers=bob, json={"approve": True, "user_id": now["user_id"]})).json()["redirect"]


async def test_disconnecting_an_app_signs_out_all_its_sign_ins(api):
    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    tokens = []
    for _ in range(2):  # connected twice from the same app
        v = pkce()
        tokens.append((await exchange(api, cid, (await code_for(api, admin, cid, v))["code"], v[0])).json())
    (app,) = (await api.get("/api/me/apps", headers=admin)).json()  # shown once
    assert (await disconnect(api, admin, app["client_id"])).status_code == 204
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for t in tokens:
        assert (await api.post("/api/mcp", json=ping, headers={"Authorization": f"Bearer {t['access_token']}"})).status_code == 401
        refreshed = await api.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                                          "client_id": cid})
        assert refreshed.status_code == 400
    assert (await api.get("/api/me/apps", headers=admin)).json() == []


def bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


async def test_disconnecting_also_drops_codes_not_yet_exchanged(api):
    """A sign-in approved but not exchanged before the disconnect cannot bring the app back."""
    admin = await login(api)
    bob = await make_user(api, admin, "bob@test.io", "editor")
    cid = (await register(api)).json()["client_id"]
    v = pkce()
    await exchange(api, cid, (await code_for(api, admin, cid, v))["code"], v[0])
    later = pkce()
    waiting = (await code_for(api, admin, cid, later))["code"]  # approved, not exchanged
    vb = pkce()
    bobs = (await exchange(api, cid, (await code_for(api, bob, cid, vb))["code"], vb[0])).json()

    assert (await disconnect(api, admin, cid)).status_code == 204
    r = await exchange(api, cid, waiting, later[0])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert (await api.get("/api/me/apps", headers=admin)).json() == []
    # Bob's own sign-in from the same app is his: untouched.
    assert (await api.post("/api/mcp", json=PING, headers=bearer(bobs))).status_code == 200
    assert [a["client_id"] for a in (await api.get("/api/me/apps", headers=bob)).json()] == [cid]


async def test_a_code_exchanged_while_disconnecting_does_not_survive(api):
    import asyncio

    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    v = pkce()
    await exchange(api, cid, (await code_for(api, admin, cid, v))["code"], v[0])
    later = pkce()
    waiting = (await code_for(api, admin, cid, later))["code"]
    r, gone = await asyncio.gather(exchange(api, cid, waiting, later[0]),
                                   disconnect(api, admin, cid))
    assert gone.status_code == 204
    if r.status_code == 200:  # exchanged first: the disconnect removed its grant too
        assert (await api.post("/api/mcp", json=PING, headers=bearer(r.json()))).status_code == 401
    assert (await api.get("/api/me/apps", headers=admin)).json() == []


async def test_disconnect_works_from_a_list_older_than_the_sign_ins(api):
    """The list named the app, not one sign-in: one ending on its own does not break the button."""
    admin = await login(api)
    cid = (await register(api)).json()["client_id"]
    first, second = [], []
    for out in (first, second):
        v = pkce()
        out.append((await exchange(api, cid, (await code_for(api, admin, cid, v))["code"], v[0])).json())
    (listed,) = (await api.get("/api/me/apps", headers=admin)).json()
    assert (await api.post("/oauth/revoke", data={"token": first[0]["refresh_token"], "client_id": cid})).status_code == 200
    assert (await api.post("/api/mcp", json=PING, headers=bearer(second[0]))).status_code == 200

    assert (await disconnect(api, admin, listed["client_id"])).status_code == 204
    assert (await api.post("/api/mcp", json=PING, headers=bearer(second[0]))).status_code == 401
    assert (await disconnect(api, admin, cid)).status_code == 404  # nothing left


async def test_disconnect_is_for_the_account_the_page_showed(api):
    """Alice's Account page, Bob signed in since in another tab: the click disconnects no one."""
    admin = await login(api)
    alice = await make_user(api, admin, "alice@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    cid = (await register(api)).json()["client_id"]
    tokens = {}
    for name, user in (("alice", alice), ("bob", bob)):  # both connected to the same app
        v = pkce()
        tokens[name] = (await exchange(api, cid, (await code_for(api, user, cid, v))["code"], v[0])).json()

    r = await disconnect(api, bob, cid, as_user=alice)  # Bob's token, Alice's account on the page
    assert r.status_code == 409 and "bob@test.io" in r.json()["detail"]
    missing = await api.delete("/api/me/apps", params={"client_id": cid}, headers=bob)
    assert missing.status_code == 422  # whom it is for is required
    for name, user in (("alice", alice), ("bob", bob)):
        assert (await api.post("/api/mcp", json=PING, headers=bearer(tokens[name]))).status_code == 200
        assert [a["client_id"] for a in (await api.get("/api/me/apps", headers=user)).json()] == [cid]

    assert (await disconnect(api, bob, cid)).status_code == 204  # the page shows Bob now: his app goes
    assert (await api.post("/api/mcp", json=PING, headers=bearer(tokens["bob"]))).status_code == 401
    assert (await api.post("/api/mcp", json=PING, headers=bearer(tokens["alice"]))).status_code == 200
