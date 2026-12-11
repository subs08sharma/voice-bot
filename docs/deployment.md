# Deployment

Build and run the single image on a Linux VM with credentials in a local `.env` file. Keep one Uvicorn worker so the registry and room ownership are process-local.

```sh
docker build -t voice-playground .
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 voice-playground
```

For a public demo, create a temporary VM, install Docker and Compose, point a DNS name at the VM, allow inbound 80/443, and set `DEMO_DOMAIN` plus `PUBLIC_ORIGIN=https://your-domain`. Start the application and Caddy from this checkout.

```sh
docker compose --profile https up -d --build
docker compose ps
curl -f "https://your-domain/health"
curl -f "https://your-domain/ready"
```

Caddy terminates TLS and proxies HTTP and WebSockets. The browser microphone needs a secure context on deployed hosts. The app host needs outbound access to LiveKit Cloud and the AI providers. Keep the app port bound to loopback or behind Caddy. The app defaults to trusting Uvicorn’s direct client address for rate limiting. Behind Compose, the proxy may appear as a shared client unless the operator configures the specific trusted proxy network for forwarded addresses. Keep the global creation cap enabled.

Set the local STT and Sonic concurrency budgets to the capacity available to this process. Ink-2 and Sonic share `CARTESIA_API_KEY` and use separate concurrency limits. For example, an otherwise idle Pro account can reserve three Sonic slots and twelve Ink-2 streams. [Cartesia concurrency limits](https://docs.cartesia.ai/use-the-api/concurrency-limits-and-timeouts)

Measure a short warm benchmark from the intended audience region, then run the same fixtures and revision with the same client location against the alternative VM region. Record the STT provider, the LiveKit project region policy and the provider account. When comparing Flux endpoints, set the Flux region explicitly. When finished, run `docker compose --profile https down`, destroy the temporary VM and associated billable volumes or addresses, remove the DNS record, and rotate temporary demo credentials.

Group rooms use the same image and a single worker. Size `MAX_GROUP_PARTICIPANTS` and `MAX_CONCURRENT_HUMANS` along with the per-provider STT limits. Each connected microphone consumes its own STT connection. WebRTC carries human-to-human audio directly through LiveKit Cloud. Run the group replay against the deployed image to verify mixed participant counts against the selected provider quotas.
