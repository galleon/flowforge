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
- `video-transcribe`: asynchronously sends a video artifact to a configurable OpenRouter video model and returns timestamped transcript segments. The first model default is `google/gemini-3.1-flash-lite`.
- `highlight-ranker`: asynchronously scores short candidate clips with explainable dimensions using the same OpenRouter adapter.
- `highlight-selector`: accepts typed timestamped candidates and selects non-overlapping segments under a duration budget.

Both services implement the Flowforge v1 service contract and are exposed at:

- `http://localhost:8121/probe`
- `http://localhost:8121/selector`
- `http://localhost:8121/transcribe`
- `http://localhost:8121/rank`

## Run locally

From the repository root:

```bash
cp demos/video-highlights/.env.example demos/video-highlights/.env
# Set SERVICE_TOKEN in demos/video-highlights/.env
# OPENROUTER_API_KEY is needed by video-transcribe (or provide it in node config)
docker compose --env-file demos/video-highlights/.env \
  -f demos/video-highlights/docker-compose.yml up -d --build
curl http://localhost:8121/health
```

Register each service in Flowforge under **Services → Register service** using its URL. The service
uses Flowforge artifacts for video input and never embeds video bytes in workflow JSON.

## Test video

The local test fixture is intentionally ignored because it is a 33 MB binary. It comes from NASA's
public science media page and is suitable for testing spoken narration plus visual context:

- [Learning About Astronaut Suits On-Board the International Space Station](https://science.nasa.gov/eclips/videos/learning-about-astronaut-suits-on-board-the-international-space-station/)
- Direct MP4: `https://assets.science.nasa.gov/content/dam/science/cds/eclips/assets/videos/our-world-learning-about-astronaut-suits-on-board-the-international-space-station/video.mp4`

Download it to `testdata/iss-astronaut-suits.mp4` before an integration run. Confirm NASA's current
usage terms before publishing generated clips; the fixture is for local testing only.
## Intended next steps

1. Add async scene and audio/visual signal services.
2. Add a ranker that emits explainable score contributions.
3. Add an approval node and an async FFmpeg renderer for 9:16 MP4, subtitles, and a source manifest.
4. Add a setup script, sample fixture, and end-to-end evaluation.

The implementation is deliberately split into services so expensive steps can run in parallel and be
retried independently.
