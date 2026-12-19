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

export function chatRequest(conversation: string, visitor?: Visitor) {
  const headers = new Headers();
  if (visitor) headers.set("X-Chat-Token", visitor.token ?? "");
  else {
    const token = getToken();
    if (token) headers.set("Authorization", "Bearer " + token);
  }
  const prefix = visitor ? "/api/chat/" + encodeURIComponent(visitor.key) : "/api";
  return { path: prefix + "/conversations/" + conversation, headers };
}

export async function fetchSpeech(conversation: string, message: string, signal: AbortSignal, visitor?: Visitor) {
  const { path, headers } = chatRequest(conversation, visitor);
  const res = await fetch(path + "/messages/" + message + "/speech",
    { method: "POST", headers, signal });
  if (!res.ok) throw new Error("Speech unavailable");
  return res.arrayBuffer();
}

export interface AvatarDriver {
  start: (buffer: AudioBuffer) => (time: number) => void;
  reset: () => void;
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
    this.avatar?.reset();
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
      node.connect(ctx.destination);
      const start = ctx.currentTime;
      let update: ((time: number) => void) | undefined;
      const animate = () => {
        if (signal.aborted) return;
        try {
          if (this.avatar) {
            update ??= this.avatar.start(buffer);
            const outputTime = ctx.getOutputTimestamp?.().contextTime || ctx.currentTime;
            update(Math.max(0, outputTime - start));
          }
          this.frame = requestAnimationFrame(animate);
        } catch {
          // A renderer failure must not interrupt a spoken reply.
          this.avatar?.reset();
        }
      };
      node.onended = () => {
        if (signal.aborted) return;
        this.stop();
        status("");
      };
      node.start(start);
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
