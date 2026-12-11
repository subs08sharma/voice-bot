# Deployment and operations

## Runtime topology

Deploy one application container on a Linux VM. The multi-stage image builds the React bundle, installs Python dependencies from the uv lockfile, and runs FastAPI as a non-root user. One Uvicorn worker owns the in-memory room registry. LiveKit Cloud and the AI providers run outside the deployment. Optional Silero and audio processing use local CPU. The deployed inference path uses remote providers and requires no local GPU.

```sh
docker build -t voice-playground .
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 voice-playground
```

Compose can run Caddy for HTTPS and WebSocket forwarding. Set `DEMO_DOMAIN` and `PUBLIC_ORIGIN` for the deployed browser origin and permit inbound TCP 80 and 443. Keep the FastAPI port on loopback or behind the proxy. Browser microphone capture requires a secure context on a remote deployment. The VM needs outbound access to LiveKit Cloud and the configured AI providers.

```sh
docker compose --profile https config --quiet
docker compose --profile https up -d --build
docker compose ps
curl -f "https://your-domain/health"
curl -f "https://your-domain/ready"
```

The SPA fallback serves frontend routes and reserves API, health, readiness, and asset paths. The image healthcheck calls `/health`. Recreating the app process ends active sessions and clears its room registry. Record the previous image before a rollout so it can be restored if verification fails.

## Credentials and public access

| Setting | Role |
| --- | --- |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | Cloud media endpoint and server-side room and token operations |
| `CARTESIA_API_KEY` | Ink-2 recognition, Sonic synthesis, and public voice discovery. Sonic still requires it when Flux is selected. |
| `TTS_VOICE_ID` | Optional override for the default Sonic voice |
| `OPENROUTER_API_KEY` | LLM credential for the default OpenRouter backend |
| `DEEPGRAM_API_KEY` | Enables the optional Flux recognizer |
| `GROQ_API_KEY` | LLM credential when the deployment selects direct Groq |

Keep credentials in the host's `.env` or runtime secret store. The repository ships `.env.example` and excludes local credential files from Git and the Docker build context. Browsers receive short-lived scoped media grants and a separate application capability. Store invite links and capabilities as access credentials and redact them from shared logs, screenshots, and reports. See [API access](conversation-lifecycle.md#http-and-websocket-contracts).

The browser discloses AI processing before joining a group. Room members can read the shared transcript and diagnostics. Raw audio recording is outside the application. Recognition, inference, and synthesis each send the data required by their provider. Review provider retention for the intended deployment.

## Admission and sizing

One agent room reserves one Sonic slot, and every admitted human reserves a slot from the selected STT provider. Size provider budgets for the capacity available to this process after other users of the same account are accounted for. The default settings allow five configured rooms, capped at two by Sonic capacity, 12 human reservations across all rooms, and four humans per group. The default room lifetime is 15 minutes with a two-minute idle timeout, a 30-second join deadline, and a 20-second disconnect grace period. See [Provider capacity](configuration.md#provider-capacity).

Room creation and group joining have their own global and per-IP rate limits. Uvicorn's effective client address determines the per-IP key. Behind a proxy, verify the trusted proxy configuration or a shared proxy address may group callers under one limit. Monitor room admission, active participants, provider use, reconnects, errors, CPU contention, memory, event-loop lag, and cleanup during load tests. Room diagnostics expose per-room events. Fleet-wide monitoring requires separate infrastructure.

## Troubleshooting a deployed call

Use both HTTP checks and a voice smoke. `/health` checks the web process. `/ready` checks that the default configuration has required values. Session startup is where the app exercises provider connections, model access, and synthesis. A successful create response can precede a failed provider startup.

| Observation | What to check |
| --- | --- |
| HTTPS or page load fails | Inspect Caddy, TLS, service health, and proxy reachability. Compare public and loopback health before testing media. |
| Page works and microphone or audio playback is blocked | Check browser microphone permission, selected input, mute state, and the playback unlock control. |
| Session create returns `429` or `503` | Inspect the response detail, admission rate, configured room and STT budgets, and required settings. |
| Session creates and then fails | Inspect `session.state`, `configuration.status`, and `provider.error` in the session diagnostics. Check LiveKit, STT, LLM, and TTS connection states from the app host. |
| Group room is active and a human has no transcript | Check the member's microphone track and individual STT connection state. Other participants can be active while that stream is connecting or degraded. |
| Group transcript arrives and the agent stays silent | Check the response decision and floor. Give an explicit invitation with **Address agent** to distinguish addressee policy from media failure. |
| Configuration activation fails | Check the reported reason and effective revision. The runtime attempts to restore the previous confirmed configuration. |

On the 11 December 2026 deployment, public health and readiness both returned 200 while calls in both modes failed during provider startup. Probes from the app container confirmed Cartesia returned HTTP 402 `quota_exceeded` for STT and TTS, while voice lookup succeeded. Check the Cartesia workspace's available quota when this pattern recurs. After quota is available, verify a new call with real provider audio. [Cartesia pricing and credits](https://www.cartesia.ai/pricing)

## Release and regional verification

Run the backend and frontend suites, build the production image, and confirm container startup and public HTTPS. With credentials and authorized provider usage, run the live-provider smoke against the same deployed endpoint. Verify direct microphone and agent audio, group participation and context with independent clients, and teardown. The deterministic suites exercise authorization, admission and rollback, per-track media isolation, native speculative release, stale output, interruptions, and replay reporting. See [Benchmarking](benchmarking.md).

For region comparisons, reuse the same browser or harness location, fixtures, configuration, models, and media project. Record app region, LiveKit location or routing policy, provider route, and whether streams were warm. A VM or endpoint region is an experiment setting. Compare measured transport and provider timings before selecting it for latency.
