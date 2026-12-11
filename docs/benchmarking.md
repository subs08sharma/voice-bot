# Benchmarking

The CLI paces input as 20 ms frames against absolute monotonic deadlines and records the worst scheduling slip. The checked-in 16 kHz mono WAV fixtures are synthetic and annotated in sample counts. They include short and long questions, silence, pauses, an incomplete sentence, correction, a barge-in attempt, multiple turns and added noise. Both replay paths stream PCM silence after the fixture for at least the longest configured STT timeout in the comparison plus three seconds. This keeps the recognizer receiving audio and gives slow turns the same observation window. The fixture generator uses eSpeak NG and FFmpeg and is only needed to regenerate the WAV files.

```sh
cd backend
uv run voice-benchmark --scene short --repeat 3 --upstream-provider groq
uv run voice-benchmark --scene pause --scene short --preset all --warm --concurrency 2
uv run voice-benchmark --scene short --stt-provider deepgram --preset both
uv run voice-benchmark --mode pipeline --scene short --config /path/to/voice-configuration.json --output ../benchmarks/reports/token
```

LiveKit receiver onset is the primary repeatable end-to-end measurement and the CLI default. Start FastAPI before replay. Both modes use OpenRouter and pin the exact upstream in `only` and `order` with fallback disabled. The CLI uses the explicit `--upstream-provider`, the exported upstream, or `groq`, in that order. Keep the same STT and LLM providers and models when isolating the effect of eagerness. `--preset both` changes eagerness alone. `--preset all` runs the baseline and the selected STT's three eager profiles on the same fixtures. Ink-2 uses Responsive, Balanced and Patient. Flux uses Conservative, Balanced and Aggressive. Startup includes a short route check, separate from conversational inference counts. Warm runs complete a warm-up turn before sampling. The default Sonic quota permits two simultaneous rooms. Set higher account budgets explicitly for larger runs.

Reports include raw events, per-turn CSV, summary JSON/CSV, and Markdown. Latency percentiles include attributable slow replies. Missed, failed, premature and unattributed responses have explicit counts. Over-segmentation is estimated conservatively as observed STT endings above the annotated count. Pipeline mode also counts EOT signals that arrive during annotated speech. Reports include cancellation rate, additional inference requests from withdrawn predictions, and event coverage. Separate reports by STT provider, deployment region, mode, and cold or warm setup. Pipeline mode classifies filler by frame type. LiveKit replay with filler enabled cannot attribute received audio to filler or substantive speech. Received PCM timing precedes speaker playout. Match complex or overlapping turns against raw events before using automated onset attribution as accuracy evidence.

`VOICE_PROVIDER_SMOKE=1 uv run pytest -m provider` runs the opt-in provider smoke for each credentialed recognizer. Set `VOICE_SMOKE_APP_URL=http://127.0.0.1:8000` with the app running to exercise the LiveKit microphone and receiver path. Synthetic fixtures are a reproducible probe, with limited external validity for false-EOT rate, noise robustness and recognition accuracy in natural speech. For those experiments, provide a human-recorded manifest with speech-boundary annotations and manually checked transcript references.

## Group replay

Use a running deployment with LiveKit Cloud and provider credentials, then select annotated group scenes. The harness joins one independent LiveKit client per participant and uses the same capture format and microphone publication grants as the browser.

```sh
cd backend
uv run --locked voice-benchmark --mode group --app-url http://127.0.0.1:8000 \
  --scene agent-question --compare-direct --preset both
uv run --locked voice-benchmark --mode group --app-url http://127.0.0.1:8000 \
  --scene overlap --preset both --group-policy contextual --group-policy explicit \
  --group-settling-ms 0 --group-settling-ms 100 --group-participants 2
```

Use `--scene` repeatedly, `--repeat`, and `--concurrency` to select coverage and load. Repeated participant-count, policy, and settling flags form comparison variants. `--compare-direct` uses the same agent-question clip in both conversation modes. Group baseline disables speculative generation while retaining provider eagerness. Group replay uses empty initial context and disables fillers to identify substantive audio accurately. The `concurrent-rooms` scene creates two rooms together and records each independently. When running batches, configure room, provider, global-human and admission-rate quotas for the load. Runs rejected by the API are reported as errors.

Group comparison fixtures use the agent name Alex. The checked-in synthetic eSpeak NG manifest describes speaker identity, audio clip, scheduled sample offsets, expected response under each policy, interruption or reconnect actions, and optional coalesced-response grouping. The reference boundary for overlapping or coalesced turns is the **latest annotated speech end among the grouped tracks**. Other responses use the requesting speaker's own annotated end. Audio onset is measured on the observing LiveKit client with the same monotonic clock that schedules replay. The closest of five HTTP round-trip samples estimates server clock alignment for attribution and distinguishes publication before the annotated boundary from receiver onset. Clock RTT, pacing error, missing events, and unclassified or unattributed output are reported explicitly.

The group runner writes `group-runs.json`, `group-summary.json`, and `group-summary.csv`. Reports include eligible misses, inappropriate responses, ignored human-to-human turns, premature replies, duplicate answers, attribution and coverage gaps, answer-content and interruption checks, speculation outcomes, and the received-audio latency distribution. Floor wait and optional classifier latency are recorded independently of provider turn detection. Group provider smoke also checks that both test participants receive one another's audio. Enable it with `VOICE_PROVIDER_SMOKE=1` and `VOICE_SMOKE_APP_URL` set to a credentialed deployment.

## Deployment verification sample

On 11 December 2026, the Bengaluru-hosted Linux deployment passed production HTTPS checks and a credentialed group smoke. Two independent LiveKit participants heard each other's audio. The addressed agent also recalled the other speaker's earlier statement. Cartesia baseline and eager smoke tests and the pinned OpenRouter streaming check passed. The two Deepgram smoke cases were skipped because the host lacked `DEEPGRAM_API_KEY`.

The matched `agent-question` comparison captured complete telemetry and one attributable first-audio sample per variant. These are single observations from the benchmark host, measured from annotated fixture speech end to received substantive PCM.

| Conversation | Baseline | Eager |
| --- | ---: | ---: |
| Direct, one human | 1798.61 ms | 1366.16 ms |
| Group, two humans | 2092.93 ms | 2025.87 ms |

An earlier spoken-name replay exposed a recognition error on the agent's name. The contextual policy recorded an ambiguous addressee and stayed silent. The live group smoke used the authenticated address action to verify context and audio delivery independently of name recognition. Keep spoken-name trials in policy benchmarks and report recognition, missed responses, and unintended responses alongside latency.
