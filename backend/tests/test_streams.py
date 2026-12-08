"""Streaming between nodes: a loop over what a stream node emits, end to end."""
from datetime import datetime

from .conftest import login
from .test_control import start
from .test_runs import nodes_by_id, publish, services


def graph(src_service, use_service, n="params.n"):
    return {
        "params_schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
        "nodes": [
            {"id": "count", "service_id": src_service, "inputs": {"count": n}, "config": {"delay_s": 0.02}},
            {"id": "each", "service_id": use_service, "for_each": "nodes.count.stream", "max_parallel": 3,
             "inputs": {"count": "item.value"}, "config": {"delay_s": 0}},
        ],
        "edges": [{"source": "count", "target": "each"}],
        "outputs": {"totals": "nodes.each.outputs[*].total", "sum": "nodes.count.outputs.total"},
    }


async def test_a_loop_over_a_stream(api, engine):
    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = await publish(api, h, graph(counter, counter))
    run = await start(api, h, wid, {"n": 5})
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"totals": [1, 3, 6, 10, 15], "sum": 15}
    n = nodes_by_id(run)
    each, src = n["each"], n["count"]
    assert each["item_count"] == 5 and [i["inputs"] for i in each["items"]] == [{"count": v} for v in range(1, 6)]
    # the consumer started while its source was running
    assert datetime.fromisoformat(each["started_at"]) < datetime.fromisoformat(src["finished_at"])


async def test_a_failed_source_fails_its_consumer(api, engine):
    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = await publish(api, h, graph(counter, counter))
    run = await start(api, h, wid, {"n": 99999})  # over the service's limit: invalid inputs
    n = nodes_by_id(run)
    assert run["status"] == "failed" and n["count"]["status"] == "failed"
    assert n["each"]["status"] == "failed" and n["each"]["error"]["message"] == "stream source 'count' failed"


async def test_stream_consumers_are_checked(api):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = (await api.post("/api/workflows", headers=h, json={"name": "s"})).json()["id"]
    g = graph(counter, counter)
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert issues == []  # item is typed from slow-counter's stream_schema: item.value is an integer
    g["nodes"][1]["inputs"]["count"] = "item"
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert any("expression gives object, expected integer" in i["message"] for i in issues)
    g["nodes"][1]["inputs"]["count"] = "nodes.count.outputs.total"
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert any("still running" in i["message"] and i["level"] == "warning" for i in issues)
    g["edges"] = []
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert any("connect 'count'" in i["message"] for i in issues)
    g = graph(stats, counter)
    g["nodes"][0]["inputs"] = {"text": "'x'"}
    g["nodes"][0]["config"] = {}
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)).json()["issues"]
    assert any("not a stream service" in i["message"] for i in issues)
