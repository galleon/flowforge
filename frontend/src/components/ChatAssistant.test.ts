import { expect, it } from "vitest";
import { sameSpeech } from "./ChatAssistant";

it("treats speech settings put back as unchanged", () => {
  expect(sameSpeech({ enabled: false, avatar: false, voice: "af_heart", speed: 1 }, undefined)).toBe(true);
  expect(sameSpeech({ enabled: true, avatar: false, voice: "af_heart", speed: 1 }, undefined)).toBe(false);
  expect(sameSpeech({ enabled: true, avatar: true, voice: "am_adam", speed: 1.2 },
    { speed: 1.2, voice: "am_adam", avatar: true, enabled: true })).toBe(true);
});

it("keeps voice input independent of spoken replies and defaults silence filtering on", () => {
  const prior = { enabled: true, avatar: true, voice: "af_heart" as const, speed: 1 };
  expect(sameSpeech(prior, { ...prior, microphone: false, vad: true })).toBe(true);
  expect(sameSpeech(prior, { ...prior, microphone: true })).toBe(false);
  expect(sameSpeech({ ...prior, microphone: true }, { ...prior, microphone: true, vad: false })).toBe(false);
});
