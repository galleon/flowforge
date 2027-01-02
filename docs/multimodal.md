# Speaking assistants

See [Phase 2 voice input](#phase-2-voice-input) for microphone setup. Phase 1 adds spoken output to typed chat. Text remains the default for workflows without a published chat experience. For those older assistants, open **Chat options** (•••) to choose audio, avatar or voice when available.

Published workflows use the configured mode automatically. The speaker icon in the header mutes
future replies and interrupts current playback. Unmuting applies to the next reply. While speaking,
the animated bars double as **Stop speaking**. Stopping reveals the full transcript and leaves
future replies audible. It cancels the browser request. An upstream computation may still finish.

## Workflow chat experience

For an assistant with a string `message` parameter and a `reply` output, deselect any node in
the workflow editor. Open **Chat experience** and enable **Publish chat settings**. Choose
the permitted modes, starting mode, captions, voice, speed and framing.
Use **Preview avatar** to check framing. Avatar runs in the browser and does not request microphone access. Selecting Voice enables
push-to-talk and sends on release. Other modes offer editable dictation only if you enable
the microphone. A cutoff always becomes a draft.

Save and publish. In **Instances → Chat assistant**, review the effective version, choose
the named services, and use **Test services** before turning on chat. This checks provider
health without sending conversation content. Use **Open in Chat** for an end-to-end preview.
The instance may start in another mode allowed by that version. A stale override is
ignored when it is outside the published choices. Launching the visitor page and embedded
widget uses the same policy. Reload open tabs after a deployment change. Enable **Allow mode switching** to show the permitted modes under **Chat options** (•••).
New editor profiles leave this off. A single permitted mode never shows a menu.

For example, the following optional top-level workflow graph field starts the local
avatar without a microphone. Both presets use the same character. Portrait frames the
head and relaxed includes the upper body.

```json
{
  "chat_experience": {
    "modes": ["Text", "Audio", "Avatar"],
    "default_mode": "Avatar",
    "allow_switch": false,
    "captions": "synchronized",
    "voice": "af_heart",
    "speed": 1,
    "avatar_preset": "portrait",
    "microphone": false,
    "vad": true
  }
}
```

The published profile determines capabilities. Deployment-specific service names and
the optional starting override live in `chat_settings.tts_binding`, `stt_binding` and
`default_mode`. Unset names use `FLOWFORGE_TTS_URL` and `FLOWFORGE_STT_URL`.
Operators may declare additional compatible base URLs in the API environment, for example

```dotenv
FLOWFORGE_TTS_BINDINGS={"support":"http://kokoro:8880"}
FLOWFORGE_STT_BINDINGS={"support":"http://whisper:8000"}
```

Use only trusted services. Use letters, digits, underscores and hyphens for names.
No addresses are sent to the browser. The instance owner or an admin can POST settings
to `/api/instances/{id}/chat-services?probe=true` to list names and check availability.
A missing binding fails closed for that media capability. Edit the instance to select
another service. Text continues working. Pinning a previous version restores its policy.
Without a profile, existing instance settings, Text startup and batch speech remain intact.

### Progressive playback

With a published profile, the browser requests `?progressive=true` on either speech POST
below. The request starts only after the assistant reply is settled. The API synthesizes
one phrase at a time and sends newline-delimited JSON (`application/x-ndjson`). Each
record carries zero-based `index`, exact `text`, a base64 MP3 in `audio`, and boolean
`last`. A failure after headers sends a generic error record. Preserve response streaming
at the reverse proxy. The API sets `X-Accel-Buffering: no` for nginx. A whole reply
uses one quota entry and one synthesis slot. The combined audio limit remains 8 MiB.

The browser decodes one phrase ahead. In synchronized mode the visible reply grows with
each phrase's playback. The avatar uses the same audio clock. Interruption and playback errors restore
the complete transcript. Choose **Immediately** for full text on arrival. The API and history always retain
the full reply. Caption timing is by phrase, not word or phoneme.

To inspect the latest playback in browser developer tools, run

```js
performance.getEntriesByType("measure")
  .filter(entry => entry.name.startsWith("flowforge.speech."))
  .map(entry => [entry.name, Math.round(entry.duration)])
```

Times are milliseconds from the player's start request to fetch, decode, first observed
playback, caption callback and avatar update. They exclude workflow execution and do not
measure speaker hardware latency. No text, audio or identifiers are logged.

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
Without a workflow profile, an omitted or null multimodal section leaves speech off. No database migration is needed.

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

The default batch response is private, no-store audio/mpeg. An inaccessible conversation, disabled
assistant or ineligible message returns 404 after authentication. Oversize replies
return 413. Quota or concurrency exhaustion returns 429. Provider failures return 503.
The router allows 20 requests per conversation per ten minutes and four concurrent
syntheses per API process. Enforce aggregate limits at ingress
for multiple replicas. Text is capped at 3,000 characters, MP3 at 8 MiB, HTTP inactivity
at 45 seconds and inference at 60 seconds. Progressive replies share that inference
budget across phrases. Each send has a separate 30-second limit so time spent waiting
for the player to read audio does not consume the synthesis budget.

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
History restored already complete stays silent.
Player aborts outstanding fetches and checks cancellation after decoding. In Avatar mode, HeadAudio classifies decoded speech samples
slightly ahead of playback. The renderer blends adjacent predictions for 14 mouth
shapes using the audio output clock. This is an estimate of speech sounds. It cannot
guarantee word-level alignment. If the classifier model fails to load, the avatar
uses basic amplitude-driven movement. Stop clears all speech targets. Replace loadAvatar
in frontend/src/components/avatar.ts to provide another driver. The bundled GLB includes
the Oculus speech shapes and TalkingHead rig. No custom asset registration or remote rendering is provided.

## Troubleshooting

- Unexpected mode — check the published workflow and instance override, then reload.
- Silent playback — check the speaker icon, browser sound permissions,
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
approval, real synthesis, WebGL, playback, stop, mute and transcript preservation.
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

## Phase 2 voice input

An assistant can accept microphone input independently of spoken replies. Existing assistants
keep their previous behavior. There is no database migration. The browser requests microphone
access only when the user presses the round **Push to talk** microphone button beside Send or in the Voice panel. Use HTTPS or localhost. The microphone
and speakers belong to the client device. No audio hardware is required on the server.

### Operator setup

```sh
docker compose --profile voice up -d --build api ui whisper kokoro
docker compose exec api python -c "import asyncio; from app.speech import recognizer; print(asyncio.run(recognizer().healthy()))"
```

The optional voice profile includes the existing Kokoro service. The speech profile still
starts only Kokoro. For dictation without speech output, start only api, ui and whisper.
The first build downloads the pinned multilingual small checkpoint. Mirror or transfer
the built image for disconnected networks. Runtime loads the local model in CPU INT8 mode
with four threads. No GPU runtime is needed. The service has no published host port.
Like Kokoro it assumes a trusted private network. Keep it inaccessible to public clients.
For a compatible private service set FLOWFORGE_STT_URL to its base URL and recreate the API.

On the assistant's instance, select **Chat assistant → Voice and spoken replies**,
enable **Offer microphone input** and save. **Filter silence with Silero VAD** is on by
default. Enable audio output for Voice mode and optionally enable the avatar. Reload
existing tabs. This applies to signed-in users and to visitors if the assistant is public.
Opening an assistant to visitors remains a separate action. To roll back, uncheck microphone
input and stop whisper. Audio output and typed chat can remain enabled.

### User controls

- **Text, Audio and Avatar** use dictation. Tap once, allow microphone access, speak and tap
  **Finish recording**, or hold the button and release when done. A short tap (under 350 ms)
  keeps the microphone request open while you answer the permission prompt. Releasing
  a longer hold before the microphone is ready cancels the request and says so; hold the
  button again to talk. Keyboard users can activate
  the button twice. Check the detected language and edit the draft before sending it.
  Clear the current draft or attachments before recording another message.
- **Voice** uses push-to-talk without requiring the keyboard. Finishing a recording sends
  the recognized text immediately as a normal chat message. Configure dictation for review
  before sending, especially for amounts, identifiers and business requests. **Show text**
  reveals the transcript and composer. At the 30-second cutoff a recording becomes a draft.
- Pressing the microphone stops current playback or its pending browser request. It never
  cancels a business workflow. While a reply or approval is pending the microphone is disabled.
  Decisions still require the existing authorized approval UI.
- **Cancel**, switching modes, leaving the page or hiding the widget discards pending input.
  A request already delivered to the inference service may finish there. No continuous
  listening, wake words, automatic end-of-turn detection or streaming audio are involved.

### API, privacy and limits

The existing chat_settings.multimodal object accepts two additional booleans. For example:

```json
{"enabled":true,"avatar":true,"microphone":true,"vad":true,"voice":"af_heart","speed":1}
```

Here enabled controls output. Microphone defaults to false. Both routes require a conversation
and an enabled microphone. A first recording may create a conversation; until a message is sent
in it, it stays out of the user's list of conversations. The transcription
route only returns a preview. The normal messages endpoint submits the text.

| POST with Content-Type audio/pcm | Authorization |
|---|---|
| /api/conversations/{conversation_id}/transcriptions | Conversation owner's bearer token |
| /api/chat/{key}/conversations/{conversation_id}/transcriptions | Public key and matching X-Chat-Token |

Send raw 16 kHz, mono, signed little-endian 16-bit samples, without a WAV header.
The browser captures native samples with AudioWorklet and resamples with OfflineAudioContext.
The fixed format allows the API to enforce 0.25–30 seconds (8,000–960,000 bytes) without
decoding untrusted media. Results are private, no-store JSON such as
`{"text":"Bonjour","language":"fr"}`. Automatic language detection can be unreliable
for short clips. The current Kokoro voices remain US English. Recognition does not translate.

The API limits upload time to 15 seconds, provider time to 50 seconds and attempts to 20 per
conversation per ten minutes. One signed-in user, or one visitor address, may upload two
recordings at a time; each API process buffers at most 32 recordings in total (uploads, queued
clips and active transcriptions) as a memory guard. Each upload reserves a quota entry
immediately. Only a busy response releases it without charging the attempt: timed-out and
abandoned uploads count, so they cannot be repeated for free.
Only complete recordings compete for the two recognizer slots, waiting up to 10 seconds. The reference recognizer runs one inference at a time, even if the
request times out, and queues a second request for up to 10 seconds before answering busy. HTTP 404 covers disabled or inaccessible input,
408 upload timeout, 413 too large, 415 incorrect format, 422 empty, malformed or silent
audio, 429 API quota or capacity limits (including a busy recognizer), and 503 provider failure.
Check microphone site permissions, device selection, HTTPS and the embedding page's
Permissions-Policy for microphone errors. The supplied widget delegates microphone access
to its frame origin. An embedding site's stricter policy can block that delegation.

Raw recordings are transient. The bundled nginx streams these requests without disk
buffering. Disable body capture and request buffering on external proxies. No recording
enters artifacts, Temporal, the conversation database or browser storage. Only text sent
as a message follows existing chat retention and audit policies. A custom provider must
enforce its own privacy and retention policy.

### Provider and testing

Implement SpeechToTextProvider in backend/app/speech.py and replace recognizer() to
change providers. The bundled adapter uses GET /health and POST /transcribe?vad=true
or false with the same PCM body. [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper)
1.2.1 (MIT) runs with CTranslate2 and the
[pinned small model](https://huggingface.co/Systran/faster-whisper-small/tree/536b0662742c02347bc0e980a01041f333bce120)
marked MIT. Its bundled [Silero VAD](https://github.com/snakers4/silero-vad) uses ONNX
Runtime to filter the finished clip. Review model provenance and distribution rights for
your deployment. Inference dependencies stay in services/whisper.

To extend the optional browser test above, provide a local mono WAV file around five seconds
long with a short English phrase containing the word “return” in the first three seconds.
Use synthetic audio without customer information. Chromium uses it as a simulated microphone.

```sh
export TEST_WHISPER_URL=http://$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$(docker compose --profile voice ps -q whisper)"):8000
export TEST_VOICE_WAV=/absolute/path/to/return.wav
pytest -q tests/test_chat_experience.py tests/test_voice.py tests/test_speaking_demo.py
```

Set TEST_CHAT_UI and TEST_KOKORO_URL as described above. This tests browser recording,
real local recognition, editing before submission, an approval pause, interrupting a
spoken response, cancel, mute and direct Voice submission without writing to Odoo.

### Microphone language

In the workflow editor, enable the microphone under **Chat experience** and choose **Spoken language**.
Publish the workflow to apply the choice. Automatic detection remains the default. For short utterances
or frequent language mix-ups, choose English or French. This sets `chat_experience.input_language`
to `en` or `fr` and passes a language hint to Whisper. Omitting the field or using `auto` keeps the
original request format. Update the Whisper service alongside the API for explicit languages.
This setting does not change the assistant's reply language or voice.

### Starting a reply

Avatar mode loads the renderer while preparing the first audio phrase. If the
renderer is still starting after decoding, the player shows “Loading avatar”
and waits up to five seconds. Failure or timeout allows audio and captions to
continue. Muting or leaving the conversation cancels the wait. In Voice mode
the approval message remains visible even when the transcript is collapsed.
