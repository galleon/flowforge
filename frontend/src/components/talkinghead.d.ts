declare module "@met4citizen/talkinghead" {
  export class TalkingHead {
    constructor(container: HTMLElement, options: {
      lightDirectIntensity: number; lipsyncModules: string[]; cameraView: string; avatarMood: string;
    });
    audioCtx: AudioContext;
    showAvatar(options: { url: string; body: string }): Promise<void>;
    setFixedValue(name: string, value: number | null): void;
    dispose(): void;
  }
}
