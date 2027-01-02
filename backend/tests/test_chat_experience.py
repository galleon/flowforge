import asyncio
import base64
import json
import os
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app import speech
from app.config import get_settings
from app.routers import chat as router
from app.workflow import Graph, validate_graph
from .conftest import login
from .test_chat import GRAPH, answered
from .test_runs import publish, services

PROFILE = {"modes": ["Text", "Avatar"], "default_mode": "Avatar", "speed": 1.2}


def test_presentation_contract():
    assert "chat_experience" not in Graph().model_dump()
    for bad in [{"modes": ["Voice"], "default_mode": "Voice"}, {"modes": ["Text", "Text"]},
                {"default_mode": "Avatar"}, {"url": "http://example.org"}]:
        with pytest.raises(ValidationError):
            Graph(chat_experience=bad)
    assert any("Chat experience" in i.message for i in validate_graph(Graph(chat_experience=PROFILE), {}))
    assert speech.effective({"default_mode": "Voice"}, {"chat_experience": PROFILE}).experience.default_mode == "Avatar"


def test_incompatible_stored_profile_disables_speech():
    raw = {"chat_experience": {**PROFILE, "future": True}}
    with pytest.raises(ValidationError):
        Graph.model_validate(raw)
    assert Graph.for_execution(raw).chat_experience.modes == ["Text"]
    effective = speech.effective({"multimodal": {"enabled": True, "microphone": True}}, raw)
    assert not effective.enabled and not effective.microphone
    assert raw["chat_experience"]["future"]


async def test_profile_version_and_stream(api, engine, monkeypatch):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    graph = GRAPH(stats)
    graph["outputs"]["reply"] = "params.message"
    graph["chat_experience"] = PROFILE
    wid = await publish(api, h, graph)
    root = f"/api/workflows/{wid}"
    inst = (await api.post(root + "/instances", headers=h, json={"name": "chat"})).json()
    assert inst["chat_experience"]["default_mode"] == "Avatar" and not inst["chat_enabled"]
    path = "/api/instances/" + inst["id"]
    cfg = get_settings()
    monkeypatch.setattr(cfg, "tts_bindings", {"local": "http://private"})
    assert (await api.put(path, headers=h, json={"chat_settings": {"tts_binding": "missing"}})).status_code == 422
    settings = {"default_mode": "Text", "tts_binding": "local"}
    inst = (await api.put(path, headers=h, json={"chat_enabled": True, "chat_settings": settings})).json()
    assert inst["chat_experience"]["default_mode"] == "Avatar"
    with monkeypatch.context() as removed:
        removed.setattr(cfg, "tts_bindings", {})
        update = {"chat_settings": {**settings, "title": "New title"}}
        assert (await api.put(path, headers=h, json=update)).status_code == 200
        update["chat_settings"]["tts_binding"] = "other"
        assert (await api.put(path, headers=h, json=update)).status_code == 422
    listed = (await api.get("/api/assistants", headers=h)).json()[0]
    assert listed["multimodal"]["experience"]["default_mode"] == "Text"
    assert listed["multimodal"]["microphone"] is False
    provider = AsyncMock()
    provider.synthesize.return_value = b"mp3"
    provider.healthy.return_value = True
    monkeypatch.setattr(speech, "Kokoro", lambda url: provider if url == "http://private" else None)
    monkeypatch.setattr(speech, "recognizer", lambda: provider)
    check = await api.post(path + "/chat-services?probe=true", headers=h, json=settings)
    assert check.json()["healthy"] == [True, True] and "private" not in check.text
    key = (await api.post(path + "/chat-key", headers=h)).json()["chat_key"]
    public = "/api/chat/" + key
    assistant = await api.get(public)
    assert "private" not in assistant.text and "tts_binding" not in assistant.text
    assert assistant.json()["multimodal"] == listed["multimodal"]
    visitor = (await api.post(public + "/conversations")).json()
    url = public + "/conversations/" + visitor["id"]
    auth = {"X-Chat-Token": visitor["token"]}
    text = "Your order is on its way and should arrive tomorrow. " * 5
    await api.post(url + "/messages", headers=auth, json={"content": text})

    async def read():
        return (await api.get(url, headers=auth)).json()

    reply = (await answered(read, 2))["messages"][-1]
    endpoint = url + "/messages/" + reply["id"] + "/speech?progressive=true"
    assert (await api.post(endpoint)).status_code == 404
    monkeypatch.setattr(router, "PER_CONVERSATION", (1, 600))
    quota = "speech:" + visitor["id"]
    with monkeypatch.context() as stalled:
        entered = asyncio.Event()

        async def wait():
            entered.set()
            await asyncio.Event().wait()

        stalled.setattr(speech.slots, "acquire", wait)
        pending = asyncio.create_task(api.post(endpoint, headers=auth))
        await asyncio.wait_for(entered.wait(), 3)
        assert router._inflight[quota] == 1
        assert (await api.post(endpoint, headers=auth)).status_code == 429
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert quota not in router._inflight
        stalled.setattr(router, "SPEECH_ACQUIRE_TIMEOUT", 0.01)
        assert (await api.post(endpoint, headers=auth)).status_code == 429
        assert quota not in router._inflight
    res = await api.post(endpoint, headers=auth)
    assert res.headers["x-accel-buffering"] == "no" and "no-store" in res.headers["cache-control"]
    records = [json.loads(line) for line in res.text.splitlines()]
    assert len(records) > 1 and "".join(r["text"] for r in records) == reply["content"]
    for i, record in enumerate(records):
        assert record["index"] == i and record["last"] == (i == len(records) - 1)
        assert base64.b64decode(record["audio"]) == b"mp3"
        assert provider.synthesize.await_args_list[i].args[1].speed == 1.2
    assert (await api.post(endpoint, headers=auth)).status_code == 429
    assert "speech:" + visitor["id"] not in router._inflight

    # A draft alone changes nothing. Publishing and pinning back resolve different profiles.
    del graph["chat_experience"]
    await api.put(root + "/draft", headers=h, json=graph)
    assert (await api.get(public)).json()["multimodal"]["avatar"]
    assert (await api.post(root + "/versions", headers=h, json={})).status_code == 201
    assert (await api.get(public)).json()["multimodal"] is None
    await api.put(path, headers=h, json={"version": 1})
    assert (await api.get(public)).json()["multimodal"]["avatar"]


async def test_progressive_errors_and_cancellation(monkeypatch):
    import httpx
    from starlette.requests import ClientDisconnect

    provider = AsyncMock()
    monkeypatch.setattr(speech, "provider", lambda: provider)
    provider.synthesize.side_effect = [b"one", httpx.ConnectError("private address")]
    text = "This is the first sentence that will play. " + "Another phrase. " * 10
    router._inflight["test"] += 1
    parts = router._SpeechStream("test", text, speech.SpeechSettings(), None).body_iterator
    first = json.loads(await anext(parts))
    assert not first["last"] and provider.synthesize.await_count == 1
    assert json.loads(await anext(parts)) == {"error": "speech unavailable"}

    # An aborted HTTP send must release both reservations.
    monkeypatch.setattr(speech, "slots", asyncio.Semaphore(1))
    await speech.slots.acquire()
    quota = "speech:disconnect"
    router._inflight[quota] += 1
    response = router._SpeechStream(quota, text, speech.SpeechSettings(), None)

    async def cancel(event):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), cancel)
    assert not speech.slots.locked() and quota not in router._inflight

    async def stalled_send(event):
        if event["type"] == "http.response.body":
            await asyncio.Event().wait()

    monkeypatch.setattr(router, "SPEECH_SEND_TIMEOUT", 0.02)
    provider.synthesize.side_effect = [b"audio"]
    await speech.slots.acquire()
    router._inflight[quota] += 1
    response = router._SpeechStream(quota, text, speech.SpeechSettings(), None)
    # ASGI 2.4 maps send failures (including TimeoutError) to ClientDisconnect.
    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), stalled_send)
    assert response.charged and not speech.slots.locked() and quota not in router._inflight


@pytest.mark.parametrize("switch", [True, False])
@pytest.mark.skipif(not os.getenv("TEST_CHAT_UI"), reason="requires built UI and Playwright")
async def test_authoring_and_default_mode(api, engine, monkeypatch, switch):
    from playwright.async_api import async_playwright, expect

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, GRAPH(stats))
    root = f"/api/workflows/{wid}"
    ui = os.environ["TEST_CHAT_UI"]

    async def proxy(route):
        req = route.request
        path = req.url.split("/api/", 1)[1]
        if path.startswith("approvals"):
            return await route.fulfill(json=[])
        res = await api.request(req.method, "/api/" + path, headers={**h, "Content-Type": "application/json"},
                                content=req.post_data_buffer)
        await route.fulfill(status=res.status_code, body=res.content, content_type="application/json")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--enable-unsafe-swiftshader"])
        page = await browser.new_page(viewport={"width": 1440, "height": 940})
        await page.route("**/api/**", proxy)
        await page.add_init_script("localStorage.setItem('flowforge.token','test')")
        await page.goto(ui + "/workflows/" + wid)
        await page.get_by_label("Publish chat settings").check(timeout=7000)
        await page.get_by_label("Avatar", exact=True).check()
        await page.get_by_role("button", name="Preview avatar").click()
        await expect(page.locator("canvas")).to_be_visible(timeout=20000)
        await page.get_by_role("button", name="Close preview").click()
        await expect(page.locator("canvas")).to_have_count(0)
        await page.get_by_label("Avatar", exact=True).uncheck()
        await page.get_by_label("Audio", exact=True).check()
        await page.get_by_label("Start in").select_option("Audio")
        if switch:
            await page.get_by_label("Allow mode switching").check()
        async with page.expect_response("**/draft"):
            await page.get_by_role("button", name="Save", exact=True).click()
        await expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()
        await expect(page.get_by_text("Unsaved changes", exact=True)).to_have_count(0)
        await page.reload()
        await expect(page.get_by_label("Start in")).to_have_value("Audio")
        assert (await api.post(root + "/versions", headers=h, json={})).status_code == 201
        inst = (await api.post(root + "/instances", headers=h, json={"name": "desk"})).json()
        assert inst["chat_experience"]["default_mode"] == "Audio" and not inst["chat_enabled"]
        path = "/api/instances/" + inst["id"]
        service = AsyncMock()
        service.healthy.return_value = True
        monkeypatch.setattr(speech, "provider", lambda: service)
        monkeypatch.setattr(speech, "recognizer", lambda: service)
        await page.goto(ui + "/instances/" + inst["id"])
        await page.get_by_role("button", name="Test services").click(timeout=7000)
        await expect(page.get_by_text("Available", exact=True)).to_be_visible()
        async with page.expect_response("**/instances/" + inst["id"]):
            await page.get_by_role("button", name="Turn on chat").click()
        await expect(page.get_by_role("link", name="Open in Chat")).to_be_visible()
        key = (await api.post(path + "/chat-key", headers=h)).json()["chat_key"]
        for url in ["/chat", f"/c/{key}", f"/c/{key}?embed=1"]:
            await page.goto(ui + url)
            mute = page.get_by_role("button", name="Mute replies", exact=True)
            await expect(mute).to_be_visible()
            await expect(page.locator(".chat select")).to_have_count(0)
            menu = page.locator('summary[aria-label="Chat options"]')
            if switch:
                await menu.click()
                await expect(page.locator(".speech-options button")).to_have_text(["Text", "Audio"])
                await page.get_by_role("button", name="Text", exact=True).click()
                await expect(mute).to_have_count(0)
                await menu.click()
                await page.get_by_role("button", name="Audio", exact=True).click()
                await expect(mute).to_be_visible()
            else:
                await expect(menu).to_have_count(0)
            await expect(page.get_by_text("Replay", exact=True)).to_have_count(0)
            await expect(page.get_by_role("button", name="Stop speaking")).to_have_count(0)
            await mute.click()
            await page.get_by_role("button", name="Unmute replies").click()
            await expect(mute).to_be_visible()
            await expect(page.locator(".mic-button")).to_have_count(0)
            if switch and "embed" in url:
                await page.evaluate("window.postMessage({type:'flowforge-chat:hidden'}, '*')")
                await expect(mute).to_have_count(0)
        await browser.close()


async def test_workflow_microphone_language(api, engine, monkeypatch):
    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    graph = GRAPH(stats)
    graph["chat_experience"] = {**PROFILE, "microphone": True, "input_language": "en"}
    wid = await publish(api, h, graph)
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "chat"})).json()
    path = "/api/instances/" + inst["id"]
    await api.put(path, headers=h, json={"chat_enabled": True})
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    provider = AsyncMock()
    provider.transcribe.return_value = speech.Transcript(text="Hello", language="en")
    monkeypatch.setattr(speech, "recognizer", lambda: provider)
    pcm = bytes(speech.PCM_SECOND)
    result = await api.post(f"/api/conversations/{conv['id']}/transcriptions",
                            headers={**h, "Content-Type": "audio/pcm"}, content=pcm)
    assert result.json() == {"text": "Hello", "language": "en"}
    provider.transcribe.assert_awaited_once_with(pcm, vad=True, language="en")


async def test_unknown_published_profile_keeps_text_chat_available(api, engine):
    from sqlalchemy import select
    from app import db
    from app.models import WorkflowVersion
    from .test_chat import assistant

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    async with db.SessionLocal() as session:
        version = (await session.execute(select(WorkflowVersion))).scalar_one()
        version.graph = {**version.graph, "chat_experience": {**PROFILE, "future": True}}
        await session.commit()

    info = (await api.get(f"/api/instances/{inst['id']}", headers=h)).json()
    assert info["chat_experience"]["modes"] == ["Text"]
    listed = (await api.get("/api/assistants", headers=h)).json()
    assert not listed[0]["multimodal"]["enabled"]
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    url = f"/api/conversations/{conv['id']}"

    async def read():
        return (await api.get(url, headers=h)).json()

    assert (await api.post(url + "/messages", headers=h, json={"content": "one two"})).status_code == 200
    reply = (await answered(read, 2))["messages"][-1]
    assert reply["content"] == "You wrote 2 words."
    assert (await api.post(f"{url}/messages/{reply['id']}/speech", headers=h)).status_code == 404
    assert (await api.post(url + "/transcriptions", headers=h)).status_code == 404


async def test_progressive_playback_and_synthesis_have_separate_budgets(monkeypatch):
    # Scale the deadlines down. A player can take longer than the entire synthesis
    # budget to read the reply while still accepting each phrase promptly.
    text = "This is a complete sentence for the playback test. " * 18
    provider = AsyncMock()
    provider.synthesize.return_value = b"audio"
    monkeypatch.setattr(speech, "provider", lambda: provider)
    monkeypatch.setattr(speech, "slots", asyncio.Semaphore(1))
    monkeypatch.setattr(router, "SPEECH_SYNTHESIS_TIMEOUT", 0.1)
    monkeypatch.setattr(router, "SPEECH_SEND_TIMEOUT", 0.2)

    async def stream(quota):
        records = []

        async def read(event):
            if event.get("body"):
                records.append(json.loads(event["body"]))
                await asyncio.sleep(0.03)

        await speech.slots.acquire()
        router._inflight[quota] += 1
        response = router._SpeechStream(quota, text, speech.SpeechSettings(), None)
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), read)
        assert not speech.slots.locked() and quota not in router._inflight
        return records

    records = await stream("speech:paced")
    assert len(records) > 4 and records[-1]["last"]
    assert "".join(record["text"] for record in records) == text

    async def slow_provider(*args):
        await asyncio.sleep(0.06)
        return b"audio"

    provider.synthesize.side_effect = slow_provider
    records = await stream("speech:slow-provider")
    assert len(records) == 2 and records[0]["index"] == 0
    assert records[1] == {"error": "speech unavailable"}


async def test_editor_rejects_incompatible_stored_graph_without_overwriting(api):
    from sqlalchemy import select
    from app import db
    from app.models import Workflow, WorkflowVersion

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    wid = await publish(api, h, GRAPH(stats))
    root = f"/api/workflows/{wid}"
    async with db.SessionLocal() as session:
        workflow = (await session.execute(select(Workflow))).scalar_one()
        version = (await session.execute(select(WorkflowVersion))).scalar_one()
        title = workflow.title
        draft = {**workflow.draft, "chat_experience": {**PROFILE, "future": "private-value"}}
        published = {**version.graph, "chat_experience": {**PROFILE, "voice": "retired"}}
        workflow.draft, version.graph = draft, published
        await session.commit()

    for method, suffix, body in [("GET", "", None), ("PATCH", "", {"title": "Changed"}),
                                 ("POST", "/versions", {}), ("GET", "/versions/1", None),
                                 ("POST", "/versions/1/restore", {})]:
        response = await api.request(method, root + suffix, headers=h, json=body)
        assert response.status_code == 422
        field = "voice" if suffix.startswith("/versions/1") else "future"
        assert f"chat_experience.{field}" in response.json()["detail"]
        assert "private-value" not in response.text

    async with db.SessionLocal() as session:
        workflow = (await session.execute(select(Workflow))).scalar_one()
        version = (await session.execute(select(WorkflowVersion))).scalar_one()
        assert workflow.draft == draft and workflow.title == title
        assert version.graph == published
