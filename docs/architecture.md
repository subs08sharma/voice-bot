# Architecture

```mermaid
flowchart LR
    Browser <-->|WebRTC audio| LK[LiveKit Cloud]
    LK <-->|WebRTC audio| Transport[Pipecat LiveKit transport]
    Transport --> Flux --> User[User context and Flux turn policy]
    User --> Router[OpenRouter with native speculation gate]
    Router --> Cartesia --> Output[Coordinated output]
    Output --> Transport
    Output --> Assistant[Assistant context after output]
    Browser <-->|HTTP and telemetry WebSocket| API[FastAPI]
    API --> Registry[Session manager and local allocator]
    Registry --> Runtime[One async runtime per room]
    Runtime --> Transport
```

The FastAPI lifespan owns room admission, teardown and the LiveKit API client. Session capabilities authorize HTTP and telemetry and remain independent of the LiveKit join grants. Each room runtime owns its task, configuration revision, connection and expiry states, event ring and transcript. The runtime serializes config, reset, expiry and rollback. Pipecat frame tasks handle audio and provider I/O directly. The bounded registry, event ring, admission window, history, PCM cache and explicit media output buffer cap application memory growth.

Only the expected human identity enters STT. LiveKit gives the pipeline mono 16 kHz input; Cartesia and output operate at mono 24 kHz. Pipecat and LiveKit handle resampling. The browser and agent independently join the room. FastAPI serves static assets and the SPA fallback outside API and health paths.

`config.py` defines typed server settings and mutable session settings. `domain.py` carries room, participant, generation and strategy types. `sessions.py` exposes the media and pipeline boundaries for injecting fakes. `pipeline.py` owns Pipecat-specific adapters and frame hooks. `telemetry.py` is independent of provider SDKs.
