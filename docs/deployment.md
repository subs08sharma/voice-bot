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

Measure a short warm benchmark from the intended audience region, then run the same fixtures and revision with the same client location against the alternative VM region. Vary the Flux region explicitly and record the LiveKit project region policy and provider account. When finished, run `docker compose --profile https down`, destroy the temporary VM and associated billable volumes or addresses, remove the DNS record, and rotate temporary demo credentials.
