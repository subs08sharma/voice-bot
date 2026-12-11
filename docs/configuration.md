# Configuration

Copy `.env.example` for local settings. Server-only values include API credentials, enabled voices and models, regional endpoint and application limits. `GET /api/config/defaults` returns the editable defaults. `GET /api/config/capabilities` returns the active allowlists and the JSON Schema of the complete per-session config.

| Area | Defaults and constraints |
| --- | --- |
| Flux | English, eager .50, final .80, 1000 ms timeout. Eager .30–.90, final .50–.99, eager ≤ final, timeout 500–60,000 ms. Final 1.0 belongs to explicit forced-turn applications. Multilingual is selectable. |
| Silero | Off. Supports confidence, minimum volume, speech-start and speech-stop timing. |
| Groq | GPT-OSS 20B, low reasoning, .4 temperature, 512 completion tokens, 12 history turns. Completion cap 64–1024, prompt cap 4000 characters, history 1–30 turns. GPT-OSS accepts low, medium and high. The optional Qwen model supports none and default in addition to those efforts. |
| Cartesia | Sonic 3.6, environment-selected voice, English, 1×, sentence aggregation with zero provider buffer. Speed .6–1.5. Token aggregation requires positive managed buffering up to 5000 ms. |
| Acknowledgements | Off, 600 ms when enabled. Select one or more of the four approved English phrases. Delay 200–2500 ms. |
| Admission | Five rooms, 15 minutes maximum, two minutes idle. One session capability per browser instance. |

A PATCH sends the full config and expected revision. The runtime accepts one pending revision. Updates are announced as pending and applying and become applied after the idle pipeline reconnects. Reset explicitly cancels an active turn and clears history on successful restart. If a revision fails, the runtime restores the prior config and history when recovery succeeds. The current adapter has no application-level acknowledgement for Flux's midstream success, so this implementation uses an announced idle reconnect for all pipeline revisions. Thresholds and other provider updates can adopt native live changes once acknowledgement and rollback are verified.

Baseline and Eager change just the eagerness switch. Low latency also experiments with earlier Flux thresholds and token-mode buffering. Restore Defaults resets the draft. Export saves the draft, so export the effective settings after a successful apply when reproducing a run.
