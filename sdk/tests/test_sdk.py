import asyncio
import importlib.util
import json
import pathlib
import time

import httpx
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "services" / name / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://svc")


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.strip().split("\n\n"):
        ev = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            k, _, v = line.partition(": ")
            ev[k] = v
        if "event" in ev:
            events.append({"id": int(ev["id"]), "event": ev["event"], "data": json.loads(ev["data"])})
    return events


@pytest.mark.asyncio
async def test_sync_describe_and_invoke():
    app = load("text_stats").app
    async with client(app) as c:
        m = (await c.get("/describe")).json()
        assert m["mode"] == "sync" and m["contract_version"] == "1"
        assert m["input_schema"]["required"] == ["text"]
        assert "config_schema" in m
        r = await c.post("/invoke", json={"inputs": {"text": "a b a\nc"}, "config": {"top_n": 1}})
        assert r.status_code == 200
        out = r.json()["outputs"]
        assert out == {"chars": 7, "words": 4, "lines": 2, "top_words": [{"word": "a", "count": 2}]}


@pytest.mark.asyncio
async def test_sync_invalid_input():
    app = load("text_stats").app
    async with client(app) as c:
        r = await c.post("/invoke", json={"inputs": {}})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_inputs"


@pytest.mark.asyncio
async def test_stream_job_events_and_result():
    app = load("slow_counter").app
    async with client(app) as c:
        r = await c.post("/invoke", json={"inputs": {"count": 4}, "config": {"delay_s": 0.01}})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        s = await c.get(f"/jobs/{job_id}/stream")
        events = parse_sse(s.text)
        data = [e["data"]["data"]["value"] for e in events if e["event"] == "data"]
        assert data == [1, 2, 3, 4]
        assert events[-1]["event"] == "result"
        assert events[-1]["data"]["outputs"] == {"total": 10, "emitted": 4}
        # resume from an event id
        s2 = await c.get(f"/jobs/{job_id}/stream", headers={"Last-Event-ID": str(events[-2]["id"])})
        assert [e["event"] for e in parse_sse(s2.text)] == ["result"]
        j = (await c.get(f"/jobs/{job_id}")).json()
        assert j["status"] == "succeeded" and j["progress"] == 1.0


@pytest.mark.asyncio
async def test_cancel():
    app = load("slow_counter").app
    async with client(app) as c:
        job_id = (await c.post("/invoke", json={"inputs": {"count": 100}, "config": {"delay_s": 0.05}})).json()["job_id"]
        await asyncio.sleep(0.1)
        r = await c.post(f"/jobs/{job_id}/cancel")
        assert r.json()["status"] == "cancelled"
        await asyncio.sleep(0.1)
        assert (await c.get(f"/jobs/{job_id}")).json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_thread_handler_and_errors():
    from flowforge_sdk import Service, ServiceError

    svc = Service(name="t", version="0.1.0", mode="async", token="secret")

    @svc.handler
    def run(inputs, config, ctx):
        ctx.progress(0.5, "half")
        time.sleep(0.02)
        if inputs.get("fail"):
            raise ServiceError("nope", code="boom", retryable=True)
        return {"ok": True}

    async with client(svc.app) as c:
        assert (await c.get("/describe")).status_code == 401
        h = {"Authorization": "Bearer secret"}
        assert (await c.get("/health")).status_code == 200
        ok = (await c.post("/invoke", json={"inputs": {}}, headers=h)).json()["job_id"]
        ko = (await c.post("/invoke", json={"inputs": {"fail": True}}, headers=h)).json()["job_id"]
        for _ in range(50):
            a = (await c.get(f"/jobs/{ok}", headers=h)).json()
            b = (await c.get(f"/jobs/{ko}", headers=h)).json()
            if a["status"] in ("succeeded", "failed") and b["status"] in ("succeeded", "failed"):
                break
            await asyncio.sleep(0.02)
        assert a["status"] == "succeeded" and a["outputs"] == {"ok": True}
        assert b["status"] == "failed" and b["error"] == {"code": "boom", "message": "nope", "retryable": True}


def test_model_field_and_ctx_model():
    import pytest
    from pydantic import BaseModel

    from flowforge_sdk import Context, ServiceError, model_field

    class Config(BaseModel):
        embedding_model: str | None = model_field("embedding")

    prop = Config.model_json_schema()["properties"]["embedding_model"]
    assert prop["x-model"] == "embedding"
    ctx = Context({"models": {"e": {"name": "e", "kind": "embedding", "base_url": "http://x/v1", "model": "m"}}}, None)
    assert ctx.model("e", "embedding")["model"] == "m"
    for name, kind, code in ((None, "embedding", "no_model"), ("z", None, "unknown_model"), ("e", "chat", "wrong_model_kind")):
        with pytest.raises(ServiceError) as e:
            ctx.model(name, kind)
        assert e.value.code == code


@pytest.mark.asyncio
async def test_usage_reported_with_results_jobs_and_errors():
    from flowforge_sdk import Service, ServiceError

    sync = Service(name="u-sync", version="1.0.0", mode="sync")

    @sync.handler
    async def run_sync(inputs, config, ctx):
        ctx.usage("m-1", 10, 5, declared="local")
        if (inputs or {}).get("fail"):
            raise ServiceError("bad answer", "invalid_output")
        ctx.usage("m-1", 3, 2, cache_read_tokens=7)
        return {}

    async with client(sync.app) as c:
        body = (await c.post("/invoke", json={"inputs": {}})).json()
        assert [(u["input_tokens"], u["output_tokens"], u["cache_read_tokens"]) for u in body["usage"]] == \
            [(10, 5, 0), (3, 2, 7)]
        assert body["usage"][0]["declared"] == "local"
        r = await c.post("/invoke", json={"inputs": {"fail": True}})
        assert r.status_code == 400 and r.json()["usage"][0]["input_tokens"] == 10  # spent before failing

    job = Service(name="u-job", version="1.0.0", mode="async")

    @job.handler
    def run_job(inputs, config, ctx):  # a thread handler
        for _ in range(3):
            ctx.usage("m-2", 100, 10)
        return {}

    async with client(job.app) as c:
        job_id = (await c.post("/invoke", json={"inputs": {}})).json()["job_id"]
        events = parse_sse((await c.get(f"/jobs/{job_id}/stream")).text)
        assert [e["data"]["usage"]["input_tokens"] for e in events if e["event"] == "usage"] == [100, 100, 100]
        assert len(events[-1]["data"]["usage"]) == 3  # the result lists every call
        assert len((await c.get(f"/jobs/{job_id}")).json()["usage"]) == 3
