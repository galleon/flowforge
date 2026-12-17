"""Files and photos sent in a chat: uploaded to the conversation, then sent with a message."""
from .conftest import login, reset_settings
from .test_api import make_user
from .test_chat import GRAPH, answered
from .test_runs import publish, services

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def graph(gz):
    """Zips each file it is sent and says which it got."""
    return {
        "params_schema": {"type": "object", "required": ["message"], "properties": {
            "message": {"type": "string"},
            "attachments": {"type": "array", "items": {"type": "object", "format": "artifact"}}}},
        "nodes": [{"id": "zip", "service_id": gz, "inputs": {"file": "item"}, "for_each": "params.attachments"}],
        "edges": [],
        "outputs": {
            "reply": "join('', ['Got ', to_string(length(params.attachments)), ' file(s): ', "
                     "join(', ', params.attachments[*].filename), ' / ', params.message])",
            "archives": "nodes.zip.outputs[*].archive"}}


async def assistant(api, h, graph_, name="photos"):
    wid = await publish(api, h, graph_, name=name)
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "chat"})).json()
    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={"chat_enabled": True})
    assert r.json()["chat_issues"] == [], r.json()
    return r.json()


async def attach(api, path, name, data, ctype, headers):
    return await api.post(f"{path}/files", headers=headers, files={"file": (name, data, ctype)})


async def test_a_signed_in_user_sends_a_photo(api, s3, engine):
    admin = await login(api)
    (gz,) = await services(api, admin, "gzip-file")
    a = await assistant(api, admin, graph(gz))
    viv = await make_user(api, admin, "viv@test.io", "viewer")  # anyone signed in can chat
    bob = await make_user(api, admin, "bob@test.io", "viewer")

    (listed,) = (await api.get("/api/assistants", headers=viv)).json()
    assert listed["accepts_files"] is True and "image/*" in listed["file_types"] and listed["max_file_mb"] == 20
    conv = (await api.post("/api/conversations", headers=viv, json={"instance_id": a["id"]})).json()
    path = f"/api/conversations/{conv['id']}"
    up = await attach(api, path, "damaged box.png", PNG, "image/png", viv)
    assert up.status_code == 201, up.text
    photo = up.json()
    assert photo["filename"] == "damaged_box.png" and photo["content_type"] == "image/png"

    sent = await api.post(f"{path}/messages", headers=viv, json={"content": "It arrived broken", "attachments": [photo]})
    assert sent.status_code == 200, sent.text
    c = await answered(lambda: _get(api, path, viv), 2)
    user_msg, reply = c["messages"]
    assert [f["filename"] for f in user_msg["attachments"]] == ["damaged_box.png"]
    assert reply["content"] == "Got 1 file(s): damaged_box.png / It arrived broken", reply
    assert len(reply["data"]["archives"]) == 1  # the workflow got the file

    # the sender opens it; someone else does not
    assert (await api.post(f"{path}/link", headers=viv, json={"ref": photo})).status_code == 200
    assert (await api.post("/api/artifacts/link", headers=viv, json={"ref": photo})).status_code == 200
    assert (await api.post(f"{path}/link", headers=bob, json={"ref": photo})).status_code == 404
    assert (await api.post("/api/artifacts/link", headers=bob, json={"ref": photo})).status_code == 404

    # a photo alone is a message too; the title comes from it
    conv2 = (await api.post("/api/conversations", headers=viv, json={"instance_id": a["id"]})).json()
    p2 = f"/api/conversations/{conv2['id']}"
    other = (await attach(api, p2, "receipt.pdf", b"%PDF-1.4 x", "application/pdf", viv)).json()
    assert (await api.post(f"{p2}/messages", headers=viv, json={"attachments": [other]})).status_code == 200
    c2 = await answered(lambda: _get(api, p2, viv), 2)
    assert c2["messages"][1]["content"] == "Got 1 file(s): receipt.pdf /" and c2["title"] == "receipt.pdf"


async def _get(api, path, h):
    return (await api.get(path, headers=h)).json()


async def test_what_is_refused(api, s3, engine, monkeypatch):
    admin = await login(api)
    gz, stats = await services(api, admin, "gzip-file", "text-stats")
    a = await assistant(api, admin, graph(gz))
    conv = (await api.post("/api/conversations", headers=admin, json={"instance_id": a["id"]})).json()
    path = f"/api/conversations/{conv['id']}"

    bad = await attach(api, path, "setup.exe", b"MZ", "application/x-msdownload", admin)
    assert bad.status_code == 415 and bad.json()["detail"]["code"] == "file_type"
    monkeypatch.setenv("FLOWFORGE_CHAT_MAX_FILE_MB", "1")
    reset_settings()
    big = await attach(api, path, "huge.png", b"\0" * (1024 * 1024 + 1), "image/png", admin)
    assert big.status_code == 413 and big.json()["detail"]["code"] == "file_too_large"

    # only files attached to this conversation can be sent with its messages
    elsewhere = (await api.post("/api/conversations", headers=admin, json={"instance_id": a["id"]})).json()
    theirs = (await attach(api, f"/api/conversations/{elsewhere['id']}", "a.png", PNG, "image/png", admin)).json()
    uploaded = (await api.post("/api/artifacts", headers=admin, files={"file": ("b.png", PNG, "image/png")})).json()
    for ref in (theirs, uploaded, {"$artifact": "s3://elsewhere/x.png"}):
        r = await api.post(f"{path}/messages", headers=admin, json={"content": "hi", "attachments": [ref]})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_artifact", r.text
    assert (await api.post(f"{path}/messages", headers=admin, json={"content": "  "})).status_code == 422

    # an assistant whose workflow takes no files
    plain = await assistant(api, admin, GRAPH(stats), name="plain")
    listed = {x["instance_id"]: x for x in (await api.get("/api/assistants", headers=admin)).json()}
    assert listed[plain["id"]]["accepts_files"] is False and listed[plain["id"]]["file_types"] == []
    pc = (await api.post("/api/conversations", headers=admin, json={"instance_id": plain["id"]})).json()
    no = await attach(api, f"/api/conversations/{pc['id']}", "a.png", PNG, "image/png", admin)
    assert no.status_code == 409 and no.json()["detail"]["code"] == "no_files"


async def test_a_visitor_sends_a_photo(api, s3, engine):
    admin = await login(api)
    (gz,) = await services(api, admin, "gzip-file")
    a = await assistant(api, admin, graph(gz))
    key = (await api.post(f"/api/instances/{a['id']}/chat-key", headers=admin)).json()["chat_key"]
    assert (await api.get(f"/api/chat/{key}")).json()["accepts_files"] is True

    start = (await api.post(f"/api/chat/{key}/conversations")).json()
    path, tok = f"/api/chat/{key}/conversations/{start['id']}", {"X-Chat-Token": start["token"]}
    assert (await attach(api, path, "a.png", PNG, "image/png", {})).status_code == 404  # no token
    photo = (await attach(api, path, "dent.jpg", PNG, "image/jpeg", tok)).json()
    assert (await api.post(f"{path}/messages", headers=tok, json={"content": "", "attachments": [photo]})).status_code == 200
    c = await answered(lambda: _get(api, path, tok), 2)
    assert c["messages"][1]["content"] == "Got 1 file(s): dent.jpg /"
    assert c["messages"][0]["attachments"][0]["filename"] == "dent.jpg"
    assert "data" not in c["messages"][1]  # visitors never see the run

    assert (await api.post(f"{path}/link", headers=tok, json={"ref": photo})).status_code == 200
    other = (await api.post(f"/api/chat/{key}/conversations")).json()
    other_path, other_tok = f"/api/chat/{key}/conversations/{other['id']}", {"X-Chat-Token": other["token"]}
    assert (await api.post(f"{other_path}/link", headers=other_tok, json={"ref": photo})).status_code == 404
    r = await api.post(f"{other_path}/messages", headers=other_tok, json={"content": "mine?", "attachments": [photo]})
    assert r.status_code == 422
    # the instance's owner sees it (the run is theirs)
    assert (await api.post("/api/artifacts/link", headers=admin, json={"ref": photo})).status_code == 200
    files = (await api.get("/api/storage/files", headers=admin)).json()["uploads"]
    assert [f["kept"] for f in files if f["name"] == "dent.jpg"] == ["used by a run"]
