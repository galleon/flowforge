"""Webhook trigger: a secret URL per instance starts runs (files become artifacts)."""
from .conftest import login
from .test_api import make_user
from .test_runs import publish, services, wait_run


async def file_workflow(api, h):
    (gz,) = await services(api, h, "gzip-file")
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {
            "doc": {"type": "object", "format": "artifact"}, "copies": {"type": "integer"},
            "label": {"type": "string"}}, "required": ["doc"]},
        "nodes": [{"id": "zip", "service_id": gz, "inputs": {"file": "params.doc"}}],
        "edges": [],
        "outputs": {"size": "nodes.zip.outputs.original_size", "name": "nodes.zip.outputs.archive.filename",
                    "copies": "params.copies", "label": "params.label"},
    }, name="zipper")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h,
                           json={"name": "inbox", "params": {"label": "default"}})).json()
    return inst


async def test_webhook_starts_runs(api, s3, engine):
    h = await login(api)
    inst = await file_workflow(api, h)
    assert inst["webhook"] is False
    hook = (await api.post(f"/api/instances/{inst['id']}/webhook", headers=h)).json()
    assert hook["path"].startswith("/api/hooks/ffwh_") and hook["token"] in hook["path"]
    assert (await api.get(f"/api/instances/{inst['id']}", headers=h)).json()["webhook"] is True

    # multipart: the file becomes the `doc` artifact, `copies` is decoded (integer), no sign-in needed
    r = await api.post(hook["path"] + "?wait=30", files={"doc": ("invoice.pdf", b"%PDF-1.4 " + b"x" * 100, "application/pdf")},
                       data={"copies": "3"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded", body
    assert body["outputs"] == {"size": 109, "name": "invoice.pdf.gz", "copies": 3, "label": "default"}
    run = (await api.get(f"/api/runs/{body['run_id']}", headers=h)).json()
    assert run["instance_id"] == inst["id"] and run["created_by_email"] == "admin@test.io" and run["trigger"] == "webhook"

    # JSON body, no wait: accepted, runs in the background
    doc = (await api.post("/api/artifacts", headers=h, files={"file": ("a.txt", b"hello", "text/plain")})).json()
    r = await api.post(hook["path"], json={"doc": doc, "label": "json"})
    assert r.status_code == 202 and r.json()["status"] in ("queued", "running"), r.text
    done = await wait_run(api, h, r.json()["run_id"])
    assert done["outputs"]["label"] == "json" and done["outputs"]["size"] == 5

    # bad input: refused before any run
    assert (await api.post(hook["path"], json=[1, 2])).status_code == 422
    assert (await api.post(hook["path"], content=b"x", headers={"content-type": "text/plain"})).status_code == 415
    missing = await api.post(hook["path"], json={})
    assert missing.status_code == 422, missing.text

    # rotating replaces the URL; turning it off removes it
    hook2 = (await api.post(f"/api/instances/{inst['id']}/webhook", headers=h)).json()
    assert (await api.post(hook["path"], json={"doc": doc})).status_code == 404
    assert (await api.post(hook2["path"] + "?wait=30", json={"doc": doc})).json()["status"] == "succeeded"
    assert (await api.delete(f"/api/instances/{inst['id']}/webhook", headers=h)).status_code == 204
    assert (await api.post(hook2["path"], json={"doc": doc})).status_code == 404
    assert (await api.post("/api/hooks/ffwh_guess", json={})).status_code == 404


async def test_webhook_permissions(api, s3):
    h = await login(api)
    inst = await file_workflow(api, h)
    viewer = await make_user(api, h, "v@test.io", "viewer")
    assert (await api.post(f"/api/instances/{inst['id']}/webhook", headers=viewer)).status_code == 403
    other = await make_user(api, h, "e@test.io", "editor")
    assert (await api.post(f"/api/instances/{inst['id']}/webhook", headers=other)).status_code == 403
