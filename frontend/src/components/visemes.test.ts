import { expect, it, vi } from "vitest";
import { blend, shapes } from "./visemes";
import { Player } from "./speech";

it("crossfades neighboring mouth shapes and relaxes in silence", () => {
  const cues = Array.from({ length: 10 }, (_, i) => ({ time: i * 0.016, index: i < 5 ? 0 : 3 }));
  const [aa, , , rounded] = blend(cues, 0.072);
  expect(aa).toBeCloseTo(rounded);
  expect(aa + rounded).toBeCloseTo(0.9);
  expect(blend(cues, 0.03)[0]).toBeGreaterThan(0.7);
  expect(blend(cues, 0.12)[3]).toBeGreaterThan(0.7);
  expect(blend(cues, 0.25)).toEqual(new Float32Array(shapes.length));
});

it("follows speaker time, clears the pose on Stop and ignores stale frames", async () => {
  const update = vi.fn(), reset = vi.fn();
  const frames = vi.fn();
  vi.stubGlobal("requestAnimationFrame", frames);
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("AudioContext", class {
    state = "running";
    currentTime = 3;
    resume = async () => {};
    decodeAudioData = async () => ({});
    getOutputTimestamp = () => ({ contextTime: 3.125 });
    createBufferSource = () => ({ connect() {}, disconnect() {}, start() {}, stop() {} });
    close = vi.fn();
  });
  try {
    const player = new Player();
    player.avatar = { start: () => update, reset, dispose: vi.fn() };
    const playing = player.play(async () => new ArrayBuffer(4), vi.fn());
    await vi.waitFor(() => expect(update).toHaveBeenCalledWith(0.125));
    reset.mockClear();
    player.stop();
    await playing;
    expect(reset).toHaveBeenCalledOnce();
    frames.mock.calls[0][0]();
    expect(update).toHaveBeenCalledOnce();
    player.dispose();
  } finally {
    vi.unstubAllGlobals();
  }
});
