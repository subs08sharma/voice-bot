# Voice AI Playground

A real-time, one-human-to-one-agent conversation playground for comparing baseline and eager OpenRouter inference. Cartesia Ink-2 is the default speech recognizer, and Deepgram Flux is selectable. LiveKit Cloud carries microphone and agent audio. FastAPI manages sessions and streams diagnostics to a React browser client.

## Quick start

Install Python 3.12, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Node.js 22. Copy the example environment file to `.env` in the repository root. Supply the LiveKit Cloud URL, API key and secret, an OpenRouter API key, a Cartesia API key and an accessible Cartesia voice ID. One Cartesia key serves Ink-2 and Sonic. Supply `DEEPGRAM_API_KEY` only to enable Flux. The default configuration uses Ink-2 Balanced and `openai/gpt-oss-20b`.

```sh
cp .env.example .env
cd backend
uv sync --locked
uv run voice-platform
```

In a second terminal, from the repository root:

```sh
cd frontend
npm ci
npm run dev
```

Open the URL printed by Vite, usually `http://localhost:5173`. Click **Join conversation**, allow microphone access and ask a question. Switch to **Baseline**, apply it after the current turn, and compare the next turns in the diagnostics. A second tab starts an independent room. The configuration panel can export the exact settings for benchmark replay.

`/health` checks process liveness. `/ready` reports whether the server has its required configuration. Credential and quota verification occurs when the media and provider connections open. The browser supports playback unlock if its autoplay policy blocks remote audio.

## Tests, build and replay

```sh
cd backend
uv run --locked pytest
uv run --locked ruff check src tests
uv run --locked voice-benchmark --scene short --preset both --upstream-provider groq
```

```sh
cd frontend
npm run lint
npm run typecheck
npm test
npm run build
```

From the root, `docker compose up --build` serves the compiled UI and API together at `http://localhost:8000`. The replay CLI uses LiveKit by default and requires the running application. Use `--mode pipeline` for a transport-free run. Both modes pin one OpenRouter upstream and disable fallback. Benchmark calls consume provider usage. See [Benchmarking](docs/benchmarking.md) for the manifest, expected reports and opt-in provider smoke test.

## Repository

| Path | Purpose |
| --- | --- |
| `backend/src/voice_platform/` | API, admission, room lifecycle, provider adapters, policies and metrics |
| `backend/tests/` | Credential-free deterministic tests and an opt-in provider smoke test |
| `frontend/` | TypeScript playground, LiveKit JS client and diagnostic charts |
| `benchmarks/fixtures/` | Annotated synthetic audio and fixture generator |
| `infrastructure/` | Optional HTTPS proxy |
| `docs/` | Implementation, operations and extension references |

[Architecture](docs/architecture.md) · [Conversation lifecycle](docs/conversation-lifecycle.md) · [Configuration](docs/configuration.md) · [Metrics](docs/latency-and-metrics.md) · [Deployment](docs/deployment.md) · [Extensibility](docs/extensibility.md) · [Decisions](docs/decisions.md) · [Limitations](docs/limitations.md)

The 500 ms meaningful-response target is an experiment goal. Use comparable measured run outputs for any performance claim.

## Group rooms

Use **Create group**, enter a display name, and share the room invite with the other participants. Up to four humans can join by default. Name the agent in conversation or use **Address agent** before speaking. Hosts can change room settings or end the room for everyone. The [group architecture and lifecycle](docs/group-conversations.md) cover speaker attribution, floor policy, speculation, resource budgets, and diagnostics. [Group replay instructions](docs/benchmarking.md#group-replay) describe the annotated LiveKit benchmarks.
