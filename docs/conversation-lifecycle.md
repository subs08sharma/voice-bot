# Conversation lifecycle

```mermaid
sequenceDiagram
    participant F as Ink-2 or Flux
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

Baseline waits for the selected recognizer's confirmed end of turn. Eager mode asks Pipecat's native eager strategy to speculate. Pipecat's speculation timeout starts when a prediction is made. Ink-2's timeout measures time without new transcript text. Flux's timeout measures silence. Exact matching, speculation timeout, resumed speech and STT disconnect determine when a prediction is withdrawn. Reconnect invalidates the old stream epoch, clears the visible partial transcript, and drains the closed turn before the new stream can start a turn. An unfinalized fragment never enters conversation history or triggers an inference. Pipeline teardown cancels unresolved generations. The confirmed user message enters bounded context once. Interim updates update the UI. Speculative output stays inside Pipecat’s LLM gate until confirmation.

With Silero enabled its start decision can trigger Pipecat interruption early. The selected STT service owns final turn completion. Without Silero, the provider's start event owns interruption. An interruption cancels generation and the Sonic context, clears controllable LiveKit audio and invalidates timers. Per-attempt data and Cartesia context IDs prevent late frames from a cancelled attempt reaching synthesis or publication. Sonic word-placement frames feed the assistant aggregator after output, so interrupted context relies on transport-timed spoken text. Remote jitter and device buffers can still retain an audible tail.

Optional filler is pre-generated on config activation. Its timer starts at committed generation. The output coordinator sends bounded 20 ms clips into the same transport. Substantive PCM stops further filler frames at the next frame boundary, and queued portions drain in order. Filler never contributes semantic context.
