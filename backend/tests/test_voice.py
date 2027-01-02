"""Speech input has no authority to send a message or approve an action."""
from unittest.mock import AsyncMock

import httpx
import pytest

from app import speech
from .conftest import login
from .test_api import make_user
from .test_chat import assistant
from .test_runs import services

PCM = b"\0" * speech.PCM_SECOND


async def test_voice_preview(api, engine, monkeypatch):
    h = await login(api)
    other = await make_user(api, h, "voice@test.io", "viewer")
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    instance = "/api/instances/" + inst["id"]
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    path = "/api/conversations/" + conv["id"]
    provider = AsyncMock()
    provider.transcribe.return_value = speech.Transcript(text="Bonjour", language="fr")
    monkeypatch.setattr(speech, "recognizer", lambda: provider)

    async def record(url, auth, audio=PCM, mime="audio/pcm"):
        return await api.post(url + "/transcriptions", headers={**auth, "Content-Type": mime}, content=audio)

    assert (await record(path, h)).status_code == 404
    settings = {"microphone": True, "vad": False}
    res = await api.put(instance, headers=h, json={"chat_settings": {"multimodal": settings}})
    assert res.status_code == 200
    assert (await record(path, other)).status_code == 404
    assert (await record(path, h, mime="audio/mpeg")).status_code == 415
    assert (await record(path, h, PCM[:100], mime="Audio/PCM; rate=16000")).status_code == 422  # parameters are fine
    for audio in [b"", PCM[:7998], PCM[:-1]]:
        assert (await record(path, h, audio)).status_code == 422
    assert (await record(path, h, PCM * 30 + b"xx")).status_code == 413
    provider.transcribe.assert_not_called()
    result = await record(path, h)
    provider.transcribe.assert_awaited_once_with(PCM, vad=False)
    assert result.json() == {"text": "Bonjour", "language": "fr"}
    assert "no-store" in result.headers["cache-control"]
    assert (await api.get(path, headers=h)).json()["messages"] == []
    assert (await api.get("/api/conversations", headers=h)).json() == []  # nothing sent: not in Recent

    key = (await api.post(instance + "/chat-key", headers=h)).json()["chat_key"]
    public = f"/api/chat/{key}/conversations"
    visitor = (await api.post(public)).json()
    second = (await api.post(public)).json()
    url = public + "/" + visitor["id"]
    auth = {"X-Chat-Token": visitor["token"]}
    assert (await record(url, {})).status_code == 404
    assert (await record(public + "/" + second["id"], auth)).status_code == 404
    assert (await record(url, auth)).json() == result.json()
    assert (await api.get(url, headers=auth)).json()["messages"] == []
    provider.transcribe.return_value = speech.Transcript(text=" ")
    assert (await record(url, auth)).status_code == 422
    provider.transcribe.side_effect = httpx.ConnectError("private address")
    failure = await record(url, auth)
    assert failure.status_code == 503 and "private address" not in failure.text
    for upstream, expected in [(429, 429), (500, 503)]:
        request = httpx.Request("POST", "http://whisper/transcribe")
        response = httpx.Response(upstream, request=request)
        provider.transcribe.side_effect = httpx.HTTPStatusError("private detail", request=request, response=response)
        failure = await record(url, auth)
        assert failure.status_code == expected and "private detail" not in failure.text
    await api.delete(instance + "/chat-key", headers=h)
    assert (await record(url, auth)).status_code == 404


@pytest.mark.parametrize("language", [None, "en", "fr"])
async def test_recognizer_contract(monkeypatch, language):
    def handle(request):
        if request.url.path == "/health":
            return httpx.Response(200)
        assert str(request.url) == "http://whisper/transcribe?vad=true" + (f"&language={language}" if language else "")
        assert request.content == PCM
        return httpx.Response(200, json={"language": "fr", "text": "Merci.", "debug": "internal"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    provider = speech.FasterWhisper("http://whisper/")
    assert await provider.healthy()
    assert (await provider.transcribe(PCM, vad=True, language=language)).model_dump() == {"text": "Merci.", "language": "fr"}
    with pytest.raises(ValueError):
        speech.Transcript(text="x" * 4001)


async def test_voice_quota_and_capacity(api, engine, monkeypatch):
    import asyncio
    from app.routers import chat as chat_router

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    await api.put("/api/instances/" + inst["id"], headers=h,
                  json={"chat_settings": {"multimodal": {"microphone": True}}})
    conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
    path = "/api/conversations/" + conv["id"] + "/transcriptions"
    headers = {**h, "Content-Type": "audio/pcm"}
    monkeypatch.setattr(chat_router, "PER_CONVERSATION", (1, 600))
    monkeypatch.setattr(speech, "capture_slots", asyncio.Semaphore(1))
    monkeypatch.setattr(speech, "CAPTURE_WAIT", 0.05)
    provider = AsyncMock()
    provider.transcribe.return_value = speech.Transcript(text="Hello", language="en")
    monkeypatch.setattr(speech, "recognizer", lambda: provider)
    async with speech.capture_slots:
        assert (await api.post(path, headers=headers, content=PCM)).status_code == 429
    assert (await api.post(path, headers=headers, content=PCM * 30)).status_code == 200
    assert (await api.post(path, headers=headers, content=PCM)).status_code == 429
    provider.transcribe.assert_awaited_once_with(PCM * 30, vad=True)


@pytest.mark.parametrize("timeout", [True, False], ids=["timeout", "cancellation"])
async def test_whisper_keeps_capacity_until_worker_exits(monkeypatch, timeout):
    import asyncio
    import sys
    import threading
    from unittest.mock import Mock

    from fastapi import HTTPException

    from .conftest import load_service

    for name in ("numpy", "onnxruntime", "faster_whisper"):
        monkeypatch.setitem(sys.modules, name, Mock())
    service = load_service("whisper")
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def decode(pcm, vad, language):
        assert language is None
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return {"text": "OK"}

    async def stream():
        yield PCM

    service.decode = Mock(side_effect=decode)
    request = Mock(stream=stream)
    # Trigger the service deadline only after the inference thread is running.
    deadline = asyncio.timeout(None)
    if timeout:
        service.asyncio = Mock(wraps=asyncio)
        service.asyncio.timeout.side_effect = [deadline] + [asyncio.timeout(2) for _ in range(3)]
    task = asyncio.create_task(service.transcribe(request))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if timeout:
            deadline.reschedule(loop.time())
        else:
            task.cancel()
        with pytest.raises(TimeoutError if timeout else asyncio.CancelledError):
            await task
        with pytest.raises(HTTPException) as busy:
            await service.transcribe(request)
        assert busy.value.status_code == 429
        service.decode.assert_called_once()
    finally:
        release.set()
    async with asyncio.timeout(2):
        while service.inference.locked():
            await asyncio.sleep(0.01)
    assert await service.transcribe(request) == {"text": "OK"}


async def test_whisper_queues_a_second_request(monkeypatch):
    import asyncio
    import sys
    import threading
    from unittest.mock import Mock

    from fastapi import HTTPException

    from .conftest import load_service

    for name in ("numpy", "onnxruntime", "faster_whisper"):
        monkeypatch.setitem(sys.modules, name, Mock())
    service = load_service("whisper")
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def decode(pcm, vad, language):
        assert language is None
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return {"text": "OK"}

    async def stream():
        yield PCM

    service.decode = Mock(side_effect=decode)
    request = Mock(stream=stream)
    first = asyncio.create_task(service.transcribe(request))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(service.transcribe(request))  # waits for its turn
    await asyncio.sleep(0.1)
    assert not second.done()
    release.set()
    assert await first == {"text": "OK"} and await second == {"text": "OK"}

    release.clear()
    started.clear()
    monkeypatch.setattr(service, "QUEUE_WAIT", 0.05)
    blocking = asyncio.create_task(service.transcribe(request))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(HTTPException) as busy:  # too long a wait: busy
        await service.transcribe(request)
    assert busy.value.status_code == 429
    release.set()
    await blocking


async def test_concurrent_voice_uploads_reserve_quota_and_buffers(api, engine, monkeypatch):
    import asyncio
    from app.routers import chat as chat_router

    h = await login(api)
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    await api.put("/api/instances/" + inst["id"], headers=h,
                  json={"chat_settings": {"multimodal": {"microphone": True}}})

    async def conversation():
        conv = (await api.post("/api/conversations", headers=h, json={"instance_id": inst["id"]})).json()
        return "/api/conversations/" + conv["id"] + "/transcriptions"

    first, second, third = await conversation(), await conversation(), await conversation()
    monkeypatch.setattr(chat_router, "PER_CONVERSATION", (1, 600))
    monkeypatch.setattr(speech, "upload_slots", asyncio.Semaphore(2))
    monkeypatch.setattr(speech, "capture_slots", asyncio.Semaphore(1))
    provider = AsyncMock()
    provider.transcribe.return_value = speech.Transcript(text="Hello")
    monkeypatch.setattr(speech, "recognizer", lambda: provider)

    async def record(path, body=PCM):
        return await api.post(path, headers={**h, "Content-Type": "audio/pcm"}, content=body)

    async def stalled(started):
        yield PCM
        started.set()
        await asyncio.Event().wait()

    tasks = []
    try:
        for path in (first, second):
            started = asyncio.Event()
            tasks.append(asyncio.create_task(record(path, stalled(started))))
            await asyncio.wait_for(started.wait(), 3)
            if path == first:
                # A free buffer exists, but this conversation has reserved its only attempt.
                assert (await record(first)).status_code == 429
        assert not speech.capture_slots.locked()
        assert (await record(third)).status_code == 429
        provider.transcribe.assert_not_called()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # Cancellation releases both reservations. A provider refusal also leaves room to retry.
    assert (await record(first)).status_code == 200
    provider.transcribe.side_effect = httpx.HTTPStatusError(
        "busy", request=httpx.Request("POST", "http://whisper"), response=httpx.Response(429))
    assert (await record(third)).status_code == 429
    provider.transcribe.side_effect = None
    assert (await record(third)).status_code == 200


async def test_one_client_cannot_hold_every_upload(api, engine, monkeypatch):
    import asyncio
    from app.routers import chat as chat_router

    h = await login(api)
    other = await make_user(api, h, "talker@test.io", "viewer")
    (stats,) = await services(api, h, "text-stats")
    inst = await assistant(api, h, stats)
    await api.put("/api/instances/" + inst["id"], headers=h,
                  json={"chat_settings": {"multimodal": {"microphone": True}}})

    async def conversation(who):
        conv = (await api.post("/api/conversations", headers=who, json={"instance_id": inst["id"]})).json()
        return "/api/conversations/" + conv["id"] + "/transcriptions"

    async def record(path, who, body=PCM):
        return await api.post(path, headers={**who, "Content-Type": "audio/pcm"}, content=body)

    async def stalled(started):
        yield PCM
        started.set()
        await asyncio.Event().wait()

    provider = AsyncMock()
    provider.transcribe.return_value = speech.Transcript(text="Hello")
    monkeypatch.setattr(speech, "recognizer", lambda: provider)
    mine = [await conversation(h) for _ in range(3)]
    tasks = []
    try:
        for path in mine[:2]:  # two slow uploads: this client's share
            started = asyncio.Event()
            tasks.append(asyncio.create_task(record(path, h, stalled(started))))
            await asyncio.wait_for(started.wait(), 3)
        assert (await record(mine[2], h)).status_code == 429
        assert (await record(await conversation(other), other)).status_code == 200  # others are not blocked
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert (await record(mine[2], h)).status_code == 200  # released

    # A timed-out upload uses an attempt, so it cannot be repeated for free.
    monkeypatch.setattr(chat_router, "PER_CONVERSATION", (1, 600))
    monkeypatch.setattr(speech, "UPLOAD_TIMEOUT", 0.1)
    slow = await conversation(h)
    assert (await record(slow, h, stalled(asyncio.Event()))).status_code == 408
    assert (await record(slow, h)).status_code == 429


async def test_only_the_ui_may_tell_the_visitor_address(monkeypatch):
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    def client(peer, fwd=None):
        headers = {"x-forwarded-for": fwd} if fwd else {}
        return chat_router._client(SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers))

    import asyncio
    import socket

    async def lookup(host, *args, **kwargs):
        if host != "localhost":
            raise socket.gaierror()
        return [(None, None, None, None, ("127.0.0.1", 0))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    settings = SimpleNamespace(forwarded_from="172.18.0.0/16, localhost, not-running-yet")
    monkeypatch.setattr(chat_router, "get_settings", lambda: settings)
    monkeypatch.setattr(chat_router, "_trusted", (float("-inf"), []))
    assert await client("172.18.0.5", "192.0.2.99, 198.51.100.7") == "198.51.100.7"  # the UI's last entry
    assert await client("127.0.0.1", "198.51.100.8") == "198.51.100.8"  # a name, resolved
    assert await client("203.0.113.4", "198.51.100.7") == "203.0.113.4"  # a direct caller cannot choose
    assert await client("203.0.113.4") == "203.0.113.4"


async def test_proxy_dns_timeout_is_shared_and_falls_back_to_peer(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.routers import chat as router

    started = asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    lookup = AsyncMock(side_effect=stalled)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr(router, "get_settings", lambda: SimpleNamespace(forwarded_from="ui"))
    monkeypatch.setattr(router, "_trusted", (float("-inf"), []))
    monkeypatch.setattr(router, "_trusted_lock", asyncio.Lock())
    monkeypatch.setattr(router, "_DNS_TIMEOUT", 0.1)
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"), headers={"x-forwarded-for": "192.0.2.2"})
    async with asyncio.timeout(2):
        first = asyncio.create_task(router._client(request))
        await started.wait()
        assert not first.done()  # The event loop is still servicing other work.
        assert await asyncio.gather(first, router._client(request)) == ["192.0.2.1"] * 2
        assert await router._client(request) == "192.0.2.1"
    lookup.assert_awaited_once()
