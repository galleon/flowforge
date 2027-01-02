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

export interface Segment { bytes: ArrayBuffer; text: string }

/** Each record contains one independently decodable MP3, even across arbitrary HTTP splits. */
export async function* fetchSegments(conversation: string, message: string, signal: AbortSignal,
                                     visitor?: Visitor): AsyncGenerator<Segment> {
  const { path, headers } = chatRequest(conversation, visitor);
  const res = await fetch(path + "/messages/" + message + "/speech?progressive=true",
    { method: "POST", headers, signal });
  if (!res.ok || !res.body) throw new Error("Speech unavailable");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "", index = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error("Incomplete speech");
      pending += value;
      if (pending.length > 12 * 1024 * 1024) throw new Error("Oversized speech");
      let newline;
      while ((newline = pending.indexOf("\n")) >= 0) {
        const part = JSON.parse(pending.slice(0, newline));
        pending = pending.slice(newline + 1);
        if (part.index !== index++ || typeof part.text !== "string" || !part.audio)
          throw new Error("Invalid speech segment");
        const bytes = Uint8Array.from(atob(part.audio), c => c.charCodeAt(0)).buffer;
        yield { bytes, text: part.text };
        if (part.last === true) return;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

type Load = (signal: AbortSignal) => Promise<ArrayBuffer> | AsyncGenerator<Segment>;

async function* decoded(ctx: AudioContext, load: Load, signal: AbortSignal) {
  const response = load(signal);
  const parts = response instanceof Promise ? [{ bytes: await response, text: "" }] : response;
  for await (const part of parts) {
    signal.throwIfAborted();
    const buffer = await ctx.decodeAudioData(part.bytes);
    signal.throwIfAborted();
    yield { buffer, text: part.text };
  }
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
  avatarReady?: Promise<void>;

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

  async play(load: Load, status: (state: string) => void, caption?: (text: string) => void) {
    this.stop();
    this.request = new AbortController();
    const { signal } = this.request;
    const requested = performance.now();
    const timing = (stage: string) => {
      const name = "flowforge.speech." + stage;
      performance.clearMeasures(name);
      performance.measure(name, { start: requested });
    };
    let startingAudio = false;
    status("Preparing audio");
    try {
      const ctx = this.audio();
      startingAudio = ctx.state !== "running";
      if (ctx.state !== "running" && !navigator.userActivation?.hasBeenActive) throw new Error();
      if (ctx.state === "running") await ctx.resume();
      else {
        let timeout;
        try {
          await Promise.race([ctx.resume(), new Promise<never>((_, reject) => {
            timeout = setTimeout(() => reject(new Error("Audio blocked")), 3000);
          })]);
        } finally { clearTimeout(timeout); }
      }
      signal.throwIfAborted();
      startingAudio = false;
      timing("request");
      const parts = decoded(ctx, load, signal);
      let current = await parts.next();
      timing("decoded");
      // Decode in parallel with the renderer. A stalled model must not disable speech.
      if (!current.done && this.avatarReady && !this.avatar) {
        signal.throwIfAborted();
        status("Loading avatar");
        const ready = this.avatarReady;
        await new Promise<void>(resolve => {
          const finish = () => {
            clearTimeout(timer);
            signal.removeEventListener("abort", finish);
            resolve();
          };
          const timer = setTimeout(finish, 5000);
          signal.addEventListener("abort", finish);
          ready.then(finish, finish);
        });
      }
      let firstAudio = true, firstFrame = true;
      let shown = "";
      while (!current.done) {
        signal.throwIfAborted();
        const { buffer, text } = current.value;
        const node = this.source = ctx.createBufferSource();
        node.buffer = buffer;
        node.connect(ctx.destination);
        const ended = new Promise<void>(resolve => {
          const finish = () => {
            signal.removeEventListener("abort", finish);
            resolve();
          };
          signal.addEventListener("abort", finish, { once: true });
          node.onended = finish;
        });
        const start = ctx.currentTime;
        let update: ((time: number) => void) | undefined;
        let visible = false;
        shown += text;
        const animate = () => {
          if (signal.aborted) return;
          const time = (ctx.getOutputTimestamp?.().contextTime || ctx.currentTime) - start;
          if (time >= 0 && !visible) {
            visible = true;
            if (firstAudio) {
              firstAudio = false;
              timing("playback");
              if (caption) timing("caption");
            }
            caption?.(shown);
          }
          try {
            if (this.avatar && time >= 0) {
              update ??= this.avatar.start(buffer);
              update(time);
              if (firstFrame) { timing("avatar"); firstFrame = false; }
            }
          } catch {
            this.avatar?.reset();
            this.avatar = undefined;
          }
          this.frame = requestAnimationFrame(animate);
        };
        node.start(start);
        status("Speaking");
        animate();
        // Keep only one decoded phrase ahead. Observe failures immediately.
        const next = parts.next().catch(() => null);
        await ended;
        signal.throwIfAborted();
        cancelAnimationFrame(this.frame);
        node.disconnect();
        this.source = undefined;
        this.avatar?.reset();
        const ready = await next;
        if (!ready) throw new Error("Speech interrupted");
        current = ready;
      }
      if (!signal.aborted) status("");
    } catch {
      if (!signal.aborted) {
        this.stop();
        status(startingAudio ? "Audio unavailable. Check your browser sound permissions." : "Audio unavailable. Please try again later.");
      }
    }
  }
}
