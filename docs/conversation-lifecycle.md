# Conversation lifecycle

```mermaid
sequenceDiagram
    participant F as Flux
    participant A as Pipecat context
    participant G as OpenRouter and native gate
    participant C as Cartesia
    F->>A: EagerEndOfTurn
    A->>G: Provisional context
    G-->>G: Buffer response text
    alt Matching EndOfTurn
        F->>A: Confirmed transcript
        A->>G: Confirm original request
        G->>C: Release text and continue streaming
    else User resumes or transcript changes
        F->>A: TurnResumed or changed transcript
        A->>G: Cancel and clear gate
    end
```

Baseline waits for confirmed Flux EOT. Optimized mode asks the native eager strategy to speculate. Pipecat's speculation timeout starts when a prediction is made. Flux's EOT timeout controls how much silence can pass before Flux finalizes speech. Exact matching, speculation timeout, resumed speech, and mid-turn Flux disconnect determine when a prediction is withdrawn. Reconnect invalidates the stream epoch and drops old queued turn frames. Pipeline teardown cancels unresolved generations. The confirmed user message enters bounded context once. Interim updates update the UI. Speculative output stays inside Pipecat’s LLM gate until confirmation.

With Silero enabled its start decision can trigger Pipecat interruption early. Flux still owns final turn completion. Without Silero, Flux start owns interruption. An interruption cancels generation and Cartesia context, clears controllable LiveKit audio and invalidates timers. Per-attempt data and Cartesia context IDs prevent late frames from a cancelled attempt reaching synthesis or publication. Cartesia word-placement frames feed the assistant aggregator after output, so interrupted context relies on transport-timed spoken text. Remote jitter and device buffers can still retain an audible tail.

Optional filler is pre-generated on config activation. Its timer starts at committed generation. The output coordinator sends bounded 20 ms clips into the same transport. Substantive PCM stops further filler frames at the next frame boundary, and queued portions drain in order. Filler never contributes semantic context.
