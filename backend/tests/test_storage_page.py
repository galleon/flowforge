"""The Storage page's API: files in the file store, and vector collections through the RAG services."""
import rag_common  # noqa: E402  (on sys.path through conftest.load_service)

import pytest

from .conftest import login
from .fake_models import declare, model_server  # noqa: F401  (fixture)
from .test_large_values import mount_big
from .test_rag import DOCS, ingest_workflow, run
from .test_runs import publish, services, wait_run


@pytest.fixture(autouse=True)
def memory_store():
    rag_common.set_store(rag_common.MemoryStore())
    yield
    rag_common.set_store(None)


async def test_files_by_area_and_run(api, s3, engine):
    mount_big()
    h = await login(api)
    up = (await api.post("/api/artifacts", headers=h, files={"file": ("notes.txt", b"hello", "text/plain")})).json()
    (bid,) = await services(api, h, "big")
    wid = await publish(api, h, {"nodes": [{"id": "make", "service_id": bid, "inputs": {"chars": "`200000`"}}],
                                 "edges": [], "outputs": {"n": "nodes.make.outputs.note"}})
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    assert (await wait_run(api, h, rid, timeout=60))["status"] == "succeeded"

    out = (await api.get("/api/storage/files", headers=h)).json()
    assert out["truncated"] is False
    assert out["areas"]["uploads"] == {"files": 1, "bytes": 5} and out["areas"]["values"]["files"] == 1
    (u,) = out["uploads"]
    assert u["name"] == "notes.txt" and u["kind"] == "upload" and u["ref"]["$artifact"] == up["$artifact"]
    (r,) = out["runs"]
    assert r["run_id"] == rid and r["workflow_title"] and r["status"] == "succeeded" and r["values"] == 1

    (f,) = (await api.get(f"/api/storage/files/runs/{rid}", headers=h)).json()
    assert f["kind"] == "value" and f["size"] > 200_000
    link = (await api.post("/api/artifacts/link", headers=h, json={"ref": f["ref"]})).json()
    assert (await api.get(link["url"])).json() == "x" * 200_000
    assert (await api.get("/api/storage/files/runs/a..b", headers=h)).status_code == 422


async def test_files_need_an_editor(api, s3):
    h = await login(api)
    await api.post("/api/users", headers=h, json={"email": "v@x.io", "password": "viewer-pass-1", "role": "viewer"})
    v = await login(api, "v@x.io", "viewer-pass-1")
    assert (await api.get("/api/storage/files", headers=v)).status_code == 403


async def test_collections(api, s3, engine, model_server):  # noqa: F811
    h = await login(api)
    missing = await api.get("/api/storage/collections", headers=h)
    assert missing.status_code == 404 and missing.json()["detail"]["service"] == "rag-collections"
    await declare(api, h)
    assert (await run(api, h, await ingest_workflow(api, h), {"docs": DOCS}))["status"] == "succeeded"
    for path in ("collections", "documents"):
        await api.post("/api/services/import", headers=h, json={"base_url": f"http://rag-browse/{path}"})

    out = (await api.get("/api/storage/collections", headers=h)).json()
    assert [c["name"] for c in out["collections"]] == ["science"] and out["search"] is False
    await services(api, h, "rag-search")
    assert (await api.get("/api/storage/collections", headers=h)).json()["search"] is True
    docs = (await api.get("/api/storage/collections/science?q=bee", headers=h)).json()
    assert [d["name"] for d in docs["documents"]] == ["bees.md"]
    one = (await api.get(f"/api/storage/collections/science?doc_id={docs['documents'][0]['doc_id']}", headers=h)).json()
    assert "nectar" in " ".join(one["passages"])
    hits = (await api.post("/api/storage/collections/science/search", headers=h,
                           json={"query": "what do worker bees collect?", "top_k": 2})).json()["hits"]
    assert hits[0]["document"] == "bees.md"


async def test_run_files_show_what_they_were_made_from(api, s3, engine):
    """Each run file lists the files its node (or loop item) was given: uploads, or another node's files."""
    h = await login(api)
    ups = [(await api.post("/api/artifacts", headers=h, files={"file": (n, b"hello " * 50, "text/plain")})).json()
           for n in ("a.txt", "b.txt")]
    (gz,) = await services(api, h, "gzip-file")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "object", "format": "artifact"}}}},
        "nodes": [{"id": "zip", "service_id": gz, "inputs": {"file": "item"}, "for_each": "params.files"},
                  {"id": "again", "service_id": gz, "inputs": {"file": "nodes.zip.outputs[0].archive"}}],
        "edges": [{"source": "zip", "target": "again"}],
        "outputs": {"n": "length(nodes.zip.outputs)"}})
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"files": ups}})).json()["id"]
    assert (await wait_run(api, h, rid, timeout=60))["status"] == "succeeded"
    files = {(f["node"], f["name"]): f for f in (await api.get(f"/api/storage/files/runs/{rid}", headers=h)).json()}
    assert [(s["name"], s["kind"]) for s in files[("zip/0", "a.txt.gz")]["sources"]] == [("a.txt", "upload")]
    assert [s["name"] for s in files[("zip/1", "b.txt.gz")]["sources"]] == ["b.txt"]
    (src,) = files[("again", "a.txt.gz.gz")]["sources"]
    assert src["kind"] == "output" and src["ref"]["$artifact"].endswith(f"/runs/{rid}/zip/0/a.txt.gz")
