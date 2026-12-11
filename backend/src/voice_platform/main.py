import asyncio
import logging
import sys
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from fastapi import Body, FastAPI, Header, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .config import (
    MODELS,
    PHRASES,
    TURN_PRESETS,
    SessionConfiguration,
    SessionDefaults,
    Settings,
    default_stt,
)
from .pipeline import AcknowledgementCache, build_pipeline
from .sessions import GroupRoomRuntime, LiveKitMedia, SessionError, SessionManager
from .voices import CartesiaVoiceCatalog, Voice

log = logging.getLogger(__name__)
Authorization = Annotated[str, Header(max_length=160)]
DisplayName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[^\p{Cc}\p{Cf}]+$"
    ),
]


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["direct", "group"] = "direct"
    configuration: SessionConfiguration | None = None
    display_name: DisplayName = "Host"


class JoinRoom(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invite: str = Field(min_length=20, max_length=64)
    display_name: DisplayName


class ConfigurationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    configuration: SessionConfiguration


class ResetRequest(BaseModel):
    expected_revision: int = Field(ge=1)


class RequestSizeLimit:
    def __init__(self, app, limit: int = 16384):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PATCH"):
            await self.app(scope, receive, send)
            return
        collected = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            collected.extend(message.get("body", b""))
            if len(collected) > self.limit:
                response = JSONResponse({"detail": "Request body exceeds 16 KiB"}, status_code=413)
                await response(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        async def read_body():
            nonlocal collected
            if collected is None:
                return await receive()
            body = bytes(collected)
            collected = None
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, read_body, send)


def capability(header: str) -> str:
    scheme, _, value = header.partition(" ")
    return value if scheme.lower() == "bearer" else ""


def create_app(settings=None, defaults=None, media=None, pipeline_factory=None, voice_catalog=None):
    settings = settings or Settings()
    defaults = (
        defaults
        if defaults is not None
        else SessionConfiguration.model_validate(SessionDefaults().model_dump())
    )
    missing = settings.missing(defaults)
    production_media = media is None
    media = media if media is not None else LiveKitMedia(settings)
    cache = AcknowledgementCache()

    async def factory(runtime, config, revision, history):
        if isinstance(runtime, GroupRoomRuntime):
            from .group_pipeline import build_group_pipeline

            return await build_group_pipeline(runtime, config, revision, cache)
        return await build_pipeline(runtime, config, revision, history, cache)

    catalog = voice_catalog or CartesiaVoiceCatalog(settings.cartesia_api_key.get_secret_value())
    manager = SessionManager(
        settings, defaults, media, pipeline_factory or factory, voice_catalog=catalog
    )
    manager.validate(defaults)

    @asynccontextmanager
    async def lifespan(_app):
        if production_media:
            media.open()
        try:
            yield
        finally:
            await manager.shutdown()
            if production_media:
                await media.close()

    app = FastAPI(title="Voice AI playground", version="1.0", lifespan=lifespan)
    app.add_middleware(RequestSizeLimit)
    app.state.manager = manager

    @app.exception_handler(SessionError)
    async def session_error(_request, exc):
        headers = {"Retry-After": "60"} if exc.status == 429 else None
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc):
        entries = [{"loc": item["loc"], "msg": item["msg"]} for item in exc.errors()]
        return JSONResponse({"detail": entries}, status_code=422)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        status = "ready" if not missing else "credentials_required"
        return JSONResponse(
            {"status": status, "missing": missing}, status_code=503 if missing else 200
        )

    @app.get("/api/config/defaults")
    async def api_defaults():
        return defaults.model_dump()

    @app.get("/api/config/voices")
    async def voices():
        await catalog.refresh()
        defaults_by_id = {
            voice: Voice(id=voice, name="Default voice" if voice == defaults.tts_voice_id else voice)
            for voice in settings.voices(defaults)
        }
        available = defaults_by_id | catalog.voices
        return {
            "status": catalog.status,
            "voices": [
                voice.model_copy(
                    update={
                        "preview_url": f"/api/config/voices/{quote(voice.id, safe='')}/preview"
                        if voice.preview_url
                        else None
                    }
                )
                for voice in available.values()
            ],
        }

    @app.get("/api/config/voices/{voice_id}/preview")
    async def voice_preview(voice_id: str):
        try:
            sample = await catalog.preview(voice_id)
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise SessionError(502, "Cartesia voice preview unavailable") from None
        if sample is None:
            raise SessionError(404, "Voice preview unavailable")
        media_type, audio = sample
        return Response(
            audio,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=900", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/config/capabilities")
    async def capabilities():
        return {
            "models": {model: MODELS[model] for model in settings.llm_models},
            "llm_backend": settings.llm_backend,
            "upstream_providers": settings.openrouter_providers
            if settings.llm_backend == "openrouter"
            else (),
            "stt_providers": {
                provider: {
                    "defaults": (
                        defaults.stt if defaults.stt.provider == provider else default_stt(provider)
                    ).model_dump(),
                    "presets": presets,
                    "missing": settings.missing_stt(provider),
                    "stream_limit": settings.stt_limit(provider),
                }
                for provider, presets in TURN_PRESETS.items()
            },
            "voices": settings.voices(defaults),
            "acknowledgements": PHRASES,
            "modes": ["direct", "group"],
            "max_group_participants": settings.max_group_participants,
            "missing": settings.missing_shared(defaults),
            "room_limit": settings.room_limit,
            "metrics": settings.enable_metrics,
            "events": settings.enable_event_stream,
            "stt_region": settings.stt_region,
            "config_schema": SessionConfiguration.model_json_schema(),
            "update_mode": "idle_reconnect",
        }

    @app.post("/api/sessions", status_code=201)
    async def create_session(
        request: Request, body: Annotated[CreateSession | None, Body()] = None
    ):
        body = body or CreateSession()
        config = body.configuration or defaults
        required = settings.missing(config)
        if required:
            raise SessionError(503, "Configure " + ", ".join(required) + " on the server")
        try:
            result = await manager.create(
                request.client.host if request.client else "unknown",
                config,
                mode=body.mode,
                display_name=body.display_name,
            )
        except SessionError:
            raise
        except Exception as exc:  # noqa: BLE001 - external MediaService errors are private
            log.warning("Session startup failed (%s)", type(exc).__name__)
            raise SessionError(
                502, "LiveKit room creation failed. Check deployment settings."
            ) from None
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/join", status_code=201)
    async def join_session(request: Request, body: JoinRoom):
        result = manager.join(
            request.client.host if request.client else "unknown", body.invite, body.display_name
        )
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    def group_member(session_id, authorization):
        key = capability(authorization)
        runtime = manager.get(session_id, key)
        if not isinstance(runtime, GroupRoomRuntime):
            raise SessionError(404, "Group room unavailable")
        return runtime, runtime.participant_for(key)

    @app.post("/api/sessions/{session_id}/reconnect")
    async def reconnect(session_id: str, authorization: Authorization = ""):
        runtime, member = group_member(session_id, authorization)
        if runtime.close_reason or (
            member.deadline and member.deadline <= asyncio.get_running_loop().time()
        ):
            raise SessionError(404, "Session unavailable")
        return JSONResponse(
            manager.connection(runtime, member.person, capability(authorization)),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/sessions/{session_id}/address", status_code=202)
    async def address_agent(session_id: str, authorization: Authorization = ""):
        runtime, member = group_member(session_id, authorization)
        if (
            not member.connected
            or not runtime.coordinator
            or not runtime.coordinator.invite(member.person.id)
        ):
            raise SessionError(409, "The participant stream is unavailable")
        return {"state": "addressed"}

    @app.delete("/api/sessions/{session_id}/participant", status_code=202)
    async def leave_room(session_id: str, authorization: Authorization = ""):
        runtime, member = group_member(session_id, authorization)
        runtime.leave(member.person.id)
        return {"state": "left"}

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str, authorization: Authorization = ""):
        runtime = manager.get(session_id, capability(authorization))
        return JSONResponse(runtime.snapshot(), headers={"Cache-Control": "no-store"})

    @app.patch("/api/sessions/{session_id}/config", status_code=202)
    async def configure(
        session_id: str, body: ConfigurationUpdate, authorization: Authorization = ""
    ):
        runtime = manager.get(session_id, capability(authorization), host=True)
        try:
            return await manager.configure(runtime, body.configuration, body.expected_revision)
        except SessionError:
            runtime.emit(
                "configuration.status", data={"state": "rejected", "revision": runtime.revision}
            )
            raise

    @app.post("/api/sessions/{session_id}/reset", status_code=202)
    async def reset(session_id: str, body: ResetRequest, authorization: Authorization = ""):
        runtime = manager.get(session_id, capability(authorization), host=True)
        if runtime.configuration is None:
            raise SessionError(409, "Reset requires an effective configuration")
        return runtime.stage(runtime.configuration, body.expected_revision, reset=True)

    @app.delete("/api/sessions/{session_id}", status_code=202)
    async def delete_session(session_id: str, authorization: Authorization = ""):
        manager.get(session_id, capability(authorization), host=True).request_close("user_left")
        return {"state": "closing"}

    @app.websocket("/api/sessions/{session_id}/events")
    async def events(websocket: WebSocket, session_id: str):
        origin = websocket.headers.get("origin")
        if origin:
            expected = settings.public_origin
            if expected:
                allowed = origin == expected
            else:
                allowed = urlsplit(origin).netloc == websocket.headers.get("host")
            if not allowed:
                await websocket.close(code=1008)
                return
        await websocket.accept()
        try:
            hello = await asyncio.wait_for(websocket.receive_json(), 3)
            key = hello.get("capability") if isinstance(hello, dict) else None
            runtime = manager.get(session_id, key if isinstance(key, str) else "")
            if runtime.telemetry_clients >= runtime.telemetry_limit:
                await websocket.close(code=1013)
                return
        except WebSocketDisconnect:
            return
        except (SessionError, TimeoutError, ValueError):
            await websocket.close(code=1008)
            return
        runtime.telemetry_clients += 1

        async def send(body):
            await asyncio.wait_for(websocket.send_json(body), 2)

        cursor = -1
        draft_signal = None
        receive = asyncio.create_task(websocket.receive_text())
        try:
            while True:
                if cursor != runtime.log.seq or draft_signal is not runtime.draft_signal:
                    batch = runtime.log.after(cursor) if settings.enable_event_stream else []
                    cursor = runtime.log.seq
                    draft_signal = runtime.draft_signal
                    await send(
                        {
                            "version": 1,
                            "type": "snapshot",
                            "snapshot": runtime.snapshot(),
                            "events": batch[-128:],
                        }
                    )
                if runtime.state == "closed" or not runtime.authorized(key):
                    await websocket.close()
                    return
                changed = asyncio.create_task(draft_signal.wait())
                try:
                    done, _ = await asyncio.wait(
                        (receive, changed), timeout=0.35, return_when=asyncio.FIRST_COMPLETED
                    )
                    if receive in done:
                        receive.result()
                        receive = asyncio.create_task(websocket.receive_text())
                    if changed in done:
                        await asyncio.sleep(0.07)
                finally:
                    changed.cancel()
                    with suppress(asyncio.CancelledError):
                        await asyncio.gather(changed, return_exceptions=True)
        except (WebSocketDisconnect, TimeoutError, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            receive.cancel()
            runtime.telemetry_clients -= 1
            with suppress(asyncio.CancelledError):
                await asyncio.gather(receive, return_exceptions=True)

    dist = settings.frontend_dist.resolve()
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.split("/")[0] in {"api", "health", "ready", "assets"}:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        static_file = (dist / path).resolve()
        if static_file.is_relative_to(dist) and static_file.is_file():
            return FileResponse(static_file)
        index = dist / "index.html"
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return JSONResponse(
            {"detail": "Start Vite in frontend/ or build the browser bundle."}, status_code=404
        )

    return app


def app_factory():
    settings = Settings()
    logger.remove()
    # SDK logs may include provider response bodies or conversations.
    logger.disable("pipecat")
    logger.add(sys.stderr, level=settings.log_level)
    return create_app(settings)


def run():
    settings = Settings()
    uvicorn.run(
        "voice_platform.main:app_factory",
        factory=True,
        host=settings.app_host,
        port=settings.app_port,
        workers=1,
        timeout_graceful_shutdown=12,
        log_level=settings.log_level.lower(),
        ws_max_size=8192,
        ws_max_queue=4,
    )


if __name__ == "__main__":
    run()
