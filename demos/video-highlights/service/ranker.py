"""OpenRouter-backed candidate highlight ranking service.

The service evaluates short candidate clips, not an entire source video. It returns explainable
scores while leaving duration, overlap, and final ordering to the deterministic selector.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

import httpx
from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import Artifact, Context, Service, ServiceError

TOKEN = os.getenv("SERVICE_TOKEN") or None
OPENROUTER_URL = "https://openrouter.ai/api/v1/responses"


class CandidateClip(BaseModel):
    source_index: int = Field(ge=0)
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    transcript: str = ""
    video: Artifact


class RankIn(BaseModel):
    candidates: list[CandidateClip] = Field(min_length=1, max_length=20)
    editorial_goal: str = "Select memorable, self-contained moments for a short video summary."
    language: str | None = None


class Score(BaseModel):
    source_index: int = Field(ge=0)
    narrative_value: float = Field(ge=0, le=1)
    visual_interest: float = Field(ge=0, le=1)
    emotional_intensity: float = Field(ge=0, le=1)
    completeness: float = Field(ge=0, le=1)
    redundancy: float = Field(ge=0, le=1)
    score: float = Field(ge=0, le=1)
    reason: str = Field(min_length=1, max_length=500)


class RankOut(BaseModel):
    scores: list[Score]
    backend: str
    model: str
    warning: str


class Config(BaseModel):
    model: str = "google/gemini-3.1-flash-lite"
    api_key: SecretStr | None = Field(None, description="OpenRouter API key; defaults to OPENROUTER_API_KEY")
    timeout_s: int = Field(default=600, ge=10, le=3600)


svc = Service(
    name="highlight-ranker",
    version="1.0.0",
    mode="async",
    inputs=RankIn,
    outputs=RankOut,
    config=Config,
    title="Rank video highlight candidates",
    tags=["video", "highlights", "openrouter"],
    token=TOKEN,
    description="Scores short candidate clips with an OpenRouter video-capable model.",
)

OUTPUT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["scores"],
    "properties": {"scores": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["source_index", "narrative_value", "visual_interest", "emotional_intensity", "completeness", "redundancy", "score", "reason"],
        "properties": {
            "source_index": {"type": "integer"}, "narrative_value": {"type": "number"},
            "visual_interest": {"type": "number"}, "emotional_intensity": {"type": "number"},
            "completeness": {"type": "number"}, "redundancy": {"type": "number"},
            "score": {"type": "number"}, "reason": {"type": "string"},
        },
    }}}
}


def _text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    return "".join(
        c.get("text", "")
        for item in payload.get("output", [])
        for c in item.get("content", [])
        if c.get("type") in {"output_text", "text"}
    )


def _json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ServiceError("ranker returned invalid JSON", "invalid_output", retryable=True) from exc
    if not isinstance(value, dict):
        raise ServiceError("ranker returned a non-object", "invalid_output", retryable=True)
    return value


@svc.handler
async def rank(inputs: RankIn, config: Config, ctx: Context) -> RankOut:
    key = config.api_key.get_secret_value() if config.api_key else os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise ServiceError("set the OpenRouter API key in node config or OPENROUTER_API_KEY", "no_api_key")

    content: list[dict[str, Any]] = [{"type": "input_text", "text": (
        f"{inputs.editorial_goal}\nLanguage: {inputs.language or 'detect it'}\n"
        "Score every candidate independently. Return only JSON. Do not select, reorder, trim, or merge clips. "
        "A complete thought and useful visual action matter more than loudness or fast cuts.\n\n" +
        "\n".join(f"Candidate {c.source_index} [{c.start_s:.3f}-{c.end_s:.3f}s], transcript: {c.transcript}" for c in inputs.candidates)
    )}]
    for number, candidate in enumerate(inputs.candidates, 1):
        ctx.progress(0.05 + number / (len(inputs.candidates) * 2), f"loading candidate {number}/{len(inputs.candidates)}")
        data = await ctx.aread_artifact(candidate.video)
        media_type = (candidate.video.content_type or "video/mp4").split(";", 1)[0]
        if not media_type.startswith("video/"):
            raise ServiceError(f"candidate {candidate.source_index} is not a video artifact", "unsupported_file")
        content.append({"type": "input_text", "text": f"Candidate video source_index={candidate.source_index}"})
        content.append({"type": "input_video", "video_url": f"data:{media_type};base64,{base64.b64encode(data).decode()}"})

    body = {"model": config.model, "input": [{"role": "user", "content": content}],
            "text": {"format": {"type": "json_schema", "name": "highlight_scores", "strict": True, "schema": OUTPUT_SCHEMA}}}
    ctx.progress(0.6, f"ranking with {config.model}")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout_s, connect=20)) as client:
            response = await client.post(OPENROUTER_URL, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json=body)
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
    data = _json(_text(payload))
    try:
        scores = [Score.model_validate(item) for item in data.get("scores", [])]
        expected = {c.source_index for c in inputs.candidates}
        received = {s.source_index for s in scores}
        if received != expected:
            raise ValueError(f"expected candidate indexes {sorted(expected)}, received {sorted(received)}")
    except (ValueError, TypeError) as exc:
        raise ServiceError(f"ranker output validation failed: {exc}", "invalid_output", retryable=True) from exc
    ctx.progress(1.0, f"ranked {len(scores)} candidates")
    return RankOut(scores=scores, backend="openrouter", model=config.model,
                   warning="Scores are model judgments; final selection remains deterministic and requires review.")


app = svc.app
