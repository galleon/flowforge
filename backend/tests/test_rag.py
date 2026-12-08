"""RAG services (in-memory store, hash embedder) and an agentic RAG workflow with a fake Claude."""
import json

import httpx
import pytest

import rag_common  # noqa: E402  (on sys.path through conftest.load_service)

from .conftest import login
from .test_llm import KEY, claude  # noqa: F401  (fixture)
from .test_runs import nodes_by_id, publish, services, wait_run

DOCS = [
    {"name": "volcanoes.md", "text": "Volcanoes erupt when magma rises through the crust. Lava flows cool into basalt."},
    {"name": "bees.md", "text": "Honey bees live in colonies. A queen lays eggs; worker bees collect nectar and pollen."},
    {"name": "tides.md", "text": "Tides are caused by the gravity of the moon and the sun pulling on the oceans."},
]
CFG = {"collection": "science", "embedder": "hash"}


@pytest.fixture(autouse=True)
def memory_store():
    rag_common.set_store(rag_common.MemoryStore())
    yield
    rag_common.set_store(None)


def test_chunking():
    text = "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(10))
    chunks = rag_common.chunk_text(text, 400, 80)
    assert len(chunks) > 5 and all(len(c) <= 400 for c in chunks)
    assert all(c[0].isalnum() for c in chunks)  # cut on word bounds
    assert rag_common.chunk_text("  \n ", 400, 80) == []


async def run(api, h, wid, params):
    r = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": params})).json()
    return await wait_run(api, h, r["id"])


async def ingest_workflow(api, h, config=CFG, name="ingest"):
    found = [x["id"] for x in (await api.get("/api/services", headers=h)).json() if x["name"] == "rag-ingest"]
    ingest = found[0] if found else (await services(api, h, "rag-ingest"))[0]
    return await publish(api, h, name=name, graph={
        "params_schema": {"type": "object", "properties": {
            "files": {"type": "array", "items": {"type": "object", "format": "artifact"}},
            "docs": {"type": "array", "items": {"type": "object"}}}},
        "nodes": [{"id": "add", "service_id": ingest, "config": config,
                   "inputs": {"files": "params.files || `[]`", "documents": "params.docs || `[]`",
                              "metadata": "{source: 'test'}"}}],
        "outputs": {"indexed": "nodes.add.outputs.indexed", "unchanged": "nodes.add.outputs.unchanged",
                    "total": "nodes.add.outputs.total_documents"},
    })


async def test_ingest_skips_known_documents_and_search_finds(api, s3, engine):
    h = await login(api)
    wid = await ingest_workflow(api, h)
    note = (await api.post("/api/artifacts", headers=h, files={"file": ("notes.txt", b"Bees make honey from nectar.", "text/plain")})).json()
    first = await run(api, h, wid, {"docs": DOCS[:2], "files": [note]})
    assert first["status"] == "succeeded", first
    assert first["outputs"] == {"indexed": 3, "unchanged": 0, "total": 3}
    second = await run(api, h, wid, {"docs": DOCS})
    assert second["outputs"] == {"indexed": 1, "unchanged": 2, "total": 4}

    (search,) = await services(api, h, "rag-search")
    out = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "what do worker bees collect?", "top_k": 2}, "config": {"collection": "science"}})).json()
    hits = out["outputs"]["hits"]
    assert hits[0]["document"] == "bees.md" and hits[0]["metadata"] == {"source": "test"} and len(hits) == 2
    only = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "bees", "documents": ["tides.md"]}, "config": {"collection": "science"}})).json()
    assert {x["document"] for x in only["outputs"]["hits"]} == {"tides.md"}

    # errors: unknown collection; another embedder on an existing collection
    missing = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "x"}, "config": {"collection": "nope"}})).json()
    assert missing["detail"]["code"] == "no_collection"
    other = await run(api, h, await ingest_workflow(api, h, {**CFG, "model": "hash-128"}, name="ingest-128"), {"docs": DOCS[:1]})
    assert other["status"] == "failed" and nodes_by_id(other)["add"]["error"]["code"] == "embedder_mismatch"


async def test_voyage_embedder(api, monkeypatch):
    seen = []

    def voyage(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.headers["authorization"], body["input_type"], body["model"]))
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, float(i)]} for i in range(len(body["input"]))]})

    monkeypatch.setattr(rag_common, "TRANSPORT", httpx.MockTransport(voyage))
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    with pytest.raises(rag_common.ServiceError, match="no Voyage API key"):
        await rag_common.embed("voyage", "voyage-3.5", ["a"], query=False, api_key=None)
    monkeypatch.setenv("VOYAGE_API_KEY", "vk-1")
    vecs = await rag_common.embed("voyage", "voyage-3.5", ["a"] * 130, query=False, api_key=None)
    assert len(vecs) == 130 and vecs[1] == [1.0, 1.0]
    assert seen[0] == ("Bearer vk-1", "document", "voyage-3.5") and len(seen) == 2  # batches of 128


async def test_agentic_rag_workflow(api, engine, claude):  # noqa: F811
    """Plan search queries → search each (for_each) → answer from the passages found."""
    h = await login(api)
    await run(api, h, await ingest_workflow(api, h), {"docs": DOCS})
    llm, search = await services(api, h, "llm", "rag-search")
    graph = {
        "params_schema": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
        "nodes": [
            {"id": "plan", "service_id": llm, "config": {"output_schema": {
                "type": "object", "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
                "required": ["queries"]}},
             "templates": {"prompt": "Write search queries for: {{ params.question }}"}},
            {"id": "search", "service_id": search, "for_each": "nodes.plan.outputs.data.queries",
             "inputs": {"query": "item", "top_k": "`1`"}, "config": {"collection": "science"}},
            {"id": "answer", "service_id": llm,
             "templates": {"prompt": "Sources:\n{% for r in nodes.search.outputs %}{% for h in r.hits %}"
                                     "[{{ h.document }}] {{ h.text }}\n{% endfor %}{% endfor %}"
                                     "Question: {{ params.question }}"}},
        ],
        "edges": [{"source": "plan", "target": "search"}, {"source": "search", "target": "answer"}],
        "outputs": {"answer": "nodes.answer.outputs.text",
                    "sources": "nodes.search.outputs[*].hits[0].document"},
    }
    wid = await publish(api, h, graph, name="agentic-rag")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "prod", "secrets": {"plan": {"api_key": KEY}, "answer": {"api_key": KEY}}})).json()
    claude.replies = [{"text": json.dumps({"queries": ["moon gravity oceans", "lava basalt"]})},
                      {"text": "Tides come from the moon; lava cools into basalt."}]
    r = (await api.post(f"/api/instances/{inst['id']}/runs", headers=h, json={
        "params": {"question": "What causes tides, and what does lava become?"}})).json()
    done = await wait_run(api, h, r["id"])
    assert done["status"] == "succeeded", done
    assert done["outputs"]["sources"] == ["tides.md", "volcanoes.md"]
    prompt = claude.requests[1]["body"]["messages"][0]["content"]
    prompt = prompt if isinstance(prompt, str) else prompt[0]["text"]
    assert "[tides.md] Tides are caused" in prompt and "[volcanoes.md]" in prompt
