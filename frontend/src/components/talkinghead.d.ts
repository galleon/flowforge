declare module "@met4citizen/talkinghead" {
  export class TalkingHead {
    constructor(container: HTMLElement, options: {
      avatarIdleEyeContact: number; avatarIdleHeadMove: number;
      lightDirectIntensity: number; lightAmbientIntensity: number; lipsyncModules: string[]; cameraView: string; avatarMood: string;
    });
    audioCtx: AudioContext;
    showAvatar(options: { url: string; body: string }): Promise<void>;
    mtAvatar: Record<string, { min: number; max: number; newvalue: number | null; needsUpdate: boolean }>;
    dispose(): void;
  }
}

declare module "@met4citizen/headaudio/modules/training.mjs" {
  export class Training {
    loadModel(url: string): Promise<{ model: unknown[] }>;
  }
}

declare module "@met4citizen/headaudio/modules/processor.mjs" {
  export class Processor {
    constructor(options: { sampleRate: number }, sink: {
      port: { postMessage: (event: { event: string; t: number; viseme?: number }) => void };
    });
    classifier: { import(data: { model: unknown[] }): void };
    process(samples: Float32Array): void;
  }
}
