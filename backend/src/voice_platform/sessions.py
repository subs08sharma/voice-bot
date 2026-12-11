import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import timedelta
from typing import Protocol

from livekit import api

from .config import SessionConfiguration, Settings, STTProvider
from .domain import (
    AgentDefinition,
    ConversationRoom,
    ConversationSession,
    DirectConversationStrategy,
    Participant,
)
from .telemetry import EventLog, Payload

log = logging.getLogger(__name__)
type History = list[dict[str, str]]


class SessionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class MediaService(Protocol):
    async def create(self, room: str) -> None: ...
    async def delete(self, room: str) -> None: ...
    def token(self, room: str, participant: Participant) -> str: ...


class LiveKitMedia:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client: api.LiveKitAPI | None = None

    def open(self):
        if (
            self.settings.livekit_url
            and self.settings.livekit_api_key.get_secret_value()
            and self.settings.livekit_api_secret.get_secret_value()
        ):
            self.client = api.LiveKitAPI(
                url=self.settings.livekit_url,
                api_key=self.settings.livekit_api_key.get_secret_value(),
                api_secret=self.settings.livekit_api_secret.get_secret_value(),
            )

    async def close(self):
        if self.client is not None:
            await self.client.aclose()

    async def create(self, room: str) -> None:
        if self.client is None:
            raise SessionError(503, "LiveKit Cloud credentials are required")
        async with asyncio.timeout(self.settings.provider_timeout_seconds):
            await self.client.room.create_room(
                api.CreateRoomRequest(
                    name=room, max_participants=2, empty_timeout=60, departure_timeout=30
                )
            )

    async def delete(self, room: str) -> None:
        if self.client is not None:
            async with asyncio.timeout(5):
                await self.client.room.delete_room(api.DeleteRoomRequest(room=room))

    def token(self, room: str, participant: Participant) -> str:
        return (
            api.AccessToken(
                self.settings.livekit_api_key.get_secret_value(),
                self.settings.livekit_api_secret.get_secret_value(),
            )
            .with_identity(participant.id)
            .with_name(participant.name)
            .with_ttl(timedelta(minutes=2))
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=room,
                    can_publish=True,
                    can_subscribe=True,
                    can_publish_data=False,
                    can_publish_sources=["microphone"],
                )
            )
            .to_jwt()
        )


class PipelineHandle(Protocol):
    task: asyncio.Task
    idle: bool

    async def ready(self) -> None: ...
    async def stop(self) -> None: ...
    def history(self) -> History: ...


type PipelineFactory = Callable[
    ["ConversationRuntime", SessionConfiguration, int, History], Awaitable[PipelineHandle]
]


class ConversationRuntime:
    def __init__(
        self,
        session: ConversationSession,
        capability: str,
        media: MediaService,
        settings: Settings,
        factory: PipelineFactory,
    ):
        self.session = session
        self.capability_digest = hashlib.sha256(capability.encode()).digest()
        self.settings = settings
        self.media = media
        self.factory = factory
        self.log = EventLog(session.id, settings.enable_metrics)
        self.human, self.agent = session.room.participants
        self.created_at = self.last_activity = time.monotonic()
        self.disconnected_at: float | None = None
        self.joined = False
        self.participant_connected = False
        self.state = "starting"
        self.agent_state = "listening"
        self.providers: dict[str, str] = {}
        self.transcript: deque[Payload] = deque(maxlen=60)
        self.partial = ""
        self.desired_configuration = session.agent.configuration
        self.desired_revision = 1
        self.configuration: SessionConfiguration | None = None
        self.revision = 0
        self.next_revision = 2
        self.configuration_status: Payload = {"state": "pending", "revision": 1}
        self.pending: tuple[SessionConfiguration, int, bool] | None = None
        self.rebuilding = False
        self.wake = asyncio.Event()
        self.close_reason: str | None = None
        self.task: asyncio.Task | None = None
        self.telemetry_clients = 0

    def authorized(self, capability: str) -> bool:
        return len(capability) <= 128 and hmac.compare_digest(
            self.capability_digest, hashlib.sha256(capability.encode()).digest()
        )

    def emit(
        self,
        kind: str,
        *,
        data: Payload | None = None,
        turn: str | None = None,
        generation: str | None = None,
        participant: str | None = None,
        revision: int | None = None,
        at_ms: float | None = None,
    ):
        self.log.emit(
            kind,
            self.revision if revision is None else revision,
            data=data,
            turn=turn,
            generation=generation,
            participant=participant,
            at_ms=at_ms,
        )

    def on_participant(self, connected: bool):
        self.participant_connected = connected
        self.joined |= connected
        self.disconnected_at = None if connected else time.monotonic()
        if connected:
            self.last_activity = time.monotonic()
        self.emit("media.participant", data={"connected": connected}, participant=self.human.id)
        self.wake.set()

    def snapshot(self) -> Payload:
        return {
            "session_id": self.session.id,
            "room": self.session.room.id,
            "participants": [asdict(person) for person in self.session.room.participants],
            "state": self.state,
            "agent_state": self.agent_state,
            "providers": self.providers.copy(),
            "human_connected": self.participant_connected,
            "revision": self.revision,
            "effective_revision": self.revision or None,
            "configuration": self.configuration.model_dump() if self.configuration else None,
            "desired_revision": self.desired_revision,
            "desired_configuration": self.desired_configuration.model_dump(),
            "configuration_status": self.configuration_status,
            "transcript": list(self.transcript),
            "partial": self.partial,
            "metrics": self.log.metrics.snapshot(),
            "cursor": self.log.seq,
        }

    def set_state(self, state: str, reason: str | None = None):
        self.state = state
        self.emit("session.state", data={"state": state, "reason": reason})

    def stage(self, config: SessionConfiguration, expected: int, *, reset=False) -> Payload:
        if self.close_reason or self.state != "active":
            raise SessionError(409, "Configuration changes require an active session")
        if self.pending or self.rebuilding or expected != self.revision:
            raise SessionError(409, "Configuration changed or an update is already pending")
        revision = self.next_revision
        self.next_revision += 1
        self.desired_configuration = config
        self.desired_revision = revision
        self.pending = (config, revision, reset)
        self.config_status("pending", revision, reset=reset)
        self.wake.set()
        return self.configuration_status

    def config_status(self, state: str, revision: int, **detail):
        self.configuration_status = {"state": state, "revision": revision, **detail}
        self.emit("configuration.status", data=self.configuration_status)

    def request_close(self, reason: str):
        if self.close_reason is None:
            self.close_reason = reason
            self.wake.set()

    def expiry(self, now: float) -> str | None:
        if now - self.created_at >= self.settings.max_session_duration_seconds:
            return "maximum_duration"
        if not self.joined and now - self.created_at >= self.settings.session_join_timeout_seconds:
            return "join_timeout"
        if (
            self.disconnected_at
            and now - self.disconnected_at >= self.settings.reconnect_grace_seconds
        ):
            return "disconnected"
        if self.joined and now - self.last_activity >= self.settings.session_idle_timeout_seconds:
            return "inactive"
        return None

    async def _start_pipeline(
        self, config: SessionConfiguration, revision: int, history: History
    ) -> PipelineHandle:
        self.providers.clear()
        handle = None
        try:
            async with asyncio.timeout(self.settings.provider_timeout_seconds):
                handle = await self.factory(self, config, revision, history)
                await handle.ready()
        except BaseException:
            if handle is not None:
                await handle.stop()
            raise
        return handle

    async def run(self):
        handle = None
        self.set_state("starting")
        try:
            self.config_status("applying", self.desired_revision)
            handle = await self._start_pipeline(
                self.desired_configuration, self.desired_revision, []
            )
            self.configuration = self.desired_configuration
            self.revision = self.desired_revision
            self.config_status("applied", self.revision)
            self.set_state("active")
            while not self.close_reason:
                expiry = self.expiry(time.monotonic())
                if expiry:
                    self.request_close(expiry)
                    break
                if handle.task.done():
                    raise RuntimeError("Pipeline ended")
                if self.pending and (handle.idle or self.pending[2]):
                    config, revision, reset = self.pending
                    self.pending = None
                    self.rebuilding = True
                    self.config_status("applying", revision, reset=reset)
                    history = handle.history()
                    await handle.stop()
                    try:
                        handle = await self._start_pipeline(
                            config, revision, [] if reset else history
                        )
                    except Exception:  # noqa: BLE001 - rollback any replacement pipeline failure
                        self.desired_configuration = self.configuration
                        self.desired_revision = self.revision
                        self.config_status("rolling_back", revision)
                        handle = await self._start_pipeline(
                            self.configuration, self.revision, history
                        )
                        self.config_status(
                            "failed",
                            revision,
                            reason="Provider confirmation failed. Restored the previous revision.",
                        )
                    else:
                        self.configuration = config
                        self.revision = revision
                        if reset:
                            self.transcript.clear()
                            self.partial = ""
                            self.emit("conversation.reset")
                        self.config_status("applied", revision, reset=reset)
                    finally:
                        self.rebuilding = False
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), 0.2)
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            self.request_close("shutdown")
            raise
        except Exception as exc:  # noqa: BLE001 - always report terminal runtime failures
            log.warning("Room %s pipeline stopped (%s)", self.session.id, type(exc).__name__)
            if self.configuration_status["state"] in ("applying", "rolling_back"):
                self.config_status(
                    "failed",
                    self.configuration_status["revision"],
                    reason="Provider confirmation or recovery failed",
                )
            self.emit(
                "provider.error",
                data={
                    "message": "Voice pipeline stopped. Check provider credentials, region and quotas, then join again."
                },
            )
            self.set_state("failed", "pipeline_failed")
            # Let the browser receive the terminal reason before removing the room.
            try:
                await asyncio.wait_for(self.wake.wait(), 1)
            except TimeoutError:
                pass
        finally:
            try:
                if handle is not None:
                    await handle.stop()
            finally:
                self.set_state("closed", self.close_reason or "pipeline_failed")


class LocalSessionAllocator:
    def __init__(self):
        self.sessions: dict[str, ConversationRuntime] = {}


class SessionManager:
    def __init__(
        self,
        settings: Settings,
        defaults: SessionConfiguration,
        media: MediaService,
        factory: PipelineFactory,
        allocator: LocalSessionAllocator | None = None,
    ):
        self.settings, self.defaults, self.media, self.factory = settings, defaults, media, factory
        self.allocator = allocator or LocalSessionAllocator()
        self.created: deque[tuple[float, str]] = deque()
        self.closed = False
        self.startups: set[asyncio.Task] = set()

    def validate(self, config: SessionConfiguration):
        try:
            self.settings.validate_llm(config)
        except ValueError as exc:
            raise SessionError(422, str(exc)) from None
        if (
            config.tts_voice_id or self.defaults.tts_voice_id
        ) and config.tts_voice_id not in self.settings.voices(self.defaults):
            raise SessionError(422, "Choose a voice enabled for this deployment")

    def _check_stt_capacity(
        self, provider: STTProvider, current: ConversationRuntime | None = None
    ):
        missing = self.settings.missing_stt(provider)
        if missing:
            raise SessionError(503, f"{provider.title()} STT requires {missing[0]} on the server")
        rooms = sum(
            runtime is not current
            and (
                runtime.desired_configuration.stt.provider == provider
                or (
                    runtime.configuration is not None
                    and runtime.configuration.stt.provider == provider
                )
            )
            for runtime in self.allocator.sessions.values()
        )
        if rooms >= self.settings.stt_limit(provider):
            raise SessionError(503, f"All {provider.title()} transcription slots are busy")

    def configure(self, runtime: ConversationRuntime, config: SessionConfiguration, expected: int):
        self.validate(config)
        self._check_stt_capacity(config.stt.provider, current=runtime)
        return runtime.stage(config, expected)

    def _admit(self, client: str, provider: STTProvider):
        now = time.monotonic()
        while self.created and now - self.created[0][0] >= 60:
            self.created.popleft()
        if (
            len(self.created) >= self.settings.session_creations_per_minute
            or sum(ip == client for _, ip in self.created)
            >= self.settings.session_creations_per_minute_per_ip
        ):
            raise SessionError(429, "Session creation rate limit reached. Try again in a minute.")
        if self.closed or len(self.allocator.sessions) >= self.settings.room_limit:
            raise SessionError(503, "All voice sessions are busy. Try again shortly.")
        self._check_stt_capacity(provider)
        self.created.append((now, client))

    async def create(self, client: str, config: SessionConfiguration) -> Payload:
        self.validate(config)
        self._admit(client, config.stt.provider)
        session_id = secrets.token_urlsafe(18)
        capability = secrets.token_urlsafe(32)
        human = Participant(f"human-{session_id}", "human", "You")
        agent = Participant(f"agent-{session_id}", "agent", "Voice agent")
        room = ConversationRoom(f"voice-{session_id}", (human, agent))
        DirectConversationStrategy().validate(room)
        session = ConversationSession(session_id, room, AgentDefinition(agent, config))
        runtime = ConversationRuntime(session, capability, self.media, self.settings, self.factory)
        self.allocator.sessions[session_id] = runtime
        startup = asyncio.current_task()
        self.startups.add(startup)
        try:
            await self.media.create(room.id)
            if self.closed:
                raise SessionError(503, "The application is shutting down")
            token = self.media.token(room.id, human)
            runtime.task = asyncio.create_task(self._run(runtime), name=f"room-{session_id}")
        except BaseException:
            await self._remove(runtime)
            raise
        finally:
            self.startups.discard(startup)
        return {
            "session_id": session_id,
            "capability": capability,
            "room": room.id,
            "url": self.settings.livekit_url,
            "token": token,
            "human_id": human.id,
            "agent_id": agent.id,
        }

    def get(self, session_id: str, capability: str) -> ConversationRuntime:
        runtime = self.allocator.sessions.get(session_id)
        if runtime is None or not runtime.authorized(capability):
            raise SessionError(404, "Session unavailable")
        return runtime

    async def _run(self, runtime: ConversationRuntime):
        try:
            await runtime.run()
        finally:
            await self._remove(runtime)

    async def _remove(self, runtime: ConversationRuntime):
        try:
            await self.media.delete(runtime.session.room.id)
        except Exception as exc:  # noqa: BLE001 - registry must release capacity even on provider failure
            log.warning("Room cleanup failed (%s)", type(exc).__name__)
        finally:
            self.allocator.sessions.pop(runtime.session.id, None)
            runtime.transcript.clear()
            runtime.log.events.clear()
            runtime.log.metrics.turns.clear()
            runtime.partial = ""

    async def shutdown(self):
        self.closed = True
        startups = tuple(self.startups)
        for task in startups:
            task.cancel()
        for runtime in list(self.allocator.sessions.values()):
            runtime.request_close("shutdown")
        tasks = [runtime.task for runtime in self.allocator.sessions.values() if runtime.task]
        for task in tasks:
            task.cancel()
        if tasks or startups:
            await asyncio.gather(*tasks, *startups, return_exceptions=True)
        if self.allocator.sessions:
            await asyncio.gather(
                *(self._remove(runtime) for runtime in list(self.allocator.sessions.values()))
            )
