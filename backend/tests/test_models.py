"""Model registry: declaring, checking, choosing a model in a node, the LLM node on a declared model."""
import json

from .conftest import login
from .fake_models import declare, model_server  # noqa: F401  (fixture)
from .test_llm import ANSWER, claude  # noqa: F401  (fixture)
from .test_runs import nodes_by_id, publish, services, wait_run


async def test_declare_and_check(api, model_server):  # noqa: F811
    h = await login(api)
    m = await declare(api, h, api_key="sk-local", query_prefix="q: ")
    assert m["last_health"] == "ok" and m["dims"] == 64 and m["has_api_key"] and "api_key" not in m
    assert model_server.requests[0]["auth"] == "Bearer sk-local"
    # a model the server does not serve is down, with the reason
    bad = await declare(api, h, name="ghost", model="nope")
    assert bad["last_health"] == "down" and "not served here" in bad["last_error"] and "embed-1" in bad["last_error"]
    # served again later: "check now"
    model_server.served.append("nope")
    assert (await api.post(f"/api/models/{bad['id']}/check", headers=h)).json()["last_health"] == "ok"
    # unreachable
    off = (await api.post("/api/models", headers=h, json={"name": "off", "kind": "chat", "base_url": "http://nowhere.invalid/v1",
                                                         "model": "x"})).json()
    assert off["last_health"] == "down" and "unreachable" in off["last_error"]
    # names are unique; edits keep the key unless given
    assert (await api.post("/api/models", headers=h, json={"name": "embedder", "kind": "chat", "base_url": "http://x/v1",
                                                          "model": "x"})).status_code == 409
    upd = (await api.put(f"/api/models/{m['id']}", headers=h, json={**{k: m[k] for k in (
        "name", "kind", "protocol", "base_url", "model", "query_prefix", "document_prefix")}, "description": "local"})).json()
    assert upd["has_api_key"] and upd["description"] == "local"
    # only admins declare
    await api.post("/api/users", headers=h, json={"email": "ed@test.io", "password": "editor-pass", "role": "editor"})
    he = await login(api, "ed@test.io", "editor-pass")
    assert len((await api.get("/api/models", headers=he)).json()) == 3
    assert (await api.post("/api/models", headers=he, json={"name": "x", "kind": "chat", "base_url": "http://x/v1",
                                                           "model": "x"})).status_code == 403
    assert (await api.delete(f"/api/models/{off['id']}", headers=h)).status_code == 204


async def test_validator_checks_model_choice(api, model_server):  # noqa: F811
    h = await login(api)
    await declare(api, h)
    await declare(api, h, name="chatty", kind="chat", model="chat-1")
    down = await declare(api, h, name="down", model="nope")
    assert down["last_health"] == "down"
    (search,) = await services(api, h, "rag-search")
    wid = (await api.post("/api/workflows", headers=h, json={"name": "v"})).json()["id"]

    def node(i, model):
        return {"id": i, "service_id": search, "inputs": {"query": "'x'"}, "config": {"embedding_model": model}}

    g = {"nodes": [node("a", "embedder"), node("b", "missing"), node("c", "chatty"), node("d", "down")]}
    issues = {(i["node_id"], i["level"]): i["message"] for i in (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]}
    assert ("a", "error") not in issues and ("a", "warning") not in issues
    assert "no model named 'missing'" in issues[("b", "error")]
    assert "is a chat model, a embedding model is needed" in issues[("c", "error")]
    assert "down at the last check" in issues[("d", "warning")]


async def test_llm_on_declared_chat_model(api, engine, claude, model_server):  # noqa: F811
    claude.module.OPENAI_TRANSPORT = model_server.transport
    h = await login(api)
    await declare(api, h, name="gemma", kind="chat", model="chat-1", api_key="nim-key")
    (llm,) = await services(api, h, "llm")
    wid = await publish(api, h, name="local-llm", graph={
        "params_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "nodes": [{"id": "ask", "service_id": llm, "templates": {"prompt": "Q: {{ params.q }}"},
                   "inputs": {"system": "'Be brief.'"}, "config": {"chat_model": "gemma", "output_schema": ANSWER}}],
        "outputs": {"answer": "nodes.ask.outputs.data.answer", "model": "nodes.ask.outputs.model",
                    "tokens": "nodes.ask.outputs.usage.output_tokens"},
    })
    model_server.replies = [json.dumps({"answer": "Paris", "confidence": 0.9})]
    r = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"q": "capital of France?"}})).json()
    done = await wait_run(api, h, r["id"])
    assert done["status"] == "succeeded", done
    assert done["outputs"] == {"answer": "Paris", "model": "chat-1", "tokens": 5}
    assert not claude.requests  # Claude was not called
    req = next(x for x in model_server.requests if x["path"].endswith("/chat/completions"))
    body = req["body"]
    assert req["auth"] == "Bearer nim-key" and body["model"] == "chat-1" and body["stream"] is True
    assert body["messages"][0] == {"role": "system", "content": "Be brief."}
    assert body["messages"][1]["content"][-1] == {"type": "text", "text": "Q: capital of France?"}
    assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
    assert "max_tokens" not in body  # the server's limit
    logs = " ".join(l["message"] for l in nodes_by_id(done)["ask"]["logs"])
    assert "nim-key" not in logs
