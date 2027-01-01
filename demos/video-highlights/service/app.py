"""Video Highlights demo services for Flowforge.

This first slice provides two typed services:

* ``video-probe`` reads a video artifact and returns validated media metadata.
* ``highlight-selector`` selects non-overlapping highlight candidates under a duration budget.

The heavier transcription, scene analysis, and FFmpeg rendering services can be added without
changing the workflow contract: they exchange artifacts and typed JSON outputs.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from flowforge_sdk import Artifact, Context, Service, ServiceError
from transcription import svc as transcription_svc
from ranker import svc as ranker_svc

TOKEN = os.getenv("SERVICE_TOKEN") or None
TAGS = ["video", "highlights", "demo"]


class VideoProbeIn(BaseModel):
    video: Artifact = Field(description="Source video artifact")


class VideoProbeOut(BaseModel):
    filename: str
    duration_s: float = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: float = Field(gt=0)
    video_codec: str
    audio_codec: str | None = None
    has_audio: bool


probe_svc = Service(
    name="video-probe",
    version="1.0.0",
    mode="sync",
    inputs=VideoProbeIn,
    outputs=VideoProbeOut,
    title="Probe video metadata",
    tags=TAGS,
    token=TOKEN,
    description="Reads a video artifact with ffprobe and returns validated media metadata.",
)


def _fps(value: str | None) -> float:
    if not value or value in {"0/0", "N/A"}:
        return 0.0
    try:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    except (ValueError, ZeroDivisionError):
        return 0.0


@probe_svc.handler
def probe_video(inputs: VideoProbeIn, config: dict, ctx: Context) -> VideoProbeOut:
    suffix = Path(inputs.video.filename or "video.mp4").suffix or ".mp4"
    try:
        data = ctx.read_artifact(inputs.video)
        with tempfile.TemporaryDirectory(prefix="flowforge-video-probe-") as directory:
            source = Path(directory) / f"source{suffix}"
            source.write_bytes(data)
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries",
                    "format=duration:stream=index,codec_type,codec_name,width,height,avg_frame_rate",
                    "-of", "json", str(source),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
    except FileNotFoundError as exc:
        raise ServiceError("ffprobe is not installed in the service image", code="missing_dependency") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceError("ffprobe timed out", code="probe_timeout", retryable=True) from exc

    if result.returncode != 0:
        raise ServiceError(result.stderr.strip()[:500] or "ffprobe could not read the video", code="invalid_video")
    try:
        payload: dict[str, Any] = json.loads(result.stdout)
        streams = payload.get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video")
    except (ValueError, StopIteration, TypeError) as exc:
        raise ServiceError("video stream metadata is incomplete", code="invalid_video") from exc

    duration = float(payload.get("format", {}).get("duration") or 0)
    fps = _fps(video.get("avg_frame_rate"))
    if duration <= 0 or fps <= 0 or not video.get("width") or not video.get("height"):
        raise ServiceError("video metadata is incomplete", code="invalid_video")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return VideoProbeOut(
        filename=inputs.video.filename or "video",
        duration_s=duration,
        width=int(video["width"]),
        height=int(video["height"]),
        fps=fps,
        video_codec=video.get("codec_name", "unknown"),
        audio_codec=audio.get("codec_name") if audio else None,
        has_audio=audio is not None,
    )


class Candidate(BaseModel):
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    score: float = Field(ge=0, le=1)
    reason: str = ""

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


class SelectIn(BaseModel):
    candidates: list[Candidate]
    target_duration_s: float = Field(default=45, gt=0)
    min_segment_duration_s: float = Field(default=3, gt=0)
    max_segment_duration_s: float = Field(default=20, gt=0)
    source_duration_s: float | None = Field(default=None, gt=0)


class SelectedSegment(Candidate):
    source_index: int = Field(ge=0)


class SelectOut(BaseModel):
    segments: list[SelectedSegment]
    total_duration_s: float = Field(ge=0)
    rejected: list[dict[str, Any]]
    explanation: str


selector_svc = Service(
    name="highlight-selector",
    version="1.0.0",
    mode="sync",
    inputs=SelectIn,
    outputs=SelectOut,
    title="Select video highlights",
    tags=TAGS,
    token=TOKEN,
    description="Selects high-scoring, non-overlapping segments under a target duration.",
)


@selector_svc.handler
def select_highlights(inputs: SelectIn, config: dict, ctx: Context) -> SelectOut:
    ranked = sorted(enumerate(inputs.candidates), key=lambda item: (-item[1].score, item[1].start_s))
    selected: list[SelectedSegment] = []
    rejected: list[dict[str, Any]] = []
    total = 0.0

    for index, candidate in ranked:
        duration = min(candidate.duration_s, inputs.max_segment_duration_s)
        reason: str | None = None
        if candidate.end_s <= candidate.start_s:
            reason = "end must be after start"
        elif duration < inputs.min_segment_duration_s:
            reason = "below minimum duration"
        elif inputs.source_duration_s is not None and candidate.end_s > inputs.source_duration_s:
            reason = "outside source duration"
        elif total + duration > inputs.target_duration_s:
            reason = "target duration reached"
        elif any(candidate.start_s < item.end_s and candidate.end_s > item.start_s for item in selected):
            reason = "overlaps a higher-scoring segment"

        if reason:
            rejected.append({"source_index": index, "reason": reason})
            continue
        selected.append(SelectedSegment(
            start_s=candidate.start_s,
            end_s=min(candidate.start_s + duration, candidate.end_s),
            score=candidate.score,
            reason=candidate.reason,
            source_index=index,
        ))
        total += duration

    selected.sort(key=lambda item: item.start_s)
    return SelectOut(
        segments=selected,
        total_duration_s=round(total, 3),
        rejected=rejected,
        explanation=f"Selected {len(selected)} segment(s) from {len(inputs.candidates)} candidate(s).",
    )


SERVICES = {"probe": probe_svc, "selector": selector_svc, "transcribe": transcription_svc, "rank": ranker_svc}
app = FastAPI(title="Flowforge Video Highlights demo")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "services": {path: service.name for path, service in SERVICES.items()}}


for path, service in SERVICES.items():
    app.mount(f"/{path}", service.app)
