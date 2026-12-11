# Conversation lifecycle and API

## Room lifecycle

```mermaid
stateDiagram-v2
    [*] --> starting: reserve capacity and create LiveKit room
    starting --> active: agent pipeline passes readiness checks
    starting --> failed: initialization fails
    active --> active: apply configuration or reconnect media
    active --> failed: pipeline or rollback fails
    active --> closed: teardown requested or room expires
    failed --> closed: report failure and stop resources
    closed --> [*]: release registry and capacity
```

`POST /api/sessions` validates configuration, reserves capacity, and provisions a LiveKit room before returning participant connection data. The room's runtime initializes providers asynchronously. The `201` indicates that room allocation succeeded. The snapshot reaches `active` after the agent pipeline's readiness checks. In direct mode this includes STT. Group mode opens each STT stream independently when its microphone track becomes available. Browser and provider connections are visible through the participant and provider fields.

A direct room expires after its join deadline, disconnect grace, idle timeout, or maximum duration. In a group room, a member can leave without ending the room. Disconnection reserves the participant identity for the reconnect grace period. A never-connected reservation expires at the join deadline. The runtime also responds to explicit termination, process shutdown, and terminal provider errors. Cleanup stops pipeline resources, attempts LiveKit room deletion, and releases the registry and admission reservations.

## Direct turns and native speculation

```mermaid
sequenceDiagram
    participant S as Ink-2 or Flux
    participant A as Pipecat user context
    participant G as LLM service and native gate
    participant T as Cartesia Sonic
    S->>A: Eager transcript
    A->>G: Start inference with provisional context
    G-->>G: Hold response text
    alt Matching final transcript
        S->>A: Confirmed end of turn
        A->>G: Confirm original request
        G->>T: Release text and stream later chunks
    else Resume, mismatch, timeout, or stream loss
        A->>G: Withdraw speculation
        G-->>G: Invalidate queued and late output
    end
```

The direct track implicitly addresses the agent. Baseline waits for confirmed STT end of turn. Eager mode starts inference through Pipecat's eager strategy with exact transcript matching. Ink-2's fallback timeout measures time without new transcript text. Flux's fallback timeout measures silence. The speculation timeout starts from prediction and controls how long the provisional request can remain open. A final turn can start ordinary inference when its candidate was withdrawn.

Interim transcripts update the UI. A confirmed human message enters context once. On STT reconnect, the adapter advances the stream epoch, clears the partial transcript, and drains the old turn before accepting a new one. An unfinalized fragment is excluded from semantic history. The group path uses the same native gate with room-level confirmation fenced by the originating turn and generation. See [group speculation](group-conversations.md#addressing-floor-and-playback).

In either mode, the text released by the native gate goes to synthesis and to the browser as a generation-scoped assistant draft. The authenticated WebSocket coalesces rapid updates. A draft may advance ahead of audio. Speculative text held by the gate stays absent from the draft. When playback ends or is interrupted, the draft clears and the transcript shows the speech recorded for that response.

## Interruption, playback, and history

Optional Silero provides an acoustic speech start that can trigger early direct interruption. The recognizer retains authority for final turn completion. Without Silero, the STT start event drives direct interruption. A committed interruption cancels generation and the Sonic context, clears controllable LiveKit audio, and invalidates timers. Generation identity and Sonic context IDs fence late text and audio. Group interruptions follow the room's configured floor and barge-in policy.

In direct rooms the Pipecat assistant aggregator receives Sonic spoken-text events after the output transport. Group history keeps generated, synthesized, and estimated delivered text separately and renders delivered text in subsequent assistant messages. Both approaches estimate delivered speech. Remote jitter and device buffers can still produce an audible tail after the server stops.

A bounded process-wide cache holds approved acknowledgement clips keyed by synthesis settings. The pipeline prepares waveform data during startup or configuration activation. With acknowledgements disabled, the cache still prepares a short voice-probe clip on a cache miss. Failure to prepare a needed clip can fail pipeline activation. The response timer starts on a committed generation. Cached clips are paced in 20 ms frames along the shared output path. Substantive PCM stops further filler emission. Group playback also gates fillers on an available floor and can clear controllable queued filler when the floor changes. Acknowledgements are measured separately and excluded from semantic context.

## Configuration transitions

A client submits a full configuration and the current `expected_revision`. The runtime stages one desired revision at a time. Normal changes wait for pipeline idle, then rebuild the provider streams and restore retained context. Reset can rebuild during a turn and clears history on successful replacement. If activation fails, the runtime attempts to restore the previous configuration and reports the outcome. A group revision can be active on the shared agent while a connected human's STT stream is still pending. Check each stream's effective revision in the snapshot. See [Configuration](configuration.md).

## HTTP and WebSocket contracts

Protected HTTP routes use `Authorization: Bearer <capability>`. Connection responses carry room- and identity-scoped LiveKit join data and a separate application capability. A LiveKit JWT grants joining one room, microphone publication, and subscription. It has a two-minute TTL. The group host also receives the invite code.

| Route | Access and behavior |
| --- | --- |
| `GET /health`, `GET /ready` | Public. Liveness and presence of required default provider settings. |
| `GET /api/config/defaults`, `GET /api/config/capabilities` | Public. Editable defaults, provider options, allowlists, room limits, and schema. |
| `GET /api/config/voices` | Public. Cached active public Cartesia voices and deployment-configured voice options. Includes names, locales, available previews, and catalog status. |
| `GET /api/config/voices/{voice_id}/preview` | Public. Plays the provider's existing preview for an available public voice. Cartesia authentication stays on the server. |
| `POST /api/sessions` | Public within admission limits. Creates a direct or group room. |
| `POST /api/sessions/join` | Public with a valid group invite and display name. Issues a participant capability. |
| `GET /api/sessions/{session_id}` | Direct participant or group member. Returns the room snapshot. |
| `PATCH /api/sessions/{session_id}/config` | Direct participant or group host. Stages a versioned configuration. |
| `POST /api/sessions/{session_id}/reset` | Direct participant or group host. Stages a versioned reset. |
| `DELETE /api/sessions/{session_id}` | Direct participant or group host. Requests room termination. |
| `POST /api/sessions/{session_id}/reconnect` | Group member with a valid reservation. Refreshes the token for the same participant identity. |
| `POST /api/sessions/{session_id}/address` | Group member with connected recognition. Invites an agent response to the current or next utterance within the invitation window. |
| `DELETE /api/sessions/{session_id}/participant` | Group member. Releases that participant's reservation. |
| `WS /api/sessions/{session_id}/events` | Direct participant or group member. Authenticates via the first JSON message `{"capability":"…"}` within three seconds and sends versioned snapshots and a bounded event batch. |

An application session ID identifies a room. The capability determines access. Group invite lookup authorizes admission only. Control-plane requests carry configuration and telemetry. Microphone and agent media flow through LiveKit.
