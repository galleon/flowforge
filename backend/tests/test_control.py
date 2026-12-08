"""Conditions and loops, end to end on a local Temporal server."""
import asyncio
import gzip

from .conftest import login
from .test_runs import nodes_by_id, publish, services, wait_run

TEXTS = {"type": "object", "properties": {"texts": {"type": "array", "items": {"type": "string"}}, "go": {"type": "boolean"}}}


async def start(api, h, wid, params):
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": params})
    assert r.status_code == 201, r.text
    return await wait_run(api, h, r.json()["id"])


async def test_conditions_choose_a_branch_and_branches_rejoin(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"go": {"type": "boolean"}}},
        "nodes": [
            {"id": "yes", "service_id": stats, "inputs": {"text": "'a b c'"}, "when": "params.go"},
            {"id": "no", "service_id": stats, "inputs": {"text": "'a'"}, "when": "!(params.go)"},
            {"id": "after_yes", "service_id": counter, "inputs": {"count": "nodes.yes.outputs.words"}, "config": {"delay_s": 0}},
            {"id": "join", "service_id": counter, "trigger": "none_failed", "config": {"delay_s": 0},
             "inputs": {"count": "nodes.yes.outputs.words || nodes.no.outputs.words"}},
        ],
        "edges": [{"source": "yes", "target": "after_yes"}, {"source": "yes", "target": "join"}, {"source": "no", "target": "join"}],
        "outputs": {"n": "nodes.join.outputs.emitted"},
    })
    run = await start(api, h, wid, {"go": False})
    n = nodes_by_id(run)
    assert run["status"] == "succeeded" and run["outputs"] == {"n": 1}
    assert (n["yes"]["status"], n["no"]["status"], n["after_yes"]["status"], n["join"]["status"]) == \
        ("skipped", "succeeded", "skipped", "succeeded")
    assert n["yes"]["message"] == "condition is false: params.go" and n["after_yes"]["message"] is None
    run = await start(api, h, wid, {"go": True})
    assert run["outputs"] == {"n": 3} and nodes_by_id(run)["no"]["status"] == "skipped"


async def test_a_loop_runs_once_per_item_and_gives_a_list(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": TEXTS,
        "nodes": [
            {"id": "each", "service_id": stats, "for_each": "params.texts", "max_parallel": 2, "inputs": {"text": "item"}},
            {"id": "total", "service_id": counter, "inputs": {"count": "sum(nodes.each.outputs[*].words)"}, "config": {"delay_s": 0},
             "when": "length(nodes.each.outputs) > `0`"},
        ],
        "edges": [{"source": "each", "target": "total"}],
        "outputs": {"words": "nodes.each.outputs[*].words", "total": "nodes.total.outputs.emitted"},
    })
    run = await start(api, h, wid, {"texts": ["a", "a b", "a b c"]})
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"words": [1, 2, 3], "total": 6}
    each = nodes_by_id(run)["each"]
    assert each["item_count"] == 3 and [len(o["top_words"]) for o in each["outputs"]] == [1, 2, 3]
    assert [(i["item"], i["status"], i["inputs"]) for i in each["items"]] == \
        [(0, "succeeded", {"text": "a"}), (1, "succeeded", {"text": "a b"}), (2, "succeeded", {"text": "a b c"})]

    run = await start(api, h, wid, {"texts": []})  # nothing to do is fine
    assert run["status"] == "succeeded" and run["outputs"] == {"words": [], "total": None}
    assert nodes_by_id(run)["total"]["status"] == "skipped"
    each = nodes_by_id(run)["each"]
    assert each["status"] == "succeeded" and each["outputs"] == [] and each["items"] == []


async def test_a_failing_item_fails_the_loop_and_stops_new_items(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"texts": {"type": "array"}}},
        "nodes": [
            {"id": "each", "service_id": stats, "for_each": "params.texts", "max_parallel": 1, "inputs": {"text": "item"}},
            {"id": "after", "service_id": counter, "inputs": {"count": "length(nodes.each.outputs)"}},
        ],
        "edges": [{"source": "each", "target": "after"}],
    })
    run = await start(api, h, wid, {"texts": ["ok", 42, "never"]})
    n = nodes_by_id(run)
    assert run["status"] == "failed" and n["after"]["status"] == "skipped"
    assert n["each"]["status"] == "failed" and n["each"]["error"]["message"].startswith("item 1: invalid inputs")
    assert [i["status"] for i in n["each"]["items"]] == ["succeeded", "failed", "skipped"]
    assert run["error"]["nodes"]["each"].startswith("item 1:")

    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"word": {}}},
        "nodes": [{"id": "each", "service_id": stats, "for_each": "params.word", "inputs": {"text": "item"}}],
    }, name="not-a-list")
    run = await start(api, h, wid, {"word": "not a list"})
    each = nodes_by_id(run)["each"]
    assert each["status"] == "failed" and each["error"]["code"] == "invalid_loop" and "gave str" in each["error"]["message"]


async def test_files_in_a_loop_get_one_folder_per_item(api, engine, s3):
    h = await login(api)
    (gz,) = await services(api, h, "gzip-file")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"docs": {"type": "array", "items": {"type": "object", "format": "artifact"}}}},
        "nodes": [{"id": "gz", "service_id": gz, "for_each": "params.docs", "inputs": {"file": "item"}}],
        "outputs": {"archives": "nodes.gz.outputs[*].archive"},
    })
    refs = [(await api.post("/api/artifacts", headers=h, files={"file": (f"{i}.txt", bytes([65 + i]) * 3000, "text/plain")})).json()
            for i in range(2)]
    run = await start(api, h, wid, {"docs": refs})
    assert run["status"] == "succeeded", run
    for i, a in enumerate(run["outputs"]["archives"]):
        assert a["$artifact"].startswith(f"s3://{s3.bucket}/runs/{run['id']}/gz/{i}/")
        link = (await api.post("/api/artifacts/link", headers=h, json={"ref": a})).json()["url"]
        assert gzip.decompress((await api.get(link)).content) == bytes([65 + i]) * 3000


async def test_cancelling_a_loop(api, engine):
    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"ns": {"type": "array"}}},
        "nodes": [{"id": "slow", "service_id": counter, "for_each": "params.ns", "max_parallel": 1,
                   "inputs": {"count": "item"}, "config": {"delay_s": 0.05}}],
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"ns": [1000, 1000, 1000]}})).json()["id"]
    for _ in range(100):
        node = nodes_by_id((await api.get(f"/api/runs/{rid}", headers=h)).json())["slow"]
        if node["items"] and node["items"][0]["status"] == "running":  # (in tests, service progress arrives at the end)
            break
        await asyncio.sleep(0.1)
    assert node["status"] == "running" and node["progress"] == 0 and node["message"] == "0/3 items"
    assert [i["status"] for i in node["items"]] == ["running", "pending", "pending"]  # max_parallel 1
    assert (await api.post(f"/api/runs/{rid}/cancel", headers=h)).status_code == 200
    run = await wait_run(api, h, rid)
    slow = nodes_by_id(run)["slow"]
    assert run["status"] == "cancelled" and slow["status"] == "cancelled"
    assert [i["status"] for i in slow["items"]] == ["cancelled", "cancelled", "cancelled"]
