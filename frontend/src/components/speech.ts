import { getToken, type ChatMessage } from "../api";

export type Visitor = { key: string; token?: string };

export function completed(message?: ChatMessage) {
  return message?.role === "assistant" && message.status === "done" ? message.id : undefined;
}

// A reconnect can repeat an entire snapshot. Seed with history on mount.
export function claimReply(seen: Set<string>, message?: ChatMessage) {
  const id = completed(message);
  if (!id || seen.has(id)) return;
  seen.add(id);
  return id;
}

export async function fetchSpeech(conversation: string, message: string, signal: AbortSignal, visitor?: Visitor) {
  const headers = new Headers();
  if (visitor) headers.set("X-Chat-Token", visitor.token ?? "");
  else headers.set("Authorization", "Bearer " + getToken());
  const prefix = visitor ? "/api/chat/" + encodeURIComponent(visitor.key) : "/api";
  const res = await fetch(prefix + "/conversations/" + conversation + "/messages/" + message + "/speech",
    { method: "POST", headers, signal });
  if (!res.ok) throw new Error("Speech unavailable");
  return res.arrayBuffer();
}

export interface AvatarDriver {
  mouth: (level: number) => void;
  dispose: () => void;
}

export class Player {
  private context?: AudioContext;
  private request?: AbortController;
  private source?: AudioBufferSourceNode;
  private frame = 0;
  avatar?: AvatarDriver;

  private audio() {
    return this.context ??= new AudioContext();
  }

  stop() {
    this.request?.abort();
    cancelAnimationFrame(this.frame);
    if (this.source) {
      this.source.onended = null;
      this.source.stop();
      this.source.disconnect();
      this.source = undefined;
    }
    this.avatar?.mouth(0);
  }

  dispose() {
    this.stop();
    void this.context?.close();
    this.context = undefined;
  }

  async play(load: (signal: AbortSignal) => Promise<ArrayBuffer>, status: (state: string) => void) {
    this.stop();
    this.request = new AbortController();
    const { signal } = this.request;
    status("Preparing audio");
    try {
      const ctx = this.audio();
      // A suspended browser can leave resume() pending indefinitely without a gesture.
      if (ctx.state !== "running" && !navigator.userActivation?.hasBeenActive) throw new Error();
      await ctx.resume();
      if (signal.aborted) return;
      const bytes = await load(signal);
      if (signal.aborted) return;
      const buffer = await ctx.decodeAudioData(bytes);
      if (signal.aborted) return;
      const node = this.source = ctx.createBufferSource();
      node.buffer = buffer;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      node.connect(analyser).connect(ctx.destination);
      signal.addEventListener("abort", () => analyser.disconnect(), { once: true });
      const samples = new Float32Array(analyser.fftSize);
      const animate = () => {
        if (signal.aborted) return;
        if (this.avatar) {
          analyser.getFloatTimeDomainData(samples);
          let power = 0;
          for (const sample of samples) power += sample * sample;
          this.avatar.mouth(Math.min(1, Math.sqrt(power / samples.length) * 6));
        }
        this.frame = requestAnimationFrame(animate);
      };
      node.onended = () => {
        if (signal.aborted) return;
        this.stop();
        status("");
      };
      node.start();
      status("Speaking");
      animate();
    } catch {
      if (!signal.aborted) {
        this.stop();
        status("Audio unavailable. Read the reply or try Replay.");
      }
    }
  }
}
