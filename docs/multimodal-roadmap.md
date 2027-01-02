# Multimodal roadmap

## Decisions and boundaries

Keep one conversation and one run per submitted message. The SDK already accepts history,
and app/chat.py settles only successful, nonempty reply outputs. Treat that database record
as the release boundary. Reading run outputs, agent streams or approval details in a media
adapter would create a second disclosure policy. Audio is ephemeral and explicitly requested.
Durable exports belong in the existing artifact store.

Use the instance JSON introduced with chat (migration 0017). Validate on InstanceUpdate
and project public options through AssistantOut. Reuse instance edit permissions.
The current model registry resolves chat and embedding models for services. A single
operator-controlled TTS endpoint avoids changing every registry consumer and giving
instance authors network access. Revisit when deployments need multiple models, secrets
or per-model costing. Avoid a new registry, session database, socket service and SDK changes.
The widget embeds PublicChat, so extend ChatView once.

### System architecture
```mermaid
flowchart LR
  Browser --> ChatAPI --> PostgreSQL
  ChatAPI --> Temporal --> Workflow
  Workflow -->|settled reply| PostgreSQL
  ChatAPI -->|bounded text| Kokoro
  Kokoro -->|audio via API| Browser
  Browser -->|local| TalkingHead
```

## Delivery gates

1. **Speaking assistant**. First add typed options, an async batch provider, bounded
   authenticated and visitor message reads and an isolated CPU profile. Test denial,
   provider errors and legacy behavior. Then add opt-in playback, local rig animation,
   cancellation and deduplication to the shared view. Exercise the website instance,
   including a gated write. Require real audio, visible lip motion, working stop/replay,
   text fallback and green CI before sign-off. Roll back by disabling speech on instances
   and stopping the optional service.
2. **Voice input** (implemented on the Phase 2 branch). Start with permission-based push-to-talk, bounded
   uploads and Faster-Whisper behind a batch transcription adapter. Preview editable
   text and language before normal send. Discard audio immediately. Test denial, size,
   duration, concurrent turns and device release. Use Silero to filter completed clips.
   Extend model kinds and encrypted credential resolution with capability probes
   before supporting multiple inference endpoints.
3. **Streaming** (completed-reply phrase playback implemented on the chat-experience branch). Define an explicitly released speech event contract.
   Preserve completed-only delivery for approval-sensitive outputs. Measure first audio,
   dropped chunks and interruption latency against batch. Introduce short-lived media
   credentials and quotas before binary transport. Adopt Pipecat only if measured
   buffering and cancellation complexity justifies an adapter. Test reconnect and reorder.
4. **Remote rendering** (blocked on 3). Compare LiveTalking, MuseTalk and SoulX-FlashHead
   on licensed assets and verified GPU targets. Require consent records, WebRTC expiry,
   session isolation, resource limits and automatic local fallback. Keep inference in
   optional images. Ship a test adapter if licensing blocks redistribution.
5. **Durable services and operations** (blocked on 4). Wrap shared providers using SDK
   typed artifact inputs and outputs, cancellation and retention. Add usage reporting,
   fleet quotas, kiosk inactivity reset, embed accessibility and coworker citation tests.
   Gate release on tenant isolation, load, cost and recovery tests.

Before integrating each future candidate verify current APIs, maintenance, dependencies,
code, weights, voices and dataset rights separately. Benchmark CPU, ARM64 and GPU images
on target hardware before publishing support claims.

### Conversation lifecycle
```mermaid
stateDiagram-v2
  Idle --> Pending: normal send
  Pending --> Waiting: approval
  Waiting --> Pending: workflow resumes
  Pending --> Done: settled reply
  Pending --> Failed: no reply
  Done --> Speaking: opt in
  Speaking --> Done: end or stop
  Done --> Pending: next message
```

### Provider boundaries
```mermaid
flowchart LR
  Route --> TextToSpeechProvider --> Kokoro
  Player --> AvatarDriver --> TalkingHead
  Capture --> SpeechToTextProvider --> FasterWhisper
  Session -. future .-> RealtimeTransportProvider
```

### Streaming pipeline (future)
```mermaid
flowchart LR
  ReleasedText --> PhraseBuffer --> TTS --> BinaryTransport
  BinaryTransport --> TurnAndSequenceCheck --> AudioClock --> Renderer
  SSE -->|semantic events| TurnAndSequenceCheck
```

### Interruption
```mermaid
flowchart LR
  Stop --> AbortFetch --> InvalidatePlayback --> Silence --> ResetMouth
  NewInput --> PendingCheck -->|idle| NormalSend
  PendingCheck -->|busy| Wait
```

### Human approval
```mermaid
sequenceDiagram
  Workflow->>Chat: pending
  Workflow->>Approver: existing gated action
  Chat->>Viewer: waiting status only
  Approver->>Workflow: authorized decision
  Workflow->>Chat: settle final reply
  Viewer->>Chat: request audio by message ID
```

## Phase 1 implementation report

Merged and exercised on Linux ARM64. The approved demo return was verified in Odoo.
See [operations and API](multimodal.md) and the [demo](../demos/customer-service/README.md#spoken-customer-service-demo).

| Area | Changes |
|---|---|
| API | backend/app/config.py, schemas.py, routers/instances.py and routers/chat.py validate and persist opt-in options, check access and serve completed replies. speech.py contains the Kokoro adapter and health probe. |
| UI | frontend/src/api.ts, ChatAssistant, ChatView, Chat and PublicChat expose settings and modes. SpeechPanel, speech.ts, avatar.ts and talkinghead.d.ts manage rendering and playback. widget.js silences hidden chat. |
| Dependencies | frontend/package.json and lockfile pin TalkingHead 1.8.2 and resolve Three.js 0.186.1. frontend/public contains the CC0 MPFB rig and license notices. docker-compose.yml adds optional Kokoro-FastAPI 0.10.0 by digest. No new Python runtime dependency. |
| Demo | demos/customer-service/flowforge/setup_flowforge.py accepts --speaking and preserves existing multimodal settings on normal reconfiguration. The demo README covers order lookup and a gated return. |
| Tests | backend/tests/test_chat.py, test_speech.py, test_speaking_demo.py and frontend/src/components/speech.test.ts cover the gate, both access paths, provider limits, reconnects, cancellation and cleanup. |

Validation on 2026-12-18

- The full backend rerun passed 155 tests and skipped the two optional integrations.
  The separate provider-enabled run passed 10 including both integrations. These
  counts overlap. The SDK suite passed 7 tests.
- Frontend passed 18 tests and the production build including TypeScript checks.
  Vite reported large chunks and a React compiler directive warning. The renderer is
  a separate lazy chunk. No dedicated lint command is configured in CI.
- Default and speech Compose configurations validated. Started the pinned profile
  independently and exercised health and MP3 synthesis with model downloads disabled.
  Chromium rendered the local rig and played real audio. Verified waiting, automatic
  delivery, stop, replay, deduplication and returning to text.
- The smoke test substitutes the language model and Odoo operation, and simulates SSE
  reconnects with actual conversation snapshots. Live Odoo writes, mobile hardware,
  cross-origin embedding, commercial voice clearance and other CPU/GPU targets remain
  unverified. The first release used waveform-driven jaw motion and US English voices.
  No microphone, phoneme alignment, remote avatar or streaming synthesis is included.

### Live acceptance on the Spark

Deployed the API, UI and speech profile alongside the existing model services. Enabled
audio and the avatar for the existing website instance without rotating its public key.
The live order lookup matched Odoo's delivery date and item count. A second conversation
requested one unused gripper return and reached the human approval gate without speech.

| Observation | Single local run |
|---|---:|
| Order lookup from pending to settled | 5.4 s |
| Avatar selection to loaded rig in headless Chromium | 3.6 s |
| Replay click to Web Audio start | 4.7 s |
| Playback of the order response | 10.4 s |
| Request submission to visible approval wait | 7.1 s |
| Kokoro container after playback | 1.6 GiB |
| Host memory available after playback | 24 GiB |

These are single observations on Linux ARM64 with the existing models loaded.
They do not measure peak usage, listener perception, network latency from another
machine or concurrent capacity. A separate 390 px Chromium viewport test blocked
the GLB and simulated a speech 503. The transcript remained visible and the text
composer stayed enabled.

### Phase 1 lip sync revision

MacBook feedback identified weak articulation. The original implementation only
smoothed jaw opening from volume. The revised player uses HeadAudio 1.1.0 to
estimate speech shapes in the decoded reply. It tracks speaker time, resets on
Stop and skips missed frames when a hidden tab resumes. The browser downloads
the classifier only in Avatar mode. No new server process or microphone access.

## Phase 2 implementation report

The input adapter uses a bounded recording per turn. The microphone is independent of
Kokoro and off by default. Push-to-talk interrupts the browser player immediately.
Voice mode submits the transcript after explicit finish and speaks the completed reply.
Text, Audio and Avatar modes create editable drafts. The user can restore the transcript
and keyboard at any time. The 30-second cutoff always produces a draft.

```mermaid
sequenceDiagram
  participant Browser
  participant API
  participant Whisper
  participant Workflow
  Browser->>Browser: Stop playback, request mic and capture one clip
  Browser->>API: Send bounded mono PCM with conversation credentials
  API->>API: Check access, input settings, limits and capacity
  API->>Whisper: Transcribe with optional silence filtering
  Whisper-->>API: Text and detected language
  API-->>Browser: Private preview
  opt User sends or explicitly finishes in Voice mode
    Browser->>API: Existing message request
    API->>Workflow: Normal text turn and approval policy
    Workflow-->>Browser: Existing conversation updates via API
  end
```

| Area | Implementation |
|---|---|
| Capture | voice-capture.js, voice.ts and VoiceInput.tsx use Web Audio, explicit mic permission, keyboard or pointer controls and track cleanup. No additional frontend dependency. |
| Integration | ChatView, SpeechPanel, Chat and PublicChat reuse the existing first-conversation promise, visitor token, pending state and normal send handler. The instance form controls input and VAD. |
| API | Backend speech adapter and chat routes accept raw mono samples. Fixed rate, channel count and sample width make size and duration validation independent of container metadata. nginx forwards clips without request buffering. |
| Deployment | Optional voice profile, pinned multilingual small checkpoint, Faster-Whisper CPU image, bundled Silero filter. No inference packages in the API or worker. |
| Demo | Customer-service setup supports --voice. The opt-in browser test extends the existing approval scenario with a synthetic microphone. |

### Validation and limitations

- Tested Linux ARM64 CPU inference on the Spark with a synthetic spoken English clip.
  VAD on and off produced the same expected text and language. Silent PCM was rejected
  as a message. The model runs offline once the image is built.
- Tested the public browser path with real Chromium audio capture from a WAV fixture,
  real recognition, synthesis and Temporal, a scripted model and a harmless gated tool.
  Verified permission denial and fallback separately in a narrow browser viewport.
- Individual recordings are limited to 30 seconds. Only the active push-to-talk gesture
  interrupts audio. Silero filters completed clips. Continuous listening, partial speech,
  wake words and incremental synthesis remain outside this phase.
- Physical MacBook microphone quality, Safari, multilingual accuracy, real Odoo writes
  through voice and multi-user throughput still need field evaluation. See
  [voice operations and test commands](multimodal.md#phase-2-voice-input).

Validation on 2026-12-19 covered 161 passing backend tests with two optional tests
skipped, 27 frontend tests and seven SDK tests. A separate 11-test run included
both optional integrations with real providers. The runs overlap. Type checking,
production UI build, API/UI/recognizer image builds, nginx configuration and all
three Compose configurations passed. No dedicated lint command is defined in CI.

## Issue 36 · workflow presentation and progressive replies

The [chat experience](multimodal.md#workflow-chat-experience) is optional graph metadata.
A published version carries the presentation policy. Named service bindings resolve on the
instance, outside the execution DAG. The default services are still Kokoro, Faster-Whisper
and the browser-rendered TalkingHead. No new runtime or database migration is required.

This first streaming increment uses the existing authenticated POST and independently
decodable MP3 phrases. It adds neither a media session token nor a bidirectional transport.
Only completed assistant replies can enter synthesis. An interrupted or malformed response
reveals the stored text. The next phrase decodes during playback. Revisit continuous PCM
if measured inter-phrase gaps or time to first audio justify another transport.

### Spark timing sample

The test used the two-sentence approval response in `backend/tests/test_speaking_demo.py`,
the default Heart voice at normal speed and the local CPU Kokoro service. After a warm-up
pair, five pairs alternated which path ran first. Median wall times from the Python caller
were 3.30 s to receive the batch MP3 and 1.90 s to receive the first progressive record.
The last progressive record arrived at a median 3.73 s. Splitting improved startup by
about 42% while increasing total synthesis time. These measurements exclude the agent,
reverse proxy, browser and audio output. They are a small sample, not a p95 result.

The proposed 1.5 s first-audio target remains open. Before changing the renderer, measure
cold and warm latency on a MacBook through Caddy, inter-phrase gaps, lip timing and Stop
latency. Keep the existing renderer for this increment. LTX, FlashHead and Godot remain
separate experiments.
