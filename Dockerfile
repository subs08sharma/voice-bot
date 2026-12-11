FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.14 AS uv
FROM python:3.12-slim-bookworm AS backend
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app/backend
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY backend/src/ src/
RUN uv sync --locked --no-dev

FROM python:3.12-slim-bookworm AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 libgomp1 libsndfile1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 voice-platform \
    && useradd --create-home --uid 10001 --gid voice-platform voice-platform
WORKDIR /app/backend
COPY --from=backend --chown=voice-platform:voice-platform /app/backend /app/backend
COPY --from=frontend --chown=voice-platform:voice-platform /build/dist /app/frontend/dist
ENV PATH="/app/backend/.venv/bin:${PATH}" FRONTEND_DIST=/app/frontend/dist \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 APP_PORT=8000
USER voice-platform
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ['APP_PORT']+'/health', timeout=3)"
CMD ["voice-platform"]
