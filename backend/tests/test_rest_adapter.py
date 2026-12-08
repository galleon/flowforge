"""The rest adapter and OpenAPI import, against the demo bookshelf API (and a multipart one)."""
import httpx
import pytest
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import PlainTextResponse

from app.adapters import http as adapter_http
from app.openapi import OpenAPIError, load, operations

from .conftest import login
from .test_runs import publish, wait_run

BOOKSHELF = "http://bookshelf/openapi.json"
KEY = "shelf-key-42"


async def import_ops(api, h, *keys, **extra):
    r = await api.post("/api/services/openapi/import", headers=h, json={"url": BOOKSHELF, "operations": list(keys), **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def test_preview_lists_operations(api):
    h = await login(api)
    r = await api.post("/api/services/openapi/preview", headers=h, json={"url": BOOKSHELF})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["title"] == "Bookshelf" and p["base_url"] == "http://bookshelf" and p["prefix"] == "bookshelf"
    ops = {o["key"]: o for o in p["operations"]}
    assert set(ops) == {"GET /books", "POST /books", "GET /books/{book_id}", "GET /books/{book_id}/cover"}
    assert all(o["supported"] and o["registered"] is None for o in ops.values())
    assert ops["GET /books/{book_id}"]["name"] == "bookshelf-get-book"
    add = ops["POST /books"]["manifest"]
    assert add["input_schema"]["required"] == ["author", "title"]
    assert add["config_schema"]["properties"]["api_key"]["format"] == "password"


async def test_import_and_call(api, s3):
    h = await login(api)
    res = await import_ops(api, h, "GET /books", "GET /books/{book_id}", "POST /books", "GET /books/{book_id}/cover")
    assert not res["skipped"]
    svc = {s["name"]: s for s in res["created"]}
    assert all(s["adapter"] == "rest" and s["version"] == "1.0.0" for s in svc.values())

    async def call(name, inputs, config=None):
        return await api.post(f"/api/services/{svc[name]['id']}/test", headers=h, json={"inputs": inputs, "config": config or {}})

    r = await call("bookshelf-list-books", {"author": "le guin", "limit": 1})
    assert r.status_code == 200, r.text
    assert [b["id"] for b in r.json()["outputs"]["result"]] == [1] and not r.json()["output_warnings"]
    r = await call("bookshelf-get-book", {"book_id": 3})
    assert r.json()["outputs"]["author"] == "Octavia E. Butler"
    r = await call("bookshelf-get-book", {"book_id": 99})
    assert r.status_code == 422 and r.json()["detail"]["message"] == "HTTP 404: no book 99"
    # the API key: missing, then from the instance config (a secret)
    r = await call("bookshelf-add-book", {"title": "Dawn", "author": "Octavia E. Butler"})
    assert r.status_code == 422 and "401" in r.json()["detail"]["message"]
    r = await call("bookshelf-add-book", {"title": "Dawn", "author": "Octavia E. Butler", "year": 1987}, {"api_key": KEY})
    assert r.status_code == 200 and r.json()["outputs"]["id"] == 4 and r.json()["outputs"]["year"] == 1987
    # a file response becomes an artifact
    r = await call("bookshelf-get-cover", {"book_id": 1})
    out = r.json()["outputs"]["file"]
    assert out["content_type"] == "image/svg+xml" and out["filename"] == "cover-1.svg" and out["size"] > 100

    # importing again skips what exists
    res = await import_ops(api, h, "GET /books", "DELETE /nope")
    assert res["created"] == [] and [s["key"] for s in res["skipped"]] == ["GET /books", "DELETE /nope"]
    r = await api.post("/api/services/openapi/preview", headers=h, json={"url": BOOKSHELF})
    assert all(o["registered"] for o in r.json()["operations"])


async def test_service_token_is_the_fallback_key(api):
    h = await login(api)
    res = await import_ops(api, h, "POST /books", prefix="shelf", auth_token=KEY)
    (svc,) = res["created"]
    assert svc["name"] == "shelf-add-book"
    r = await api.post(f"/api/services/{svc['id']}/test", headers=h, json={"inputs": {"title": "X", "author": "Y"}})
    assert r.status_code == 200, r.text


async def test_rest_services_in_a_workflow(api, s3, engine):
    h = await login(api)
    svc = {s["name"]: s["id"] for s in (await import_ops(api, h, "GET /books", "GET /books/{book_id}/cover"))["created"]}
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "properties": {"author": {"type": "string"}}},
        "nodes": [
            {"id": "find", "service_id": svc["bookshelf-list-books"], "inputs": {"author": "params.author"}},
            {"id": "cover", "service_id": svc["bookshelf-get-cover"], "for_each": "nodes.find.outputs.result",
             "inputs": {"book_id": "item.id"}},
        ],
        "edges": [{"source": "find", "target": "cover"}],
        "outputs": {"titles": "nodes.find.outputs.result[*].title", "covers": "nodes.cover.outputs[*].file.filename"},
    })
    run = (await api.post(f"/api/workflows/{wid}/runs", headers=h, json={"params": {"author": "Le Guin"}})).json()
    run = await wait_run(api, h, run["id"])
    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"titles": ["The Left Hand of Darkness", "A Wizard of Earthsea"],
                              "covers": ["cover-1.svg", "cover-2.svg"]}


async def test_multipart_upload_and_text(api, s3):
    up = FastAPI(title="Uploader", version="2")

    @up.post("/scan", operation_id="scan")
    async def scan(document: UploadFile = File(...), lang: str = Form("en")) -> dict:
        return {"size": len(await document.read()), "name": document.filename, "lang": lang}

    @up.get("/ping", operation_id="ping", response_class=PlainTextResponse)
    def ping():
        return "pong"

    adapter_http.MOUNTS["http://uploader"] = httpx.ASGITransport(app=up)
    h = await login(api)
    res = (await api.post("/api/services/openapi/import", headers=h, json={
        "document": up.openapi(), "base_url": "http://uploader", "operations": ["POST /scan", "GET /ping"]})).json()
    svc = {s["name"]: s["id"] for s in res["created"]}
    assert set(svc) == {"uploader-scan", "uploader-ping"}, res
    art = (await api.post("/api/artifacts", headers=h, files={"file": ("a.txt", b"hello world", "text/plain")})).json()
    r = await api.post(f"/api/services/{svc['uploader-scan']}/test", headers=h,
                       json={"inputs": {"document": art, "lang": "fr"}})
    assert r.status_code == 200, r.text
    assert r.json()["outputs"] == {"size": 11, "name": "a.txt", "lang": "fr"}
    r = await api.post(f"/api/services/{svc['uploader-ping']}/test", headers=h, json={"inputs": {}})
    assert r.json()["outputs"] == {"text": "pong"}


def test_openapi_conversion():
    doc = load("""
openapi: 3.0.3
info: {title: Pets, version: "2.1"}
servers: [{url: "https://{env}.pets.io/v1", variables: {env: {default: api}}}]
paths:
  /pets/{id}:
    parameters: [{name: id, in: path, required: true, schema: {type: string}}]
    put:
      operationId: updatePet
      security: [{bearer: []}]
      requestBody:
        required: true
        content: {application/json: {schema: {$ref: "#/components/schemas/Pet"}}}
      responses: {"200": {description: ok, content: {application/json: {schema: {$ref: "#/components/schemas/Pet"}}}}}
    delete:
      responses: {"204": {description: gone}}
  /pets/{id}/photo:
    post:
      requestBody: {content: {image/png: {schema: {type: string, format: binary}}}}
      responses: {"200": {description: ok}}
components:
  securitySchemes: {bearer: {type: http, scheme: bearer}}
  schemas:
    Pet:
      type: object
      required: [name]
      properties:
        id: {type: string, readOnly: true}
        name: {type: string, nullable: true}
        age: {type: integer, minimum: 0, exclusiveMinimum: true}
        parent: {$ref: "#/components/schemas/Pet"}
""")
    ops = {o.key: o for o in operations(doc)}
    put = ops["PUT /pets/{id}"]
    assert put.name == "update-pet" and put.adapter_config["base_url"] == "https://api.pets.io/v1"
    props = put.manifest["input_schema"]["properties"]
    # the body has an "id" too: kept whole under "body"
    assert set(props) == {"id", "body"} and put.adapter_config["body_input"] == "body"
    pet = props["body"]["properties"]
    assert pet["name"]["type"] == ["string", "null"] and pet["age"] == {"type": "integer", "exclusiveMinimum": 0}
    assert "recursive" in pet["parent"]["description"]
    assert put.adapter_config["auth"] == {"type": "bearer", "config_field": "api_key"}
    assert ops["DELETE /pets/{id}"].adapter_config["output"] == "none"
    photo = ops["POST /pets/{id}/photo"]
    assert not photo.supported and "image/png" in photo.reason
    with pytest.raises(OpenAPIError, match="Swagger 2.0"):
        load('{"swagger": "2.0", "paths": {}}')
