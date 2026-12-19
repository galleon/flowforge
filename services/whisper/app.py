"""Private batch recognizer. Mono 16 kHz signed little-endian PCM stays in memory."""
import asyncio

import numpy as np
import onnxruntime
from fastapi import FastAPI, HTTPException, Request
from faster_whisper import WhisperModel

onnxruntime.disable_telemetry_events()
app = FastAPI()
model = WhisperModel("/model", device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True)
slot = asyncio.Lock()


@app.get("/health")
async def health():
    return {"status": "ok"}


def recognize(pcm: bytearray, vad: bool):
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if np.max(np.abs(samples)) < 0.001:
        return {"text": "", "language": None}
    segments, info = model.transcribe(samples, vad_filter=vad, beam_size=3, condition_on_previous_text=False)
    text = "".join(s.text for s in segments).strip()
    return {"text": text, "language": info.language if text else None}


@app.post("/transcribe")
async def transcribe(request: Request, vad: bool = True):
    if slot.locked():
        raise HTTPException(429, "busy")
    async with slot, asyncio.timeout(60):
        pcm = bytearray()
        async for chunk in request.stream():
            if len(pcm) + len(chunk) > 960000:
                raise HTTPException(413)
            pcm.extend(chunk)
        if len(pcm) < 8000 or len(pcm) % 2:
            raise HTTPException(422)
        return await asyncio.to_thread(recognize, pcm, vad)
