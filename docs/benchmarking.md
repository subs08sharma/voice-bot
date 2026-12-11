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
