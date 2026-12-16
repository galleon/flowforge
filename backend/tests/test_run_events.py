import asyncio
import json

from .conftest import login
from .test_runs import publish, services, wait_run


def parse(body: str) -> list[tuple[str, dict]]:
    out = []
    for block in body.split("\n\n"):
        lines = [x for x in block.splitlines() if x and not x.startswith(":")]
        if lines:
            ev = next(x[7:] for x in lines if x.startswith("event: "))
            data = json.loads(next(x[6:] for x in lines if x.startswith("data: ")))
            out.append((ev, data))
    return out


async def collect(api, h, run_id, timeout=30) -> list[tuple[str, dict]]:
    async def read():
        async with api.stream("GET", f"/api/runs/{run_id}/events", headers=h) as r:
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
            return parse((await r.aread()).decode())
    return await asyncio.wait_for(read(), timeout)


async def test_a_run_streams_its_changes(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        "nodes": [
            {"id": "stats", "service_id": stats, "inputs": {"text": "params.text"}},
            {"id": "count", "service_id": counter, "inputs": {"count": "nodes.stats.outputs.words"}, "config": {"delay_s": 0.3}},
        ],
        "edges": [{"source": "stats", "target": "count"}],
        "outputs": {"total": "nodes.count.outputs.total"},
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"text": "a b c d e"}})).json()["id"]
    evs = await collect(api, h, rid)
    kinds = [e for e, _ in evs]
    assert kinds[0] == "snapshot" and kinds[-1] == "end" and evs[-1][1]["status"] == "succeeded"
    snap = evs[0][1]
    assert snap["id"] == rid and {n["node_id"] for n in snap["nodes"]} == {"stats", "count"} and "graph" in snap

    count_states = [d for e, d in evs if e == "node" and d["node_id"] == "count"]
    assert "logs" not in count_states[0]
    assert [s["status"] for s in count_states][-1] == "succeeded"
    assert any(s["status"] == "running" for s in count_states)
    logs = [d for e, d in evs if e == "logs" and d["node_id"] == "count"]
    assert logs and not logs[-1]["reset"] and logs[-1]["entries"][-1]["message"] == "done, total=15"
    runs = [d for e, d in evs if e == "run"]
    assert runs[-1]["status"] == "succeeded" and runs[-1]["outputs"] == {"total": 15}
    assert "nodes" not in runs[-1] and "graph" not in runs[-1]


async def test_a_finished_run_sends_a_snapshot_and_ends(api, engine):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, {"nodes": [{"id": "s", "service_id": stats, "inputs": {"text": "'hi'"}}]})
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    await wait_run(api, h, rid)
    evs = await collect(api, h, rid)
    assert [e for e, _ in evs] == ["snapshot", "end"] and evs[0][1]["status"] == "succeeded"
    assert (await api.get("/api/runs/00000000-0000-0000-0000-000000000000/events", headers=h)).status_code == 404


async def test_changes_are_pushed_as_they_happen(api):
    """Writes made the way the worker makes them reach an open stream, logs included.

    Each write waits for its events before the next one: a stream coalesces changes made close
    together (by design), so writing on a timer would make what is sent depend on the machine."""
    import uuid

    from app import db
    from app.engine.activities import _set_node
    from app.events import publish as wake_streams
    from app.models import NodeRun, Run

    from .test_approvals import Stream

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, {"nodes": [{"id": "n", "service_id": stats, "inputs": {"text": "'x'"}}]})
    rid = uuid.uuid4()
    async with db.SessionLocal() as s:
        s.add(Run(id=rid, workflow_id=uuid.UUID(wid), version=1, params={}, status="running"))
        s.add(NodeRun(run_id=rid, node_id="n", status="pending", attempt=0, warnings=[], logs=[]))
        await s.commit()
    r = str(rid)
    stream = Stream(api._transport.app, f"/api/runs/{r}/events", h)

    async def until(kind: str) -> list[tuple[str, dict]]:
        """The events up to the first of this kind."""
        got = []
        while not got or got[-1][0] != kind:
            got.append(await stream.next(10))
        return got

    def node(evs):
        return [(d["status"], d["progress"]) for e, d in evs if e == "node"]

    def logs(evs):
        return [(d["reset"], [x["message"] for x in d["entries"]]) for e, d in evs if e == "logs"]

    try:
        assert (await stream.next(10))[0] == "snapshot"
        await _set_node(r, "n", status="running", attempt=1, progress=0.25)
        assert node(await until("node")) == [("running", 0.25)]
        await _set_node(r, "n", progress=0.5, logs=[{"level": "info", "message": "one"}], log_count=1)
        evs = await until("node")
        assert logs(evs) == [(False, ["one"])] and node(evs) == [("running", 0.5)]
        lines = [{"level": "info", "message": m} for m in ("one", "two", "three")]
        await _set_node(r, "n", logs=lines, log_count=3)  # (the node's state has its log count: a node event too)
        evs = await until("node")
        assert logs(evs) == [(False, ["two", "three"])] and node(evs) == [("running", 0.5)]
        await _set_node(r, "n", logs=[{"level": "info", "message": "x"}], log_count=999)  # more than kept: gap
        evs = await until("node")
        assert logs(evs) == [(True, ["x"])] and node(evs) == [("running", 0.5)]
        # as the worker does: the node's last state, then the run's
        await _set_node(r, "n", status="succeeded", progress=1.0)
        async with db.SessionLocal() as s:
            run = await s.get(Run, rid)
            run.status, run.outputs = "succeeded", {"ok": True}
            await s.commit()
        wake_streams(r)
        evs = await until("end")
        assert node(evs) == [("succeeded", 1.0)]
        assert [d["outputs"] for e, d in evs if e == "run"][-1] == {"ok": True}
        assert evs[-1] == ("end", {"status": "succeeded"})
    finally:
        await stream.close()
