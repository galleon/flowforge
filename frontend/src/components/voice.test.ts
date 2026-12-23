import { afterEach, expect, it, vi } from "vitest";
import { capture, releaseMic, pcm16, transcribe, VoiceError } from "./voice";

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

it("releases a microphone granted after a hold ended during startup", async () => {
  const stop = vi.fn(), close = vi.fn(), ready = vi.fn();
  const controller = new AbortController();
  const getUserMedia = vi.fn(async () => {
    releaseMic(350, null, () => controller.abort());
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

it.each([1, 30])("preserves the stop reason through resampling a %is clip", async seconds => {
  const sampleRate = 48000;
  const samples = new Float32Array(sampleRate * seconds);
  const port = { onmessage: (_e: { data: Float32Array }) => {}, close() {}, postMessage: vi.fn() };
  let release: () => void;
  class Recorder {
    port = port;
    disconnect() {}
  }
  vi.stubGlobal("window", { AudioWorkletNode: Recorder, setTimeout, clearTimeout });
  vi.stubGlobal("AudioWorkletNode", Recorder);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: async () => ({
    getAudioTracks: () => [{}], getTracks: () => [],
  }) } });
  vi.stubGlobal("AudioContext", class {
    sampleRate = sampleRate;
    audioWorklet = { addModule: async () => {} };
    resume() {}
    close() {}
    createMediaStreamSource() { return { connect() {} }; }
  });
  vi.stubGlobal("OfflineAudioContext", class {
    createBuffer() { return { getChannelData: () => samples }; }
    createBufferSource() { return { connect() {}, start() {} }; }
    async startRendering() {
      if (seconds === 30) release(); // Pointer up after the worklet already stopped.
      return { getChannelData: () => new Float32Array(16000 * seconds) };
    }
  });
  const result = await capture(new AbortController().signal, stop => {
    release = stop;
    if (seconds < 30) release();
    port.onmessage({ data: samples });
  });
  expect(result.reachedLimit).toBe(seconds === 30);
  expect(result.pcm.byteLength).toBe(seconds * 32000);
});

it("reports a busy recognizer as retryable", async () => {
  vi.stubGlobal("fetch", async () => new Response("private", { status: 429 }));
  await expect(transcribe("c", new ArrayBuffer(0), new AbortController().signal))
    .rejects.toThrow("Voice input busy. Please try again later.");
});

it.each([[408, "The upload timed out"], [413, "Recording too long"], [500, "Transcription unavailable"]])(
  "explains a %i from the API in words the user can act on", async (status, words) => {
    vi.stubGlobal("fetch", async () => new Response("private", { status }));
    const failure = transcribe("c", new ArrayBuffer(0), new AbortController().signal);
    await expect(failure).rejects.toBeInstanceOf(VoiceError);
    await expect(failure).rejects.toThrow(words);
  });

it("ends a recording the clock cut off as a draft, even if the microphone started late", async () => {
  vi.useFakeTimers();
  try {
    const sampleRate = 48000;
    const late = new Float32Array(sampleRate * 28); // 2 s of audio never arrived
    const port = { onmessage: (_e: { data: Float32Array }) => {}, close() {}, postMessage: vi.fn() };
    port.postMessage.mockImplementation(() => port.onmessage({ data: late }));
    class Recorder { port = port; disconnect() {} }
    vi.stubGlobal("window", { AudioWorkletNode: Recorder, setTimeout, clearTimeout });
    vi.stubGlobal("AudioWorkletNode", Recorder);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: async () => ({ getAudioTracks: () => [{}], getTracks: () => [] }) } });
    vi.stubGlobal("AudioContext", class {
      sampleRate = sampleRate;
      audioWorklet = { addModule: async () => {} };
      resume() {}
      close() {}
      createMediaStreamSource() { return { connect() {} }; }
    });
    vi.stubGlobal("OfflineAudioContext", class {
      createBuffer() { return { getChannelData: () => late }; }
      createBufferSource() { return { connect() {}, start() {} }; }
      async startRendering() { return { getChannelData: () => new Float32Array(16000 * 28) }; }
    });
    const result = capture(new AbortController().signal, () => {});
    await vi.advanceTimersByTimeAsync(31000);
    expect(port.postMessage).toHaveBeenCalledWith("finish");
    expect((await result).reachedLimit).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps a short tap active during startup and finishes on a second tap or hold release", () => {
  const cancel = vi.fn(), finish = vi.fn();
  releaseMic(349, null, cancel);
  releaseMic(100, finish, cancel);
  expect(finish).not.toHaveBeenCalled();
  releaseMic(null, finish, cancel);
  releaseMic(350, finish, cancel);
  expect(finish).toHaveBeenCalledTimes(2);
  expect(cancel).not.toHaveBeenCalled();
});
