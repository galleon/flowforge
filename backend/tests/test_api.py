import json

import pytest

from .conftest import login

pytestmark = pytest.mark.asyncio


async def make_user(c, admin, email, role, password="password123"):
    r = await c.post("/api/users", headers=admin, json={"email": email, "password": password, "role": role})
    assert r.status_code == 201, r.text
    return await login(c, email, password)


# ------------------------------------------------------------------------------ auth
async def test_login_and_me(api):
    assert (await api.get("/api/auth/me")).status_code == 401
    h = await login(api)
    me = (await api.get("/api/auth/me", headers=h)).json()
    assert me["email"] == "admin@test.io" and me["role"] == "admin"
    bad = await api.post("/api/auth/login", json={"email": "admin@test.io", "password": "nope"})
    assert bad.status_code == 401


async def test_roles(api):
    admin = await login(api)
    viewer = await make_user(api, admin, "v@test.io", "viewer")
    assert (await api.get("/api/users", headers=viewer)).status_code == 403
    assert (await api.post("/api/services/import", headers=viewer, json={"base_url": "http://text-stats"})).status_code == 403
    assert (await api.get("/api/services", headers=viewer)).status_code == 200


async def test_last_admin_protected(api):
    admin = await login(api)
    me = (await api.get("/api/auth/me", headers=admin)).json()
    r = await api.patch(f"/api/users/{me['id']}", headers=admin, json={"role": "viewer"})
    assert r.status_code == 400


async def test_change_password(api):
    admin = await login(api)
    r = await api.post("/api/auth/me/password", headers=admin, json={"current_password": "admin-pass", "new_password": "new-password-1"})
    assert r.status_code == 204
    await login(api, password="new-password-1")


# -------------------------------------------------------------------------- services
async def test_import_native_service(api):
    h = await login(api)
    r = await api.post("/api/services/import", headers=h, json={"base_url": "http://text-stats"})
    assert r.status_code == 201, r.text
    s = r.json()
    assert (s["name"], s["version"], s["mode"], s["adapter"]) == ("text-stats", "1.0.0", "sync", "native")
    assert s["last_health"] == "ok"
    assert s["manifest"]["input_schema"]["required"] == ["text"]
    # duplicate name@version
    assert (await api.post("/api/services/import", headers=h, json={"base_url": "http://text-stats"})).status_code == 409
    listing = (await api.get("/api/services?q=text", headers=h)).json()
    assert [x["name"] for x in listing] == ["text-stats"]


async def test_unreachable_service(api):
    h = await login(api)
    r = await api.post("/api/services/import", headers=h, json={"base_url": "http://127.0.0.1:9"})
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == "unreachable"


async def test_manual_manifest_and_validation(api):
    h = await login(api)
    bad = {"adapter": "native", "adapter_config": {"base_url": "http://text-stats"},
           "manifest": {"name": "x", "version": "1", "mode": "sync", "input_schema": {"type": "string"}}}
    r = await api.post("/api/services", headers=h, json=bad)
    assert r.status_code == 422
    bad_cfg = {"adapter": "native", "adapter_config": {"base_url": "not a url"}}
    assert (await api.post("/api/services", headers=h, json=bad_cfg)).status_code == 422
    unknown = {"adapter": "nope", "adapter_config": {}}
    assert (await api.post("/api/services", headers=h, json=unknown)).status_code == 422


async def test_sync_test_invoke(api):
    h = await login(api)
    sid = (await api.post("/api/services/import", headers=h, json={"base_url": "http://text-stats"})).json()["id"]
    r = await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"text": "to be or not to be"}, "config": {"top_n": 2}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "succeeded" and out["output_warnings"] == []
    assert out["outputs"]["words"] == 6
    assert out["outputs"]["top_words"] == [{"word": "to", "count": 2}, {"word": "be", "count": 2}]
    # inputs validated by the platform before calling the service
    r = await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"text": 3}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_inputs"


async def test_stream_service_through_platform(api):
    h = await login(api)
    sid = (await api.post("/api/services/import", headers=h, json={"base_url": "http://slow-counter"})).json()["id"]
    r = await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"count": 3}, "config": {"delay_s": 0.01}})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    assert r.json()["status"] == "queued"
    s = await api.get(f"/api/services/{sid}/jobs/{job_id}/stream", headers=h)
    events = []
    for block in s.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        events.append((lines["event"], json.loads(lines["data"])))
    assert [d["data"]["value"] for e, d in events if e == "data"] == [1, 2, 3]
    assert events[-1] == ("result", {"outputs": {"total": 6, "emitted": 3}})
    st = (await api.get(f"/api/services/{sid}/jobs/{job_id}", headers=h)).json()
    assert st["status"] == "succeeded"


async def test_ownership(api):
    admin = await login(api)
    alice = await make_user(api, admin, "alice@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    sid = (await api.post("/api/services/import", headers=alice, json={"base_url": "http://text-stats", "auth_token": None})).json()["id"]
    assert (await api.patch(f"/api/services/{sid}", headers=bob, json={"title": "hijack"})).status_code == 403
    r = await api.patch(f"/api/services/{sid}", headers=alice, json={"title": "Stats", "auth_token": "s3cret"})
    assert r.status_code == 200 and r.json()["title"] == "Stats" and r.json()["has_auth_token"] is True
    assert "s3cret" not in r.text
    assert (await api.delete(f"/api/services/{sid}", headers=admin)).status_code == 204


async def test_adapters_catalogue(api):
    h = await login(api)
    kinds = (await api.get("/api/services/adapters", headers=h)).json()
    by_kind = {k["kind"]: k for k in kinds}
    assert [k["kind"] for k in kinds] == ["mcp", "native", "rest"]
    assert "base_url" in by_kind["native"]["config_schema"]["properties"]
    assert {"url", "tool"} <= set(by_kind["mcp"]["config_schema"]["required"])
