"""Runs and files private to their owner (#28): see app/access.py."""
import datetime

from .conftest import login
from .test_api import make_user
from .test_approvals import approval_service, start, waiting
from .test_runs import publish, services, wait_run

PARAMS = {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "object", "format": "artifact"}}}}


async def zip_workflow(api, h):
    (gz,) = await services(api, h, "gzip-file")
    return await publish(api, h, {
        "params_schema": PARAMS,
        "nodes": [{"id": "zip", "service_id": gz, "inputs": {"file": "item"}, "for_each": "params.files"}],
        "edges": [], "outputs": {"archives": "nodes.zip.outputs[*].archive"}})


async def upload(api, h, name):
    return (await api.post("/api/artifacts", headers=h, files={"file": (name, b"secret " * 40, "text/plain")})).json()


async def link(api, h, ref):
    return (await api.post("/api/artifacts/link", headers=h, json={"ref": ref})).status_code


async def test_a_run_and_its_files_are_its_owners(api, s3, engine):
    admin = await login(api)
    ann = await make_user(api, admin, "ann@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    viv = await make_user(api, admin, "viv@test.io", "viewer")
    wid = await zip_workflow(api, admin)

    payslip = await upload(api, ann, "payslip.txt")
    rid = await start(api, ann, wid, {"files": [payslip]})
    run = await wait_run(api, ann, rid, timeout=60)
    assert run["status"] == "succeeded", run["error"]
    archive = run["outputs"]["archives"][0]
    bob_rid = await start(api, bob, wid, {"files": [await upload(api, bob, "notes.txt")]})
    await wait_run(api, bob, bob_rid, timeout=60)

    # Ann: her run, her upload, her outputs
    assert [r["id"] for r in (await api.get("/api/runs", headers=ann)).json()] == [rid]
    assert await link(api, ann, payslip) == 200 and await link(api, ann, archive) == 200
    # Bob and Viv: not found, everywhere
    for h in (bob, viv):
        assert rid not in [r["id"] for r in (await api.get("/api/runs", headers=h)).json()]
        assert (await api.get(f"/api/runs/{rid}", headers=h)).status_code == 404
        assert (await api.get(f"/api/runs/{rid}/events", headers=h)).status_code == 404
        assert await link(api, h, payslip) == 404 and await link(api, h, archive) == 404
    assert (await api.post(f"/api/runs/{rid}/cancel", headers=bob)).status_code == 404
    assert (await api.get(f"/api/storage/files/runs/{rid}", headers=bob)).status_code == 404
    # nor can Bob hand Ann's files to a run of his
    refused = await api.post(f"/api/workflows/{wid}/runs", headers=bob, json={"params": {"files": [payslip]}})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "invalid_artifact"

    # Storage page: each sees their own; an admin may ask for everyone's
    ann_files = (await api.get("/api/storage/files", headers=ann)).json()
    assert [u["name"] for u in ann_files["uploads"]] == ["payslip.txt"] and ann_files["uploads"][0]["owner_email"] == "ann@test.io"
    assert [r["run_id"] for r in ann_files["runs"]] == [rid] and ann_files["runs"][0]["owner_email"] == "ann@test.io"
    assert ann_files["scope"] == "mine" and ann_files["areas"]["uploads"]["files"] == 1
    every = (await api.get("/api/storage/files?everyone=true", headers=admin)).json()
    assert every["scope"] == "all" and {r["run_id"] for r in every["runs"]} == {rid, bob_rid}
    assert (await api.get("/api/storage/files?everyone=true", headers=bob)).json()["scope"] == "mine"
    assert (await api.get("/api/storage/files", headers=admin)).json()["runs"] == []  # the admin's own: none

    # admins see every run and file; the Overview counts the runs one sees
    assert (await api.get(f"/api/runs/{rid}", headers=admin)).status_code == 200 and await link(api, admin, payslip) == 200
    today = datetime.date.today()
    q = {"metrics": ["runs"], "start": str(today - datetime.timedelta(days=1)), "end": str(today + datetime.timedelta(days=1))}
    mine = (await api.post("/api/metrics/query", headers=ann, json=q)).json()
    assert mine["scope"] == "mine" and mine["totals"]["runs"] == 1
    assert (await api.post("/api/metrics/query", headers=admin, json=q)).json()["totals"]["runs"] == 2


async def test_an_approver_sees_the_run_they_decide_on(api, engine):
    admin = await login(api)
    ed = await make_user(api, admin, "ed@test.io", "editor")
    other = await make_user(api, admin, "other@test.io", "editor")
    (stats,) = await services(api, admin, "text-stats")
    wid = await publish(api, admin, {
        "nodes": [{"id": "stats", "service_id": stats, "inputs": {"text": "'hello there'"}},
                  {"id": "approve", "service_id": await approval_service(api, admin),
                   "templates": {"title": "Fine?"}, "config": {"approvers": ["ed@test.io"]}}],
        "edges": [{"source": "stats", "target": "approve"}], "outputs": {}})
    rid = await start(api, admin, wid)
    req = await waiting(api, admin, rid)
    assert (await api.get(f"/api/runs/{rid}", headers=ed)).status_code == 200
    assert [a["id"] for a in (await api.get("/api/approvals", headers=ed)).json()] == [req["id"]]
    assert (await api.get(f"/api/runs/{rid}", headers=other)).status_code == 404
    assert (await api.get("/api/approvals", headers=other)).json() == []
    assert (await api.post(f"/api/approvals/{req['id']}/decision", headers=ed, json={"approve": True})).status_code == 200
    assert (await api.get(f"/api/runs/{rid}", headers=ed)).status_code == 200  # they decided: still theirs to see


async def test_anyones_requests_show_runs_only_while_pending(api, engine):
    """A request any editor may decide shows its run to every editor while it waits, then only to who decided."""
    admin = await login(api)
    ed = await make_user(api, admin, "ed@test.io", "editor")
    other = await make_user(api, admin, "other@test.io", "editor")
    wid = await publish(api, admin, {
        "nodes": [{"id": "approve", "service_id": await approval_service(api, admin), "templates": {"title": "Fine?"}}],
        "edges": [], "outputs": {}})
    rid = await start(api, admin, wid)
    req = await waiting(api, admin, rid)
    assert (await api.get(f"/api/runs/{rid}", headers=other)).status_code == 200
    assert (await api.post(f"/api/approvals/{req['id']}/decision", headers=ed, json={"approve": True})).status_code == 200
    await wait_run(api, admin, rid)
    assert (await api.get(f"/api/runs/{rid}", headers=ed)).status_code == 200
    assert (await api.get(f"/api/runs/{rid}", headers=other)).status_code == 404
    assert (await api.get(f"/api/approvals/{req['id']}", headers=other)).status_code == 404


async def test_service_test_files_are_the_testers(api, s3):
    admin = await login(api)
    ann = await make_user(api, admin, "ann@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    (gz,) = await services(api, admin, "gzip-file")
    mine = await upload(api, ann, "a.txt")
    out = (await api.post(f"/api/services/{gz}/test", headers=ann, json={"inputs": {"file": mine}})).json()["outputs"]
    assert await link(api, ann, out["archive"]) == 200 and await link(api, bob, out["archive"]) == 404
    refused = await api.post(f"/api/services/{gz}/test", headers=bob, json={"inputs": {"file": mine}})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "invalid_artifact"
    tests = (await api.get("/api/storage/files", headers=ann)).json()["runs"]
    assert len(tests) == 1 and tests[0]["owner_email"] == "ann@test.io"
    assert (await api.get("/api/storage/files", headers=bob)).json()["runs"] == []
