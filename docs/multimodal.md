# Speaking assistants

Phase 1 adds spoken output to typed chat. Text remains the default. The user can choose
**Audio** for automatic playback of new completed replies or **Avatar** for the same
audio with a browser-rendered face. Changing modes preserves history. The latest
completed turn can be replayed manually. Stop affects local playback and the browser
request only. An upstream batch computation may finish after Stop.

## Deployment and administration

From a configured FlowForge checkout, build the changed API and UI and start speech.

```sh
docker compose --profile speech up -d --build api ui kokoro
docker compose exec api python -c "import asyncio; from app.speech import provider; print(asyncio.run(provider().healthy()))"
```

Wait for startup and a True result. Kokoro runs on the Compose network with no published
port. The profile uses a pinned CPU image, bundled weights and offline startup.
The default stack has no dependency on this service. The manifest includes amd64 and
arm64. The CPU profile was exercised on Linux arm64. GPU acceleration and other
architectures are unverified. For an existing private compatible server, set
FLOWFORGE_TTS_URL to its base URL without /v1 and recreate the API. Only the operator
controls this setting. Use TLS across trust boundaries and restrict ingress to trusted
callers. Phase 1 assumes a trusted private service without API keys.

Open **Instances → instance → Chat assistant** as its owner with edit access or an admin.
Enable chat, check **Offer audio for completed replies**, select a voice and speed,
optionally check **Offer 3D avatar**, then save. Reload existing chat tabs.
This also enables the option on an already-public page and its widget. Enabling speech
alone never publishes an assistant. To roll back, clear the audio option and run
`docker compose --profile speech stop kokoro`.

Try the [customer service demonstration](../demos/customer-service/README.md#spoken-customer-service-demo).
See the [roadmap and diagrams](multimodal-roadmap.md) for phase boundaries.

## API and extension points

PUT /api/instances/{id} replaces chat_settings. Preserve existing fields when editing it.
An omitted or null multimodal section leaves speech off. No database migration is needed.

```json
{
  "chat_settings": {
    "title": "Northwind Robotics support",
    "multimodal": {"enabled": true, "avatar": true, "voice": "af_heart", "speed": 1.0}
  }
}
```

The allowlist is af_heart (default), af_bella and am_adam, all US English.
Speed ranges from 0.5 to 2. Unknown nested settings fail validation. Assistant responses
include these public options. There are no endpoint, credential or arbitrary asset fields.

| POST with empty body | Required access |
|---|---|
| /api/conversations/{conversation_id}/messages/{message_id}/speech | Bearer token of the conversation owner |
| /api/chat/{key}/conversations/{conversation_id}/messages/{message_id}/speech | Current public key and corresponding X-Chat-Token |

Success returns private, no-store audio/mpeg. An inaccessible conversation, disabled
assistant or ineligible message returns 404 after authentication. Oversize replies
return 413. Quota or concurrency exhaustion returns 429. Provider failures return 503.
The router allows 20 requests per conversation per ten minutes and four concurrent
syntheses per API process. Replay consumes quota. Enforce aggregate limits at ingress
for multiple replicas. Text is capped at 3,000 characters, MP3 at 8 MiB, HTTP inactivity
at 45 seconds and inference at 60 seconds. No truncation of business confirmations.

The server resolves only the stored content of a done assistant message in that conversation.
Existing workflow authors must keep reply safe for the viewer. Prompts, other outputs,
tool traces, errors and waiting details are never added to speech. No media goes through
Temporal, SSE, storage or a new conversation table. Existing chat retention still applies.
Synthesis sends the full reply, including any Markdown, to the configured endpoint.
Review logging and retention there before handling personal data. The profile disables
voice tags, SSML, optional WebSocket routes and the web player, and reduces provider
logging because the upstream defaults can print transcripts.

To replace inference, implement TextToSpeechProvider in backend/app/speech.py and change
provider(). Return bounded MP3 bytes, support cancellation, map upstream failures to
HTTPError, ValueError or TimeoutError, and supply a health probe. Kokoro uses GET /health
and nonstreaming POST /v1/audio/speech. Health is an operator probe and never blocks chat.
Update voice validation and the instance form together for a different voice catalog.

The shared SpeechPanel follows existing ChatView updates. It speaks only a previously
observed pending message settling successfully and deduplicates IDs across SSE snapshots.
History restored already complete stays silent. Replay explicitly requests synthesis.
Player aborts outstanding fetches and checks cancellation after decoding. In Avatar mode, HeadAudio classifies decoded speech samples
slightly ahead of playback. The renderer blends adjacent predictions for 14 mouth
shapes using the audio output clock. This is an estimate of speech sounds. It cannot
guarantee word-level alignment. If the classifier model fails to load, the avatar
uses basic amplitude-driven movement. Stop clears all speech targets. Replace loadAvatar
in frontend/src/components/avatar.ts to provide another driver. The bundled GLB includes
the Oculus speech shapes and TalkingHead rig. No custom asset registration or remote rendering is provided.

## Troubleshooting

- Missing selector — save on the correct instance and reload. Check the assistant response.
- Silent playback — try Replay after a user gesture, check browser sound permissions,
  probe the service and inspect the speech HTTP status. Slow CPU synthesis can time out.
- Missing face — allow WebGL and check /mpfb.glb. The first Avatar selection fetches
  about 35 MiB plus the lazy renderer chunk. Use Audio or Text on constrained devices.
- Waiting for approval — an authorized reviewer acts through FlowForge. The waiting
  notification remains visual. A typed confirmation has no approval authority.

## Validation

Run the repository CI commands from their respective directories. For the optional
integration test, serve the production build with `npm run preview -- --host 127.0.0.1`
in frontend. In a backend test environment with CI dependencies installed, run the
following from backend. Set TEST_KOKORO_URL to the private service address reachable
from the test host. The address below uses Linux Docker bridge networking.

```sh
python -m pip install playwright==1.66.0
python -m playwright install chromium
export TEST_CHAT_UI=http://127.0.0.1:4173
export TEST_KOKORO_URL=http://$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$(docker compose --profile speech ps -q kokoro)"):8880
pytest -q tests/test_speech.py tests/test_speaking_demo.py tests/test_chat.py
```

The browser smoke test uses the demo chat graph, a scripted model and a harmless gated
tool in a temporary database. It forwards requests to FastAPI and supplies repeated
snapshots in place of a permanently open SSE response. It exercises Temporal, waiting,
approval, real synthesis, WebGL, playback, stop, replay and transcript preservation.
Playwright is optional. Regular CI uses mocks and skips the external tests.

## License inventory

- [HeadAudio](https://github.com/met4citizen/HeadAudio) 1.1.0 uses MIT. Avatar mode
  loads the package's mixed English classifier locally. The upstream training notes
  describe four synthesized HeadTTS voices and Harvard sentences. No separate commercial
  rights assessment of the training sources has been performed.

- [TalkingHead](https://github.com/met4citizen/TalkingHead) 1.8.2 and Three.js 0.186.1
  use MIT. See [shipped notices](../frontend/public/avatar-licenses.txt).
- [MPFB avatar](https://github.com/met4citizen/TalkingHead/blob/main/avatars/mpfb.glb)
  is the CC0 example identified in the upstream README. Local SHA-256
  `63c645a2a863b9972e9a9c2ed576a1de4c390b8475508e1473e69c87a3ee299c`.
  Other upstream examples have separate restrictions.
- [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI) 0.10.0 and
  [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) weights are identified
  upstream as Apache-2.0. The optional image is pulled by digest. Upstream identifies
  adapted StyleTTS2 inference code as MIT. Voice-specific rights, dataset provenance
  and commercial clearance have not been independently established. Review before
  redistribution or commercial deployment. No voice cloning or user likeness upload.
