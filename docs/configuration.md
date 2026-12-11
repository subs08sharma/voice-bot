# Configuration

Copy `.env.example` for local settings. Server-only values include API credentials, enabled voices and models, regional endpoint and application limits. `GET /api/config/defaults` returns the editable defaults. `GET /api/config/capabilities` returns the active allowlists and the JSON Schema of the complete per-session config.

| Area | Defaults and constraints |
| --- | --- |
| Flux | English with the Balanced preset. Eager .30–.90, final .50–.99, eager ≤ final, timeout 500–60,000 ms. Final 1.0 belongs to explicit forced-turn applications. Multilingual is selectable. |
| Pipecat speculation | 5000 ms by default. The timeout withdraws an unresolved eager prediction, leaving any eventual Flux confirmation eligible for normal inference. |
| Silero | Off. Supports confidence, minimum volume, speech-start and speech-stop timing. |
| OpenRouter | `openai/gpt-oss-20b`, low reasoning, .4 temperature, 512 completion tokens, 12 history turns. Completion cap 64–1024, prompt cap 4000 characters, history 1–30 turns. GPT-OSS accepts low, medium and high. The optional Qwen model also supports none and default. Reasoning is excluded from Chat Completions output. |
| Cartesia | Sonic 3.6, environment-selected voice, English, 1×, sentence aggregation with zero provider buffer. Speed .6–1.5. Token aggregation requires positive managed buffering up to 5000 ms. |
| Acknowledgements | Off, 600 ms when enabled. Select one or more of the four approved English phrases. Delay 200–2500 ms. |
| Admission | Five rooms, 15 minutes maximum, two minutes idle. One session capability per browser instance. |

A PATCH sends the full config and expected effective revision. The runtime accepts one desired revision at a time and exposes desired and effective settings separately. The first effective revision appears after the provider connections open and a bounded LLM route probe succeeds. A short Cartesia synthesis verifies the voice and is cached by settings. The audio input remains paused while a replacement is being activated. Reset explicitly cancels an active turn and clears history on successful restart. A rejected activation restores the previous confirmed settings, including the desired revision, and exposes the rollback outcome. Flux's pinned adapter has no public application-level success acknowledgement for midstream updates, so revisions use a visible idle reconnect. Eager enable or disable replaces the turn strategy with it.

| Eager preset | Eager threshold | Final threshold | Flux EOT timeout |
| --- | ---: | ---: | ---: |
| Conservative | .50 | .85 | 2000 ms |
| Balanced (default) | .40 | .70 | 1000 ms |
| Aggressive | .30 | .60 | 500 ms |

Baseline and Eager toggle only eagerness. The three named presets set only the Flux thresholds and timeout, and enable eagerness. Restore Defaults resets the draft. Export saves the draft.

## OpenRouter routing

`LLM_MODELS` and `OPENROUTER_PROVIDERS` are server allowlists. When routing is automatic, the priority control selects OpenRouter's default or sorts the allowed upstreams by latency, throughput or price. Selecting an upstream gives it routing precedence. Disabling fallback with an explicit upstream restricts routing to that slug. Use the full endpoint tag where a provider has variants. The route must also pass OpenRouter account guardrails and parameter compatibility. [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)

The default deployment requires only `OPENROUTER_API_KEY` for inference. `LLM_BACKEND=groq` and `GROQ_API_KEY` opt into the direct Groq extension and hide the OpenRouter routing controls. Selecting `groq` as an upstream from an OpenRouter deployment uses the OpenRouter credential.
