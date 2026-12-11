# Decisions

- Run one web process with an independent Pipecat worker per admitted room. Use LiveKit RTC for media and an authenticated application WebSocket for diagnostics.
- Pin Pipecat 1.18.0 and the compatible LiveKit 1.x server SDK. Keep provider request building, speech gating, TTS ordering and interruption handling on supported Pipecat paths. The narrow adapter subclasses add timestamps, defensive output filtering and generation correlation against the exact pinned version.
- Use the same streaming architecture in Baseline and Eager. Restrict audible output to confirmed turns. Keep sentence aggregation and zero managed buffering as the default, with explicit managed buffering for token runs.
- Use an idle reconnect for config activation with revisioned events and retained semantic history. Cache only the approved acknowledgement phrases and share immutable PCM across rooms by synthesis key.
- Keep benchmark input sample time and output receipt time on the same harness clock. Record server stages independently for diagnosis. Treat 500 ms as the substantive response target.
