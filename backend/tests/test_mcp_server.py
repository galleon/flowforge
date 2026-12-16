"""Flowforge as an MCP server: instances offered as tools, driven by the official MCP client."""
import base64
from contextlib import asynccontextmanager

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .conftest import login
from .test_api import make_user
from .test_runs import publish, services

GRAPH = {
    "params_schema": {"type": "object", "required": ["text"], "properties": {
        "text": {"type": "string", "description": "Text to count"},
        "doc": {"type": "object", "format": "artifact", "description": "A file"}}},
    "nodes": [{"id": "stats", "service_id": None, "inputs": {"text": "params.text"}}],
    "edges": [],
    "outputs": {"words": "nodes.stats.outputs.words", "file": "params.doc"},
}


@asynccontextmanager
async def mcp_session(api, token):
    app = api._transport.app
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://ff",
                              headers={"Authorization": f"Bearer {token}"}, timeout=60)
    async with http, streamable_http_client("http://ff/api/mcp", http_client=http) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def test_instances_as_mcp_tools(api, engine, s3):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    GRAPH["nodes"][0]["service_id"] = stats
    wid = await publish(api, h, GRAPH, name="counter")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "prod", "params": {"text": "saved default text"}})).json()
    tok = (await api.post("/api/me/tokens", headers=h, json={"name": "test client"})).json()
    assert tok["token"].startswith("ffk_") and (await api.get("/api/auth/me", headers={
        "Authorization": f"Bearer {tok['token']}"})).status_code == 200  # the whole API takes it

    async with mcp_session(api, tok["token"]) as s:
        assert [t.name for t in (await s.list_tools()).tools] == ["get_run", "list_approvals", "decide_approval"]  # no run tool yet
    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={"mcp_enabled": True})
    assert r.json()["mcp_enabled"] and r.json()["mcp_tool"] == "counter__prod"

    async with mcp_session(api, tok["token"]) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
        schema = tools["counter__prod"].input_schema
        assert "text" not in schema.get("required", [])  # the instance has it saved
        assert schema["properties"]["text"]["default"] == "saved default text"
        assert "content_base64" in schema["properties"]["doc"]["properties"]

        res = await s.call_tool("counter__prod", {})
        assert not res.is_error and res.structured_content["outputs"]["words"] == 3
        assert res.structured_content["run_url"].endswith(f"/runs/{res.structured_content['run_id']}")

        doc = {"filename": "note.txt", "content_type": "text/plain", "content_base64": base64.b64encode(b"hi").decode()}
        res = await s.call_tool("counter__prod", {"text": "one two", "doc": doc})
        out = res.structured_content["outputs"]
        assert out["words"] == 2 and out["file"]["filename"] == "note.txt", res.structured_content

        res = await s.call_tool("get_run", {"run_id": res.structured_content["run_id"]})
        assert res.structured_content["status"] == "succeeded"
        res = await s.call_tool("counter__prod", {"text": 42})  # refused: the model can correct itself
        assert res.is_error and res.structured_content["status"] == "refused"

    runs = (await api.get("/api/runs", headers=h)).json()
    assert {r["trigger"] for r in runs} == {"mcp"} and len(runs) == 2

    # Viewers see no tools; a revoked token is refused.
    await make_user(api, h, "v@test.io", "viewer")
    vh = await login(api, "v@test.io", "password123")
    vtok = (await api.post("/api/me/tokens", headers=vh, json={"name": "v"})).json()["token"]
    async with mcp_session(api, vtok) as s:
        assert [t.name for t in (await s.list_tools()).tools] == ["get_run"]
    await api.delete(f"/api/me/tokens/{tok['id']}", headers=h)
    r = await api.post("/api/mcp", headers={"Authorization": f"Bearer {tok['token']}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
