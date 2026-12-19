import { afterEach, expect, it, vi } from "vitest";
import { capture, pcm16, transcribe } from "./voice";

afterEach(() => vi.unstubAllGlobals());

it("encodes signed little-endian mono and clips peaks", () => {
  expect([...new Uint8Array(pcm16(Float32Array.of(-2, -0.5, 0, 0.5, 1)))])
    .toEqual([0, 128, 0, 192, 0, 0, 0, 64, 255, 127]);
});

it("uses the visitor's token and sends only the binary recording", async () => {
  const pcm = new ArrayBuffer(8000);
  const signal = new AbortController().signal;
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => Response.json({ text: "Bonjour", language: "fr" }));
  vi.stubGlobal("fetch", fetch);
  expect(await transcribe("c", pcm, signal, { key: "a", token: "secret" })).toEqual({ text: "Bonjour", language: "fr" });
  const [url, init] = fetch.mock.calls[0];
  expect(url).toBe("/api/chat/a/conversations/c/transcriptions");
  expect(init.body).toBe(pcm);
  expect(init.signal).toBe(signal);
  expect([...new Headers(init.headers).entries()]).toEqual([["content-type", "audio/pcm"], ["x-chat-token", "secret"]]);
});

it("releases a microphone granted after cancellation", async () => {
  const stop = vi.fn(), close = vi.fn(), ready = vi.fn();
  const controller = new AbortController();
  const getUserMedia = vi.fn(async () => {
    controller.abort();
    return { getTracks: () => [{ stop }] };
  });
  vi.stubGlobal("window", { AudioWorkletNode: class {}, clearTimeout });
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  vi.stubGlobal("AudioContext", class {
    state = "running";
    resume = async () => {};
    close() { this.state = "closed"; close(); }
  });
  await expect(capture(controller.signal, ready)).rejects.toMatchObject({ name: "AbortError" });
  expect(stop).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalledOnce();
  expect(ready).not.toHaveBeenCalled();
});

it("keeps the provider error private on transcription failure", async () => {
  vi.stubGlobal("fetch", async () => new Response("private", { status: 503 }));
  await expect(transcribe("c", new ArrayBuffer(0), new AbortController().signal))
    .rejects.toThrow("Transcription unavailable. You can still type.");
});
