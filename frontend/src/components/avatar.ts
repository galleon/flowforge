import type { AvatarDriver } from "./speech";

/** The renderer owns its WebGL scene and suspends its own audio context on stop.
 * Keep the reply audio independent so renderer failure never silences it. */
export async function loadAvatar(host: HTMLElement, cancelled: () => boolean): Promise<AvatarDriver | undefined> {
  const { TalkingHead } = await import("@met4citizen/talkinghead");
  if (cancelled()) return;
  const head = new TalkingHead(host, {
    lightDirectIntensity: 10, lipsyncModules: [], cameraView: "head", avatarMood: "neutral",
  });
  const dispose = () => {
    head.dispose();
    void head.audioCtx.close();
  };
  // showAvatar starts its own animation loop. The caller disposes late arrivals.
  try {
    await head.showAvatar({ url: "/mpfb.glb", body: "F" });
    return { mouth: value => head.setFixedValue("jawOpen", value), dispose };
  } catch (error) {
    dispose();
    throw error;
  }
}
