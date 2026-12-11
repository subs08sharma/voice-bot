# Configuration

Copy `.env.example` for local settings. Server-only values include credentials, enabled models, the optional Deepgram region and application limits. `GET /api/config/defaults` returns the editable defaults. `GET /api/config/capabilities` returns provider availability, provider-specific defaults and presets, stream limits, allowlists and the per-session JSON Schema.

| Area | Defaults and constraints |
| --- | --- |
| Speech recognition | Cartesia Ink-2, 16 kHz mono PCM, eagerness on and the Cartesia Balanced profile. Deepgram Flux is selectable when its key is configured. |
| Pipecat speculation | 5000 ms by default. This timer starts at the eager prediction and withdraws unresolved speculation. A later confirmed turn can still start ordinary inference. |
| Silero | Off. Supports confidence, minimum volume, speech-start and speech-stop timing. |
| OpenRouter | `openai/gpt-oss-20b`, low reasoning, .4 temperature, 512 completion tokens, 12 history turns. Completion cap 64–1024, prompt cap 4000 characters, history 1–30 turns. GPT-OSS accepts low, medium and high. The optional Qwen model also supports none and default. Reasoning is excluded from Chat Completions output. |
| Speech synthesis | Cartesia Sonic 3.6, environment-selected voice, English, 1×, sentence aggregation with zero provider buffer. Speed .6–1.5. Token aggregation requires positive managed buffering up to 5000 ms. |
| Acknowledgements | Off, 600 ms when enabled. Select one or more of the four approved English phrases. Delay 200–2500 ms. |
| Admission | Five configured rooms, capped at two by the default Sonic budget. Twelve human reservations across rooms and up to four humans per group. |

A PATCH sends the full config and expected room revision. The runtime accepts one desired revision at a time and exposes desired and effective settings separately. A normal change waits for a safe idle boundary and reconnects the pipeline. Direct readiness waits for STT, LiveKit, Sonic, and the bounded LLM route probe. Group readiness checks the shared agent pipeline, then each participating STT stream confirms its revision individually. A short Cartesia synthesis verifies the voice on a cache miss. Reset can interrupt an active turn and clears history on successful restart. A failed activation attempts to restore the previous confirmed configuration and exposes the rollback outcome.

`history_turns` controls the recent context slice. Direct prompts retain up to twice that many conversation messages. Group prompts retain up to twice that many spoken history entries before room roster and request metadata are appended.

## Speech recognition

The typed `stt` object selects its schema through `stt.provider`. For application defaults, set `STT__PROVIDER` and use only that provider's nested variables. Baseline waits for turn confirmation before generating. Ink-2 can still send an eager prediction event in Baseline, which the native turn strategy ignores. Eager mode uses the prediction to start speculative generation. A provider's turn-detection preset sets its own numeric values and enables eagerness. Restore Defaults resets the draft. Export saves the draft.

### Cartesia Ink-2

Cartesia's turn thresholds represent separate probabilities for speech start, eager end and final end. Allowed ranges are .50–.90, .30–.80 and .05–.50 respectively, with start > eager end > final end. The timeout is 640–11,200 ms measured from the most recent new transcript text, or turn start when no new text has arrived. The fields are `turn_start_threshold`, `turn_eager_end_threshold`, `turn_end_threshold` and `turn_end_timeout_ms` under `stt`. [Cartesia turn detection](https://docs.cartesia.ai/use-the-api/stt/turns)

| Ink-2 preset | Start | Eager end | Final end | No-new-text timeout |
| --- | ---: | ---: | ---: | ---: |
| Responsive | .70 | .60 | .40 | 4500 ms |
| Balanced (default) | .80 | .60 | .30 | 5600 ms |
| Patient | .80 | .30 | .10 | 8000 ms |

### Deepgram Flux

Set `DEEPGRAM_API_KEY` to make Flux available. To make it the server default, set `STT__PROVIDER=deepgram` and `STT__MODEL=flux-general-en` or `flux-general-multi`. Use `STT__EAGER_EOT_THRESHOLD`, `STT__EOT_THRESHOLD` and `STT__EOT_TIMEOUT_MS` for overrides. Eager confidence supports .30–.90, final .50–.99, eager ≤ final, and the Flux silence timeout supports 500–60,000 ms. Set `STT_REGION` for the deployment's Flux endpoint. [Deepgram Flux configuration](https://developers.deepgram.com/docs/flux/configuration)

| Flux preset | Eager threshold | Final threshold | Flux silence timeout |
| --- | ---: | ---: | ---: |
| Conservative | .50 | .85 | 2000 ms |
| Balanced | .40 | .70 | 1000 ms |
| Aggressive | .30 | .60 | 500 ms |

## Provider capacity

`CARTESIA_STT_CONCURRENCY` and `CARTESIA_TTS_CONCURRENCY` default to eight STT reservations and two Sonic reservations. Each admitted room reserves one Sonic slot, including rooms using Flux. Each admitted human reserves one slot of the selected STT provider. `DEEPGRAM_STT_CONCURRENCY` defaults to five. The room ceiling is the lower of `MAX_CONCURRENT_SESSIONS` and the Sonic budget. The provider-specific STT budgets and `MAX_CONCURRENT_HUMANS` are enforced independently. A pending STT switch reserves capacity against both providers until it applies or rolls back. Size these budgets for your account after subtracting capacity reserved for other clients. [Cartesia concurrency limits](https://docs.cartesia.ai/use-the-api/concurrency-limits-and-timeouts)

## OpenRouter routing

`LLM_MODELS` and `OPENROUTER_PROVIDERS` are server allowlists. When routing is automatic, the priority control selects OpenRouter's default or sorts the allowed upstreams by latency, throughput or price. Selecting an upstream gives it routing precedence. Disabling fallback with an explicit upstream restricts routing to that slug. Use the full endpoint tag where a provider has variants. The route must also pass OpenRouter account guardrails and parameter compatibility. [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)

The default deployment requires only `OPENROUTER_API_KEY` for inference. `LLM_BACKEND=groq` and `GROQ_API_KEY` opt into the direct Groq extension and hide the OpenRouter routing controls. Selecting `groq` as an upstream from an OpenRouter deployment uses the OpenRouter credential.

## Reply language and voices

In **Speech synthesis**, **Reply language** sets the language instruction used by the LLM and the language used by Sonic. Hindi replies use Devanagari. Cartesia Ink-2 automatically recognizes Hindi. With Deepgram selected, use Flux Multilingual for Hindi. Cached acknowledgements are available for English replies. [Cartesia STT languages](https://docs.cartesia.ai/use-the-api/stt/languages)

The voice picker discovers active public voices through Cartesia using the server's existing API key. Search by voice name or filter by language or accent, including Hindi locales on multilingual voices. Preview controls play the provider's sample when available. Cartesia's catalog metadata describes the sample and available accents. The **Reply language** still controls the language passed to the synthesizer. [Cartesia List Voices](https://docs.cartesia.ai/api-reference/voices/list)

`TTS_VOICE_ID` is an optional override for the built-in Skylar default. Existing deployments can keep their configured default and optional `TTS_VOICE_IDS` overrides. Catalog discovery excludes private and archived voices. The backend caches successful responses for 15 minutes and serves the last successful catalog and configured voices during a temporary outage. The room host controls the voice and reply language in group mode.

## Group rooms

Select **Create group** in the playground or pass `mode: "group"` in the session creation request. Room-only options are nested under `group`. Environment defaults use `GROUP__` keys. The server advertises the maximum room size and reserves STT capacity per human. Connected participant streams confirm their effective revision individually. The room reports partial configuration if any connected participant stream is disconnected, muted, or still starting. Only the host may change shared settings. See [Group conversations](group-conversations.md).

| Setting | Default and effect |
| --- | --- |
| `agent_name`, `agent_aliases` | Alex, with `assistant` as an alias. The response policy also recognizes common Devanagari transcriptions of both defaults. |
| `response_policy` | `contextual`. Also supports `explicit` and `open`. |
| `ambiguous_classifier_enabled` | Off. Enables a bounded inference for selected ambiguous turns. |
| `floor_settling_ms` | 100 ms after a contested floor clears. |
| `response_intent_ms` | 4000 ms lifetime for pending eligible response intents. |
| `interruption_policy`, `interruption_speech_ms` | `sustained` and 450 ms. The group policy also supports `directed` and `disabled`. |
| `speculation_enabled` | On. Group speculative inference also requires the shared `eager_enabled` setting. |
| `speculation_invalidation` | `conservative`. This is the supported group policy. |
