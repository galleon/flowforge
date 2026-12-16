"""RAG services (in-memory store, a declared embedding model on a fake OpenAI-compatible server),
Docling conversion, and an agentic RAG workflow with a fake Claude."""
import json

import httpx
import pytest

import rag_common  # noqa: E402  (on sys.path through conftest.load_service)

from .conftest import load_service, login
from .fake_models import declare, model_server  # noqa: F401  (fixture)
from .test_llm import KEY, claude  # noqa: F401  (fixture)
from .test_runs import nodes_by_id, publish, services, wait_run

DOCS = [
    {"name": "volcanoes.md", "text": "Volcanoes erupt when magma rises through the crust. Lava flows cool into basalt."},
    {"name": "bees.md", "text": "Honey bees live in colonies. A queen lays eggs; worker bees collect nectar and pollen."},
    {"name": "tides.md", "text": "Tides are caused by the gravity of the moon and the sun pulling on the oceans."},
]
CFG = {"collection": "science", "embedding_model": "embedder"}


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
    md = "# Report\n\nIntro.\n\n## Costs\n\n" + "Costs rose. " * 60 + "\n\n```\n# not a heading\n```\n## Risks\nNone."
    parts = rag_common.chunk_markdown(md, 300, 50)
    assert parts[0] == "Report\n\nIntro." and parts[1].startswith("Report > Costs\n\nCosts rose.")
    assert any("# not a heading" in p for p in parts) and parts[-1] == "Report > Risks\n\nNone."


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


async def test_ingest_skips_known_documents_and_search_finds(api, s3, engine, model_server):  # noqa: F811
    h = await login(api)
    await declare(api, h, document_prefix="doc: ", query_prefix="query: ")
    wid = await ingest_workflow(api, h)
    note = (await api.post("/api/artifacts", headers=h, files={"file": ("notes.txt", b"Bees make honey from nectar.", "text/plain")})).json()
    first = await run(api, h, wid, {"docs": DOCS[:2], "files": [note]})
    assert first["status"] == "succeeded", first
    assert first["outputs"] == {"indexed": 3, "unchanged": 0, "total": 3}
    second = await run(api, h, wid, {"docs": DOCS})
    assert second["outputs"] == {"indexed": 1, "unchanged": 2, "total": 4}

    (search,) = await services(api, h, "rag-search")
    out = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "what do worker bees collect?", "top_k": 2}, "config": CFG})).json()
    hits = out["outputs"]["hits"]
    assert hits[0]["document"] == "bees.md" and hits[0]["metadata"] == {"source": "test"} and len(hits) == 2
    only = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "bees", "documents": ["tides.md"]}, "config": CFG})).json()
    assert {x["document"] for x in only["outputs"]["hits"]} == {"tides.md"}

    # errors: unknown collection; another embedder on an existing collection
    missing = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "x"}, "config": {**CFG, "collection": "nope"}})).json()
    assert missing["detail"]["code"] == "no_collection"
    await declare(api, h, name="other", model="chat-1")
    other = await run(api, h, await ingest_workflow(api, h, {**CFG, "embedding_model": "other"}, name="ingest-2"), {"docs": DOCS[:1]})
    assert other["status"] == "failed" and nodes_by_id(other)["add"]["error"]["code"] == "embedder_mismatch"
    # prefixes of the declared model are sent; the key never is in the run
    embeds = [r for r in model_server.requests if r["path"].endswith("/embeddings") and r["body"]["model"] == "embed-1"]
    assert any(t.startswith("doc: Honey bees") for r in embeds for t in r["body"]["input"])
    assert any(r["body"]["input"] == ["query: what do worker bees collect?"] for r in embeds)


async def test_voyage_embedder(monkeypatch):
    seen = []

    def voyage(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), request.headers["authorization"], body["input_type"], body["model"]))
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, float(i)]} for i in range(len(body["input"]))]})

    monkeypatch.setattr(rag_common, "TRANSPORT", httpx.MockTransport(voyage))
    model = {"name": "voyage", "protocol": "voyage", "base_url": "", "model": "voyage-3.5", "api_key": "vk-1"}
    vecs = await rag_common.embed(model, ["a"] * 130, query=False)
    assert len(vecs) == 130 and vecs[1] == [1.0, 1.0] and len(seen) == 3  # batches of 64
    assert seen[0] == ("https://api.voyageai.com/v1/embeddings", "Bearer vk-1", "document", "voyage-3.5")


DOCLING_MD = "# Annual report\n\n## Volcanoes\n\nLava flows cool into basalt rock.\n\n| Year | Eruptions |\n|---|---|\n| 2025 | 3 |\n"


async def test_docling_then_ingest(api, s3, engine, model_server):  # noqa: F811
    """Convert files with Docling (cached by content), then index the Markdown."""
    calls = []

    def docling(request: httpx.Request) -> httpx.Response:
        calls.append(request.content)
        assert request.url.path == "/v1/convert/file" and b'name="to_formats"' in request.content
        return httpx.Response(200, json={"status": "success", "errors": [], "processing_time": 0.1,
                                         "document": {"filename": "report.pdf", "md_content": DOCLING_MD}})

    mod = load_service("docling")
    mod.TRANSPORT = httpx.MockTransport(docling)
    from app.adapters import http as adapter_http
    adapter_http.MOUNTS["http://docling"] = httpx.ASGITransport(app=mod.app)
    h = await login(api)
    await declare(api, h)
    conv, ingest, search = await services(api, h, "docling", "rag-ingest", "rag-search")
    wid = await publish(api, h, name="docs", graph={
        "params_schema": {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "object", "format": "artifact"}}}},
        "nodes": [{"id": "convert", "service_id": conv, "for_each": "params.files", "inputs": {"file": "item"}, "cache": True},
                  {"id": "add", "service_id": ingest, "inputs": {"documents": "nodes.convert.outputs[*].document"}, "config": CFG}],
        "edges": [{"source": "convert", "target": "add"}],
        "outputs": {"indexed": "nodes.add.outputs.indexed", "md": "nodes.convert.outputs[0].file.filename"},
    })
    pdf = (await api.post("/api/artifacts", headers=h, files={"file": ("report.pdf", b"%PDF-1.4 fake", "application/pdf")})).json()
    first = await run(api, h, wid, {"files": [pdf]})
    assert first["status"] == "succeeded", first
    assert first["outputs"] == {"indexed": 1, "md": "report.md"}
    second = await run(api, h, wid, {"files": [pdf]})
    assert nodes_by_id(second)["convert"]["items"][0]["cached"] is True and len(calls) == 1
    hit = (await api.post(f"/api/services/{search}/test", headers=h, json={
        "inputs": {"query": "lava basalt", "top_k": 1}, "config": CFG})).json()["outputs"]["hits"][0]
    assert hit["text"].startswith("Annual report > Volcanoes\n\nLava flows") and "| 2025 | 3 |" in hit["text"]

    # a PDF straight into rag-ingest: pointed to Docling
    direct = await run(api, h, await ingest_workflow(api, h, name="direct"), {"files": [pdf]})
    assert "Docling" in nodes_by_id(direct)["add"]["error"]["message"]


async def test_agentic_rag_workflow(api, engine, claude, model_server):  # noqa: F811
    """Plan search queries → search each (for_each) → answer from the passages found."""
    h = await login(api)
    await declare(api, h)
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
             "inputs": {"query": "item", "top_k": "`1`"}, "config": CFG},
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


async def test_browse_collections_and_documents(api, s3, engine, model_server):  # noqa: F811
    h = await login(api)
    await declare(api, h)
    run_ = await run(api, h, await ingest_workflow(api, h), {"docs": DOCS})
    assert run_["status"] == "succeeded", run_
    cols = (await api.post("/api/services/import", headers=h, json={"base_url": "http://rag-browse/collections"})).json()
    docs = (await api.post("/api/services/import", headers=h, json={"base_url": "http://rag-browse/documents"})).json()
    assert (cols["name"], docs["name"]) == ("rag-collections", "rag-documents")

    out = (await api.post(f"/api/services/{cols['id']}/test", headers=h, json={"inputs": {}})).json()["outputs"]
    (c,) = out["collections"]
    assert (c["name"], c["embedding_model"], c["documents"]) == ("science", "embedder", 3) and c["chunks"] >= 3
    assert c["updated_at"]

    listed = (await api.post(f"/api/services/{docs['id']}/test", headers=h, json={
        "inputs": {"collection": "science", "limit": 2}})).json()["outputs"]
    assert listed["total"] == 3 and [d["name"] for d in listed["documents"]] == ["bees.md", "tides.md"]
    assert listed["documents"][0]["metadata"] == {"source": "test"} and listed["passages"] is None
    named = (await api.post(f"/api/services/{docs['id']}/test", headers=h, json={
        "inputs": {"collection": "science", "name": "VOLC"}})).json()["outputs"]
    assert [d["name"] for d in named["documents"]] == ["volcanoes.md"]
    one = (await api.post(f"/api/services/{docs['id']}/test", headers=h, json={
        "inputs": {"collection": "science", "doc_id": named["documents"][0]["doc_id"]}})).json()["outputs"]
    assert one["documents"][0]["name"] == "volcanoes.md" and "magma" in " ".join(one["passages"])
    missing = (await api.post(f"/api/services/{docs['id']}/test", headers=h, json={
        "inputs": {"collection": "nope"}})).json()
    assert missing["detail"]["code"] == "no_collection"
