# Benchmarking

The CLI paces input as 20 ms frames against absolute monotonic deadlines and records the worst scheduling slip. The checked-in 16 kHz mono WAV fixtures are synthetic and annotated in sample counts. They include short and long questions, silence, pauses, an incomplete sentence, correction, a barge-in attempt, multiple turns and added noise. Replays at concurrency 2–5 exercise independent sessions. The fixture generator uses eSpeak NG and FFmpeg and is only needed to regenerate the WAV files.

```sh
cd backend
uv run voice-benchmark --mode pipeline --scene short --repeat 3
uv run voice-benchmark --mode livekit --scene pause --scene short --warm --concurrency 2
uv run voice-benchmark --scene short --config /path/to/voice-configuration.json --output ../benchmarks/reports/token
```

Start FastAPI before LiveKit mode. Use authorized cloud credentials for both modes. The CLI alternates baseline/eager jobs over the same fixtures and overrides only `eager_enabled`. Use separate runs for cold and warm tests. Warm runs replay a sacrificial turn into the same session. Run fixed configurations one at a time for threshold, VAD, TTS buffering, reasoning and model comparisons. Parallel runs use the selected concurrency as a ceiling. Account limits and application admission may reduce usable concurrency.

Reports include run JSON, raw events, per-turn CSV, summary JSON/CSV, and Markdown. The run records include WER against reference text when final transcripts are available, plus a count of Flux EOT signals inside annotated speech intervals for pipeline mode. Separate reports by deployment region, mode, and cold or warm setup. Pipeline mode classifies filler by frame type. LiveKit mode with filler enabled leaves received substantive latency unavailable because the mixed stream does not identify filler. Received PCM timing falls before speaker playout. Pacing timestamps approximate the input write clock. Match complex or overlapping turns against raw events before using automated onset attribution as accuracy evidence.

`VOICE_PROVIDER_SMOKE=1 uv run pytest -m provider` runs the opt-in provider smoke when configured. Set `VOICE_SMOKE_APP_URL=http://127.0.0.1:8000` with the app running to exercise the LiveKit microphone and receiver path. Synthetic fixtures are a reproducible probe, with limited external validity for false-EOT rate, noise robustness and recognition accuracy in natural speech. For those experiments, provide a human-recorded manifest with speech-boundary annotations and manually checked transcript references.
