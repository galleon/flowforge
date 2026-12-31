"""CORS for MCP clients running in a web page (#39). The sign-in endpoints answer any origin,
without credentials. /api/mcp checks Origin (MCP transport: DNS rebinding) and refuses other sites
with 403. The rest of the API keeps the FLOWFORGE_CORS_ORIGINS rule."""
import pytest

from app.public_cors import MCP, OPEN

from .conftest import login, reset_settings

OWN = "https://ff.test"
SITE = "https://inspector.example"
LISTED = "http://localhost:5173"  # a default FLOWFORGE_CORS_ORIGINS entry
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", OWN)
    reset_settings()
    yield
    monkeypatch.undo()
    reset_settings()


def configure(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(f"FLOWFORGE_{k}", v)
    reset_settings()


def preflight(api, path, origin=SITE, method="POST", headers="authorization, content-type, mcp-protocol-version"):
    return api.options(path, headers={"Origin": origin, "Access-Control-Request-Method": method,
                                      "Access-Control-Request-Headers": headers})


# ------------------------------------------------------------------ sign-in endpoints: any origin
@pytest.mark.parametrize("path", sorted(OPEN))
@pytest.mark.parametrize("origin", [SITE, LISTED])
async def test_sign_in_endpoints_allow_any_origin_without_credentials(api, path, origin):
    r = await preflight(api, path, origin, OPEN[path])
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers
    assert OPEN[path] in r.headers["access-control-allow-methods"]
    allowed = r.headers["access-control-allow-headers"].lower()
    for h in ("authorization", "content-type", "mcp-protocol-version"):
        assert h in allowed


async def test_metadata_is_readable_from_another_site(api):
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/api/mcp"):
        r = await api.get(path, headers={"Origin": SITE, "MCP-Protocol-Version": "2025-11-25"})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "*"
    r = await api.get("/.well-known/oauth-authorization-server", headers={"Origin": LISTED})
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers


async def test_registration_and_token_errors_are_readable_from_another_site(api):
    r = await api.post("/oauth/register", json={"redirect_uris": ["javascript:alert(1)"]}, headers={"Origin": SITE})
    assert r.status_code == 400 and r.headers["access-control-allow-origin"] == "*"
    r = await api.post("/oauth/token", data={"grant_type": "authorization_code", "code": "nope"}, headers={"Origin": SITE})
    assert r.status_code in (400, 401) and r.headers["access-control-allow-origin"] == "*"


# ------------------------------------------------------------------ /api/mcp: Origin checked
async def test_a_native_client_sends_no_origin_and_is_served(api):
    r = await api.post(MCP, json=PING)
    assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
    assert "access-control-allow-origin" not in r.headers
    r = await api.post(MCP, json=PING, headers=await login(api))
    assert r.status_code == 200 and r.json()["result"] == {}


@pytest.mark.parametrize("origin", [SITE, LISTED, "http://localhost:6274", "null", "https://ff.test.evil.example",
                                    "http://ff.test", "https://ff.test:8443", "not an origin"])
async def test_mcp_refuses_other_sites(api, origin):
    admin = await login(api)
    r = await preflight(api, MCP, origin)
    assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
    r = await api.post(MCP, json=PING, headers={**admin, "Origin": origin})
    assert r.status_code == 403 and r.json()["error"] == "origin_not_allowed"
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("origin", [OWN, "https://FF.test", "https://ff.test:443"])
async def test_mcp_allows_flowforge_itself(api, origin):
    r = await api.post(MCP, json=PING, headers={**await login(api), "Origin": origin})
    assert r.status_code == 200 and r.json()["result"] == {}
    assert r.headers["access-control-allow-origin"] == origin
    assert "origin" in r.headers["vary"].lower()


async def test_mcp_allows_the_listed_web_clients(api, monkeypatch):
    configure(monkeypatch, MCP_ORIGINS=f'["{SITE}/"]')
    r = await preflight(api, MCP, SITE)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == SITE
    assert "access-control-allow-credentials" not in r.headers
    assert "POST" in r.headers["access-control-allow-methods"] and "origin" in r.headers["vary"].lower()
    assert "mcp-session-id" in r.headers["access-control-allow-headers"].lower()
    # The sign-in challenge is readable, then a call with a token.
    r = await api.post(MCP, json=PING, headers={"Origin": SITE})
    assert r.status_code == 401 and r.headers["access-control-allow-origin"] == SITE
    assert "www-authenticate" in r.headers["access-control-expose-headers"].lower()
    r = await api.post(MCP, json=PING, headers={**await login(api), "Origin": SITE})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == SITE
    assert "access-control-allow-credentials" not in r.headers
    # Only that site.
    r = await api.post(MCP, json=PING, headers={"Origin": "https://other.example"})
    assert r.status_code == 403


@pytest.mark.parametrize(
    ("configured", "sent", "rejected"),
    [
        ("https://bücher.example", "https://xn--bcher-kva.example", "https://xn--bcher-kva.example:8443"),
        ("https://faß.example", "https://xn--fa-hia.example", "https://fass.example"),
        ("https://[2001:0db8:0:0:0:0:0:1]:8443", "https://[2001:db8::1]:8443", "https://[2001:db8::1]:9443"),
    ],
)
async def test_mcp_normalizes_idn_and_ipv6_origins(api, monkeypatch, configured, sent, rejected):
    configure(monkeypatch, MCP_ORIGINS=f'["{configured}"]')
    r = await preflight(api, MCP, sent)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == sent
    admin = await login(api)
    r = await api.post(MCP, json=PING, headers={**admin, "Origin": sent})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == sent
    r = await preflight(api, MCP, rejected)
    assert r.status_code == 403
    r = await api.post(MCP, json=PING, headers={**admin, "Origin": rejected})
    assert r.status_code == 403


async def test_pages_on_this_computer_only_without_a_public_address(api, monkeypatch):
    for url, expected in [("", 200), ("https://ff.test", 403), ("https://ff.test/with-a-path", 403)]:
        configure(monkeypatch, PUBLIC_URL=url)
        admin = await login(api)
        for origin in ("http://localhost:6274", "http://127.0.0.1:6274"):
            r = await api.post(MCP, json=PING, headers={**admin, "Origin": origin})
            assert r.status_code == expected, (url, origin)
    configure(monkeypatch, PUBLIC_URL="")
    r = await api.post(MCP, json=PING, headers={**await login(api), "Origin": SITE})
    assert r.status_code == 403


# ------------------------------------------------------------------ the rest of the API
async def test_the_rest_of_the_api_keeps_its_origin_list(api):
    r = await preflight(api, "/api/auth/me", SITE, "GET", "authorization")
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers
    r = await api.get("/api/health", headers={"Origin": SITE})
    assert "access-control-allow-origin" not in r.headers
    r = await preflight(api, "/api/auth/me", LISTED, "GET", "authorization")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == LISTED
    assert r.headers["access-control-allow-credentials"] == "true"
    for path in ("/api/mcp/", "/api/mcpx", "/oauth/authorize", "/api/oauth/requests/x"):
        r = await preflight(api, path, SITE)
        assert r.headers.get("access-control-allow-origin") != "*", path
        assert r.status_code != 403, path  # not the MCP check either
