import { Processor } from "@met4citizen/headaudio/modules/processor.mjs";
import { Training } from "@met4citizen/headaudio/modules/training.mjs";
import url from "@met4citizen/headaudio/dist/model-en-mixed.bin?url";

// Index order in HeadAudio's mixed English model. Class 14 is silence.
export const shapes = ["aa", "E", "I", "O", "U", "PP", "SS", "TH", "DD", "FF", "kk", "nn", "RR", "CH"];
export const loadModel = () => new Training().loadModel(url);

export interface Cue { time: number; index: number }

// Blend neighboring 16 ms predictions so a single noisy frame cannot snap the lips.
export function blend(cues: Cue[], time: number) {
  const weights = new Float32Array(shapes.length);
  let total = 0;
  for (const cue of cues) {
    const weight = Math.max(0, 1 - Math.abs(cue.time - time) / 0.055);
    total += weight;
    if (cue.index >= 0 && cue.index < shapes.length) weights[cue.index] += weight;
  }
  for (let i = 0; i < weights.length; i++) weights[i] *= 0.9 / Math.max(3, total);
  return weights;
}

// Batch TTS already gives us the samples. Run HeadAudio slightly ahead of the
// speaker clock, without an additional worklet, server or artificial audio delay.
export function track(buffer: AudioBuffer, model: { model: unknown[] }) {
  const samples = buffer.getChannelData(0);
  const cues: Cue[] = [];
  let cursor = 0;
  let offset = 0;
  const create = () => {
    const processor = new Processor({ sampleRate: buffer.sampleRate }, {
      port: { postMessage({ event, t, viseme }) {
        if (event === "viseme" && viseme !== undefined) cues.push({ time: offset + t, index: viseme });
      } },
    });
    processor.classifier.import(model);
    return processor;
  };
  let processor = create();
  return (time: number) => {
    const end = Math.min(samples.length, Math.ceil((time + 0.1) * buffer.sampleRate));
    // Animation frames pause in background tabs. Skip missed speech on resume.
    if (end - cursor > buffer.sampleRate * 0.5) {
      cursor = Math.max(0, end - Math.floor(buffer.sampleRate * 0.25));
      offset = cursor / buffer.sampleRate;
      cues.length = 0;
      processor = create();
    }
    if (end <= cursor) return blend(cues, time);
    processor.process(samples.subarray(cursor, end));
    cursor = end;
    while (cues.length && cues[0].time < time - 0.06) cues.shift();
    return blend(cues, time);
  };
}
