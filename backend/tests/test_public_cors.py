"""CORS for MCP clients running in a web page (#39): the MCP endpoints answer any origin, without
credentials; the rest of the API keeps the FLOWFORGE_CORS_ORIGINS rule."""
import pytest

from app.public_cors import PUBLIC

from .conftest import login, reset_settings

SITE = "https://inspector.example"
LISTED = "http://localhost:5173"  # a default FLOWFORGE_CORS_ORIGINS entry


@pytest.fixture(autouse=True)
def public_url(monkeypatch):
    monkeypatch.setenv("FLOWFORGE_PUBLIC_URL", "https://ff.test")
    reset_settings()
    yield
    monkeypatch.undo()
    reset_settings()


def preflight(api, path, origin=SITE, method="POST", headers="authorization, content-type, mcp-protocol-version"):
    return api.options(path, headers={"Origin": origin, "Access-Control-Request-Method": method,
                                      "Access-Control-Request-Headers": headers})


@pytest.mark.parametrize("path", sorted(PUBLIC))
@pytest.mark.parametrize("origin", [SITE, LISTED])
async def test_mcp_endpoints_allow_any_origin_without_credentials(api, path, origin):
    method = PUBLIC[path].split(", ")[-1] if path != "/api/mcp" else "POST"
    r = await preflight(api, path, origin, method)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers
    assert method in r.headers["access-control-allow-methods"]
    allowed = r.headers["access-control-allow-headers"].lower()
    for h in ("authorization", "content-type", "mcp-protocol-version", "mcp-session-id"):
        assert h in allowed


async def test_metadata_is_readable_from_another_site(api):
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/api/mcp"):
        r = await api.get(path, headers={"Origin": SITE, "MCP-Protocol-Version": "2025-11-25"})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "*"
    # A listed origin gets the same open answer, never credentials, on these paths.
    r = await api.get("/.well-known/oauth-authorization-server", headers={"Origin": LISTED})
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers


async def test_the_sign_in_challenge_is_readable_from_another_site(api):
    r = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": SITE})
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == "*"
    assert "www-authenticate" in r.headers["access-control-expose-headers"].lower()
    assert "resource_metadata=" in r.headers["www-authenticate"]


async def test_registration_and_token_errors_are_readable_from_another_site(api):
    r = await api.post("/oauth/register", json={"redirect_uris": ["javascript:alert(1)"]}, headers={"Origin": SITE})
    assert r.status_code == 400 and r.headers["access-control-allow-origin"] == "*"
    r = await api.post("/oauth/token", data={"grant_type": "authorization_code", "code": "nope"}, headers={"Origin": SITE})
    assert r.status_code in (400, 401) and r.headers["access-control-allow-origin"] == "*"


async def test_mcp_works_from_another_site_with_a_token(api):
    admin = await login(api)
    r = await api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={**admin, "Origin": SITE})
    assert r.status_code == 200 and r.json()["result"] == {}
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers


async def test_the_rest_of_the_api_keeps_its_origin_list(api):
    r = await preflight(api, "/api/auth/me", SITE, "GET", "authorization")
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers
    r = await api.get("/api/health", headers={"Origin": SITE})
    assert "access-control-allow-origin" not in r.headers
    # The web app's own origin keeps its credentialed rule.
    r = await preflight(api, "/api/auth/me", LISTED, "GET", "authorization")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == LISTED
    assert r.headers["access-control-allow-credentials"] == "true"
    # Close lookalikes of the open paths are not open.
    for path in ("/api/mcp/", "/api/mcpx", "/oauth/authorize", "/api/oauth/requests/x"):
        r = await preflight(api, path, SITE)
        assert r.headers.get("access-control-allow-origin") != "*", path
