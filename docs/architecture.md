# Architecture

Voice Lab runs as a modular monolith. A single FastAPI process manages admission and owns isolated, in-memory rooms. A direct room contains one human and one agent. A group room supports up to four humans by default, each with an independent microphone track, and one shared agent. Pipecat handles streaming and native speculation. LiveKit Cloud carries audio between browsers and the agent.

## Media and control planes

```mermaid
flowchart LR
    Browser[React browser] <-->|WebRTC| LiveKit[LiveKit Cloud]
    Browser <-->|HTTP and telemetry WebSocket| API[FastAPI]
    subgraph App[Single application process]
        API --> Sessions[SessionManager and local allocator]
        Sessions --> Room[One runtime per room]
        Room --> Input[Direct transport or group track readers]
        Input --> Recognition[STT and optional VAD]
        Recognition --> Policy[Native direct turns or group coordinator]
        Policy --> LLM[Streaming LLM and Pipecat gate]
        LLM --> TTS[Streaming synthesis]
        TTS --> Output[Coordinated agent output]
        Room --> Events[Bounded event log]
        Events --> API
    end
    LiveKit --> Input
    Output --> LiveKit
```

The audio path runs over WebRTC. FastAPI serves the compiled React app, issues LiveKit join tokens, validates settings, and streams diagnostic snapshots. In a group, LiveKit distributes human-to-human audio over its own media plane. The browser publishes its microphone and plays subscribed tracks from the other humans and the agent.

## Stack and boundaries

| Layer | Implementation |
| --- | --- |
| Browser | React, TypeScript, Vite, and `livekit-client` 2.26.3 |
| Application | Python 3.12, FastAPI, asyncio, and one Uvicorn worker |
| Media | LiveKit Cloud, Python RTC SDK 1.3.0, LiveKit API SDK 1.2.3 |
| Voice orchestration | Pipecat 1.18.0, including native turn strategies and the LLM speculation gate |
| Recognition | Cartesia Ink-2 Turns by default, with Deepgram Flux available when configured |
| Acoustic analysis | Optional local Silero VAD |
| Generation | OpenRouter by default with `openai/gpt-oss-20b`. Direct Groq is selectable at deployment. |
| Synthesis | Streaming Cartesia Sonic, 3.6 by default |
| Packaging | Locked uv and npm dependencies, multi-stage Docker image, optional Caddy HTTPS proxy |

The model, gateway, and inference host are separate choices. GPT-OSS 20B is the model, OpenRouter is the default gateway, and Groq is one selectable host. Direct Groq is a separate backend configuration. See [OpenRouter routing](configuration.md#openrouter-routing).

| Owner | Responsibility |
| --- | --- |
| FastAPI lifespan and `SessionManager` | Open the LiveKit API client, reserve capacity, allocate rooms, issue capabilities and join grants, and clean up |
| Room runtime | Own configuration revisions, readiness, timeouts, runtime task, transcript, and event retention |
| Transport and recognition adapters | Connect to LiveKit and the STT provider, normalize audio and turn events, and fence superseded streams |
| Direct turn path or group coordinator | Decide when to commit a turn, request a response, confirm speculation, or interrupt output |
| Generation and output | Stream answer text and Sonic PCM, filter stale output, serialize cached acknowledgements and speech, and publish the agent track |
| Telemetry and frontend | Correlate events and display diagnostics without making audio processing wait on the browser |

## Direct and group audio paths

A direct room uses the Pipecat LiveKit transport to deliver the expected human's PCM to one STT service. Pipecat's context aggregators and turn strategies manage the dialogue. An eager prediction can start a provisional LLM request. The native gate releases text to synthesis on confirmation.

A group runtime reads each participating microphone through its own LiveKit RTC `AudioStream` and STT worker. The track adapter binds each stream to a participant and publication, then fences superseded streams on reconnect or replacement. The group coordinator consumes normalized events, keeps speaker-attributed history, and authorizes one LLM and TTS pipeline. See [Group conversations](group-conversations.md).

Both paths deliver mono 16 kHz PCM to recognition and use mono 24 kHz PCM for synthesis and agent output. Confirmed text streams from the gate to TTS, and the agent publishes PCM as synthesis produces it. Each admitted human reserves one STT slot. Each room reserves one Sonic slot. Mutable dialogue state stays local to its room, while the process shares provider credentials and a bounded acknowledgement cache.

## Repository map

| Code | Responsibility |
| --- | --- |
| [`main.py`](../backend/src/voice_platform/main.py), [`config.py`](../backend/src/voice_platform/config.py) | FastAPI routes, lifecycle, server settings, and validated room configuration |
| [`sessions.py`](../backend/src/voice_platform/sessions.py), [`domain.py`](../backend/src/voice_platform/domain.py) | Admission, authorization, LiveKit provisioning, runtime state, and room identities |
| [`stt.py`](../backend/src/voice_platform/stt.py), [`pipeline.py`](../backend/src/voice_platform/pipeline.py) | Recognition adapters, direct Pipecat pipeline, shared LLM/TTS instrumentation and output |
| [`perception.py`](../backend/src/voice_platform/perception.py), [`group.py`](../backend/src/voice_platform/group.py), [`group_pipeline.py`](../backend/src/voice_platform/group_pipeline.py) | Group track routing, room policy, native gate controls, and agent playback |
| [`telemetry.py`](../backend/src/voice_platform/telemetry.py), [`frontend/src/`](../frontend/src/) | Versioned events, metric aggregation, media controls, and diagnostic views |
| [`benchmark.py`](../backend/src/voice_platform/benchmark.py), [`group_benchmark.py`](../backend/src/voice_platform/group_benchmark.py), [fixtures](../benchmarks/fixtures/) | Direct and group replay, sample annotations, and reporting |

A process restart clears local room state and accounting. See [Deployment](deployment.md) for container topology and release checks, and [Extensibility](extensibility.md) for future room dispatch and multi-agent ownership.
