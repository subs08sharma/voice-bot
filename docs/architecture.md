# Architecture

```mermaid
flowchart LR
    Browser <-->|WebRTC audio| LK[LiveKit Cloud]
    LK <-->|WebRTC audio| Transport[Pipecat LiveKit transport]
    Transport --> STT[Cartesia Ink-2 or Deepgram Flux] --> User[User context and native turn policy]
    User --> Router[OpenRouter with native speculation gate]
    Router --> Cartesia --> Output[Coordinated output]
    Output --> Transport
    Output --> Assistant[Assistant context after output]
    Browser <-->|HTTP and telemetry WebSocket| API[FastAPI]
    API --> Registry[Session manager and local allocator]
    Registry --> Runtime[One async runtime per room]
    Runtime --> Transport
```

The FastAPI lifespan owns room admission, teardown and the LiveKit API client. Each room reserves a slot from its STT provider and from the shared Sonic budget. Provider switches reserve both STT routes until confirmation or rollback. Session capabilities authorize HTTP and telemetry and remain independent of the LiveKit join grants. Each room runtime owns its task, configuration revision, connection and expiry states, event ring and transcript. The runtime serializes config, reset, expiry and rollback. Pipecat frame tasks handle audio and provider I/O directly. The bounded registry, event ring, admission window, history, PCM cache and explicit media output buffer cap application memory growth.

Only the expected human identity enters STT. LiveKit gives the pipeline mono 16 kHz input; Cartesia and output operate at mono 24 kHz. Pipecat and LiveKit handle resampling. The browser and agent independently join the room. FastAPI serves static assets and the SPA fallback outside API and health paths.

`config.py` defines typed server settings and provider-specific session settings. `domain.py` carries room, participant, generation and strategy types. `sessions.py` exposes the media and pipeline boundaries for injecting fakes. `stt.py` wraps the two native turn-aware recognizers with shared stream fencing. `pipeline.py` assembles the pipeline and owns LLM and output integration. `telemetry.py` is independent of provider SDKs.

## Shared rooms

Group rooms extend the same runtime and deployment. Each admitted human has an isolated LiveKit microphone reader and Pipecat perception worker. A room coordinator owns normalized turn events and shared, speaker-attributed history, then authorizes the single LLM and TTS pipeline. The direct path retains its native Pipecat context aggregation and eager-turn strategy. See [Group conversations](group-conversations.md).
