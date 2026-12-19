import { expect, it } from "vitest";
import { sameSpeech } from "./ChatAssistant";

it("treats speech settings put back as unchanged", () => {
  expect(sameSpeech({ enabled: false, avatar: false, voice: "af_heart", speed: 1 }, undefined)).toBe(true);
  expect(sameSpeech({ enabled: true, avatar: false, voice: "af_heart", speed: 1 }, undefined)).toBe(false);
  expect(sameSpeech({ enabled: true, avatar: true, voice: "am_adam", speed: 1.2 },
    { speed: 1.2, voice: "am_adam", avatar: true, enabled: true })).toBe(true);
});
