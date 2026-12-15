"""The extract service: Docling to Markdown, then a declared chat model fills the node's schema."""
import json

import httpx

from app.adapters import http as adapter_http

from .conftest import load_service, login
from .fake_models import declare, model_server  # noqa: F401
from .test_runs import nodes_by_id, publish, services, wait_run

INVOICE_MD = ("# INVOICE INV-2026-0042\n\nAcme Supplies GmbH, VAT DE123456789\n\n"
              "| Description | Qty | Unit price |\n|---|---|---|\n| Steel bolts M8 | 200 | 0.35 |\n")
SCHEMA = {
    "type": "object",
    "properties": {
        "vendor": {"type": "object", "properties": {"name": {"type": "string"}, "vat": {"type": ["string", "null"]}},
                   "required": ["name", "vat"], "additionalProperties": False},
        "invoice_number": {"type": "string", "minLength": 3},
        "lines": {"type": "array", "minItems": 1, "items": {
            "type": "object", "properties": {"description": {"type": "string"}, "quantity": {"type": "number"},
                                             "unit_price": {"type": "number", "minimum": 0}},
            "required": ["description", "quantity", "unit_price"]}},
    },
    "required": ["vendor", "invoice_number", "lines"],
}
GOOD = {"vendor": {"name": "Acme Supplies GmbH", "vat": "DE123456789"}, "invoice_number": "INV-2026-0042",
        "lines": [{"description": "Steel bolts M8", "quantity": 200, "unit_price": 0.35}]}


def setup(model_server):  # noqa: F811
    calls = []

    def docling(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"status": "success", "errors": [],
                                         "document": {"filename": "inv.pdf", "md_content": INVOICE_MD}})

    mod = load_service("extract")
    mod.DOCLING_TRANSPORT = httpx.MockTransport(docling)
    mod.MODEL_TRANSPORT = model_server.transport
    adapter_http.MOUNTS["http://extract"] = httpx.ASGITransport(app=mod.app)
    return calls


async def test_extract_in_a_workflow(api, s3, engine, model_server):  # noqa: F811
    calls = setup(model_server)
    h = await login(api)
    await declare(api, h, name="chatty", kind="chat", model="chat-1", prices={"input": 1.0, "output": 2.0})
    (extract,) = await services(api, h, "extract")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"invoice": {"type": "object", "format": "artifact"}},
                          "required": ["invoice"]},
        "nodes": [{"id": "read", "service_id": extract, "inputs": {"file": "params.invoice"},
                   "config": {"chat_model": "chatty", "output_schema": SCHEMA, "retries": 1}}],
        "edges": [],
        # typed by the node's schema: the validator checks these paths exist
        "outputs": {"vendor": "nodes.read.outputs.data.vendor.name", "total": "sum(nodes.read.outputs.data.lines[*].quantity)",
                    "attempts": "nodes.read.outputs.attempts"},
    })
    # A path the schema does not have is refused at design time.
    bad = await api.put(f"/api/workflows/{wid}/draft", headers=h, json={
        "nodes": [{"id": "read", "service_id": extract, "inputs": {"text": "'x'"},
                   "config": {"chat_model": "chatty", "output_schema": SCHEMA}}],
        "edges": [], "outputs": {"x": "nodes.read.outputs.data.vendor.iban"}})
    assert any("iban" in i["message"] for i in bad.json()["issues"]), bad.json()

    # First answer breaks the schema (minimum, missing vat), the second one is right.
    model_server.replies = [json.dumps({**GOOD, "vendor": {"name": "Acme"},
                                        "lines": [{"description": "x", "quantity": 1, "unit_price": -1}]}),
                            json.dumps(GOOD)]
    pdf = (await api.post("/api/artifacts", headers=h, files={"file": ("inv.pdf", b"%PDF-1.4 fake", "application/pdf")})).json()
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h,
                                                 json={"params": {"invoice": pdf}})).json()["id"], timeout=60)
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"vendor": "Acme Supplies GmbH", "total": 200, "attempts": 2}
    assert len(calls) == 1 and b'name="to_formats"' in calls[0].content

    chats = [r["body"] for r in model_server.requests if r["path"].endswith("/chat/completions")]
    assert len(chats) == 2
    wire = chats[0]["response_format"]["json_schema"]["schema"]
    assert wire["additionalProperties"] is False and "minLength" not in json.dumps(wire)
    assert INVOICE_MD in chats[0]["messages"][1]["content"] and chats[0]["temperature"] == 0
    retry = chats[1]["messages"][-1]["content"]
    assert "does not match the schema" in retry and "vendor: 'vat' is a required property" in retry
    assert "lines/0/unit_price" in retry
    out = nodes_by_id(run)["read"]["outputs"]
    assert out["markdown"] == INVOICE_MD and out["usage"]["input_tokens"] == 24
    # Both model calls count, priced with the declared model's prices (12 in, 5 out each).
    usage = nodes_by_id(run)["read"]["usage"]
    assert usage["calls"] == 2 and usage["input_tokens"] == 24 and usage["output_tokens"] == 10
    assert usage["cost_usd"] == 2 * (12 * 1.0 + 5 * 2.0) / 1e6 and not usage["unpriced"]
    assert usage["by_model"][0]["model"] == "chatty"
    assert run["usage"]["cost_usd"] == usage["cost_usd"]
    summary = next(r for r in (await api.get("/api/runs", headers=h)).json() if r["id"] == run["id"])
    assert summary["usage"]["calls"] == 2  # the run lists show it too


async def test_extract_gives_up(api, s3, engine, model_server):  # noqa: F811
    setup(model_server)
    h = await login(api)
    await declare(api, h, name="chatty", kind="chat", model="chat-1")
    (extract,) = await services(api, h, "extract")
    wid = await publish(api, h, {
        "nodes": [{"id": "read", "service_id": extract, "inputs": {"text": "'INVOICE 7'"}, "retries": 0,
                   "config": {"chat_model": "chatty", "output_schema": SCHEMA, "retries": 1}}],
        "edges": []})
    model_server.replies = ["not json", "{}"]
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"],
                         timeout=60)
    err = nodes_by_id(run)["read"]["error"]
    assert run["status"] == "failed" and err["code"] == "invalid_output", run
    assert "after 2 attempt(s)" in err["message"] and "required property" in err["message"]
    # The tokens of a failed node still count; the declared model has no prices here.
    usage = nodes_by_id(run)["read"]["usage"]
    assert usage["calls"] == 2 and usage["unpriced"] and usage["cost_usd"] == 0
    assert run["usage"]["input_tokens"] == 24
