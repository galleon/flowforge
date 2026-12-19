import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from app import speech
from app.schemas import SpeechSettings
from .conftest import login
from .test_api import make_user
from .test_chat import answered, assistant
from .test_runs import services


async def test_speech_access(api, engine, monkeypatch):
    h = await login(api)
    other = await make_user(api, h, "speaker@test.io", "viewer")
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    url = f"/api/instances/{inst['id']}"
    settings = inst["chat_settings"]
    assert "multimodal" not in settings
    provider = AsyncMock()
    provider.synthesize.return_value = b"mp3"
    monkeypatch.setattr(speech, "provider", lambda: provider)

    async def configure(options):
        return await api.put(url, headers=h, json={"chat_settings": {**settings, "multimodal": options}})

    for bad in [{"speed": 10}, {"voice": "../x"}, {"url": "http://example.org"}]:
        assert (await configure(bad)).status_code == 422

    async def turn(path, headers):
        await api.post(path + "/messages", headers=headers, json={"content": "order status"})
        async def read():
            return (await api.get(path, headers=headers)).json()
        user, reply = (await answered(read, 2))["messages"]
        return [path + "/messages/" + m["id"] + "/speech" for m in (user, reply)]

    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    user, reply = await turn("/api/conversations/" + conv["id"], h)
    assert (await api.post(reply, headers=h)).status_code == 404
    assert (await configure({"enabled": True, "avatar": True})).status_code == 200
    assert (await api.post(user, headers=h)).status_code == 404
    assert (await api.post(reply, headers=other)).status_code == 404
    provider.synthesize.assert_not_called()
    res = await api.post(reply, headers=h)
    assert res.content == b"mp3" and "no-store" in res.headers["cache-control"]
    provider.synthesize.assert_awaited_once_with("You wrote 2 words.", SpeechSettings(enabled=True, avatar=True))

    key = (await api.post(url + "/chat-key", headers=h)).json()["chat_key"]
    public = f"/api/chat/{key}/conversations"
    visitor = (await api.post(public)).json()
    headers = {"X-Chat-Token": visitor["token"]}
    _, answer = await turn(public + "/" + visitor["id"], headers)
    assert (await api.post(answer)).status_code == 404
    assert (await api.post(answer, headers={"X-Chat-Token": "bad"})).status_code == 404
    assert (await api.post(answer.replace(answer.split("/")[-2], reply.split("/")[-2]), headers=headers)).status_code == 404
    assert (await api.post(answer, headers=headers)).content == b"mp3"
    provider.synthesize.side_effect = httpx.ConnectError("private endpoint")
    res = await api.post(answer, headers=headers)
    assert res.status_code == 503 and "private" not in res.text
    assert (await api.get(public + "/" + visitor["id"], headers=headers)).json()["messages"][1]["content"] == "You wrote 2 words."
    await api.delete(url + "/chat-key", headers=h)
    assert (await api.post(answer, headers=headers)).status_code == 404


async def test_kokoro(monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    provider = speech.provider()
    assert isinstance(provider, speech.Kokoro)
    client.get.return_value = httpx.Response(200)
    assert await provider.healthy()
    for error in (httpx.ConnectError("offline"), httpx.StreamClosed()):
        client.get.side_effect = error
        assert not await provider.healthy()


async def test_health_with_invalid_endpoint():
    assert not await speech.Kokoro("http://localhost:bad").healthy()


@pytest.mark.skipif(not os.getenv("TEST_KOKORO_URL"), reason="requires optional speech service")
async def test_real_kokoro():
    provider = speech.Kokoro(os.environ["TEST_KOKORO_URL"])
    assert await provider.healthy()
    audio = await provider.synthesize("Welcome to Northwind Robotics support.", SpeechSettings())
    assert len(audio) > 1024


async def test_batch_contract(monkeypatch):
    import json

    response = httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"audio")

    def handle(request):
        assert str(request.url) == "http://kokoro:8880/v1/audio/speech"
        assert json.loads(request.content) == {"input": "Approved.", "voice": "af_bella", "speed": 1.2,
                                               "response_format": "mp3", "model": "kokoro", "stream": False}
        return response

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    provider = speech.Kokoro("http://kokoro:8880/")
    options = SpeechSettings(voice="af_bella", speed=1.2)
    assert await provider.synthesize("Approved.", options) == b"audio"
    response = httpx.Response(200, json={"error": "details"})
    with pytest.raises(ValueError):
        await provider.synthesize("Approved.", options)
    monkeypatch.setattr(speech, "MAX_BYTES", 2)
    response = httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"audio")
    with pytest.raises(ValueError):
        await provider.synthesize("Approved.", options)


async def test_failed_speech_does_not_use_the_quota(api, engine, monkeypatch):
    """Only spoken replies count: a provider that is down (or a bad URL) gives 503, never a lock-out."""
    from app.routers import chat as chat_router

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    await api.put(f"/api/instances/{inst['id']}", headers=h,
                  json={"chat_settings": {**inst["chat_settings"], "multimodal": {"enabled": True}}})
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    path = "/api/conversations/" + conv["id"]
    await api.post(path + "/messages", headers=h, json={"content": "hello"})

    async def read():
        return (await api.get(path, headers=h)).json()
    reply = (await answered(read, 2))["messages"][1]["id"]
    speak = f"{path}/messages/{reply}/speech"

    provider = AsyncMock()
    monkeypatch.setattr(speech, "provider", lambda: provider)
    limit, _ = chat_router.PER_CONVERSATION
    for error in [httpx.ConnectError("down"), httpx.InvalidURL("bad url"), httpx.StreamClosed()]:
        provider.synthesize.side_effect = error
        for _ in range(limit // 3 + 1):
            assert (await api.post(speak, headers=h)).status_code == 503
    provider.synthesize.side_effect = None
    provider.synthesize.return_value = b"mp3"
    assert (await api.post(speak, headers=h)).status_code == 200  # failures did not count
    for _ in range(limit - 2):
        assert (await api.post(speak, headers=h)).status_code == 200
    # Hold the last available slot during inference. Competing requests
    # must be refused before reaching the provider.
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_first(text, options):
        if not started.is_set():
            started.set()
            await release.wait()
        return b"mp3"

    provider.synthesize.side_effect = hold_first
    provider.synthesize.reset_mock()
    first = asyncio.create_task(api.post(speak, headers=h))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        others = await asyncio.gather(*(api.post(speak, headers=h) for _ in range(3)))
    finally:
        release.set()
        result = await first
    assert result.status_code == 200
    assert [r.status_code for r in others] == [429, 429, 429]
    provider.synthesize.assert_awaited_once()
    assert (await api.post(speak, headers=h)).status_code == 429


async def test_stored_settings_are_read_leniently(api, engine):
    """Settings from another version (an unknown key, a value out of range) never break the chat."""
    from app import db
    from app.models import Instance

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    for stored, expected in [({"enabled": True, "lang": "fr"}, True), ({"enabled": True, "speed": 10}, False)]:
        async with db.SessionLocal() as s:
            row = await s.get(Instance, __import__("uuid").UUID(inst["id"]))
            row.chat_settings = {**(row.chat_settings or {}), "multimodal": stored}
            await s.commit()
        (listed,) = (await api.get("/api/assistants", headers=h)).json()
        assert listed["multimodal"]["enabled"] is expected
        assert (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).status_code == 201
    assert speech.stored_settings(None) is None and speech.stored_settings("x") is None
