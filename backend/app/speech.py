"""Ephemeral transcription and speech for settled replies. Only operators select the inference endpoint."""
import asyncio
from typing import Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from .config import get_settings
from .schemas import SpeechSettings

MAX_BYTES = 8 * 1024 * 1024
slots = asyncio.Semaphore(4)


def stored_settings(data) -> SpeechSettings | None:
    """An instance's stored speech settings, read leniently: unknown keys are ignored, and invalid
    values (from another version, say) turn speech off rather than break the chat."""
    if not isinstance(data, dict):
        return None
    try:
        return SpeechSettings.model_validate({k: v for k, v in data.items() if k in SpeechSettings.model_fields})
    except ValidationError:
        return SpeechSettings()


class TextToSpeechProvider(Protocol):
    async def healthy(self) -> bool: ...
    async def synthesize(self, text: str, options: SpeechSettings) -> bytes: ...


class _SpeechEndpoint:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    async def healthy(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                return (await client.get(f"{self.base_url}/health")).is_success
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError):
            return False


class Kokoro(_SpeechEndpoint):
    async def synthesize(self, text: str, options: SpeechSettings) -> bytes:
        payload = {"model": "kokoro", "voice": options.voice, "speed": options.speed,
                   "input": text, "response_format": "mp3", "stream": False}
        async with httpx.AsyncClient(timeout=45) as client:
            async with client.stream("POST", f"{self.base_url}/v1/audio/speech", json=payload) as res:
                res.raise_for_status()
                if res.headers.get("content-type", "").split(";")[0] != "audio/mpeg":
                    raise ValueError("unexpected speech format")
                audio = bytearray()
                async for chunk in res.aiter_bytes():
                    if len(audio) + len(chunk) > MAX_BYTES:
                        raise ValueError("oversized audio")
                    audio.extend(chunk)
                if not audio:
                    raise ValueError("empty audio")
                return bytes(audio)


def provider() -> TextToSpeechProvider:
    return Kokoro(get_settings().tts_url)


# Signed little-endian 16-bit mono at 16 kHz. Fixed rate makes duration enforceable
# before decoding and avoids accepting arbitrary media containers.
PCM_SECOND = 32000
upload_slots = asyncio.Semaphore(32)  # memory guard: at most ~30 MB of buffered recordings per process
UPLOAD_TIMEOUT = 15.0  # seconds to receive a whole recording
capture_slots = asyncio.Semaphore(2)
CAPTURE_WAIT = 10.0  # seconds a complete recording may queue for a slot before "busy"


class Transcript(BaseModel):
    text: str = Field(max_length=4000)
    language: str | None = Field(None, pattern=r"^[a-z]{2,3}$")


class SpeechToTextProvider(Protocol):
    async def healthy(self) -> bool: ...
    async def transcribe(self, audio: bytes, *, vad: bool) -> Transcript: ...


class FasterWhisper(_SpeechEndpoint):
    async def transcribe(self, audio: bytes, *, vad: bool) -> Transcript:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post(f"{self.base_url}/transcribe", params={"vad": vad},
                                         content=audio, headers={"Content-Type": "audio/pcm"})
            response.raise_for_status()
            return Transcript.model_validate(response.json())


def recognizer() -> SpeechToTextProvider:
    return FasterWhisper(get_settings().stt_url)
