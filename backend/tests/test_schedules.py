import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from temporalio.service import RPCError

from .conftest import login
from .test_api import make_user
from .test_instances import GOOD_KEY, keyed_workflow
from .test_runs import wait_run


async def scheduled_runs(api, h, schedule_id, n=1, timeout=30):
    for _ in range(int(timeout / 0.2)):
        runs = [r for r in (await api.get("/api/runs", headers=h)).json() if r["schedule_id"] == schedule_id]
        if len(runs) >= n:
            return runs
        await asyncio.sleep(0.2)
    raise AssertionError("no scheduled run")


async def setup(api, h):
    wid, _ = await keyed_workflow(api, h)
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "nightly", "params": {"who": "cron"}, "secrets": {"greet": {"api_key": GOOD_KEY}}})).json()
    return inst


async def test_a_schedule_runs_its_instance(api, engine):
    h = await login(api)
    inst = await setup(api, h)
    r = await api.post(f"/api/instances/{inst['id']}/schedules", headers=h,
                       json={"cron": "0 6 * * 1-5", "timezone": "Europe/Paris", "note": "weekday mornings"})
    assert r.status_code == 201, r.text
    s = r.json()
    paris = [datetime.fromisoformat(t).astimezone(ZoneInfo("Europe/Paris")) for t in s["next_runs"]]
    assert len(paris) == 5 and all(t.hour == 6 and t.minute == 0 and t.weekday() < 5 for t in paris)
    assert s["instance_name"] == "nightly" and s["can_edit"] and s["last_run"] is None

    assert (await api.post(f"/api/schedules/{s['id']}/trigger", headers=h)).status_code == 202
    (summary,) = await scheduled_runs(api, h, s["id"])
    run = await wait_run(api, h, summary["id"])
    assert run["status"] == "succeeded" and run["outputs"] == {"greeting": "hello cron"}
    assert run["instance_name"] == "nightly" and run["created_by_email"] == "admin@test.io"
    s = (await api.get(f"/api/schedules/{s['id']}", headers=h)).json()
    assert s["last_run"]["id"] == run["id"]

    # the run is cancellable through its engine id
    assert (await api.post(f"/api/runs/{run['id']}/cancel", headers=h)).status_code == 409  # already over

    # pause, change, list
    s = (await api.put(f"/api/schedules/{s['id']}", headers=h, json={"paused": True})).json()
    assert s["paused"] and s["next_runs"] == []
    s = (await api.put(f"/api/schedules/{s['id']}", headers=h, json={"paused": False, "cron": "@hourly", "timezone": "UTC"})).json()
    assert all(datetime.fromisoformat(t).minute == 0 for t in s["next_runs"]) and len(s["next_runs"]) == 5
    assert [x["id"] for x in (await api.get(f"/api/schedules?instance_id={inst['id']}", headers=h)).json()] == [s["id"]]

    # deleting removes the engine side and keeps the history
    assert (await api.delete(f"/api/schedules/{s['id']}", headers=h)).status_code == 204
    with pytest.raises(RPCError):
        await engine.client.get_schedule_handle(f"schedule-{s['id']}").describe()
    assert (await api.get(f"/api/runs/{run['id']}", headers=h)).json()["schedule_id"] is None


async def test_a_refused_scheduled_run_is_recorded(api, engine):
    h = await login(api)
    inst = await setup(api, h)
    s = (await api.post(f"/api/instances/{inst['id']}/schedules", headers=h, json={"cron": "@daily"})).json()
    await api.put(f"/api/instances/{inst['id']}", headers=h, json={"secrets": {"greet": {"api_key": None}}})
    await api.post(f"/api/schedules/{s['id']}/trigger", headers=h)
    (summary,) = await scheduled_runs(api, h, s["id"])
    run = (await api.get(f"/api/runs/{summary['id']}", headers=h)).json()
    assert run["status"] == "failed" and run["error"]["message"].startswith("scheduled run refused: secret 'api_key'")
    # deleting the instance deletes its schedules, on the engine too
    assert (await api.delete(f"/api/instances/{inst['id']}", headers=h)).status_code == 204
    with pytest.raises(RPCError):
        await engine.client.get_schedule_handle(f"schedule-{s['id']}").describe()


async def test_schedules_are_checked(api, engine):
    h = await login(api)
    inst = await setup(api, h)
    url = f"/api/instances/{inst['id']}/schedules"
    r = await api.post(url, headers=h, json={"cron": "every tuesday"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_schedule"
    r = await api.post(url, headers=h, json={"cron": "@daily", "timezone": "Mars/Olympus"})
    assert r.status_code == 422 and "time zone" in r.json()["detail"]["message"]
    assert (await api.get(f"/api/schedules?instance_id={inst['id']}", headers=h)).json() == []
    sid = (await api.post(url, headers=h, json={"cron": "@daily"})).json()["id"]
    other = await make_user(api, h, "e@test.io", "editor")
    viewer = await make_user(api, h, "v@test.io", "viewer")
    assert (await api.put(f"/api/schedules/{sid}", headers=other, json={"paused": True})).status_code == 403
    assert (await api.post(url, headers=viewer, json={"cron": "@daily"})).status_code == 403
    assert (await api.get(f"/api/schedules/{sid}", headers=viewer)).json()["can_edit"] is False


async def test_no_engine_no_schedule(api):
    h = await login(api)
    inst = await setup(api, h)
    r = await api.post(f"/api/instances/{inst['id']}/schedules", headers=h, json={"cron": "@daily"})
    assert r.status_code == 503


async def test_a_schedule_on_an_unpublished_workflow(api, engine):
    h = await login(api)
    wid = (await api.post("/api/workflows", headers=h, json={"name": "draft-only"})).json()["id"]
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "x"})).json()
    s = (await api.post(f"/api/instances/{inst['id']}/schedules", headers=h, json={"cron": "@daily"})).json()
    await api.post(f"/api/schedules/{s['id']}/trigger", headers=h)
    (summary,) = await scheduled_runs(api, h, s["id"])
    r = await api.get(f"/api/runs/{summary['id']}", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "failed" and "publish a version" in r.json()["error"]["message"]
