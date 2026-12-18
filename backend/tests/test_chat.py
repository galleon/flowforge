"""Chat assistants: conversations with a chat-enabled instance, in the app and for anonymous visitors."""
import asyncio

from .conftest import login
from .test_api import make_user
from .test_approvals import Stream, approval_service
from .test_runs import publish, services

# An assistant without a model: it counts the words of the message and the turns it was given.
GRAPH = lambda stats: {  # noqa: E731
    "params_schema": {"type": "object", "required": ["message"], "properties": {
        "message": {"type": "string"}, "history": {"type": "array"}, "chat": {"type": "object"}}},
    "nodes": [{"id": "stats", "service_id": stats, "inputs": {"text": "params.message"}}],
    "edges": [],
    "outputs": {
        # (no reply for "fail": the answer fails)
        "reply": "params.message != 'fail' && join('', ['You wrote ', to_string(nodes.stats.outputs.words), ' words.']) "
                 "|| `null`",
        "turns": "length(params.history)",
        "channel": "params.chat.channel",
        "who": "params.chat.user.email",
    }}


async def assistant(api, h, stats, name="helper"):
    wid = await publish(api, h, GRAPH(stats), name=name)
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "chat"})).json()
    r = await api.put(f"/api/instances/{inst['id']}", headers=h, json={
        "chat_enabled": True, "chat_settings": {"title": "Word counter", "welcome": "Hi! Send me text."}})
    assert r.status_code == 200, r.text
    assert r.json()["chat_issues"] == []
    return r.json()


async def answered(get, n, timeout=30):
    """The conversation once it has n messages and none pending."""
    for _ in range(int(timeout / 0.1)):
        c = await get()
        if len(c["messages"]) >= n and all(m["status"] != "pending" for m in c["messages"]):
            return c
        await asyncio.sleep(0.1)
    raise AssertionError(f"no answer: {c}")


async def test_contract_and_settings(api, engine):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, {"nodes": [{"id": "stats", "service_id": stats, "inputs": {"text": "`\"x\"`"}}],
                                 "edges": [], "outputs": {"words": "nodes.stats.outputs.words"}}, name="notchat")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "i"})).json()
    r = (await api.put(f"/api/instances/{inst['id']}", headers=h, json={"chat_enabled": True})).json()
    assert len(r["chat_issues"]) == 2 and "message" in r["chat_issues"][0] and "reply" in r["chat_issues"][1]
    assert (await api.get("/api/assistants", headers=h)).json() == []  # not ready: not listed

    a = await assistant(api, h, stats)
    listed = (await api.get("/api/assistants", headers=h)).json()
    assert [(x["title"], x["welcome"]) for x in listed] == [("Word counter", "Hi! Send me text.")]
    assert a["chat_key"] is None
    r = await api.post(f"/api/instances/{a['id']}/chat-key", headers=h)
    key = r.json()["chat_key"]
    assert key and (await api.get(f"/api/chat/{key}")).json()["title"] == "Word counter"
    r = await api.delete(f"/api/instances/{a['id']}/chat-key", headers=h)
    assert r.json()["chat_key"] is None and (await api.get(f"/api/chat/{key}")).status_code == 404


async def test_conversation_in_the_app(api, engine):
    h = await login(api)
    viewer = await make_user(api, h, "view@test.io", "viewer")  # (chats too: runs go as the owner)
    (stats,) = await services(api, h, "text-stats")
    a = await assistant(api, h, stats)
    conv = (await api.post("/api/conversations", headers=viewer, json={"instance_id": a["id"]})).json()
    assert conv["messages"] == [] and conv["assistant"]["title"] == "Word counter"
    url = f"/api/conversations/{conv['id']}"
    get = lambda: api.get(url, headers=viewer)  # noqa: E731

    async def read():
        return (await get()).json()

    r = await api.post(f"{url}/messages", headers=viewer, json={"content": "one two three"})
    assert r.status_code == 200, r.text
    msgs = r.json()["messages"]
    assert [(m["role"], m["status"]) for m in msgs] == [("user", "done"), ("assistant", "pending")]
    assert msgs[1]["run_id"] and r.json()["title"] == "one two three"
    c = await answered(read, 2)
    reply = c["messages"][1]
    assert reply["content"] == "You wrote 3 words." and reply["status"] == "done"
    assert reply["data"] == {"turns": 0, "channel": "app", "who": "view@test.io"}

    await api.post(f"{url}/messages", headers=viewer, json={"content": "four five"})
    c = await answered(read, 4)
    assert c["messages"][3]["content"] == "You wrote 2 words." and c["messages"][3]["data"]["turns"] == 2  # history
    run = (await api.get(f"/api/runs/{c['messages'][3]['run_id']}", headers=h)).json()
    assert run["trigger"] == "chat" and run["params"]["history"] == [
        {"role": "user", "content": "one two three"}, {"role": "assistant", "content": "You wrote 3 words."}]

    # Failed: the message says so (with the reason, for signed-in users); the next one works again.
    await api.post(f"{url}/messages", headers=viewer, json={"content": "fail"})
    c = await answered(read, 6)
    assert c["messages"][5]["status"] == "failed" and "reply" in c["messages"][5]["error"]

    others = await make_user(api, h, "ed@test.io", "editor")
    assert (await api.get(url, headers=others)).status_code == 404  # one's own conversations only
    assert [x["id"] for x in (await api.get("/api/conversations", headers=viewer)).json()] == [conv["id"]]
    assert (await api.delete(url, headers=viewer)).status_code == 204
    assert (await get()).status_code == 404


async def test_visitors_with_the_public_key(api, engine):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    a = await assistant(api, h, stats)
    assert (await api.post("/api/chat/nope/conversations")).status_code == 404
    key = (await api.post(f"/api/instances/{a['id']}/chat-key", headers=h)).json()["chat_key"]
    start = (await api.post(f"/api/chat/{key}/conversations")).json()
    token, cid = start["token"], start["id"]
    assert token.startswith("ffchat_")
    base = f"/api/chat/{key}/conversations/{cid}"
    assert (await api.post(f"{base}/messages", json={"content": "hi"})).status_code == 404  # no token
    assert (await api.post(f"{base}/messages", json={"content": "hi"},
                           headers={"X-Chat-Token": "ffchat_wrong"})).status_code == 404
    auth = {"X-Chat-Token": token}
    r = await api.post(f"{base}/messages", json={"content": "hello there"}, headers=auth)
    assert r.status_code == 200 and "run_id" not in r.json()["messages"][1]  # nothing internal for visitors

    async def read():
        return (await api.get(base, headers=auth)).json()

    c = await answered(read, 2)
    assert c["messages"][1]["content"] == "You wrote 2 words." and "data" not in c["messages"][1]
    await api.post(f"{base}/messages", json={"content": "fail"}, headers=auth)
    c = await answered(read, 4)
    assert c["messages"][3]["status"] == "failed" and c["messages"][3]["content"].startswith("Sorry")
    assert "error" not in c["messages"][3]
    run = (await api.get(f"/api/runs?instance_id={a['id']}", headers=h)).json()[0]
    assert run["status"] == "succeeded"  # (the run itself is fine: it just gave no reply)

    # Turning chat off closes it to visitors at once.
    await api.put(f"/api/instances/{a['id']}", headers=h, json={"chat_enabled": False})
    assert (await api.get(base, headers=auth)).status_code == 404


async def test_live_updates(api, engine):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    a = await assistant(api, h, stats)
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": a["id"]})).json()
    s = Stream(api._transport.app, f"/api/conversations/{conv['id']}/events", h)
    try:
        ev, snap = await s.next()
        assert ev == "snapshot" and snap["messages"] == []
        await api.post(f"/api/conversations/{conv['id']}/messages", headers=h, json={"content": "a b c d"})
        seen = {}
        while not any(m["role"] == "assistant" and m["status"] == "done" for m in seen.values()):
            ev, m = await s.next()
            assert ev == "message"
            seen[m["id"]] = m
        assert [m["content"] for m in seen.values()][-1] == "You wrote 4 words."
    finally:
        await s.close()


async def test_waiting_for_an_approval(api, engine):
    """While the run waits for a person: signed-in users see for what, visitors only that it waits."""
    h = await login(api)
    approval = await approval_service(api, h)
    wid = await publish(api, h, {
        "params_schema": {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}}},
        "nodes": [{"id": "ok", "service_id": approval, "templates": {"title": "Send the answer?"},
                   "inputs": {"data": "params.message"}}],
        "edges": [], "outputs": {"reply": "nodes.ok.outputs.approved && 'Approved.' || 'Not approved.'"}}, name="gate")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "chat"})).json()
    await api.put(f"/api/instances/{inst['id']}", headers=h, json={"chat_enabled": True,
                  "chat_settings": {"multimodal": {"enabled": True}}})
    key = (await api.post(f"/api/instances/{inst['id']}/chat-key", headers=h)).json()["chat_key"]

    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    await api.post(f"/api/conversations/{conv['id']}/messages", headers=h, json={"content": "hello"})
    visitor = (await api.post(f"/api/chat/{key}/conversations")).json()
    auth = {"X-Chat-Token": visitor["token"]}
    await api.post(f"/api/chat/{key}/conversations/{visitor['id']}/messages", headers=auth, json={"content": "hi"})

    for _ in range(300):
        mine = (await api.get(f"/api/conversations/{conv['id']}", headers=h)).json()["messages"][1]["progress"]
        theirs = (await api.get(f"/api/chat/{key}/conversations/{visitor['id']}", headers=auth)).json()
        message_id = theirs["messages"][1]["id"]
        theirs = theirs["messages"][1]["progress"]
        if mine and theirs and mine["state"] == theirs["state"] == "waiting":
            break
        await asyncio.sleep(0.1)
    assert mine == {"state": "waiting", "detail": "Waiting for approval: Send the answer?"}
    assert theirs == {"state": "waiting", "detail": "Waiting for a colleague to approve"}

    path = f"/api/chat/{key}/conversations/{visitor['id']}/messages/{message_id}/speech"
    assert (await api.post(path, headers=auth)).status_code == 404
    for a in (await api.get("/api/approvals", headers=h)).json():
        await api.post(f"/api/approvals/{a['id']}/decision", headers=h, json={"approve": True})

    async def read():
        return (await api.get(f"/api/conversations/{conv['id']}", headers=h)).json()

    assert (await answered(read, 2))["messages"][1]["content"] == "Approved."
