import { afterEach, expect, it, vi } from "vitest";
import type { ChatMessage } from "../api";
import { claimReply, fetchSpeech, Player } from "./speech";

afterEach(() => vi.unstubAllGlobals());

it("accepts a settled assistant reply once per conversation", () => {
  const seen = new Set<string>();
  const m = { id: "reply", role: "assistant", status: "done" } as ChatMessage;
  expect(claimReply(seen, { ...m, role: "user" })).toBeUndefined();
  expect(claimReply(seen, { ...m, status: "pending" })).toBeUndefined();
  expect(claimReply(seen, { ...m, status: "failed" })).toBeUndefined();
  expect(claimReply(seen, m)).toBe(m.id);
  expect(claimReply(seen, { ...m })).toBeUndefined();
  expect(claimReply(new Set(), m)).toBe(m.id);
});

it("keeps visitor credentials out of URLs and sends no application token", async () => {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => new Response("audio"));
  vi.stubGlobal("fetch", fetch);
  await fetchSpeech("c", "r", new AbortController().signal, { key: "k", token: "secret" });
  const [url, init] = fetch.mock.calls[0];
  expect(url).toBe("/api/chat/k/conversations/c/messages/r/speech");
  expect([...new Headers(init.headers).entries()]).toEqual([["x-chat-token", "secret"]]);
});

it("aborts pending synthesis and discards late results even if the provider ignores stop", async () => {
  const decode = vi.fn(), close = vi.fn(), status = vi.fn();
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("AudioContext", class {
    state = "running";
    resume = async () => {};
    decodeAudioData = decode;
    close = close;
  });
  const player = new Player();
  const load = vi.fn(async (_signal: AbortSignal) => new ArrayBuffer(4));
  const pending = player.play(load, status);
  await Promise.resolve();
  player.dispose();
  await pending;
  expect(load.mock.calls[0][0].aborted).toBe(true);
  expect(decode).not.toHaveBeenCalled();
  expect(close).toHaveBeenCalledOnce();
});

it("reports a provider failure without starting audio", async () => {
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("AudioContext", class {
    state = "running";
    resume = async () => {};
    close = vi.fn();
  });
  const player = new Player();
  const status = vi.fn();
  await player.play(async () => { throw new Error("offline"); }, status);
  expect(status).toHaveBeenLastCalledWith("Audio unavailable. Please try again later.");
  player.dispose();
});

it("sends no Authorization header without a token (no storage here)", async () => {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => new Response("audio"));
  vi.stubGlobal("fetch", fetch);
  await fetchSpeech("c", "r", new AbortController().signal);
  expect(new Headers(fetch.mock.calls[0][1].headers).has("authorization")).toBe(false);
});

it("reads fragmented and coalesced speech records without waiting for the end", async () => {
  const { fetchSegments } = await import("./speech");
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start(controller) { stream = controller; } });
  vi.stubGlobal("fetch", async () => new Response(body));
  const parts = fetchSegments("c", "m", new AbortController().signal);
  const write = (str: string) => stream.enqueue(new TextEncoder().encode(str));
  write('{"index":0,"text":"First ",');
  write('"audio":"YQ==","last":false}\n');
  expect((await parts.next()).value.text).toBe("First ");
  write('{"index":1,"text":"next","audio":"Yg==","last":false}\n{"index":2,"text":".","audio":"Yw==","last":true}\n');
  expect((await parts.next()).value.text).toBe("next");
  expect((await parts.next()).value.text).toBe(".");
  expect((await parts.next()).done).toBe(true);
});

it.each(['{"index":1,"text":"bad","audio":"YQ=="}\n', '{"error":"failed"}\n', '{"index":0'])(
  "rejects broken progressive responses: %s", async body => {
    const { fetchSegments } = await import("./speech");
    vi.stubGlobal("fetch", async () => new Response(body));
    await expect(fetchSegments("c", "m", new AbortController().signal).next()).rejects.toThrow();
  });

it("decodes ahead but reveals the next phrase only when its audio starts", async () => {
  const caption = vi.fn(), status = vi.fn(), decode = vi.fn(async () => ({}));
  const nodes: { onended?: () => void }[] = [];
  vi.stubGlobal("requestAnimationFrame", vi.fn());
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("AudioContext", class {
    state = "running";
    currentTime = 0;
    resume = async () => {};
    decodeAudioData = decode;
    createBufferSource() {
      const node = { connect() {}, disconnect() {}, start() {}, stop() {}, onended: undefined };
      nodes.push(node);
      return node;
    }
  });
  const player = new Player();
  const playing = player.play(async function* () {
    yield { text: "One. ", bytes: new ArrayBuffer(4) };
    yield { text: "Two.", bytes: new ArrayBuffer(4) };
  }, status, caption);
  await vi.waitFor(() => expect(decode).toHaveBeenCalledTimes(2));
  expect(caption.mock.calls).toEqual([["One. "]]);
  expect(nodes).toHaveLength(1);
  nodes[0].onended!();
  await vi.waitFor(() => expect(nodes).toHaveLength(2));
  expect(caption.mock.calls).toEqual([["One. "], ["One. Two."]]);
  nodes[1].onended!();
  await playing;
  expect(status).toHaveBeenLastCalledWith("");
});

it.each(["ready", "timeout", "stop", "failure"])("coordinates cold avatar startup with playback (%s)", async outcome => {
  vi.useFakeTimers();
  try {
    const status = vi.fn(), start = vi.fn();
    vi.stubGlobal("requestAnimationFrame", vi.fn());
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
    vi.stubGlobal("AudioContext", class {
      state = "running";
      currentTime = 0;
      resume = async () => {};
      decodeAudioData = async () => ({});
      createBufferSource() {
        return { connect() {}, disconnect() {}, onended: () => {}, start() { start(); this.onended(); } };
      }
    });
    const player = new Player();
    let release!: () => void, fail!: () => void;
    player.avatarReady = new Promise<void>((resolve, reject) => { release = resolve; fail = reject; });
    const playing = player.play(async () => new ArrayBuffer(4), status);
    await vi.advanceTimersByTimeAsync(0);
    expect(status).toHaveBeenLastCalledWith("Loading avatar");
    expect(start).not.toHaveBeenCalled();
    if (outcome === "stop") player.stop();
    else if (outcome === "timeout") await vi.advanceTimersByTimeAsync(5000);
    else if (outcome === "failure") fail();
    else release();
    await playing;
    expect(start).toHaveBeenCalledTimes(outcome === "stop" ? 0 : 1);
    expect(vi.getTimerCount()).toBe(0);
  } finally { vi.useRealTimers(); }
});

it("reserves the permissions hint for blocked audio startup", async () => {
  vi.stubGlobal("navigator", { userActivation: { hasBeenActive: true } });
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("AudioContext", class {
    state = "suspended";
    resume = async () => { throw new Error("blocked"); };
  });
  const status = vi.fn(), load = vi.fn();
  await new Player().play(load, status);
  expect(load).not.toHaveBeenCalled();
  expect(status).toHaveBeenLastCalledWith(expect.stringContaining("sound permissions"));
});
