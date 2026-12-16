"""The agent node: a model calling registered services as tools, through the platform."""
import json

import httpx
import httpx2
import pytest

from app import agent_tools
from app.adapters import http as adapter_http

from .conftest import load_service, login
from .fake_models import declare, model_server  # noqa: F401
from .test_runs import nodes_by_id, publish, services, wait_run


class FakeClaude:
    """Answers POST /v1/messages (not streamed) with the scripted turns; records the requests."""

    def __init__(self, turns):
        self.turns, self.requests = list(turns), []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        content, stop = self.turns.pop(0)
        return httpx2.Response(200, json={
            "id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant", "model": body["model"],
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20}})


def use(i, name, args):
    return {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": args}


@pytest.fixture
def agent(api):
    mod = load_service("agent")
    mod.TOOLS_TRANSPORT = httpx.ASGITransport(app=api._transport.app)  # the agent calls the platform back
    adapter_http.MOUNTS["http://agent"] = httpx.ASGITransport(app=mod.app)
    return mod


SCHEMA = {"type": "object", "properties": {"words": {"type": "integer"}}, "required": ["words"]}


async def test_claude_agent_calls_a_service_and_answers_in_schema(api, engine, agent, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    fake = FakeClaude([
        ([{"type": "text", "text": "Let me count."}, use(1, "text-stats", {"text": "a b c d"})], "tool_use"),
        ([use(2, "final_answer", {"words": "four"})], "tool_use"),  # wrong type: sent back to fix
        ([use(3, "final_answer", {"words": 4})], "tool_use"),
    ])
    agent.TRANSPORT = httpx2.MockTransport(fake.handler)
    h = await login(api)
    ag, _ = await services(api, h, "agent", "text-stats")
    wid = await publish(api, h, {
        "nodes": [{"id": "ask", "service_id": ag, "inputs": {"prompt": "'How many words in: a b c d?'"},
                   "config": {"tools": ["text-stats"], "output_schema": SCHEMA, "max_turns": 5}}],
        "edges": [], "outputs": {"words": "nodes.ask.outputs.data.words"}})
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"],
                         timeout=60)
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"words": 4}
    out = nodes_by_id(run)["ask"]["outputs"]
    assert out["turns"] == 3 and out["stop_reason"] == "final_answer"
    assert [(s["tool"], s["ok"], s["output"]["words"]) for s in out["steps"]] == [("text-stats", True, 4)]

    first = fake.requests[0]
    names = [t["name"] for t in first["tools"]]
    assert names == ["text-stats", "final_answer"] and first["thinking"] == {"type": "adaptive"}
    assert "x-schema-from-config" not in json.dumps(first["tools"])
    result = fake.requests[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and json.loads(result["content"])["words"] == 4 and not result["is_error"]
    fix = fake.requests[2]["messages"][-1]["content"][0]
    assert fix["is_error"] and "does not match the schema" in fix["content"]
    usage = nodes_by_id(run)["ask"]["usage"]
    assert usage["calls"] == 3 and usage["by_model"][0]["model"] == "claude-opus-5-5" and usage["cost_usd"] > 0
    assert "eyJ" not in json.dumps(run)  # the tool token never shows up in the run


async def test_declared_model_agent_and_tool_errors(api, engine, agent, model_server):  # noqa: F811
    turns = [
        {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "text-stats", "arguments": '{"txt": 1}'}}]},
        {"tool_calls": [{"id": "c2", "type": "function", "function": {"name": "text-stats", "arguments": '{"text": "x y"}'}}]},
        {"content": "There are 2 words."},
    ]
    seen = []

    def chat(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "chat-1"}]})
        seen.append(body)
        t = turns.pop(0)
        return httpx.Response(200, json={"model": "chat-1", "choices": [{"message": {"role": "assistant", **t},
                                         "finish_reason": "tool_calls" if "tool_calls" in t else "stop"}],
                                         "usage": {"prompt_tokens": 50, "completion_tokens": 5}})

    agent.OPENAI_TRANSPORT = httpx.MockTransport(chat)
    h = await login(api)
    await declare(api, h, name="local", kind="chat", model="chat-1")
    ag, _ = await services(api, h, "agent", "text-stats")
    wid = await publish(api, h, {
        "nodes": [{"id": "ask", "service_id": ag, "inputs": {"prompt": "'Count the words of: x y'"},
                   "config": {"tools": ["text-stats"], "chat_model": "local"}}], "edges": []})
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"],
                         timeout=60)
    assert run["status"] == "succeeded", run
    out = nodes_by_id(run)["ask"]["outputs"]
    assert out["text"] == "There are 2 words." and out["stop_reason"] == "end_turn"
    assert [s["ok"] for s in out["steps"]] == [False, True]  # bad inputs come back as an error to recover from
    assert "invalid_inputs" in out["steps"][0]["error"]
    assert seen[0]["tools"][0]["function"]["name"] == "text-stats"
    assert seen[1]["messages"][-1]["role"] == "tool" and seen[1]["messages"][-1]["content"].startswith("Error:")
    assert nodes_by_id(run)["ask"]["usage"]["by_model"][0]["model"] == "local"


async def test_tool_tokens(api):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    call = {"tool": "text-stats", "inputs": {"text": "a b"}}
    assert (await api.post("/api/tools/call", json=call)).status_code == 401
    assert (await api.post("/api/tools/call", json=call, headers={"Authorization": "Bearer nope"})).status_code == 401
    login_token = h["Authorization"]
    assert (await api.post("/api/tools/call", json=call, headers={"Authorization": login_token})).status_code == 401
    import uuid
    token = agent_tools.mint(str(uuid.uuid4()), "n", -1, [uuid.UUID(stats)])
    auth = {"Authorization": f"Bearer {token}"}
    r = await api.post("/api/tools/call", json=call, headers=auth)
    assert r.status_code == 200 and r.json()["outputs"]["words"] == 2
    r = await api.post("/api/tools/call", json={"tool": "gzip-file", "inputs": {}}, headers=auth)
    assert r.status_code == 404  # not one of this node's tools


async def test_tool_calls_that_need_approval_wait_for_a_person(api, engine, agent, monkeypatch):
    """An approved call runs once, with the arguments as edited; a rejected one tells the model why."""
    import asyncio

    from .test_api import make_user

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    agent.APPROVAL_POLL_FACTOR = 0.02
    fake = FakeClaude([
        ([{"type": "text", "text": "Counting the words first."}, use(1, "text-stats", {"text": "a b c"})], "tool_use"),
        ([use(2, "text-stats", {"text": "x y"})], "tool_use"),
        ([use(3, "final_answer", {"words": 5})], "tool_use"),
    ])
    agent.TRANSPORT = httpx2.MockTransport(fake.handler)
    h = await login(api)
    editor = await make_user(api, h, "ed@test.io", "editor")
    ag, _ = await services(api, h, "agent", "text-stats")
    wid = await publish(api, h, {
        "nodes": [{"id": "ask", "service_id": ag, "inputs": {"prompt": "'Count'"},
                   "config": {"output_schema": SCHEMA, "max_turns": 5,
                              "tool_approval": {"tools": ["text-stats"], "approvers": ["ed@test.io"]}}}],
        "edges": [], "outputs": {"words": "nodes.ask.outputs.data.words"}})
    run_id = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"]

    async def next_request(n):
        for _ in range(300):
            run = (await api.get(f"/api/runs/{run_id}", headers=h)).json()
            assert run["status"] in ("queued", "running"), run
            pending = (await api.get(f"/api/approvals?run_id={run_id}", headers=h)).json()
            if len(pending) == 1 and nodes_by_id(run)["ask"]["status"] == "waiting" and len(fake.requests) == n:
                return pending[0]
            await asyncio.sleep(0.1)
        raise AssertionError("no approval request")

    a = await next_request(1)
    assert a["kind"] == "tool" and a["tool"] == "text-stats@1.0.0" and a["data"] == {"text": "a b c"}
    assert a["title"] == "Allow ask to call Text statistics?" and a["details"] == "Counting the words first."
    assert a["approvers"] == ["ed@test.io"] and a["editable"]
    assert "waits for a person's approval" in fake.requests[0]["tools"][0]["description"]  # the model is told
    r = await api.post(f"/api/approvals/{a['id']}/decision", headers=editor,
                       json={"approve": True, "data": {"text": "a b c d e"}, "comment": "count all five"})
    assert r.status_code == 200, r.text

    b = await next_request(2)
    assert b["data"] == {"text": "x y"}
    r = await api.post(f"/api/approvals/{b['id']}/decision", headers=editor, json={"approve": False, "comment": "no need"})
    assert r.status_code == 200

    run = await wait_run(api, h, run_id, timeout=60)
    assert run["status"] == "succeeded", run
    steps = nodes_by_id(run)["ask"]["outputs"]["steps"]
    assert steps[0]["ok"] and steps[0]["output"]["result"]["words"] == 5  # ran with the edited arguments
    assert "changed the arguments" in steps[0]["output"]["note"] and "count all five" in steps[0]["output"]["note"]
    assert not steps[1]["ok"] and "not approved: rejected by ed@test.io (no need)" in steps[1]["error"]
    second = fake.requests[2]["messages"][-1]["content"][0]
    assert second["is_error"] and "not approved" in second["content"]
    statuses = {x["status"] for x in (await api.get(f"/api/approvals?run_id={run_id}&status=all", headers=h)).json()}
    assert statuses == {"approved", "rejected"}


async def test_approval_tools_need_a_call_id_and_run_once(api, engine):
    import uuid

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    approval = {"tools": ["text-stats"], "approvers": [], "expires_h": 1}
    run_id = str(uuid.uuid4())
    token = agent_tools.mint(run_id, "n", -1, [uuid.UUID(stats)], approval, [uuid.UUID(stats)])
    auth = {"Authorization": f"Bearer {token}"}
    r = await api.post("/api/tools/call", json={"tool": "text-stats", "inputs": {"text": "a b"}}, headers=auth)
    assert r.json()["error"]["code"] == "call_id_required"
    r = await api.post("/api/tools/call", json={"tool": "text-stats", "inputs": {"text": 3}, "call_id": "c0"}, headers=auth)
    assert r.json()["error"]["code"] == "invalid_inputs"  # not worth a person's time


async def test_bound_tool_arguments(api, engine, agent, monkeypatch):
    """An argument bound from the run is hidden from the model and set on every call, whatever it sends."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    fake = FakeClaude([
        ([use(1, "text-stats", {"text": "the model tries its own text here"})], "tool_use"),
        ([{"type": "text", "text": "Done."}], "end_turn"),
    ])
    agent.TRANSPORT = httpx2.MockTransport(fake.handler)
    h = await login(api)
    ag, _ = await services(api, h, "agent", "text-stats")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"who": {"type": "string"}}},
        "nodes": [{"id": "ask", "service_id": ag,
                   "inputs": {"prompt": "'Count'", "tool_arguments": "{\"text-stats\": {text: params.who}}"},
                   "config": {"tools": ["text-stats"], "max_turns": 3, "tool_config": {"text-stats": {"top_n": 1}}}}],
        "edges": []})
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h,
                                                 json={"params": {"who": "one two"}})).json()["id"], timeout=60)
    assert run["status"] == "succeeded", run
    tool = next(t for t in fake.requests[0]["tools"] if t["name"] == "text-stats")
    assert "text" not in tool["input_schema"]["properties"]  # the model does not see it
    step = nodes_by_id(run)["ask"]["outputs"]["steps"][0]
    assert step["ok"] and step["output"]["words"] == 2  # the bound value, not the model's
    assert len(step["output"]["top_words"]) == 1  # the tool config

    # Binding a tool the node does not have is a configuration error.
    wid = await publish(api, h, {
        "nodes": [{"id": "ask", "service_id": ag,
                   "inputs": {"prompt": "'x'", "tool_arguments": "{\"gzip-file\": {name: 'a'}}"},
                   "config": {"tools": ["text-stats"]}}], "edges": []}, name="bad")
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"],
                         timeout=60)
    assert run["status"] == "failed" and "gzip-file" in json.dumps(nodes_by_id(run)["ask"]["error"])
    wid = await publish(api, h, {
        "nodes": [{"id": "ask", "service_id": ag, "inputs": {"prompt": "'x'"},
                   "config": {"tools": ["text-stats"], "tool_config": {"text-stats": {"top_n": 0}}}}], "edges": []},
        name="badcfg")
    run = await wait_run(api, h, (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})).json()["id"],
                         timeout=60)
    assert run["status"] == "failed" and "top_n" in json.dumps(nodes_by_id(run)["ask"]["error"])
