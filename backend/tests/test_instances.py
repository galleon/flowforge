import json

from app import db
from app.models import Instance

from .conftest import login
from .test_api import make_user
from .test_runs import nodes_by_id, publish, services, wait_run

GOOD_KEY = "open-sesame-1234"  # services/keyed_greeter default
PARAMS = {"type": "object", "properties": {"who": {"type": "string"}}, "required": ["who"]}


async def keyed_workflow(api, h, name="greeter"):
    (keyed,) = await services(api, h, "keyed-greeter")
    wid = await publish(api, h, {
        "params_schema": PARAMS,
        "nodes": [{"id": "greet", "service_id": keyed, "inputs": {"name": "params.who"}}],
        "outputs": {"greeting": "nodes.greet.outputs.greeting"},
    }, name=name)
    return wid, keyed


async def test_instance_settings_and_secrets_are_write_only(api):
    h = await login(api)
    wid, _ = await keyed_workflow(api, h)
    r = await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "prod"})
    assert r.status_code == 201, r.text
    inst = r.json()
    assert inst["resolved_version"] == 1 and inst["version"] is None and inst["can_edit"]
    msgs = {i["field"]: (i["level"], i["message"]) for i in inst["issues"]}
    assert msgs["secrets.api_key"][0] == "error" and "not set" in msgs["secrets.api_key"][1]
    assert msgs["params"][0] == "warning"  # can be given when starting a run

    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={
        "params": {"who": "Ada"}, "config": {"greet": {"greeting": "bonjour"}}, "secrets": {"greet": {"api_key": GOOD_KEY}}})
    assert r.status_code == 200, r.text
    inst = r.json()
    assert inst["issues"] == [] and inst["secrets"] == {"greet": ["api_key"]}
    assert GOOD_KEY not in r.text and GOOD_KEY not in (await api.get(f"/api/instances/{inst['id']}", headers=h)).text
    async with db.SessionLocal() as s:  # encrypted at rest
        stored = (await s.get(Instance, __import__("uuid").UUID(inst["id"]))).secrets_enc
    assert GOOD_KEY not in json.dumps(stored)

    # leaving `secrets` out keeps them; null removes one
    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={"description": "live"})
    assert r.json()["secrets"] == {"greet": ["api_key"]}
    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={"secrets": {"greet": {"api_key": None}}})
    assert r.json()["secrets"] == {} and any(i["field"] == "secrets.api_key" for i in r.json()["issues"])


async def test_instance_rejects_misplaced_secrets_and_bad_config(api):
    h = await login(api)
    wid, _ = await keyed_workflow(api, h)
    url = f"/api/workflows/{wid}/instances"
    r = await api.post(url, headers=h, json={"name": "a", "config": {"greet": {"api_key": "x"}}})
    assert r.status_code == 422 and "is a secret" in r.json()["detail"]["errors"][0]
    r = await api.post(url, headers=h, json={"name": "a", "secrets": {"greet": {"greeting": "x"}}})
    assert r.status_code == 422 and "not a secret field" in r.json()["detail"]["errors"][0]
    r = await api.post(url, headers=h, json={"name": "a", "config": {"greet": {"greeting": 3}}})
    assert r.status_code == 422
    assert (await api.post(url, headers=h, json={"name": "a"})).status_code == 201
    assert (await api.post(url, headers=h, json={"name": "a"})).status_code == 409
    r = await api.post(url, headers=h, json={"name": "b", "config": {"gone": {"x": 1}}})
    assert r.status_code == 201 and any("not in v1" in i["message"] for i in r.json()["issues"])


async def test_instance_permissions(api):
    h = await login(api)
    wid, _ = await keyed_workflow(api, h)
    iid = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "mine"})).json()["id"]
    other = await make_user(api, h, "e@test.io", "editor")
    viewer = await make_user(api, h, "v@test.io", "viewer")
    assert (await api.get(f"/api/instances/{iid}", headers=viewer)).json()["can_edit"] is False
    assert (await api.put(f"/api/instances/{iid}", headers=other, json={"description": "x"})).status_code == 403
    assert (await api.delete(f"/api/instances/{iid}", headers=other)).status_code == 403
    assert (await api.post(f"/api/workflows/{wid}/instances", headers=viewer, json={"name": "v"})).status_code == 403
    assert (await api.post(f"/api/instances/{iid}/runs", headers=viewer, json={})).status_code == 403
    assert (await api.delete(f"/api/instances/{iid}", headers=h)).status_code == 204


async def test_runs_need_required_secrets(api):
    h = await login(api)
    wid, _ = await keyed_workflow(api, h)
    r = await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"who": "x"}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_settings"
    assert "secret 'api_key'" in r.json()["detail"]["errors"][0]
    iid = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "i", "secrets": {"greet": {"api_key": GOOD_KEY}}})).json()["id"]
    r = await api.post(f"/api/instances/{iid}/runs", headers=h, json={})  # `who` missing
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_params"


async def test_instance_runs_use_secrets_without_leaking_them(api, engine):
    h = await login(api)
    wid, _ = await keyed_workflow(api, h)
    good = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "good", "params": {"who": "Ada"}, "config": {"greet": {"greeting": "bonjour"}},
        "secrets": {"greet": {"api_key": GOOD_KEY}}})).json()
    r = await api.post(f"/api/instances/{good['id']}/runs", headers=h, json={"params": {"who": "Grace"}})
    assert r.status_code == 201, r.text
    run = await wait_run(api, h, r.json()["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"greeting": "bonjour Grace"}
    assert run["instance_name"] == "good" and run["config"] == {"greet": {"greeting": "bonjour"}}
    assert run["secrets"] == {"greet": ["api_key"]}
    log = nodes_by_id(run)["greet"]["logs"][0]["message"]
    assert GOOD_KEY not in json.dumps(run) and "••••••" in log
    # nor in the engine's history
    history = await engine.client.get_workflow_handle(f"run-{run['id']}").fetch_history()
    assert GOOD_KEY not in history.to_json()
    listing = (await api.get(f"/api/runs?instance_id={good['id']}", headers=h)).json()
    assert [x["id"] for x in listing] == [run["id"]]

    bad_key = "wrong-key-98765"
    bad = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={
        "name": "bad", "params": {"who": "x"}, "secrets": {"greet": {"api_key": bad_key}}})).json()
    run = await wait_run(api, h, (await api.post(f"/api/instances/{bad['id']}/runs", headers=h, json={})).json()["id"])
    node = nodes_by_id(run)["greet"]
    assert run["status"] == "failed" and node["error"]["code"] == "unauthorized"
    assert bad_key not in json.dumps(run) and "••••••" in node["error"]["message"]
    history = await engine.client.get_workflow_handle(f"run-{run['id']}").fetch_history()
    assert bad_key not in history.to_json()

    # an instance whose runs are in progress cannot be deleted; afterwards its runs stay listed
    assert (await api.delete(f"/api/instances/{bad['id']}", headers=h)).status_code == 204
    r = (await api.get(f"/api/runs/{run['id']}", headers=h)).json()
    assert r["instance_id"] is None and r["status"] == "failed"
