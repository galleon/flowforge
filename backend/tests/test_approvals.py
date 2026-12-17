"""Human approval: a built-in node that pauses the run until a person decides."""
import asyncio
import json

from .conftest import login
from .test_api import make_user
from .test_runs import nodes_by_id, publish, services, wait_run


async def approval_service(api, h) -> str:
    return next(s["id"] for s in (await api.get("/api/services", headers=h)).json() if s["name"] == "approval")


async def waiting(api, h, run_id, node="approve", timeout=30):
    """The run's pending approval request, once its node waits."""
    for _ in range(int(timeout / 0.1)):
        run = (await api.get(f"/api/runs/{run_id}", headers=h)).json()
        assert run["status"] not in ("succeeded", "failed", "cancelled"), run
        if nodes_by_id(run)[node]["status"] == "waiting":
            rows = (await api.get(f"/api/approvals?run_id={run_id}", headers=h)).json()
            assert len(rows) == 1
            return rows[0]
        await asyncio.sleep(0.1)
    raise AssertionError("the approval node never waited")


async def start(api, h, wid, params=None):
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": params or {}})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_approve_with_edited_data_by_a_named_approver(api, engine):
    h = await login(api)
    editor = await make_user(api, h, "ed@test.io", "editor")
    other = await make_user(api, h, "other@test.io", "editor")
    viewer = await make_user(api, h, "view@test.io", "viewer")
    stats, counter = await services(api, h, "text-stats", "slow-counter")
    approval = await approval_service(api, h)
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "nodes": [
            {"id": "stats", "service_id": stats, "inputs": {"text": "params.text"}},
            {"id": "approve", "service_id": approval,
             "templates": {"title": "Count to {{ nodes.stats.outputs.words }}?"},
             "inputs": {"data": "nodes.stats.outputs.words"},
             "config": {"approvers": ["Ed@test.io"], "editable": True}},
            {"id": "count", "service_id": counter, "inputs": {"count": "nodes.approve.outputs.data"},
             "config": {"delay_s": 0.01}},
        ],
        "edges": [{"source": "stats", "target": "approve"}, {"source": "approve", "target": "count"}],
        "outputs": {"total": "nodes.count.outputs.total", "by": "nodes.approve.outputs.by"}})
    run_id = await start(api, h, wid, {"text": "one two three four"})
    req = await waiting(api, h, run_id)
    assert req["title"] == "Count to 4?" and req["data"] == 4 and req["editable"] and req["status"] == "pending"
    assert req["approvers"] == ["ed@test.io"] and req["can_decide"]  # (admin)
    assert req["expires_at"] and req["workflow_name"] == "wf"

    mine = (await api.get("/api/approvals?mine=true", headers=editor)).json()
    assert [a["id"] for a in mine] == [req["id"]]
    assert (await api.get("/api/approvals?mine=true", headers=other)).json() == []
    # a viewer neither decides nor sees the run: the request is not found for them (see access.py)
    assert (await api.get(f"/api/approvals/{req['id']}", headers=viewer)).status_code == 404
    assert (await api.get(f"/api/approvals/{req['id']}", headers=editor)).json()["can_decide"] is True
    url = f"/api/approvals/{req['id']}/decision"
    assert (await api.post(url, headers=viewer, json={"approve": True})).status_code == 403
    assert (await api.post(url, headers=other, json={"approve": True})).status_code == 403

    r = await api.post(url, headers=editor, json={"approve": True, "comment": " ok, but 2 ", "data": 2})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved" and r.json()["decided_by"] == "ed@test.io"
    assert (await api.post(url, headers=h, json={"approve": False})).status_code == 409

    run = await wait_run(api, h, run_id)
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"total": 3, "by": "ed@test.io"}  # 1 + 2: the edited data
    node = nodes_by_id(run)["approve"]
    assert node["status"] == "succeeded" and node["message"] == "approved by ed@test.io: ok, but 2"
    assert node["outputs"]["approved"] is True and node["outputs"]["comment"] == "ok, but 2"
    assert (await api.get("/api/approvals", headers=h)).json() == []  # nothing pending


async def test_reject_skips_or_fails_and_mcp_decides(api, engine):
    h = await login(api)
    approval = await approval_service(api, h)
    (counter,) = await services(api, h, "slow-counter")

    async def flow(name, on_reject):
        return await publish(api, h, {
            "nodes": [{"id": "approve", "service_id": approval, "templates": {"title": "Go?"},
                       "config": {"on_reject": on_reject}},
                      {"id": "count", "service_id": counter, "inputs": {"count": "`2`"}, "config": {"delay_s": 0.01}}],
            "edges": [{"source": "approve", "target": "count"}],
            "outputs": {"approved": "nodes.approve.outputs.approved"}}, name=name)

    # Rejected over MCP; the default on_reject (skip): what follows is skipped, the run succeeds.
    run_id = await start(api, h, await flow("skip", "skip"))
    req = await waiting(api, h, run_id)

    async def rpc(name, args):
        r = await api.post("/api/mcp", headers={**h, "Accept": "application/json, text/event-stream"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return r.json()["result"]

    listed = (await rpc("list_approvals", {}))["structuredContent"]
    assert [a["approval_id"] for a in listed["approvals"]] == [req["id"]]
    done = await rpc("decide_approval", {"approval_id": req["id"], "approve": False, "comment": "not now"})
    assert not done["isError"] and done["structuredContent"]["status"] == "rejected"
    run = await wait_run(api, h, run_id)
    assert run["status"] == "succeeded", run
    nodes = nodes_by_id(run)
    assert nodes["approve"]["status"] == "skipped" and nodes["approve"]["message"] == "rejected by admin@test.io: not now"
    assert nodes["count"]["status"] == "skipped"

    # on_reject fail: the run fails.
    run_id = await start(api, h, await flow("fail", "fail"))
    req = await waiting(api, h, run_id)
    assert (await api.post(f"/api/approvals/{req['id']}/decision", headers=h, json={"approve": False})).status_code == 200
    run = await wait_run(api, h, run_id)
    assert run["status"] == "failed" and nodes_by_id(run)["approve"]["error"]["code"] == "rejected"

    # on_reject continue: what follows runs and reads approved.
    run_id = await start(api, h, await flow("cont", "continue"))
    req = await waiting(api, h, run_id)
    assert (await api.post(f"/api/approvals/{req['id']}/decision", headers=h, json={"approve": False})).status_code == 200
    run = await wait_run(api, h, run_id)
    assert run["status"] == "succeeded" and run["outputs"] == {"approved": False}
    assert nodes_by_id(run)["count"]["status"] == "succeeded"


async def test_expiry_and_cancel(api, engine):
    h = await login(api)
    approval = await approval_service(api, h)
    wid = await publish(api, h, {
        "nodes": [{"id": "approve", "service_id": approval, "templates": {"title": "Go?"},
                   "config": {"expires_after_h": 0.0004, "on_expiry": "approve"}}],  # ~1.4 s
        "edges": [], "outputs": {"approved": "nodes.approve.outputs.approved",
                                 "decision": "nodes.approve.outputs.decision"}})
    run = await wait_run(api, h, await start(api, h, wid), timeout=30)
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"approved": True, "decision": "expired"}
    assert nodes_by_id(run)["approve"]["message"] == "expired: counted as approved"
    a = (await api.get("/api/approvals?status=decided", headers=h)).json()[0]
    assert a["status"] == "expired" and a["decided_by"] == "expiry"

    # A run cancelled while it waits: its request is withdrawn.
    wid = await publish(api, h, {"nodes": [{"id": "approve", "service_id": approval, "templates": {"title": "Wait"}}],
                                 "edges": [], "outputs": {}}, name="cancelme")
    run_id = await start(api, h, wid)
    req = await waiting(api, h, run_id)
    assert (await api.post(f"/api/runs/{run_id}/cancel", headers=h)).status_code == 200
    run = await wait_run(api, h, run_id)
    assert run["status"] == "cancelled"
    assert nodes_by_id(run)["approve"]["status"] == "cancelled"
    assert (await api.get(f"/api/approvals/{req['id']}", headers=h)).json()["status"] == "cancelled"
    r = await api.post(f"/api/approvals/{req['id']}/decision", headers=h, json={"approve": True})
    assert r.status_code == 409


async def test_builtin_service_is_protected(api):
    h = await login(api)
    sid = await approval_service(api, h)
    s = (await api.get(f"/api/services/{sid}", headers=h)).json()
    assert s["adapter"] == "builtin" and "human" in s["tags"]
    assert (await api.delete(f"/api/services/{sid}", headers=h)).status_code == 409
    assert (await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"title": "x"}})).status_code == 409
    assert "builtin" not in [a["kind"] for a in (await api.get("/api/services/adapters", headers=h)).json()]


class Stream:
    """Reads an endless SSE response from the ASGI app, event by event (httpx would wait for its end)."""

    def __init__(self, app, path, headers):
        self.events: asyncio.Queue = asyncio.Queue()
        self.done = asyncio.Event()
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                 "client": ("test", 1), "server": ("test", 80)}
        buf = {"text": ""}

        async def receive():
            await self.done.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.body":
                buf["text"] += msg.get("body", b"").decode()
                while "\n\n" in buf["text"]:
                    block, buf["text"] = buf["text"].split("\n\n", 1)
                    lines = dict(x.split(": ", 1) for x in block.splitlines() if x and not x.startswith(":"))
                    if "event" in lines:
                        await self.events.put((lines["event"], json.loads(lines["data"])))

        self.task = asyncio.create_task(app(scope, receive, send))

    async def next(self, timeout=30):
        return await asyncio.wait_for(self.events.get(), timeout)

    async def close(self):
        self.done.set()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def test_pending_requests_stream_to_their_approvers(api, engine):
    h = await login(api)
    approval = await approval_service(api, h)
    wid = await publish(api, h, {"nodes": [{"id": "approve", "service_id": approval, "templates": {"title": "Ship it?"}}],
                                 "edges": [], "outputs": {}})
    s = Stream(api._transport.app, "/api/approvals/events", h)
    try:
        assert await s.next() == ("pending", [])
        run_id = await start(api, h, wid)
        ev, pending = await s.next()
        assert ev == "pending" and [(a["title"], a["run_id"], a["can_decide"]) for a in pending] == [("Ship it?", run_id, True)]
        r = await api.post(f"/api/approvals/{pending[0]['id']}/decision", headers=h, json={"approve": True})
        assert r.status_code == 200
        assert await s.next() == ("pending", [])
        assert (await wait_run(api, h, run_id))["status"] == "succeeded"
    finally:
        await s.close()
