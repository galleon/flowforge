"""Large values: moved to the file store out of the engine's history, loaded back for the next node."""
import httpx
from pydantic import BaseModel

from flowforge_sdk import Context, Service

from .conftest import login
from .test_runs import nodes_by_id, publish, services, wait_run


class BigIn(BaseModel):
    chars: int = 0
    items: int = 0
    item_chars: int = 10


class BigOut(BaseModel):
    text: str
    items: list[str]
    note: str


big = Service(name="big", version="1.0.0", title="Big", description="Returns values of the requested size.",
              inputs=BigIn, outputs=BigOut)


@big.handler
async def make(inputs: BigIn, config: BaseModel, ctx: Context) -> BigOut:
    return BigOut(text="x" * inputs.chars, note="small",
                  items=[f"{i:06d}" + "y" * max(inputs.item_chars - 6, 0) for i in range(inputs.items)])


def mount_big():
    from app.adapters import http as adapter_http

    adapter_http.MOUNTS["http://big"] = httpx.ASGITransport(app=big.app)


# ------------------------------------------------------------------------------- unit
async def test_spill_moves_the_largest_strings_and_keeps_the_structure(s3):
    from app import values

    small = {"a": 1, "b": "x" * 100}
    assert await values.spill(small, "r1", 1024) is small
    data = {"doc": {"name": "a.pdf", "markdown": "m" * 50_000, "pages": 3}, "summary": "s" * 3000, "ok": True}
    out = await values.spill(data, "r1", 8 * 1024)
    ref = out["doc"]["markdown"]
    assert values.is_value_ref(ref) and ref["type"] == "string" and ref["size"] == 50_002 and ref["preview"] == "m" * 160
    assert out["doc"]["name"] == "a.pdf" and out["ok"] is True and out["summary"] == "s" * 3000  # it fits now
    assert data["doc"]["markdown"] == "m" * 50_000  # the original is untouched
    assert await values.resolve(out) == data
    again = await values.spill(data, "r1", 8 * 1024)  # same content, same object
    assert again["doc"]["markdown"][values.VALUE_KEY] == ref[values.VALUE_KEY]


async def test_spill_moves_lists_when_strings_are_not_enough(s3):
    from app import values

    data = {"rows": [{"id": i, "name": f"row {i}"} for i in range(5000)], "total": 5000}
    out = await values.spill(data, "r2", 4 * 1024)
    assert values.is_value_ref(out["rows"]) and out["rows"]["type"] == "array" and out["rows"]["preview"] == "5000 items"
    assert out["total"] == 5000 and await values.resolve(out) == data


async def test_only_run_values_can_be_loaded(s3):
    from app import values

    import pytest

    bad = {values.VALUE_KEY: f"s3://{s3.bucket}/uploads/2026/12/abc/secret.json"}
    with pytest.raises(values.LargeValueError):
        await values.load(bad)
    with pytest.raises(values.LargeValueError):
        await values.load({values.VALUE_KEY: "s3://another-bucket/runs/r/values/x.json"})


# -------------------------------------------------------------------------- end to end
async def test_a_value_over_the_engine_limit_reaches_the_next_node(api, engine, s3):
    """3 MB of text: over Temporal's 2 MB per value, so the run would fail without the file store."""
    mount_big()
    h = await login(api)
    bid, stats = await services(api, h, "big", "text-stats")
    wid = await publish(api, h, {
        "nodes": [
            {"id": "make", "service_id": bid, "inputs": {"chars": "`3000000`"}},
            {"id": "count", "service_id": stats, "inputs": {"text": "nodes.make.outputs.text"},
             "when": "nodes.make.outputs.text"},
        ],
        "edges": [{"source": "make", "target": "count"}],
        "outputs": {"chars": "nodes.count.outputs.chars", "note": "nodes.make.outputs.note",
                    "head": "nodes.make.outputs.text"},
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    run = await wait_run(api, h, rid, timeout=60)
    assert run["status"] == "succeeded", run
    assert run["outputs"]["chars"] == 3_000_000 and run["outputs"]["note"] == "small"
    assert run["outputs"]["head"] == "x" * 3_000_000  # the run's outputs are whole
    n = nodes_by_id(run)
    ref = n["make"]["outputs"]["text"]  # the node row keeps the reference
    assert ref["$value"].startswith(f"s3://{s3.bucket}/runs/{rid}/values/") and ref["size"] == 3_000_002
    assert n["count"]["inputs"]["text"]["$value"] == ref["$value"]
    link = await api.post("/api/artifacts/link", headers=h, json={"ref": ref})
    assert link.status_code == 200
    body = await api.get(link.json()["url"])
    assert body.status_code == 200 and body.json() == "x" * 3_000_000


async def test_large_values_in_loops(api, engine, s3):
    """Loop items over a large list moved to the file store, each item's large output moved too."""
    mount_big()
    h = await login(api)
    bid, stats = await services(api, h, "big", "text-stats")
    wid = await publish(api, h, {
        "nodes": [
            {"id": "list", "service_id": bid, "inputs": {"items": "`40`", "item_chars": "`60000`"}},
            {"id": "each", "service_id": stats, "inputs": {"text": "item"}, "for_each": "nodes.list.outputs.items"},
        ],
        "edges": [{"source": "list", "target": "each"}],
        "outputs": {"chars": "nodes.each.outputs[*].chars"},
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    run = await wait_run(api, h, rid, timeout=120)
    assert run["status"] == "succeeded", run
    assert run["outputs"]["chars"] == [60000] * 40
    items = nodes_by_id(run)["list"]["outputs"]["items"]  # each string moved: the list stays
    assert len(items) == 40 and all(x["$value"] for x in items)


async def test_a_loop_over_a_moved_list(api, engine, s3):
    """Many small items: no string is worth moving, so the list goes as a whole; the loop loads it back."""
    mount_big()
    h = await login(api)
    bid, stats = await services(api, h, "big", "text-stats")
    wid = await publish(api, h, {
        "nodes": [
            {"id": "list", "service_id": bid, "inputs": {"items": "`900`", "item_chars": "`200`"}},
            {"id": "each", "service_id": stats, "inputs": {"text": "item"}, "for_each": "nodes.list.outputs.items",
             "max_parallel": 20},
        ],
        "edges": [{"source": "list", "target": "each"}],
        "outputs": {"chars": "nodes.each.outputs[*].chars"},
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    run = await wait_run(api, h, rid, timeout=180)
    assert run["status"] == "succeeded", run["error"]
    assert run["outputs"]["chars"] == [200] * 900
    moved = nodes_by_id(run)["list"]["outputs"]["items"]
    assert moved["type"] == "array" and moved["preview"] == "900 items"


async def test_large_params(api, engine, s3):
    mount_big()
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        "nodes": [{"id": "count", "service_id": stats, "inputs": {"text": "params.text"}}],
        "edges": [], "outputs": {"chars": "nodes.count.outputs.chars"},
    })
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"text": "z" * 2_500_000}})
    assert r.status_code == 201, r.text[:300]
    run = await wait_run(api, h, r.json()["id"], timeout=60)
    assert run["status"] == "succeeded", run["error"]
    assert run["outputs"]["chars"] == 2_500_000 and run["params"]["text"] == "z" * 2_500_000
