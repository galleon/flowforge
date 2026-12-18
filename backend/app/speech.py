"""Ephemeral speech for settled replies. Only operators select the inference endpoint."""
import asyncio
from typing import Protocol

import httpx

from .config import get_settings
from .schemas import SpeechSettings

MAX_BYTES = 8 * 1024 * 1024
slots = asyncio.Semaphore(4)


class TextToSpeechProvider(Protocol):
    async def healthy(self) -> bool: ...
    async def synthesize(self, text: str, options: SpeechSettings) -> bytes: ...


class Kokoro:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    async def healthy(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                return (await client.get(f"{self.base_url}/health")).is_success
        except httpx.HTTPError:
            return False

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
