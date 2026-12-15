"""The mcp adapter, against a real MCP server (the official Python SDK) served in-process."""
import pytest
from mcp.server.mcpserver.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

from app.adapters import http as adapter_http
from app.adapters.mcp import _sse_messages, tool_manifest, tool_outputs

from .conftest import login
from .test_runs import publish, wait_run

URL = "http://erp-mcp/mcp"
PARTNERS = [{"id": 11, "name": "Acme Supplies", "category": "Approved Supplier"},
            {"id": 12, "name": "Shady Parts Ltd", "category": None}]


class SearchResult(BaseModel):
    records: list[dict]
    total: int
    model: str


class CreateResult(BaseModel):
    success: bool
    record: dict
    url: str


def erp_server(created: list) -> MCPServer:
    srv = MCPServer("ERP", version="0.9.0")

    @srv.tool()
    def search_records(model: str, domain: list | None = None, limit: int = 25) -> SearchResult:
        """Search records of a model."""
        name = next((c[2] for c in domain or [] if c[0] == "name"), None)
        approved = any(c[0] == "category_id.name" for c in domain or [])
        rows = [p for p in PARTNERS if (name is None or p["name"] == name) and (not approved or p["category"])]
        return SearchResult(records=rows[:limit], total=len(rows), model=model)

    @srv.tool()
    def create_record(model: str, values: dict) -> CreateResult:
        """Create a record."""
        if model == "account.move" and not values.get("partner_id"):
            raise ValueError("partner_id is required")
        created.append({"model": model, "values": values})
        return CreateResult(success=True, record={"id": 100 + len(created), **values}, url=f"http://erp/{model}/{100 + len(created)}")

    @srv.tool(structured_output=False)
    def version() -> str:
        """The ERP version, as JSON text."""
        return '{"server_version": "19.0"}'

    return srv


@pytest.fixture
async def erp():
    """The server's lifespan runs in a task of its own: it must start and stop in the same task."""
    import asyncio

    import httpx

    created: list = []
    app = erp_server(created).streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    started, stop = asyncio.Event(), asyncio.Event()

    async def serve():
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    await started.wait()
    adapter_http.MOUNTS["http://erp-mcp"] = httpx.ASGITransport(app=app)
    yield created
    adapter_http.MOUNTS.pop("http://erp-mcp", None)
    stop.set()
    await task


async def import_tools(api, h, *tools, **extra):
    r = await api.post("/api/services/mcp/import", headers=h, json={"url": URL, "tools": list(tools), **extra})
    assert r.status_code == 200, r.text
    return {s["name"]: s for s in r.json()["created"]}


async def test_preview_lists_tools(api, erp):
    h = await login(api)
    r = await api.post("/api/services/mcp/preview", headers=h, json={"url": URL})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["name"] == "ERP" and p["prefix"] == "erp"
    tools = {t["tool"]: t for t in p["tools"]}
    assert set(tools) == {"search_records", "create_record", "version"}
    assert tools["create_record"]["name"] == "erp.create_record" and tools["create_record"]["version"] == "0.9.0"
    assert tools["create_record"]["structured"] and not tools["version"]["structured"]
    assert all(t["registered"] is None for t in tools.values())


async def test_import_and_call(api, erp):
    h = await login(api)
    svc = await import_tools(api, h, "create_record", "version", "nope", prefix="odoo")
    assert set(svc) == {"odoo.create_record", "odoo.version"}
    create = svc["odoo.create_record"]
    assert create["adapter"] == "mcp" and create["last_health"] == "ok"
    m = (await api.get(f"/api/services/{create['id']}", headers=h)).json()["manifest"]
    assert m["input_schema"]["required"] == ["model", "values"]
    assert set(m["output_schema"]["properties"]) == {"success", "record", "url"}

    r = await api.post(f"/api/services/{create['id']}/test", headers=h,
                       json={"inputs": {"model": "res.partner", "values": {"name": "New"}}})
    assert r.status_code == 200, r.text
    assert r.json()["outputs"] == {"success": True, "record": {"id": 101, "name": "New"}, "url": "http://erp/res.partner/101"}
    assert erp == [{"model": "res.partner", "values": {"name": "New"}}]

    # A tool error fails the call with the tool's message.
    r = await api.post(f"/api/services/{create['id']}/test", headers=h,
                       json={"inputs": {"model": "account.move", "values": {}}})
    detail = r.json()["detail"]
    assert r.status_code == 502 and detail["code"] == "tool_error", r.text
    assert "Error executing tool create_record" in detail["message"]

    # Without an output schema: the text, parsed as JSON when it is.
    r = await api.post(f"/api/services/{svc['odoo.version']['id']}/test", headers=h, json={"inputs": {}})
    out = r.json()["outputs"]
    assert out["data"] == {"server_version": "19.0"} and out["text"] == '{"server_version": "19.0"}'

    # Registering the same tools again is refused per tool, not for the whole import.
    r = await api.post("/api/services/mcp/import", headers=h, json={"url": URL, "tools": ["create_record"], "prefix": "odoo"})
    assert r.json()["created"] == [] and "already registered" in r.json()["skipped"][0]["reason"]


async def test_unreachable_server(api):
    h = await login(api)
    r = await api.post("/api/services/mcp/preview", headers=h, json={"url": "http://127.0.0.1:9/mcp"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "mcp_unreachable"


async def test_branching_workflow_on_mcp_results(api, erp, engine):
    """The invoice pattern: look the vendor up, then create a bill only when it is approved."""
    h = await login(api)
    svc = await import_tools(api, h, "search_records", "create_record")
    graph = {
        "params_schema": {"type": "object", "properties": {"vendor": {"type": "string"}}, "required": ["vendor"]},
        "nodes": [
            {"id": "lookup", "service_id": svc["erp.search_records"]["id"], "inputs": {
                "model": "'res.partner'",
                "domain": "[['name', '=', params.vendor], ['category_id.name', '=', 'Approved Supplier']]",
                "limit": "`1`"}},
            {"id": "bill", "service_id": svc["erp.create_record"]["id"], "when": "nodes.lookup.outputs.total > `0`",
             "inputs": {"model": "'account.move'",
                        "values": "{move_type: 'in_invoice', partner_id: nodes.lookup.outputs.records[0].id, "
                                  "invoice_line_ids: [[`0`, `0`, {name: 'Widgets', quantity: `2`, price_unit: `9.5`}]]}"}},
        ],
        "edges": [{"source": "lookup", "target": "bill"}],
        "outputs": {"approved": "nodes.lookup.outputs.total > `0`", "bill": "nodes.bill.outputs.record.id"},
    }
    wid = await publish(api, h, graph)

    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h,
                                                 json={"params": {"vendor": "Acme Supplies"}})).json()["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"approved": True, "bill": 101}
    assert erp[0]["values"]["partner_id"] == 11
    assert erp[0]["values"]["invoice_line_ids"] == [[0, 0, {"name": "Widgets", "quantity": 2, "price_unit": 9.5}]]

    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h,
                                                 json={"params": {"vendor": "Shady Parts Ltd"}})).json()["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"]["approved"] is False
    assert {n["node_id"]: n["status"] for n in run["nodes"]}["bill"] == "skipped"
    assert len(erp) == 1


def test_sse_and_outputs_helpers():
    body = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n: ping\n\nevent: other\ndata: {"x":1}\n\n'
    assert list(_sse_messages(body)) == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
    assert tool_outputs({"content": [], "structuredContent": [1, 2]}, True) == {"result": [1, 2]}
    m = tool_manifest({"name": "Do Thing!", "inputSchema": {"type": "object"}}, {"version": "2026.1"}, "My Server")
    assert m["name"] == "my-server.do-thing" and m["version"] == "1.0.0" and "text" in m["output_schema"]["properties"]
