import type { AvatarDriver } from "./speech";

export async function loadAvatar(host: HTMLElement, cancelled: () => boolean, preset = "portrait"): Promise<AvatarDriver | undefined> {
  const [{ TalkingHead }, { loadModel, shapes, track }] = await Promise.all([
    import("@met4citizen/talkinghead"), import("./visemes"),
  ]);
  if (cancelled()) return;
  const head = new TalkingHead(host, {
    avatarIdleEyeContact: 0.95, avatarIdleHeadMove: 0.12,
    lightDirectIntensity: 6, lightAmbientIntensity: 1.15,
    lipsyncModules: [], cameraView: preset === "relaxed" ? "upper" : "head", avatarMood: "neutral",
  });
  const dispose = () => {
    head.dispose();
    void head.audioCtx.close();
  };
  try {
    const [model] = await Promise.all([loadModel().catch(() => null), head.showAvatar({ url: "/mpfb.glb", body: "F" })]);
    // Web Audio leaves TalkingHead in its idle animation during replies.
    // Keep its small gaze shifts and nods, but limit turns away from the viewer.
    for (const [name, target] of Object.entries(head.mtAvatar)) {
      if (/^eyes?Look/.test(name)) target.max = 0.075;
      if (name === "eyesLookDown") target.max = 0.015;
      if (/^(body|head)Rotate[XY]$/.test(name)) {
        const range = name.startsWith("body") ? 0.015 : 0.035;
        target.min = -range;
        target.max = range;
      }
    }
    const targets = shapes.map(name => head.mtAvatar["viseme_" + name]);
    if (targets.some(target => !target)) throw new Error("Missing speech morph targets");
    // Use TalkingHead's per-frame input. Fixed values apply extra smoothing
    // which suppresses fast changes between consonants and vowels.
    const apply = (values?: Float32Array) => targets.forEach((target, i) => {
      target.newvalue = values?.[i] ?? 0;
      target.needsUpdate = true;
    });
    return {
      start(buffer) {
        const predict = model && track(buffer, model);
        if (predict) return time => apply(predict(time));
        // A missing model still allows basic vowel movement.
        const samples = buffer.getChannelData(0);
        return time => {
          const start = Math.floor(time * buffer.sampleRate);
          let power = 0;
          for (const x of samples.subarray(start, start + 1024)) power += x * x;
          apply(Float32Array.of(Math.min(1, Math.sqrt(power / 1024) * 8)));
        };
      },
      reset: () => apply(),
      dispose,
    };
  } catch (error) {
    dispose();
    throw error;
  }
}
