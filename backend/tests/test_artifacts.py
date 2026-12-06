import gzip
import time

import httpx

from app.workflow import Graph, ServiceInfo, validate_graph

from .conftest import login
from .test_api import make_user

PAYLOAD = b"hello files " * 200


async def upload(api, h, data=PAYLOAD, name="notes.txt", ctype="text/plain"):
    r = await api.post("/api/artifacts", headers=h, files={"file": (name, data, ctype)})
    assert r.status_code == 201, r.text
    return r.json()


async def download(api, h, ref):
    link = (await api.post("/api/artifacts/link", headers=h, json={"ref": ref})).json()
    return await api.get(link["url"])


async def test_upload_and_download(api, s3):
    h = await login(api)
    ref = await upload(api, h, name="../../My Notes.txt")
    assert ref["$artifact"].startswith(f"s3://{s3.bucket}/uploads/") and ref["$artifact"].endswith("/My_Notes.txt")
    assert (ref["size"], ref["content_type"], ref["filename"]) == (len(PAYLOAD), "text/plain", "My_Notes.txt")

    r = await download(api, h, ref)
    assert r.status_code == 200 and r.content == PAYLOAD
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-content-type-options"] == "nosniff"

    # active content is never rendered from the app origin
    html = await upload(api, h, b"<script>alert(1)</script>", "x.html", "text/html")
    assert (await download(api, h, html)).headers["content-disposition"].startswith("attachment")

    # links are signed and expire
    link = (await api.post("/api/artifacts/link", headers=h, json={"ref": ref})).json()["url"]
    assert (await api.get(link.replace("sig=", "sig=0"))).status_code == 403
    key = s3.key_of(ref)
    exp = int(time.time()) - 1
    assert (await api.get(f"/api/artifacts/raw/{key}?exp={exp}&sig={s3._sig(key, exp)}")).status_code == 403
    # references outside the bucket are refused
    r = await api.post("/api/artifacts/link", headers=h, json={"ref": {"$artifact": "s3://other-bucket/x"}})
    assert r.status_code == 422


async def test_viewer_cannot_upload(api, s3):
    viewer = await make_user(api, await login(api), "v@test.io", "viewer")
    r = await api.post("/api/artifacts", headers=viewer, files={"file": ("a.txt", b"x", "text/plain")})
    assert r.status_code == 403


async def test_file_service_round_trip(api, s3):
    """Upload a file, call a service that reads it and writes a new one, download the result."""
    h = await login(api)
    svc = (await api.post("/api/services/import", headers=h, json={"base_url": "http://gzip-file"})).json()
    # pydantic $defs are inlined at registration: the editor sees a file field
    assert svc["manifest"]["input_schema"]["properties"]["file"]["format"] == "artifact"
    assert "$defs" not in svc["manifest"]["input_schema"]

    ref = await upload(api, h)
    r = await api.post(f"/api/services/{svc['id']}/test", headers=h, json={"inputs": {"file": ref}, "config": {"level": 9}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["output_warnings"] == []
    out = body["outputs"]
    assert out["original_size"] == len(PAYLOAD) and out["compressed_size"] < len(PAYLOAD)
    archive = out["archive"]
    assert "url" not in archive  # pre-signed URLs never leave the call
    assert archive["$artifact"].startswith(f"s3://{s3.bucket}/runs/test-") and archive["filename"] == "notes.txt.gz"
    assert gzip.decompress((await download(api, h, archive)).content) == PAYLOAD


async def test_invalid_file_inputs(api, s3):
    h = await login(api)
    sid = (await api.post("/api/services/import", headers=h, json={"base_url": "http://gzip-file"})).json()["id"]
    for ref in ({"$artifact": "s3://somewhere-else/secret"}, {"$artifact": f"s3://{s3.bucket}/uploads/missing.txt"}):
        r = await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"file": ref}})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_artifact", r.text


async def test_upload_policy_is_limited_to_the_call_prefix(api, s3):
    """A service can only write under runs/<run>/<node>/."""
    _, artifacts = await __import__("app.invocation", fromlist=["prepare"]).prepare({}, "run-1", "node-a")
    up = artifacts["upload"]
    assert up["prefix"] == "runs/run-1/node-a/"
    ok = httpx.post(up["url"], data={**up["fields"], "key": "runs/run-1/node-a/x.bin", "Content-Type": "application/octet-stream"},
                    files={"file": ("x.bin", b"x")})
    assert ok.status_code < 300, ok.text
    assert await s3.head("runs/run-1/node-a/x.bin") is not None


async def test_storage_disabled(api):
    h = await login(api)
    r = await api.post("/api/artifacts", headers=h, files={"file": ("a.txt", b"x", "text/plain")})
    assert r.status_code == 503
    sid = (await api.post("/api/services/import", headers=h, json={"base_url": "http://gzip-file"})).json()["id"]
    r = await api.post(f"/api/services/{sid}/test", headers=h, json={"inputs": {"file": {"$artifact": "s3://b/k"}}})
    assert r.status_code == 422


def test_file_types_in_workflows():
    import uuid

    art = {"type": "object", "format": "artifact", "properties": {"$artifact": {"type": "string"}}}
    img = {**art, "x-content-type": "image/*"}
    pdf = {**art, "x-content-type": "application/pdf"}
    a, b = uuid.uuid4(), uuid.uuid4()
    services = {
        a: ServiceInfo("src@1", {"type": "object"}, {"type": "object", "properties": {"doc": pdf, "name": {"type": "string"}}}, None),
        b: ServiceInfo("dst@1", {"type": "object", "properties": {"image": img, "any": art}}, {"type": "object"}, None),
    }

    def warnings(inputs):
        g = Graph.model_validate({"nodes": [{"id": "src", "service_id": str(a)}, {"id": "dst", "service_id": str(b), "inputs": inputs}],
                                  "edges": [{"source": "src", "target": "dst"}]})
        return [i.message for i in validate_graph(g, services)]

    assert warnings({"any": "nodes.src.outputs.doc"}) == []
    assert any("file<application/pdf>, expected file<image/*>" in m for m in warnings({"image": "nodes.src.outputs.doc"}))
    assert any("gives string, expected file" in m for m in warnings({"any": "nodes.src.outputs.name"}))
    # fields of a file reference can still be mapped to strings
    assert warnings({"any": "nodes.src.outputs.doc"}) == []
