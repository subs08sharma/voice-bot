# Group conversations

Create a group in the existing playground, enter a display name, and share its invitation link. Each person opens the link or enters the code in an independent browser, grants microphone access, and publishes a LiveKit microphone track. The browsers subscribe to one another and to the agent over WebRTC. The application discloses shared AI transcription before joining and recommends headphones when callers share a physical space.

## Room and participant lifecycle

FastAPI reserves one agent slot and one transcription slot per admitted human. Group rooms use an opaque invite for admission and a separate bearer capability for each participant. LiveKit JWTs grant microphone publication and subscription in one room. Joining with an invite issues a unique participant identity and token. The room ID alone grants no access. Every admitted participant can read the transcript and room diagnostics and invite the agent to their next completed turn. The host capability also grants configuration, reset, and termination. Invites are reusable while the room has capacity. Leave revokes the application capability and removes that participant's media. Explicitly leaving as the host ends that host capability. The other members can continue the conversation.

One process owns the room registry. Admission checks and reservation updates execute without an intervening await. Room creation starts one agent runtime. Join, microphone replacement, and reconnect only affect the corresponding perception runtime. A lost connection reserves the participant identity for `RECONNECT_GRACE_SECONDS`. A browser can use its existing capability to refresh the LiveKit token during that window. A never-connected reservation expires at the join timeout. The room closes when the last reservation goes away, at the idle or duration limit, or on host termination.

## Perception and coordination

```mermaid
flowchart LR
    A[Human A microphone] --> PA[Per-track LiveKit reader and STT]
    B[Human B microphone] --> PB[Per-track LiveKit reader and STT]
    C[Human C microphone] --> PC[Per-track LiveKit reader and STT]
    PA --> G[Room coordinator]
    PB --> G
    PC --> G
    G --> L[Streaming LLM with Pipecat gate]
    L --> T[Streaming Cartesia Sonic]
    T --> O[Pipecat LiveKit output]
    O --> D[Shared agent audio]
```

The agent reuses the Pipecat LiveKit room and output transport. Pipecat 1.18.0 can emit participant-tagged audio. Its public audio callbacks lack the publication SID, so the group adapter reads supported microphone publications through the SDK's bounded `AudioStream` API. It keys track readers by participant and publication and awaits teardown before opening replacement provider streams. LiveKit resamples each reader independently to mono 16 kHz. Each reader has its own Pipecat STT worker and optional Silero analyzer. The shared Cartesia and Flux adapters normalize events at the provider boundary. A participant's native interruption and turn frames stay inside their perception worker. Background queue pressure can degrade and restart that participant's stream. Other participants continue.

The coordinator processes events in queue arrival order. Each event carries its room, participant, stream epoch, turn identity where applicable, monotonic timestamp, per-stream sequence, and configuration revision. Stream epochs advance on track replacement and confirmed STT reconnect. The coordinator rejects stale epochs, repeated sequence numbers, and turn events with missing or mismatched open turns. The 256-entry queue reserves 16 positions beyond the participant admission threshold for agent and classifier events. Affected streams invalidate their open state when participant events are dropped. Agent controls are ordered independently from provider I/O. Configuration and reset hand off ownership to a fresh pipeline after the current one stops.

The coordinator commits every final human utterance, including human-to-human speech. Entries capture display name, stable identity, turn, timing, and room event sequence. Overlap is visible as concurrent turns. The commit order describes coordinator observation and can differ from acoustic speech order. Partials and eager predictions live in stream state. Agent history keeps generated text, synthesized text, and estimated delivered speech separately. LLM history uses a bounded recent slice and only renders delivered assistant text. Roster names and transcripts travel as conversation data. Group-specific system instructions define speaker labels, references, and concise participation.

## Addressing, floor, and playback

| Policy | Eligible turns |
| --- | --- |
| Explicit | Vocative name or alias, or an authenticated **Address agent** action for the current or next completed utterance within 12 seconds |
| Contextual (default) | Explicit requests and clear follow-ups from the recently answered participant |
| Open | Explicit and contextual requests plus suitable questions to the room |

Names of other participants take precedence over ambiguous heuristics. An optional bounded classifier can resolve ambiguous questions when enabled. It runs alongside room processing, returns a structured addressee decision, and discards its result when the context or stream changes. Rule decisions and classifier latency appear in diagnostics.

The deterministic rules recognize common Hindi question and follow-up phrasing, Devanagari participant names, and Hindi transcriptions of the default agent names. Add localized spellings as aliases for a custom agent name. **Address agent** also works when the spoken intent is unclear.

The floor stays with humans while a provider turn or optional VAD speech activity is open. Contested floor transitions use the configured settling window, 100 ms by default. Clear uncontested turns can proceed immediately after final STT confirmation. Pending intents expire, can be coalesced while humans are overlapping, and are reevaluated against subsequent discourse. The system never initiates a response without an eligible human turn. The UI shows the current floor, live speaker activity, and the latest response decisions.

One speculative request may run ahead of a final turn. It carries a generation ID, origin participant and turn, provider epoch, config revision, context revision, and immutable provisional messages. A final transcript matching after case, whitespace, and terminal punctuation normalization, unchanged context and policy, and a clear floor reuses that request. Resume, competing speech, changed text or context, stream replacement, config replacement, and expiry withdraw the candidate. The executor waits until the native Pipecat gate has registered the request, sends a scoped room decision using native gate controls, and waits for a downstream cancellation barrier before starting a replacement. Generation and synthesis fences reject delayed frames. [Pipecat turn strategies](https://reference-server.pipecat.ai/en/latest/api/pipecat.turns.user_stop.html)

The interruption policy defaults to sustained speech from any human. The duration debounce, recognized backchannels, and optional VAD help the coordinator distinguish speech from noise and brief acknowledgements. The directed setting also requires a name, alias, or UI invitation. Disabled interruption preserves ongoing substantive audio and still captures every stream. When a human takes the floor before substantive output starts, the room cancels pending playback and can reconsider the request. The coordinator cancels committed generation, synthesis, and controllable LiveKit audio on authorized interruption. The context uses a conservative estimate of delivered words based on timed TTS events and the local audio queue. Receiver jitter buffers and audio already played in the browser are outside that estimate.

Cached acknowledgements use the shared Sonic clip cache and the agent's normal output path. They require a delayed, committed response with a clear floor. Resumed human speech and newly available substantive audio cancel queued fillers. The diagnostics measure acknowledgement publication separately from first substantive publication.

## Configuration and limits

`MAX_GROUP_PARTICIPANTS` defaults to four humans. `MAX_CONCURRENT_HUMANS` defaults to 12 across direct and group rooms. Cartesia and Deepgram STT budgets are checked per human reservation. Each room consumes one reserved Sonic slot. Provider switches reserve both STT routes while an update is pending. Audio and event queues are bounded, and resources are released on departure and room shutdown. Group join requests have their own per-IP and global rate limits.

All humans use the room's selected STT settings, with one connection per microphone. The host can change its agent name and aliases, policy, classifier, floor settling, pending intent lifetime, interruption policy and threshold, and speculation. The existing eager-execution switch also controls provider eagerness. The supported invalidation policy is conservative. Shared configuration reports pending or partial while a connected participant's STT has yet to apply the revision. Diagnostics label the effective revision of each individual connection. A failed agent/provider replacement restores the previous room configuration. A participant-specific failure shows a degraded stream while it retries.

## Measurement and extension points

The group waterfall displays per-human provider turns, inference, arbitration, and playback. Flux can estimate speech-end timing from word offsets and Silero can provide input activity boundaries when enabled. Floor wait begins at committed STT end. Classifier latency is available on decisions that use the classifier. Concurrent speakers, overlap, admission, STT state, speculation and cancellation reasons share the room's event stream. Annotated replay reports false responses and missed eligible turns separately from intentional silence. See [Benchmarking](benchmarking.md).

The room owner, participant event schema, response policy, floor policy, and agent command interface are the extension points for future agent routing. A future multi-agent design needs explicit agent targets, per-agent generation and playback state, and a room arbiter selecting among competing agents. Agent speech must retain its role and identity. Track attribution relies on one human per microphone. Distributed allocation, persistence, private output, diarization, and autonomous agent collaboration remain outside this deployment.
