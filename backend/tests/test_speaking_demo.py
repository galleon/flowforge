"""Opt-in browser smoke test with real Temporal, approval, Kokoro and WebGL."""
import asyncio
import json
import os
import runpy

import httpx2
import pytest

from app import speech
from .conftest import ROOT, login
from .test_agent import FakeClaude, agent, use  # noqa: F401
from .test_chat import answered
from .test_runs import publish, services


@pytest.mark.skipif(not (os.getenv("TEST_CHAT_UI") and os.getenv("TEST_KOKORO_URL")),
                    reason="requires built UI, Playwright and Kokoro")
async def test_speaking_demo(api, engine, agent, monkeypatch):
    from playwright.async_api import async_playwright, expect

    wav = os.getenv("TEST_VOICE_WAV")
    if wav:
        monkeypatch.setattr(speech, "recognizer", lambda: speech.FasterWhisper(os.environ["TEST_WHISPER_URL"]))
    demo = ROOT / "demos/customer-service"
    setup = runpy.run_path(str(demo / "flowforge/setup_flowforge.py"))
    h = await login(api)
    ag, _ = await services(api, h, "agent", "text-stats")
    graph = setup["chat_graph"]({"agent": ag}, "", (demo / "data/policy.md").read_text(), [])
    config = graph["nodes"][0]["config"]
    assert "cs.create_return" in config["tool_approval"]["tools"]
    # Exercise the real gate without a live model, Odoo credentials or a business write.
    config.pop("chat_model")
    config["tools"] = config["tool_approval"]["tools"] = ["text-stats"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    agent.APPROVAL_POLL_FACTOR = 0.02
    reply = "The return request for your damaged gripper has been approved."
    fake = FakeClaude([
        ([use(1, "text-stats", {"text": "return damaged gripper"})], "tool_use"),
        ([{"type": "text", "text": reply}], "end_turn"),
    ])
    agent.TRANSPORT = httpx2.MockTransport(fake.handler)
    wid = await publish(api, h, graph, name="customer-service-chat")
    inst = (await api.post(f"/api/workflows/{wid}/instances", headers=h, json={"name": "website"})).json()
    path = "/api/instances/" + inst["id"]
    await api.put(path, headers=h, json={"chat_enabled": True, "chat_settings": {
        "title": "Northwind Robotics support", "multimodal": {"enabled": True, "avatar": True, "microphone": bool(wav)}}})
    key = (await api.post(path + "/chat-key", headers=h)).json()["chat_key"]
    base = f"/api/chat/{key}/conversations"
    visitor = (await api.post(base)).json()
    auth = {"X-Chat-Token": visitor["token"]}
    url = base + "/" + visitor["id"]
    monkeypatch.setattr(speech, "provider", lambda: speech.Kokoro(os.environ["TEST_KOKORO_URL"]))

    async def read():
        return (await api.get(url, headers=auth)).json()

    async with async_playwright() as pw:
        args = ["--enable-unsafe-swiftshader"]
        if wav:
            args.extend(["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                         f"--use-file-for-fake-audio-capture={wav}"])
        browser = await pw.chromium.launch(args=args)
        page = await browser.new_page()
        requests = []

        async def proxy(route):
            request = route.request
            path = request.url.split("/api/", 1)[1]
            if path.endswith("/events"):
                # ASGITransport buffers endless responses. Deliver a fresh snapshot on reconnect.
                return await route.fulfill(content_type="text/event-stream",
                                           body="event: snapshot\ndata: " + json.dumps(await read()) + "\n\n")
            if path.endswith("/speech"):
                requests.append(path)
            headers = {"X-Chat-Token": request.headers.get("x-chat-token", ""), "Content-Type": request.headers.get("content-type", "application/json")}
            res = await api.request(request.method, "/api/" + path, headers=headers, content=request.post_data_buffer)
            await route.fulfill(status=res.status_code, body=res.content, content_type=res.headers["content-type"])

        await page.route("**/api/**", proxy)
        await page.add_init_script(f"localStorage.setItem('ffchat:{key}', JSON.stringify("
                                   f"{{id:'{visitor['id']}',token:'{visitor['token']}'}}))")
        await page.goto(os.environ["TEST_CHAT_UI"] + "/c/" + key)
        if wav:
            mic = page.get_by_role("button", name="Push to talk", exact=True)
            await expect(page.locator(".chat-input .mic-button")).to_be_visible()
            await mic.click()
            await expect(page.get_by_role("button", name="Finish recording", exact=True)).to_be_visible(timeout=5000)
            await page.wait_for_timeout(3600)
            await page.get_by_role("button", name="Finish recording", exact=True).click()
            await expect(page.locator("textarea")).not_to_have_value("", timeout=50000)
            assert "return" in (await page.locator("textarea").input_value()).lower()
            assert (await read())["messages"] == []
        await page.locator("select").select_option("Avatar")
        await expect(page.locator("canvas")).to_be_visible(timeout=20000)
        await expect(page.get_by_text("Loading avatar…")).to_have_count(0, timeout=30000)
        await page.locator("textarea").fill("Please return the damaged gripper on S00001.")
        await page.locator("textarea").press("Enter")
        await expect(page.get_by_text("Waiting for approval", exact=True).first).to_be_visible(timeout=30000)
        if wav:
            await expect(mic).to_be_disabled()
        assert not requests
        approval = (await api.get("/api/approvals", headers=h)).json()[0]
        await api.post(f"/api/approvals/{approval['id']}/decision", headers=h, json={"approve": True})
        assert (await answered(read, 2))["messages"][-1]["content"] == reply
        speaking = page.get_by_text("Speaking", exact=True)
        await expect(speaking).to_be_visible(timeout=60000)
        if wav:
            await mic.click()
            await expect(speaking).to_have_count(0)
            await page.get_by_text("Cancel", exact=True).click()
        else:
            await page.get_by_text("Stop", exact=True).click()
        await asyncio.sleep(2.5)
        assert len(requests) == 1
        await page.get_by_text("Replay", exact=True).click()
        await expect(speaking).to_be_visible(timeout=60000)
        await page.locator("select").select_option("Text")
        await expect(page.locator("canvas")).to_have_count(0)
        await expect(page.get_by_text(reply)).to_be_visible()
        assert len(requests) == 2
        if wav:
            await page.locator("select").select_option("Voice")
            fake.turns.append(([{"type": "text", "text": "Thank you for confirming."}], "end_turn"))
            await expect(page.locator("textarea")).to_be_hidden()
            # Force only the wall-clock cutoff early. The next recording must again warn
            # that it sends immediately after the user discards the review draft.
            await page.evaluate("""() => {
                const original = window.setTimeout;
                window.setTimeout = (fn, ms, ...args) => {
                    if (ms === 31000) {
                        window.setTimeout = original;
                        return original(fn, 3600, ...args);
                    }
                    return original(fn, ms, ...args);
                };
            }""")
            await mic.click()
            review = page.get_by_text("Review the message before sending.", exact=False)
            await expect(review).to_be_visible(timeout=50000)
            await expect(page.locator("textarea")).not_to_have_value("")
            await page.locator("textarea").fill("")
            await expect(review).to_have_count(0)
            await expect(page.get_by_text("Release to send.", exact=False)).to_be_visible()
            await page.get_by_text("Hide text", exact=True).click()
            await mic.hover()
            await page.mouse.down()
            await expect(page.get_by_role("button", name="Finish & send", exact=True)).to_be_visible()
            await page.wait_for_timeout(3600)
            await page.mouse.up()
            result = await answered(read, 4, timeout=60)
            assert "return" in result["messages"][2]["content"].lower()
            await expect(speaking).to_be_visible(timeout=60000)
        await browser.close()


@pytest.mark.skipif(not os.getenv("TEST_CHAT_UI"), reason="requires built UI and Playwright")
async def test_voice_navigation():
    """Switch chats during capture and transcription, then resolve the older GET last."""
    from playwright.async_api import async_playwright, expect

    waiting, release, transcribing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    messages = []
    assistants = {key: {"instance_id": key, "title": f"Assistant {key}",
                        "multimodal": {"enabled": True, "microphone": True}} for key in "abc"}
    history = [{"id": key, "title": key, "assistant": a["title"], "updated_at": "2026-01-01T00:00:00Z"}
               for key, a in assistants.items()]

    async def proxy(route):
        path = route.request.url.split("/api/", 1)[1]
        if path.endswith("/events"):
            return await route.fulfill(content_type="text/event-stream", body="")
        if path.endswith("/messages"):
            messages.append(path)
        if path.endswith("/transcriptions"):
            transcribing.set()
            await release.wait()
            return await route.fulfill(json={"text": "Do not send"})
        if path.startswith("conversations/") and path.count("/") == 1:
            key = path.split("/")[1]
            if key == "b":
                waiting.set()
                await release.wait()
            return await route.fulfill(json={"id": key, "assistant": assistants[key], "messages": []})
        data = {"auth/me": {"role": "viewer", "email": "visitor@example.org"},
                "assistants": list(assistants.values()), "conversations": history}
        await route.fulfill(json=data.get(path, []))

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
        page = await browser.new_page()
        await page.route("**/api/**", proxy)
        await page.add_init_script("""localStorage.setItem('flowforge.token', 'test');
            const fetch = window.fetch;
            window.fetch = (url, opts) => {
                if (String(url).endsWith('/transcriptions')) window.transcriptSignal = opts.signal;
                return fetch(url, opts);
            };
            const get = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            navigator.mediaDevices.getUserMedia = async options => {
                const stream = await get(options);
                window.track = stream.getAudioTracks()[0];
                return stream;
            };""")
        await page.goto(os.environ["TEST_CHAT_UI"] + "/chat/a")
        mode = page.locator("section[aria-label='Spoken replies'] select")
        await mode.select_option("Voice", timeout=5000)
        mic = page.get_by_role("button", name="Push to talk", exact=True)
        finish = page.get_by_role("button", name="Finish & send", exact=True)
        await mic.click()
        await expect(finish).to_be_visible()
        await page.locator('a[href="/chat/c"]').click()
        await page.wait_for_function("window.track.readyState === 'ended'", timeout=3000)
        await expect(page.locator(".chat-head strong")).to_have_text("Assistant c")
        await mic.click()
        await expect(finish).to_be_visible()
        await page.wait_for_timeout(600)
        await finish.click()
        await asyncio.wait_for(transcribing.wait(), 5)
        await page.locator('a[href="/chat/b"]').click()
        await asyncio.wait_for(waiting.wait(), 5)
        await expect(mode).to_have_count(0)
        assert await page.evaluate("window.transcriptSignal.aborted")
        await page.locator('a[href="/chat/a"]').click()
        await expect(page.locator(".chat-head strong")).to_have_text("Assistant a")
        async with page.expect_response("**/api/conversations/b"):
            release.set()
        await page.wait_for_load_state("networkidle")
        await expect(page.locator(".chat-head strong")).to_have_text("Assistant a")
        assert not messages
        await browser.close()
