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
  expect(status).toHaveBeenLastCalledWith(expect.stringContaining("Audio unavailable"));
  player.dispose();
});

it("sends no Authorization header without a token (no storage here)", async () => {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => new Response("audio"));
  vi.stubGlobal("fetch", fetch);
  await fetchSpeech("c", "r", new AbortController().signal);
  expect(new Headers(fetch.mock.calls[0][1].headers).has("authorization")).toBe(false);
});
