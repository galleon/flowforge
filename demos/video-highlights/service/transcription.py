"""Video Highlights transcription service using an OpenRouter video model.

The service deliberately keeps the backend contract independent from a particular provider. The
first implementation sends the artifact as a base64 video input to OpenRouter's Responses API and
asks for timestamped transcript segments. A later local Whisper/Parakeet adapter can return the
same schema.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import Artifact, Context, Service, ServiceError

TOKEN = os.getenv("SERVICE_TOKEN") or None
OPENROUTER_URL = "https://openrouter.ai/api/v1/responses"


class TranscribeIn(BaseModel):
    video: Artifact = Field(description="Source video artifact")
    language: str | None = Field(None, description="ISO language hint, e.g. fr or en")
    prompt: str | None = Field(None, description="Optional domain vocabulary or transcription guidance")


class Word(BaseModel):
    word: str
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)


class TranscriptSegment(BaseModel):
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    text: str
    words: list[Word] = Field(default_factory=list)
    confidence: float | None = Field(None, ge=0, le=1)


class TranscribeOut(BaseModel):
    language: str | None
    segments: list[TranscriptSegment]
    text: str
    backend: str
    model: str
    timestamp_note: str


class Config(BaseModel):
    model: str = Field(
        default="google/gemini-3.1-flash-lite",
        description="OpenRouter video-capable model ID",
    )
    api_key: SecretStr | None = Field(None, description="OpenRouter API key; defaults to OPENROUTER_API_KEY")
    timeout_s: int = Field(default=600, ge=10, le=3600)


svc = Service(
    name="video-transcribe",
    version="1.0.0",
    mode="async",
    inputs=TranscribeIn,
    outputs=TranscribeOut,
    config=Config,
    title="Transcribe video with OpenRouter",
    tags=["video", "transcription", "openrouter", "highlights"],
    token=TOKEN,
    description="Transcribes a video artifact through an OpenRouter video-capable model.",
)


OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["language", "segments", "text"],
    "properties": {
        "language": {"type": ["string", "null"]},
        "text": {"type": "string"},
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["start_s", "end_s", "text", "words", "confidence"],
                "properties": {
                    "start_s": {"type": "number"},
                    "end_s": {"type": "number"},
                    "text": {"type": "string"},
                    "confidence": {"type": ["number", "null"]},
                    "words": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["word", "start_s", "end_s"],
                        "properties": {"word": {"type": "string"}, "start_s": {"type": "number"}, "end_s": {"type": "number"}},
                    }},
                },
            },
        },
    },
}


def _response_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    pieces: list[str] = []
    for item in payload.get("output", []):
        for content in item.get("content", []):
            if content.get("type") in {"output_text", "text"} and isinstance(content.get("text"), str):
                pieces.append(content["text"])
    return "".join(pieces)


def _parse_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ServiceError(f"OpenRouter returned invalid JSON: {cleaned[:240]}", "invalid_output", retryable=True) from exc
    if not isinstance(value, dict):
        raise ServiceError("OpenRouter returned a non-object transcript", "invalid_output", retryable=True)
    return value


@svc.handler
async def transcribe(inputs: TranscribeIn, config: Config, ctx: Context) -> TranscribeOut:
    key = config.api_key.get_secret_value() if config.api_key else os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise ServiceError("set the OpenRouter API key in node config or OPENROUTER_API_KEY", "no_api_key")

    ctx.progress(0.05, "downloading video artifact")
    video = await ctx.aread_artifact(inputs.video)
    if not video:
        raise ServiceError("video artifact is empty", "invalid_video")
    media_type = (inputs.video.content_type or "video/mp4").split(";", 1)[0]
    if media_type not in {"video/mp4", "video/mpeg", "video/quicktime", "video/webm"}:
        raise ServiceError(f"unsupported video content type: {media_type}", "unsupported_file")

    language_hint = f"The spoken language is probably {inputs.language}." if inputs.language else "Detect the spoken language."
    guidance = inputs.prompt or ""
    prompt = f"""Transcribe this video for an automated highlight editor. {language_hint}
Return only JSON matching the requested schema. Preserve the wording; do not summarize or rewrite.
Create complete, non-overlapping speech segments with numeric seconds from the beginning of the video.
Use an empty words array if word-level timestamps are unavailable. Include confidence only when meaningful.
Additional vocabulary guidance: {guidance}"""
    body = {
        "model": config.model,
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_video", "video_url": {"url": f"data:{media_type};base64,{base64.b64encode(video).decode()}"}},
        ]}],
        "text": {"format": {"type": "json_schema", "name": "video_transcript", "strict": True, "schema": OUTPUT_SCHEMA}},
    }
    ctx.progress(0.2, f"transcribing with {config.model}")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "HTTP-Referer": "https://github.com/galleon/flowforge"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout_s, connect=20)) as client:
            response = await client.post(OPENROUTER_URL, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise ServiceError(f"cannot reach OpenRouter: {exc}", "unreachable", retryable=True) from exc
    if response.status_code in {401, 403}:
        raise ServiceError("OpenRouter rejected the API key", "auth_failed")
    if response.status_code == 429:
        raise ServiceError("OpenRouter rate limit reached", "rate_limited", retryable=True)
    if response.status_code >= 500:
        raise ServiceError(f"OpenRouter server error: {response.text[:300]}", "provider_error", retryable=True)
    if response.status_code >= 400:
        raise ServiceError(f"OpenRouter request failed ({response.status_code}): {response.text[:300]}", "provider_request")

    payload = response.json()
    usage = payload.get("usage", {})
    ctx.usage(config.model, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
    data = _parse_json(_response_text(payload))
    try:
        result = TranscribeOut(
            language=data.get("language"),
            segments=data.get("segments", []),
            text=data.get("text", ""),
            backend="openrouter",
            model=config.model,
            timestamp_note="Timestamps are model-produced estimates; validate against audio before publication.",
        )
    except Exception as exc:
        raise ServiceError(f"transcript schema validation failed: {exc}", "invalid_output", retryable=True) from exc
    ctx.progress(1.0, f"transcribed {len(result.segments)} segments")
    return result


app = svc.app
