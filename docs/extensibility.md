# Extensibility and scaling

A room is the allocation and scaling unit. The direct strategy admits one human and one agent. The group strategy admits a bounded set of humans and one agent. Per-track recognition workers keep independent audio, transcript, and turn state. The group coordinator consumes normalized participant events and manages shared context, while the generation adapter owns the LLM and audio output. See [Group conversations](group-conversations.md).

| Capability | Direct | Group | Future multi-agent |
| --- | --- | --- | --- |
| Human tracks and STT | One | One per independently connected human | One per independently connected human |
| AI agents | One | One | Multiple with explicit target selection |
| Context | Bounded room dialogue | Speaker-attributed room history | Room history projected into agent-specific context |
| Output arbitration | Direct turn and interruption policy | Room floor policy | Human and agent floor arbitration |

## Provider extension points

Compose a new STT, LLM, or TTS service at the pipeline factory. Keep SDK types at the adapter boundary, expose supported policy settings through capabilities, and preserve participant, stream, turn, revision, and generation identities in events. Extend deterministic tests for stale events and confirmation, cancellation, and reconnection. Use the real provider smoke to validate integration assumptions.

Track-level attribution identifies the publisher of a microphone track. Speaker diarization would require a separate identity source for multiple humans sharing one microphone.

## Capacity within a single process

Admission is constrained by both room count and provider connections. Each direct room uses one human reservation. A group reserves one STT slot per admitted human and one Sonic slot for the shared agent. A pending STT provider switch reserves capacity on both routes until it takes effect or rolls back. Size `MAX_CONCURRENT_HUMANS`, STT budgets, and the Sonic budget independently. Group joins and room creation have separate rate-limit windows. See [provider capacity](configuration.md#provider-capacity).

Useful load-test dimensions include active rooms, connected humans, concurrent speakers, STT/TTS connections, provider configuration, RTC scheduling slip, and latency under overlap. Monitor resource use and queue pressure alongside response accuracy. The current admission defaults and one-VM deployment are setup choices. Determine sustainable capacity with measured workload rather than multiplying the default rooms by a nominal VM size.

## Future multi-agent rooms

A multi-agent extension needs explicit selection among eligible agents and separate generation, synthesis, and cancellation lifecycles. The room arbiter would grant a shared output floor and coordinate handoffs between humans and agents. Agent speech and internal agent messages would carry structured identities in context so they can be attributed without routing synthesized speech back through recognition. Per-agent context projections can enforce role and visibility boundaries. Turn budgets and cancellation would limit self-triggering collaboration.

## Future horizontal scaling

```mermaid
flowchart TD
    API[Gateway and admission] --> Dispatcher[Room dispatcher]
    Dispatcher --> A[Worker A with owned rooms]
    Dispatcher --> B[Worker B with owned rooms]
    Dispatcher --> C[Worker C with owned rooms]
    Dispatcher <--> Registry[Room ownership and capacity registry]
    A -.-> History[Optional durable history]
    B -.-> History
    C -.-> History
```

A distributed dispatcher would assign one authoritative worker to a room and route HTTP and telemetry there. Each worker would keep audio buffers, provider connections, the turn coordinator, and active generation state local. An ownership registry could track leases and fence stale workers. Admission would reserve capacity at the worker and provider account levels. Regional dispatch would need to consider both browser-to-LiveKit paths and worker-to-provider paths.

Recovery could rejoin the media room and reload a checkpoint through explicit reconnect semantics. In-flight audio and active remote provider requests would need to be recreated or abandoned. Durable history and opt-in recordings can be added behind a defined retention policy, outside per-frame processing. Distributed routing, storage, and multiple agents remain design options for the current single-worker deployment.
