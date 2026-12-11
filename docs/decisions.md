# Decisions

- Run one web process with an independent Pipecat worker per admitted room. Use LiveKit RTC for media and an authenticated application WebSocket for diagnostics.
- Pin Pipecat 1.18.0 and the compatible LiveKit 1.x server SDK. Keep provider request building, speech gating, TTS ordering and interruption handling on supported Pipecat paths. The narrow adapter subclasses add timestamps, defensive output filtering and generation correlation against the exact pinned version.
- Use the same streaming architecture in Baseline and Eager. Restrict audible output to confirmed turns. Keep sentence aggregation and zero managed buffering as the default, with explicit managed buffering for token runs.
- Use an idle reconnect for config activation, expose desired and effective revisions independently, and retain semantic history. Confirm the voice with a short synthesis and confirm the LLM configuration with a small OpenRouter request before activating the pipeline. Cache the approved acknowledgement PCM across rooms by synthesis key.
- Use native OpenRouter for the default LLM, with an optional direct Groq adapter for explicit deployments. Controlled replays pin one upstream and disable fallback.
- Use native Cartesia Ink-2 Turns for default STT and retain Deepgram Flux as an optional adapter. Expose provider-native thresholds through typed configuration and apply them on an idle reconnect. Fence old stream events at reconnect so incomplete turns cannot enter semantic history or confirm speculation.
- Keep benchmark input sample time and output receipt time on the same harness clock. Record server stages independently for diagnosis. Treat 500 ms as the substantive response target.
