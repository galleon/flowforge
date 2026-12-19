// A mono input, no output. Keep recording memory bounded even if the UI stalls.
class VoiceCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.pcm = new Float32Array(sampleRate * 30);
    this.offset = 0;
    this.port.onmessage = () => this.finish();
  }
  finish() {
    if (!this.pcm) return;
    const data = this.pcm.slice(0, this.offset);
    this.pcm = null;
    this.port.postMessage(data, [data.buffer]);
  }
  process(inputs) {
    if (!this.pcm) return false;
    const data = inputs[0]?.[0];
    if (data) {
      const n = Math.min(data.length, this.pcm.length - this.offset);
      this.pcm.set(data.subarray(0, n), this.offset);
      this.offset += n;
      if (this.offset === this.pcm.length) this.finish();
    }
    return true;
  }
}
registerProcessor("voice-capture", VoiceCapture);
