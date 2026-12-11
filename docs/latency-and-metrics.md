# Latency and observability

The engineering target is first substantive audio within 500 ms where feasible. Every latency result needs a named start, a named endpoint, and a sample count. A cached acknowledgement has its own timing series.

## Critical path

```mermaid
flowchart LR
    A[Acoustic speech end estimate] --> B[Final STT end of turn]
    P[Eager prediction] -.-> L[Provisional LLM request]
    B --> G[Gate release or ordinary inference]
    L --> G
    G --> F[First text submitted to TTS]
    F --> T[First TTS PCM]
    T --> O[First agent audio published]
    O --> R[Decoded receiver onset]
```

Recognition, model inference, text aggregation, and synthesis can overlap. An eager event can precede the last actual speech sample. Adding all provider durations double-counts overlapping work. The server and browser clocks have different origins, so compute durations within a clock domain or use the replay harness's explicit alignment method.

| Boundary | Implementation |
| --- | --- |
| Semantic EOT estimate | `speech.end_estimated` to `stt.end`. Flux maps the final recognized word to the server STT input clock. Group Silero can supply a VAD stop observation during an open turn. |
| Server response | Estimated end at STT input to first substantive PCM accepted for LiveKit output. It includes provider network time and the intervening server path. |
| Confirmed to publish | Final provider EOT receipt to the same publication point. It includes any remaining floor and generation wait. |
| Browser onset estimate | Last detected voiced microphone level sample to sustained decoded agent level onset, sampled on one Web Audio `AudioContext` clock. The UI shows the most recent estimate in direct mode with fillers disabled. |
| Harness response | Annotated speech end to the first attributable substantive PCM onset in the LiveKit receiver or the pipeline-only replay output. |

Ink-2 provides cumulative turn transcripts without word timing. Direct server metrics that require an acoustic end estimate show N/A in Ink-2 sessions. Optional group Silero uses its stop observation as an estimate, including the detector's stop window and frame processing delay. The browser monitor samples levels every 20 ms and applies local speech and remote onset thresholds. It has limited visibility into overlap, background noise, and media rendering. Its estimates are displayed independently of server turn IDs. Publication records the server output boundary. Physical speaker playout, including Bluetooth and device buffering, is outside these measurements.

## Provider and group metrics

| Metric | Start and endpoint |
| --- | --- |
| Eager lead | Speculative `llm.started` to the same turn's final `stt.end` |
| LLM TTFB | Request start to the native first-byte callback |
| First speakable text | Request start to first nonblank filtered answer text |
| LLM duration | Request start to completion of that attempt |
| Text aggregation | First post-gate answer text at TTS to first synthesis submission |
| Cartesia TTFA | First synthesis submission to first matching PCM at the Cartesia adapter |
| Cartesia real-time factor | Synthesis elapsed time divided by generated PCM duration |
| Acknowledgement | Estimated speech end to first cached acknowledgement PCM published |
| Server output stop | Interruption speech-start detection to the associated output-stop event |
| Group floor wait | Accepted final-turn intent to `floor.granted`, recorded for each eligible intent, including coalesced ones |
| Classifier latency | Elapsed time for a group decision using the optional addressee classifier |
| WebRTC statistics | Nominated-pair RTT and inbound jitter where exposed. Packet loss uses interval count deltas, and jitter-buffer delay uses the delay delta divided by the emitted-count delta. |

Eager lead measures how much earlier the LLM request started. In a simplified run with otherwise identical inference, the startup time hidden at confirmation is at most the smaller of that lead and the first-answer latency. Use matched eager and baseline trials to estimate savings. An earlier request can also advance later tokens and reduce text aggregation wait.

The setup route probe is recorded separately from conversational requests. Speculative hit rate divides commits by attempts. The dashboard's additional-request count uses cancelled predictions as a proxy for extra work. A provider may bill an attempt even if it is withdrawn. Completion-token rate uses the interval from native first byte to LLM completion. Token usage may be unavailable for cancelled streams.

## Events, waterfall, and distributions

Every server event carries a schema version, session ID, sequence number, monotonic timestamp in milliseconds, configuration revision, and participant, turn, and generation IDs where applicable. Group stream epochs appear in relevant STT payloads. Sequence numbers represent server observation order and help associate speculative and final events with the same turn. They are independent of cross-device acoustic order.

The event log retains 512 events, and each telemetry snapshot carries up to 128 recent events. Metrics retain up to 100 turn rows and up to 20 generations per turn. The direct timeline overlays STT, individual LLM attempts, TTS startup, EOT, and publication. The group waterfall adds one lane per human with separate floor, inference, and playback events. Group snapshots also expose overlap, stream reconnect counts, missed eligible turns, and intentional silence.

Server percentiles use completed retained rows with finite, ordered endpoints. P50, P95, P99, sample count, and strict percentage below 500 ms are reported per boundary. Missing values show N/A. Replay includes explicit errors, missed responses, wrong or premature responses, and attribution gaps alongside valid first-audio samples. See [Benchmarking](benchmarking.md) for experiment controls and report fields.
