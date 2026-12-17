"""How long runs and files are kept, and deleting them (#27): see app/retention.py."""
from datetime import timedelta

import rag_common  # noqa: E402  (on sys.path through conftest.load_service)

import pytest

from .conftest import login, reset_settings
from .fake_models import declare, model_server  # noqa: F401  (fixture)
from .test_access import link, upload, zip_workflow
from .test_api import make_user
from .test_approvals import approval_service, start, waiting
from .test_rag import DOCS, ingest_workflow, run as rag_run
from .test_runs import publish, wait_run

DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def memory_store():
    rag_common.set_store(rag_common.MemoryStore())
    yield
    rag_common.set_store(None)


async def clean(dry_run=True, after=timedelta(0)):
    from app import db, retention

    async with db.SessionLocal() as s:
        return await retention.clean(s, dry_run=dry_run, now=retention.utcnow() + after)


async def service_id(api, h, name):
    return next(x["id"] for x in (await api.get("/api/services", headers=h)).json() if x["name"] == name)


def key(ref):
    return ref["$artifact"].split("/", 3)[3]


async def test_deleting_a_run_deletes_its_files_and_the_uploads_only_it_used(api, s3, engine):
    admin = await login(api)
    ann = await make_user(api, admin, "ann@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    wid = await zip_workflow(api, admin)
    own, shared = await upload(api, ann, "own.txt"), await upload(api, ann, "shared.txt")
    rid = await start(api, ann, wid, {"files": [own, shared]})
    other = await start(api, ann, wid, {"files": [shared]})
    for r in (rid, other):
        assert (await wait_run(api, ann, r, timeout=60))["status"] == "succeeded"
    archive = (await api.get(f"/api/runs/{rid}", headers=ann)).json()["outputs"]["archives"][0]

    assert (await api.delete(f"/api/runs/{rid}", headers=bob)).status_code == 404  # not his to see
    gone = await api.delete(f"/api/runs/{rid}", headers=ann)
    assert gone.status_code == 200, gone.text
    assert gone.json()["uploads"] == [key(own)] and gone.json()["bytes"] > 0
    assert (await api.get(f"/api/runs/{rid}", headers=ann)).status_code == 404
    assert await s3.head(key(own)) is None and await s3.head(key(archive)) is None
    assert await link(api, ann, shared) == 200  # the other run still uses it
    assert (await api.get(f"/api/storage/files/runs/{rid}", headers=admin)).status_code == 200  # nothing left
    assert (await api.get(f"/api/storage/files/runs/{rid}", headers=admin)).json() == []


async def test_a_running_run_is_not_deleted(api, engine):
    admin = await login(api)
    wid = await publish(api, admin, {"nodes": [{"id": "approve", "service_id": await approval_service(api, admin),
                                                "templates": {"title": "Fine?"}}], "edges": [], "outputs": {}})
    rid = await start(api, admin, wid)
    await waiting(api, admin, rid)
    refused = await api.delete(f"/api/runs/{rid}", headers=admin)
    assert refused.status_code == 409 and "cancel it first" in refused.json()["detail"]


async def test_clean_up_by_age(api, s3, engine):
    admin = await login(api)
    ann = await make_user(api, admin, "ann@test.io", "editor")
    wid = await zip_workflow(api, admin)
    given, lost = await upload(api, ann, "given.txt"), await upload(api, ann, "lost.txt")
    rid = await start(api, ann, wid, {"files": [given]})
    assert (await wait_run(api, ann, rid, timeout=60))["status"] == "succeeded"
    gz = await service_id(api, admin, "gzip-file")
    tested = (await api.post(f"/api/services/{gz}/test", headers=ann, json={"inputs": {"file": given}})).json()
    test_dir = key(tested["outputs"]["archive"]).split("/")[1]

    assert (await clean(after=DAY)).summary().startswith("clean-up would remove 0 run(s), 0 upload(s), 0 other")
    week = await clean(after=8 * DAY)
    assert week.folders == [f"runs/{test_dir}/"] and week.uploads == [] and week.runs == []
    month = await clean(after=31 * DAY)
    assert month.uploads == [key(lost)] and month.runs == []  # `given` is the run's
    later = await clean(after=91 * DAY)
    assert later.runs == [rid] and later.uploads == sorted([key(given), key(lost)])
    assert await s3.head(key(lost)) is not None  # dry runs only tell

    done = await clean(dry_run=False, after=91 * DAY)
    assert done.runs == [rid] and not done.errors and done.bytes > 0
    assert (await api.get(f"/api/runs/{rid}", headers=admin)).status_code == 404
    assert await s3.head(key(given)) is None and await s3.head(key(lost)) is None
    assert (await api.get("/api/storage/files?everyone=true", headers=admin)).json()["runs"] == []
    assert (await clean(after=91 * DAY)).summary().startswith("clean-up would remove 0 run(s), 0 upload(s)")


async def test_what_uses_an_upload_keeps_it(api, s3, engine):
    admin = await login(api)
    wid = await zip_workflow(api, admin)
    kept = await upload(api, admin, "kept.txt")
    inst = await api.post(f"/api/workflows/{wid}/instances", headers=admin, json={"name": "monthly", "params": {"files": [kept]}})
    assert inst.status_code == 201, inst.text
    assert (await clean(after=365 * DAY)).uploads == []
    out = (await api.get("/api/storage/files", headers=admin)).json()
    assert out["uploads"][0]["kept"] == "used by an instance" and out["uploads"][0]["removal"] is None
    refused = await api.delete("/api/storage/files", headers=admin, params={"key": key(kept)})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "in_use"


async def test_runs_of_a_deleted_workflow_leave_no_files(api, s3, engine):
    admin = await login(api)
    wid = await zip_workflow(api, admin)
    rid = await start(api, admin, wid, {"files": [await upload(api, admin, "a.txt")]})
    await wait_run(api, admin, rid, timeout=60)
    assert (await api.delete(f"/api/workflows/{wid}", headers=admin)).status_code == 204
    assert (await clean(after=timedelta(minutes=5))).folders == []  # a moment's grace
    soon = await clean(dry_run=False, after=2 * timedelta(hours=1))
    assert soon.folders == [f"runs/{rid}/"]
    assert (await s3.list(f"runs/{rid}/"))[0] == []


async def test_a_run_that_built_a_collection_is_kept_while_it_exists(api, s3, engine, model_server):  # noqa: F811
    h = await login(api)
    await declare(api, h)
    wid = await ingest_workflow(api, h)
    rid = (await rag_run(api, h, wid, {"docs": DOCS}))["id"]
    late = 91 * DAY
    unknown = await clean(after=late)  # the collections cannot be listed: kept
    assert unknown.runs == [] and unknown.kept_for_collections == 1
    for path in ("collections", "documents"):
        await api.post("/api/services/import", headers=h, json={"base_url": f"http://rag-browse/{path}"})
    assert (await clean(after=late)).kept_for_collections == 1  # "science" exists

    rag_common.set_store(rag_common.MemoryStore())  # the collection is gone
    assert (await clean(after=late)).runs == [rid]


async def test_keep_collection_files_off(api, s3, engine, model_server, monkeypatch):  # noqa: F811
    h = await login(api)
    await declare(api, h)
    rid = (await rag_run(api, h, await ingest_workflow(api, h), {"docs": DOCS}))["id"]
    monkeypatch.setenv("FLOWFORGE_KEEP_COLLECTION_FILES", "false")
    reset_settings()
    assert (await clean(after=91 * DAY)).runs == [rid]


async def test_storage_page_dates_and_deleting(api, s3, engine):
    admin = await login(api)
    ann = await make_user(api, admin, "ann@test.io", "editor")
    bob = await make_user(api, admin, "bob@test.io", "editor")
    wid = await zip_workflow(api, admin)
    used, spare = await upload(api, ann, "used.txt"), await upload(api, ann, "spare.txt")
    rid = await start(api, ann, wid, {"files": [used]})
    await wait_run(api, ann, rid, timeout=60)
    gz = await service_id(api, admin, "gzip-file")
    tested = (await api.post(f"/api/services/{gz}/test", headers=ann, json={"inputs": {"file": spare}})).json()
    test_dir = key(tested["outputs"]["archive"]).split("/")[1]

    out = (await api.get("/api/storage/files", headers=ann)).json()
    assert out["retention"] == {"runs_days": 90, "uploads_days": 30, "tests_days": 7, "keep_collections": True}
    files = {f["name"]: f for f in out["uploads"]}
    assert files["used.txt"]["kept"] == "used by a run" and files["used.txt"]["removal"] is None
    assert files["spare.txt"]["removal"] and files["spare.txt"]["kept"] is None
    runs = {r["run_id"]: r for r in out["runs"]}
    assert runs[rid]["removal"] and runs[test_dir]["removal"]

    assert (await api.delete("/api/storage/files", headers=bob, params={"key": key(spare)})).status_code == 404
    assert (await api.delete("/api/storage/files", headers=ann, params={"key": key(used)})).status_code == 409
    assert (await api.delete("/api/storage/files", headers=ann, params={"key": f"runs/{rid}/"})).status_code == 409
    assert (await api.delete("/api/storage/files", headers=bob, params={"key": f"runs/{test_dir}/"})).status_code == 404
    assert (await api.delete("/api/storage/files", headers=ann, params={"key": f"runs/{test_dir}/"})).status_code == 200
    ok = await api.delete("/api/storage/files", headers=ann, params={"key": key(spare)})
    assert ok.status_code == 200 and ok.json()["bytes"] > 0
    assert await s3.head(key(spare)) is None
    assert (await api.delete("/api/storage/files", headers=ann, params={"key": "uploads/../x"})).status_code == 422


async def test_the_worker_cleans_up_on_its_schedule(api, s3, engine):
    from app.config import get_settings
    from app.engine.cleanup import SCHEDULE_ID, ensure_schedule

    q = get_settings().temporal_task_queue
    await ensure_schedule(engine.client, "17 3 * * *", q)
    await ensure_schedule(engine.client, "0 4 * * *", q)  # again: updated
    desc = await engine.client.get_schedule_handle(SCHEDULE_ID).describe()
    (cal,) = desc.schedule.spec.calendars  # Temporal keeps a cron as a calendar
    assert [h.start for h in cal.hour] == [4] and [m.start for m in cal.minute] == [0]
    out = await engine.client.execute_workflow("flowforge.cleanup", id="cleanup-now", task_queue=q)
    assert out["dry_run"] is False and out["summary"].startswith("clean-up removed 0 run(s)")
    await ensure_schedule(engine.client, "", q)  # off
    assert SCHEDULE_ID not in [s.id async for s in await engine.client.list_schedules()]
