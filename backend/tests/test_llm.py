"""Templates, per-node output schemas and the LLM service (against a fake Claude API)."""
import asyncio
import json

import httpx
import httpx2
import pytest

from app.adapters import http as adapter_http

from .conftest import load_service, login
from .test_runs import nodes_by_id, publish, services, wait_run

KEY = "sk-ant-test-0000"


class FakeClaude:
    """Answers POST /v1/messages with a streamed reply; records the requests."""

    def __init__(self):
        self.requests: list[dict] = []
        self.replies: list[dict] = []  # {"text"| "stop_reason" | "model"}

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append({"body": body, "headers": dict(request.headers)})
        reply = self.replies.pop(0) if self.replies else {"text": "Hello!"}
        model = reply.get("model", body["model"])
        events = [("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": model,
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 42, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})]
        text = reply.get("text", "")
        for i in range(0, len(text), 4):
            events.append(("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                   "delta": {"type": "text_delta", "text": text[i:i + 4]}}))
        events += [("content_block_stop", {"type": "content_block_stop", "index": 0}),
                   ("message_delta", {"type": "message_delta", "delta": {"stop_reason": reply.get("stop_reason", "end_turn"),
                                                                         "stop_sequence": None}, "usage": {"output_tokens": 7}}),
                   ("message_stop", {"type": "message_stop"})]
        sse = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())


@pytest.fixture
def claude(api):
    mod = load_service("llm")
    fake = FakeClaude()
    mod.TRANSPORT = httpx2.MockTransport(fake.handler)
    adapter_http.MOUNTS["http://llm"] = httpx.ASGITransport(app=mod.app)
    fake.module = mod
    return fake


ANSWER = {"type": "object", "properties": {"answer": {"type": "string"}, "confidence": {"type": "number", "maximum": 1}},
          "required": ["answer", "confidence"]}


def qa_graph(llm, stats, schema=ANSWER):
    return {
        "params_schema": {"type": "object", "properties": {"question": {"type": "string"}, "audience": {"type": "string"}},
                          "required": ["question"]},
        "nodes": [
            {"id": "ask", "service_id": llm, "config": {"output_schema": schema} if schema else {},
             "templates": {"prompt": "Answer for {{ params.audience or 'everyone' }}:\n{{ params.question }}"},
             "inputs": {"system": "'You answer in one sentence.'"}},
            {"id": "count", "service_id": stats, "inputs": {"text": "nodes.ask.outputs.data.answer"}},
        ],
        "edges": [{"source": "ask", "target": "count"}],
        "outputs": {"answer": "nodes.ask.outputs.data.answer", "words": "nodes.count.outputs.words",
                    "tokens": "nodes.ask.outputs.usage.output_tokens"},
    }


async def instance_with_key(api, h, wid):
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "prod", "secrets": {"ask": {"api_key": KEY}}})).json()
    return inst


async def test_llm_node_with_template_and_structured_output(api, engine, claude):
    h = await login(api)
    llm, stats = await services(api, h, "llm", "text-stats")
    wid = await publish(api, h, qa_graph(llm, stats))
    inst = await instance_with_key(api, h, wid)
    claude.replies.append({"text": json.dumps({"answer": "Paris is the capital", "confidence": 0.9})})
    run = (await api.post(f"/api/instances/{inst['id']}/runs", headers=h,
                          json={"params": {"question": "Capital of France?", "audience": "kids"}})).json()
    run = await wait_run(api, h, run["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"answer": "Paris is the capital", "words": 4, "tokens": 7}

    (req,) = claude.requests
    body = req["body"]
    assert req["headers"]["x-api-key"] == KEY
    assert body["model"] == "claude-opus-5-5" and body["system"] == "You answer in one sentence."
    assert body["messages"][0]["content"][-1]["text"] == "Answer for kids:\nCapital of France?"
    assert body["output_config"]["effort"] == "medium"
    fmt = body["output_config"]["format"]["schema"]
    assert fmt["additionalProperties"] is False and "maximum" not in fmt["properties"]["confidence"]
    assert body["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in req["headers"]["anthropic-beta"]
    ask = nodes_by_id(run)["ask"]
    assert ask["inputs"]["prompt"] == "Answer for kids:\nCapital of France?"  # the rendered template is shown
    # the key never shows up in the run
    assert KEY not in json.dumps(run)
    # Claude calls are priced from the built-in list prices (Opus 5.5: $4 in, $20 out per MTok).
    assert ask["usage"]["by_model"][0]["model"] == "claude-opus-5-5"
    assert ask["usage"]["cost_usd"] == (42 * 4 + 7 * 20) / 1e6
    assert run["usage"]["calls"] == 1 and nodes_by_id(run)["count"]["usage"] is None


async def test_llm_errors(api, engine, claude):
    h = await login(api)
    llm, stats = await services(api, h, "llm", "text-stats")
    wid = await publish(api, h, qa_graph(llm, stats))
    inst = await instance_with_key(api, h, wid)
    # an answer that breaks the schema (confidence > 1) is retried, then the next one is used
    claude.replies += [{"text": json.dumps({"answer": "x", "confidence": 3})},
                       {"text": json.dumps({"answer": "fine answer", "confidence": 0.5})}]
    run = (await api.post(f"/api/instances/{inst['id']}/runs", headers=h, json={"params": {"question": "q"}})).json()
    run = await wait_run(api, h, run["id"])
    assert run["status"] == "succeeded" and run["outputs"]["answer"] == "fine answer"
    assert nodes_by_id(run)["ask"]["attempt"] == 2
    # a refusal is final
    claude.replies.append({"text": "", "stop_reason": "refusal"})
    run = (await api.post(f"/api/instances/{inst['id']}/runs", headers=h, json={"params": {"question": "q"}})).json()
    run = await wait_run(api, h, run["id"])
    ask = nodes_by_id(run)["ask"]
    assert run["status"] == "failed" and ask["attempt"] == 1 and ask["error"]["code"] == "refusal"


async def test_plain_text_and_files(api, s3, claude):
    h = await login(api)
    (llm,) = await services(api, h, "llm")
    art = (await api.post("/api/artifacts", headers=h, files={"file": ("dot.png", b"\x89PNG fake", "image/png")})).json()
    claude.replies.append({"text": "A dot.", "model": "claude-sonnet-5-5"})
    r = await api.post(f"/api/services/{llm}/test", headers=h, json={
        "inputs": {"prompt": "What is it?", "files": [art]}, "config": {"api_key": KEY, "effort": None}})
    assert r.status_code == 200, r.text
    job = r.json()["job_id"]  # a stream service: follow the job
    for _ in range(100):
        st = (await api.get(f"/api/services/{llm}/jobs/{job}", headers=h)).json()
        if st["status"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.05)
    assert st["status"] == "succeeded", st
    out = st["outputs"]
    assert out["text"] == "A dot." and out["data"] is None and out["model"] == "claude-sonnet-5-5"
    assert out["usage"] == {"input_tokens": 42, "output_tokens": 7, "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0}
    body = claude.requests[-1]["body"]
    image, text = body["messages"][0]["content"]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/png" and text["text"] == "What is it?"
    assert "output_config" not in body


async def test_templates_and_node_schemas_are_checked(api, claude):
    h = await login(api)
    llm, stats = await services(api, h, "llm", "text-stats")
    wid = (await api.post("/api/workflows", headers=h, json={"name": "t"})).json()["id"]

    async def issues(graph):
        return {(i["node_id"], i["message"]) for i in (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=graph)).json()["issues"]}

    g = qa_graph(llm, stats)
    assert await issues(g) == set()
    # data is typed from the node's output_schema: a misspelt field, a wrong type
    g["nodes"][1]["inputs"]["text"] = "nodes.ask.outputs.data.anwser"
    g["outputs"]["answer"] = "nodes.ask.outputs.data.confidence"
    found = await issues(g)
    assert ("count", "'nodes.ask.outputs.data.anwser' does not exist in the source schema") not in found  # open object
    g["nodes"][0]["config"]["output_schema"] = {**ANSWER, "additionalProperties": False}
    assert ("count", "'nodes.ask.outputs.data.anwser' does not exist in the source schema") in await issues(g)
    g = qa_graph(llm, stats)
    g["nodes"][0]["config"]["output_schema"] = {"type": "object", "properties": {"n": {"type": "integer"}}}
    g["nodes"][1]["inputs"]["text"] = "nodes.ask.outputs.data.n"
    assert ("count", "type mismatch: expression gives integer, expected string") in await issues(g)
    g["nodes"][0]["config"]["output_schema"] = {"type": "objekt"}
    assert any(n == "ask" and m.startswith("config output_schema: not a valid JSON Schema") for n, m in await issues(g))

    # templates
    g = qa_graph(llm, stats)
    t = g["nodes"][0]["templates"]
    t["prompt"] = "{{ params.question"
    assert any(m.startswith("invalid template: unexpected end of template") for _, m in await issues(g))
    t["prompt"] = "{{ params.questoin }} {{ nodes.count.outputs.words }} {{ foo }} {{ item }}"
    g["params_schema"]["additionalProperties"] = False
    found = {m for _, m in await issues(g)}
    assert "'params.questoin' does not exist in the source schema (template line 1)" in found
    assert "node 'count' is not upstream: connect it to this node with an edge (template line 1)" in found
    assert "'foo' is not part of the context (use params, nodes or item); it renders as an empty string" in found
    assert any("'item' and 'index' are not set" in m for m in found)
    t["prompt"] = "{{ params.question }}"
    g["nodes"][0]["inputs"]["prompt"] = "params.question"
    assert ("ask", "'prompt' has both an expression and a template: keep one") in await issues(g)
    # a template feeding a non-string input
    g = qa_graph(llm, stats, schema=None)
    g["nodes"][1] = {"id": "count", "service_id": stats, "templates": {"text": "{{ nodes.ask.outputs.text }}"},
                     "config": {"top_n": "{{ 3 }}"}}
    g["outputs"] = {}
    found = await issues(g)
    assert not [m for n, m in found if n == "count" and "inputs" in m]


async def test_template_preview(api):
    h = await login(api)
    r = await api.post("/api/workflows/mapping/evaluate", headers=h, json={
        "template": "{% for d in nodes.s.outputs.docs %}[{{ loop.index }}] {{ d.title }}\n{% endfor %}{{ params | json }}",
        "context": {"params": {"q": "é<b>"}, "nodes": {"s": {"outputs": {"docs": [{"title": "A"}, {"title": "B"}]}}}}})
    assert r.json() == {"result": '[1] A\n[2] B\n{"q": "é<b>"}'}
    r = await api.post("/api/workflows/mapping/evaluate", headers=h, json={"template": "{% if %}", "context": {}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_template"


async def test_no_api_key(api, s3, claude, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")  # no `ant auth login` profile either
    h = await login(api)
    (llm,) = await services(api, h, "llm")
    job = (await api.post(f"/api/services/{llm}/test", headers=h, json={"inputs": {"prompt": "hi"}})).json()["job_id"]
    for _ in range(100):
        st = (await api.get(f"/api/services/{llm}/jobs/{job}", headers=h)).json()
        if st["status"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.05)
    assert st["status"] == "failed" and st["error"]["code"] == "no_api_key" and not claude.requests



async def test_conversation_history(api, claude):
    """Earlier turns go before the new message, cleaned up into alternating turns."""
    h = await login(api)
    (llm,) = await services(api, h, "llm")
    r = await api.post(f"/api/services/{llm}/test", headers=h, json={
        "inputs": {"prompt": "And in Spain?", "history": [
            {"role": "assistant", "content": "Hi! Ask me anything."},  # (an opening greeting: dropped)
            {"role": "user", "content": "Capital of France?"}, {"role": "assistant", "content": "Paris."}]},
        "config": {"api_key": KEY, "effort": None}})
    job = r.json()["job_id"]
    for _ in range(100):
        if (await api.get(f"/api/services/{llm}/jobs/{job}", headers=h)).json()["status"] == "succeeded":
            break
        await asyncio.sleep(0.05)
    msgs = claude.requests[-1]["body"]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[0]["content"] == "Capital of France?" and msgs[1]["content"] == "Paris."
    assert msgs[2]["content"][-1]["text"] == "And in Spain?"


def test_template_dates():
    """today() and now() say what day it is; the checker knows them."""
    from datetime import datetime, timezone

    from app import templates
    assert templates.render("{{ today() }}", {}) == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert templates.render("{{ today('%Y', tz='Asia/Riyadh') }}", {}).isdigit()
    assert templates.render("{{ now() }}", {})[:4].isdigit()
    import pytest as _pytest
    with _pytest.raises(templates.TemplateFailed):
        templates.render("{{ today(tz='Mars/Base') }}", {})
