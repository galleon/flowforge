import { chatRequest, type Visitor } from "./speech";

export interface Transcript { text: string; language?: string | null }
export type Transcribe = (pcm: ArrayBuffer, signal: AbortSignal) => Promise<Transcript>;

/** A message written for the user, safe to show as it is. */
export class VoiceError extends Error {}

const STATUS: Record<number, string> = {
  408: "The upload timed out. Please try again.",
  413: "Recording too long. Keep voice messages under 30 seconds.",
  422: "No speech detected. Please try again.",
  429: "Voice input busy. Please try again later.",
};

export async function transcribe(id: string, pcm: ArrayBuffer, signal: AbortSignal, visitor?: Visitor): Promise<Transcript> {
  const { path, headers } = chatRequest(id, visitor);
  headers.set("Content-Type", "audio/pcm");
  const res = await fetch(path + "/transcriptions", { method: "POST", headers, body: pcm, signal });
  if (!res.ok) throw new VoiceError(STATUS[res.status] ?? "Transcription unavailable. You can still type.");
  return res.json();
}

/** A second tap finishes a recording. Releasing a hold before permission cancels it. */
export function releaseMic(heldMs: number | null, finish: (() => void) | null, cancel: () => void) {
  if (heldMs === null) finish?.();
  else if (heldMs >= 350) (finish ?? cancel)();
}

export function pcm16(samples: Float32Array): ArrayBuffer {
  const out = new DataView(new ArrayBuffer(samples.length * 2));
  samples.forEach((v, i) => out.setInt16(i * 2, Math.max(-32768, Math.min(32767, Math.round(v * 32768))), true));
  return out.buffer;
}

async function convert(samples: Float32Array, rate: number) {
  if (samples.length < rate / 4) throw new VoiceError("Recording too short. Please try again.");
  const offline = new OfflineAudioContext(1, Math.round(samples.length * 16000 / rate), 16000);
  const buffer = offline.createBuffer(1, samples.length, rate);
  buffer.getChannelData(0).set(samples);
  const source = offline.createBufferSource();
  source.buffer = buffer;
  source.connect(offline.destination);
  source.start();
  return pcm16((await offline.startRendering()).getChannelData(0));
}

/** The caller owns one abort signal from permission request through transcription. */
export async function capture(signal: AbortSignal, ready: (finish: () => void) => void) {
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioWorkletNode)
    throw new VoiceError("Voice input requires HTTPS and microphone support.");
  signal.throwIfAborted();
  const ctx = new AudioContext();
  let stream: MediaStream | undefined;
  let timer: number | undefined;
  let node: AudioWorkletNode | undefined;
  const close = () => {
    window.clearTimeout(timer);
    stream?.getTracks().forEach(track => track.stop());
    node?.disconnect();
    node?.port.close();
    if (ctx.state !== "closed") void ctx.close();
  };
  signal.addEventListener("abort", close, { once: true });
  const rate = ctx.sampleRate;
  let samples: Float32Array;
  let cut = false;
  try {
    await ctx.resume();
    signal.throwIfAborted();
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true } });
    signal.throwIfAborted(); // permission may have arrived after leaving the conversation
    await ctx.audioWorklet.addModule("/voice-capture.js");
    signal.throwIfAborted();
    const recorder = new AudioWorkletNode(ctx, "voice-capture", {
      numberOfOutputs: 0, channelCount: 1, channelCountMode: "explicit",
    });
    node = recorder;
    const input = ctx.createMediaStreamSource(stream);
    const track = stream.getAudioTracks()[0];
    samples = await new Promise<Float32Array>((resolve, reject) => {
      const failed = () => reject(new VoiceError("Recording interrupted. Please try again."));
      recorder.onprocessorerror = failed;
      track.onended = failed;
      recorder.port.onmessage = e => resolve(e.data);
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      // The worklet stops itself after 30 s of audio. If the microphone started late, the
      // clock gets there first: end the recording as a cut-off draft rather than losing it.
      timer = window.setTimeout(() => {
        cut = true;
        recorder.port.postMessage("finish");
        timer = window.setTimeout(failed, 3000);
      }, 31000);
      input.connect(recorder);
      ready(() => recorder.port.postMessage("finish"));
    });
  } finally {
    signal.removeEventListener("abort", close);
    close();
  }
  signal.throwIfAborted();
  // The worklet fills exactly 30 seconds at cutoff. A release during resampling
  // cannot turn a full buffer into a manually finished recording.
  return { pcm: await convert(samples, rate), reachedLimit: cut || samples.length >= rate * 30 };
}
