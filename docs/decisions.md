# Architecture decisions and trade-offs

The dependency manifests and lockfiles define this repository's supported runtime versions. The decisions below describe the design used by both conversation modes and the trade-offs it makes.

## ADR-01 — Cascaded streaming voice

Independent STT, LLM, and TTS stages expose the critical path and make provider choice, turn thresholds, and synthesis buffering tunable. Structured text also supports speaker attribution and shared context. The cascade adds network hops and provider failure modes. Native speech-to-speech remains a possible comparison for latency and prosody.

## ADR-02 — Pipecat orchestration

Pipecat owns frame execution, direct context aggregation, native eager turn strategies, the LLM speculation gate, and interruption primitives. Repository adapters add stream identity, provider telemetry, and output fences. Group logic authorizes room-level inference around these primitives. Version-sensitive frame ordering and cancellation are covered by deterministic tests.

## ADR-03 — LiveKit Cloud for media

WebRTC provides media distribution, participant identities, and independent microphone tracks. Browsers and the agent join the same LiveKit room, and group members receive one another's tracks from LiveKit. Receiver jitter and network geography contribute latency beyond application processing.

## ADR-04 — Provider-native semantic turns

Cartesia Ink-2 Turns is the default recognizer, and Deepgram Flux is an optional turn-aware alternative. A speech pause can be a hesitation or a completed request, so provider semantic events drive finalization. Optional Silero supplies an acoustic activity signal. Ink-2 and Flux expose different threshold scales and timeout semantics. See [Speech recognition](configuration.md#speech-recognition).

## ADR-05 — OpenRouter gateway with configurable inference hosting

The default route uses OpenRouter and GPT-OSS 20B, with selectable upstreams and optional fallback. Deployments can use direct Groq. Routing flexibility supports comparisons and recovery from upstream failures, while variable upstreams can confound latency experiments. First speakable text is more useful for voice tuning than token throughput alone. Record the chosen route and pin it when running controlled comparisons.

## ADR-06 — Speculative LLM execution ahead of synthesis

Early turn predictions can overlap inference with the wait for final turn confirmation. The native gate releases eligible answer text for synthesis and lets the original request continue. Wrong predictions can still incur provider usage. Synthesizing before commit would require an additional audio gate and more complicated cancellation, and remains a separate experiment.

## ADR-07 — Cached acknowledgements on the shared output path

Short pre-generated PCM can fill a long pause without a new conversational inference request. A bounded cache shares clips across rooms with compatible synthesis settings. Playback is cancellable and measured separately from substantive speech. Group floor checks prevent an acknowledgement from claiming the floor while humans speak.

## ADR-08 — In-memory room ownership

One Uvicorn worker owns a local registry and runs independent asynchronous room and provider tasks. This keeps serialization and persistence off the audio path. A restart clears room state, and horizontal scaling requires explicit room routing and reservation ownership.

## ADR-09 — Separate media and control planes

FastAPI serves the built frontend, room API, and authenticated telemetry. LiveKit handles audio. Shipping frontend and backend together keeps UI and API schemas in sync. Bounded event retention and socket send deadlines keep diagnostic subscribers independent of the media path.

## ADR-10 — Versioned configuration at a safe boundary

A requested revision is staged, activated by restarting the pipeline at idle, and checked against provider readiness. Reset can force replacement and clear history. On failure the runtime attempts to restore the prior revision. Group recognition connections report effective revisions individually. Reconnect adds setup time, while revision tracking keeps experiments tied to the settings that actually ran.

## ADR-11 — Named latency boundaries

Acoustic speech end, semantic EOT, server publication, and received audio are distinct events. The project exposes server spans, a direct-mode browser estimate, and annotated replay timing. Clear boundaries make provider and regional comparisons interpretable. Acoustic estimates and decoded receiver events have limited visibility into physical playback.

## ADR-12 — Per-human recognition with one group agent

Direct calls retain Pipecat's native turn path. Group calls use per-track perception and one room coordinator with shared context, one LLM, and one TTS path. Track ownership supplies attribution. Group floor and addressee decisions can add coordination time, and group benchmarks measure it separately.

## ADR-13 — Scoped public access and resource budgets

Anonymous admission uses short-lived LiveKit grants, opaque participant capabilities, server-side secrets, and per-process limits. Group members can read shared diagnostics and hosts control shared mutations. The deployment can cap session lifetime, admission, and provider reservations. Sustained public usage may require stronger identity, centralized rate enforcement, and account spend controls.

## ADR-14 — Reproducible SDK and image builds

The implementation pins Pipecat 1.18.0, Python LiveKit RTC 1.3.0, LiveKit API 1.2.3, and the matching browser dependencies in committed manifests and lockfiles. The Docker image builds the frontend bundle and locked backend for one release. Upgrade provider and transport SDKs with speculation, interruption, and reconnect regression checks. See the [Python manifest](../backend/pyproject.toml) and [frontend manifest](../frontend/package.json).
