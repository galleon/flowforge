import asyncio

from .conftest import login
from .test_api import make_user


async def wait_run(api, h, run_id, until=("succeeded", "failed", "cancelled"), timeout=30):
    for _ in range(int(timeout / 0.1)):
        r = (await api.get(f"/api/runs/{run_id}", headers=h)).json()
        if r["status"] in until:
            return r
        await asyncio.sleep(0.1)
    raise AssertionError(f"run still {r['status']}: {r}")


async def publish(api, h, graph, name="wf"):
    wid = (await api.post("/api/workflows", headers=h, json={"name": name})).json()["id"]
    r = await api.put(f"/api/workflows/{wid}/draft", headers=h, json=graph)
    assert r.json()["issues"] == [], r.json()["issues"]
    assert (await api.post(f"/api/workflows/{wid}/versions", headers=h, json={})).status_code == 201
    return wid


async def services(api, h, *names):
    return [(await api.post("/api/services/import", headers=h, json={"base_url": f"http://{n}"})).json()["id"] for n in names]


def nodes_by_id(run):
    return {n["node_id"]: n for n in run["nodes"]}


async def test_chain_runs_end_to_end(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "nodes": [
            {"id": "stats", "service_id": stats, "inputs": {"text": "params.text"}, "config": {"top_n": 1}},
            {"id": "count", "service_id": counter, "inputs": {"count": "nodes.stats.outputs.words"}, "config": {"delay_s": 0.01}},
        ],
        "edges": [{"source": "stats", "target": "count"}],
        "outputs": {"words": "nodes.stats.outputs.words", "total": "nodes.count.outputs.total", "top": "nodes.stats.outputs.top_words[0].word"},
    })
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"text": "a b c a"}})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "queued" and {n["status"] for n in r.json()["nodes"]} == {"pending"}
    run = await wait_run(api, h, r.json()["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"words": 4, "total": 10, "top": "a"}
    n = nodes_by_id(run)
    assert n["stats"]["inputs"] == {"text": "a b c a"} and n["count"]["inputs"] == {"count": 4}
    assert n["count"]["job_id"] and n["count"]["progress"] == 1.0
    assert any("total=10" in log["message"] for log in n["count"]["logs"])
    assert all(x["attempt"] == 1 and x["started_at"] and x["finished_at"] for x in n.values())
    listing = (await api.get(f"/api/runs?workflow_id={wid}", headers=h)).json()
    assert [x["status"] for x in listing] == ["succeeded"] and listing[0]["workflow_name"] == "wf"


async def test_failure_skips_downstream_and_is_not_retried_when_permanent(api, engine):
    h = await login(api)
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}, "n": {"type": "integer"}}},
        "nodes": [
            {"id": "stats", "service_id": stats, "inputs": {"text": "params.text"}},  # params.text missing -> invalid inputs
            {"id": "after", "service_id": counter, "inputs": {"count": "nodes.stats.outputs.words"}},
            {"id": "other", "service_id": counter, "inputs": {"count": "params.n"}, "config": {"delay_s": 0}},
        ],
        "edges": [{"source": "stats", "target": "after"}],
    })
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"n": 2}})).json()["id"]
    run = await wait_run(api, h, rid)
    n = nodes_by_id(run)
    assert run["status"] == "failed"
    assert (n["stats"]["status"], n["after"]["status"], n["other"]["status"]) == ("failed", "skipped", "succeeded")
    assert n["stats"]["attempt"] == 1 and n["stats"]["error"]["code"] == "invalid_inputs"
    assert "text" in n["stats"]["error"]["message"]
    assert run["error"]["nodes"]["stats"].startswith("invalid inputs")


async def test_retryable_failures_are_retried(api, engine):
    h = await login(api)
    manifest = {"name": "down", "version": "1", "mode": "sync", "input_schema": {"type": "object", "properties": {}}}
    sid = (await api.post("/api/services", headers=h, json={"adapter_config": {"base_url": "http://127.0.0.1:9"}, "manifest": manifest})).json()["id"]
    wid = await publish(api, h, {"nodes": [{"id": "down", "service_id": sid, "retries": 1}]})
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    run = await wait_run(api, h, rid)
    node = nodes_by_id(run)["down"]
    assert run["status"] == "failed" and node["attempt"] == 2
    assert node["error"]["code"] == "unreachable" and node["error"]["final"] is True
    assert node["logs"][0]["message"].startswith("attempt 2 (previous:") and node["log_count"] == 1


async def test_cancel_a_running_run(api, engine):
    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = await publish(api, h, {"nodes": [{"id": "slow", "service_id": counter, "inputs": {"count": "`1000`"}, "config": {"delay_s": 0.05}}]})
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).json()["id"]
    for _ in range(100):
        node = nodes_by_id((await api.get(f"/api/runs/{rid}", headers=h)).json())["slow"]
        if node["job_id"] and node["progress"]:
            break
        await asyncio.sleep(0.1)
    assert (await api.post(f"/api/runs/{rid}/cancel", headers=h)).status_code == 200
    run = await wait_run(api, h, rid)
    assert run["status"] == "cancelled" and nodes_by_id(run)["slow"]["status"] == "cancelled"
    assert (await api.post(f"/api/runs/{rid}/cancel", headers=h)).status_code == 409
    # the service-side job was cancelled too
    job = (await api.get(f"/api/services/{counter}/jobs/{nodes_by_id(run)['slow']['job_id']}", headers=h)).json()
    assert job["status"] == "cancelled"


async def test_files_flow_between_nodes(api, engine, s3):
    import gzip

    h = await login(api)
    (gz,) = await services(api, h, "gzip-file")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"doc": {"type": "object", "format": "artifact"}}, "required": ["doc"]},
        "nodes": [
            {"id": "once", "service_id": gz, "inputs": {"file": "params.doc"}},
            {"id": "twice", "service_id": gz, "inputs": {"file": "nodes.once.outputs.archive"}},
        ],
        "edges": [{"source": "once", "target": "twice"}],
        "outputs": {"archive": "nodes.twice.outputs.archive"},
    })
    ref = (await api.post("/api/artifacts", headers=h, files={"file": ("a.txt", b"x" * 5000, "text/plain")})).json()
    rid = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"doc": ref}})).json()["id"]
    run = await wait_run(api, h, rid)
    assert run["status"] == "succeeded", run
    archive = run["outputs"]["archive"]
    assert archive["$artifact"].startswith(f"s3://{s3.bucket}/runs/{rid}/twice/") and "url" not in archive
    link = (await api.post("/api/artifacts/link", headers=h, json={"ref": archive})).json()["url"]
    assert gzip.decompress(gzip.decompress((await api.get(link)).content)) == b"x" * 5000


async def test_run_requests_are_checked(api):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = (await api.post("/api/workflows", headers=h, json={"name": "unpublished"})).json()["id"]
    assert (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={})).status_code == 409
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "nodes": [{"id": "s", "service_id": stats, "inputs": {"text": "params.text"}}]}, name="p")
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_params"
    viewer = await make_user(api, h, "v@test.io", "viewer")
    assert (await api.post(f"/api/workflows/{wid}/runs", headers=viewer, json={"params": {"text": "x"}})).status_code == 403
    # no engine configured in this test
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"text": "x"}})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "engine_unavailable"


async def test_retry_follows_the_job_of_a_crashed_attempt(api):
    """A worker died after the service accepted the job: the next attempt must not start it again."""
    import dataclasses
    import uuid as _uuid

    from temporalio.testing import ActivityEnvironment

    from app import db
    from app.engine.activities import run_node
    from app.models import NodeRun, Run

    h = await login(api)
    (counter,) = await services(api, h, "slow-counter")
    wid = await publish(api, h, {"nodes": [{"id": "slow", "service_id": counter}]})
    # The job the dead attempt had started, still running on the service.
    job = (await api.post(f"/api/services/{counter}/test", headers=h, json={"inputs": {"count": 3}, "config": {"delay_s": 0.05}})).json()
    run_id = _uuid.uuid4()
    async with db.SessionLocal() as s:
        s.add(Run(id=run_id, workflow_id=_uuid.UUID(wid), version=1, params={}, status="running"))
        s.add(NodeRun(run_id=run_id, node_id="slow", status="running", attempt=1, job_id=job["job_id"], warnings=[], logs=[]))
        await s.commit()

    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=2, heartbeat_details=[])
    node = {"id": "slow", "service_id": counter, "inputs": {"count": "`3`"}, "config": {"delay_s": 0.05}}
    outputs = await env.run(run_node, str(run_id), node, {"params": {}, "nodes": {}}, 3)
    assert outputs == {"total": 6, "emitted": 3}
    async with db.SessionLocal() as s:
        nr = (await s.execute(__import__("sqlalchemy").select(NodeRun).where(NodeRun.run_id == run_id))).scalar_one()
    assert nr.job_id == job["job_id"] and nr.status == "succeeded" and nr.attempt == 2
