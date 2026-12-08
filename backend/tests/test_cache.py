"""Per-node caching: same service version, inputs (files by content) and config → no new call."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from app import db
from app.models import NodeCache

from .conftest import login
from .test_runs import nodes_by_id, publish, services, wait_run


async def run(api, h, wid, params):
    r = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": params})).json()
    return await wait_run(api, h, r["id"])


async def test_cached_node_reuses_outputs(api, engine):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    graph = {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        "nodes": [{"id": "s", "service_id": stats, "inputs": {"text": "params.text"}, "config": {"top_n": 1}, "cache": True}],
        "outputs": {"words": "nodes.s.outputs.words"},
    }
    wid = await publish(api, h, graph)
    first = await run(api, h, wid, {"text": "a b b"})
    second = await run(api, h, wid, {"text": "a b b"})
    other = await run(api, h, wid, {"text": "a b c d"})
    assert first["outputs"] == second["outputs"] == {"words": 3} and other["outputs"] == {"words": 4}
    assert [nodes_by_id(r)["s"]["cached"] for r in (first, second, other)] == [False, True, False]
    assert nodes_by_id(second)["s"]["message"] == "from cache"
    stats_out = (await api.get(f"/api/services/{stats}/cache", headers=h)).json()
    assert stats_out["entries"] == 2 and stats_out["hits"] == 1

    # expired entries are not used
    async with db.SessionLocal() as s:
        await s.execute(update(NodeCache).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await s.commit()
    again = await run(api, h, wid, {"text": "a b b"})
    assert nodes_by_id(again)["s"]["cached"] is False

    # clearing
    assert (await api.delete(f"/api/services/{stats}/cache", headers=h)).json()["deleted"] == 2
    assert nodes_by_id(await run(api, h, wid, {"text": "a b c d"}))["s"]["cached"] is False


async def test_files_are_cached_by_content_and_loops_per_item(api, s3, engine):
    h = await login(api)
    (gz,) = await services(api, h, "gzip-file")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "object", "format": "artifact"}}}},
        "nodes": [{"id": "z", "service_id": gz, "for_each": "params.files", "inputs": {"file": "item"}, "cache": True}],
        "outputs": {"sizes": "nodes.z.outputs[*].original_size"},
    })

    async def upload(data: bytes, name: str):
        return (await api.post("/api/artifacts", headers=h, files={"file": (name, data, "text/plain")})).json()

    a1, b = await upload(b"hello " * 100, "a.txt"), await upload(b"other text", "b.txt")
    first = await run(api, h, wid, {"files": [a1, b]})
    a2 = await upload(b"hello " * 100, "a-again.txt")  # same bytes, another file
    second = await run(api, h, wid, {"files": [a2, await upload(b"new", "c.txt")]})
    assert first["status"] == second["status"] == "succeeded"
    assert [i["cached"] for i in nodes_by_id(second)["z"]["items"]] == [True, False]
    assert second["outputs"]["sizes"] == [600, 3]


async def test_cache_is_checked(api):
    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = (await api.post("/api/workflows", headers=h, json={"name": "c"})).json()["id"]
    g = {"nodes": [{"id": "count", "service_id": counter, "inputs": {"count": "`3`"}, "cache": True},
                   {"id": "each", "service_id": counter, "for_each": "nodes.count.stream", "inputs": {"count": "item.value"}}],
         "edges": [{"source": "count", "target": "each"}]}
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert any(i["field"] == "cache" and "cannot be cached" in i["message"] for i in issues)
