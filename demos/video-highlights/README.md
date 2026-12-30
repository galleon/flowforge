# Video Highlights demo

This demo is the first slice of a Flowforge workflow for turning a long video into a short summary:

```text
video artifact ──┬─ video-probe ───────────────┐
                 ├─ video-transcribe (next)     ├─ highlight-ranker (next)
                 ├─ video-scenes (next)         └─ highlight-selector
                 └─ video-signals (next)                 │
                                                  approval (workflow node)
                                                          │
                                                  video-render (next)
```

## Included services

- `video-probe`: reads a video artifact with `ffprobe`, validates the media stream, and returns metadata.
- `highlight-selector`: accepts typed timestamped candidates and selects non-overlapping segments under a duration budget.

Both services implement the Flowforge v1 service contract and are exposed at:

- `http://localhost:8121/probe`
- `http://localhost:8121/selector`

## Run locally

From the repository root:

```bash
cp demos/video-highlights/.env.example demos/video-highlights/.env
# Set SERVICE_TOKEN in demos/video-highlights/.env
docker compose --env-file demos/video-highlights/.env \
  -f demos/video-highlights/docker-compose.yml up -d --build
curl http://localhost:8121/health
```

Register each service in Flowforge under **Services → Register service** using its URL. The service
uses Flowforge artifacts for video input and never embeds video bytes in workflow JSON.

## Intended next steps

1. Add async `video-transcribe` using a configurable Whisper/faster-whisper backend.
2. Add async scene and audio/visual signal services.
3. Add a ranker that emits explainable score contributions.
4. Add an approval node and an async FFmpeg renderer for 9:16 MP4, subtitles, and a source manifest.
5. Add a setup script, sample fixture, and end-to-end evaluation.

The implementation is deliberately split into services so expensive steps can run in parallel and be
retried independently.
