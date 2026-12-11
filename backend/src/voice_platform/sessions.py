import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Protocol

from livekit import api

from .config import SessionConfiguration, Settings, STTProvider
from .domain import (
    AgentDefinition,
    ConversationRoom,
    ConversationSession,
    DirectConversationStrategy,
    GroupConversationStrategy,
    Participant,
)
from .telemetry import EventLog, Payload
from .voices import CartesiaVoiceCatalog

log = logging.getLogger(__name__)
type History = list[dict[str, str]]


class SessionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class MediaService(Protocol):
    async def create(self, room: str) -> None: ...
    async def create_group(self, room: str, max_humans: int) -> None: ...
    async def remove_participant(self, room: str, participant: str) -> None: ...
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
        await self.create_group(room, 1)

    async def create_group(self, room: str, max_humans: int) -> None:
        if self.client is None:
            raise SessionError(503, "LiveKit Cloud credentials are required")
        async with asyncio.timeout(self.settings.provider_timeout_seconds):
            await self.client.room.create_room(
                api.CreateRoomRequest(
                    name=room,
                    max_participants=max_humans + 1,
                    empty_timeout=60,
                    departure_timeout=30,
                )
            )

    async def remove_participant(self, room: str, participant: str) -> None:
        if self.client is not None:
            async with asyncio.timeout(5):
                await self.client.room.remove_participant(
                    api.RoomParticipantIdentity(room=room, identity=participant)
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
        self.assistant_draft: Payload | None = None
        self.draft_signal = asyncio.Event()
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

    @property
    def human_slots(self) -> int:
        return 1

    @property
    def telemetry_limit(self) -> int:
        return 3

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

    def append_assistant_draft(self, generation: str, turn: str, text: str) -> None:
        draft = self.assistant_draft
        previous = draft["text"] if draft and draft["generation_id"] == generation else ""
        next_text = (previous + text)[:6000]
        if next_text != previous and next_text.strip():
            self.assistant_draft = {"generation_id": generation, "turn_id": turn, "text": next_text}
            self.notify_draft()

    def clear_assistant_draft(self, generation: str | None = None) -> None:
        if self.assistant_draft and (
            generation is None or self.assistant_draft["generation_id"] == generation
        ):
            self.assistant_draft = None
            self.notify_draft()

    def notify_draft(self) -> None:
        self.draft_signal.set()
        self.draft_signal = asyncio.Event()

    def snapshot(self) -> Payload:
        return {
            "session_id": self.session.id,
            "server_at_ms": time.monotonic() * 1000,
            "room": self.session.room.id,
            "mode": self.session.room.mode,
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
            "assistant_draft": self.assistant_draft,
            "partial": self.partial,
            "metrics": self.log.metrics.snapshot(),
            "cursor": self.log.seq,
        }

    def set_state(self, state: str, reason: str | None = None):
        self.state = state
        if state in ("closed", "failed"):
            self.clear_assistant_draft()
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

    def activate(self, handle: PipelineHandle, *, reset: bool = False):
        if reset:
            self.clear_assistant_draft()
            self.transcript.clear()
            self.partial = ""
            self.emit("conversation.reset")
        self.config_status("applied", self.revision, **({"reset": True} if reset else {}))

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
            self.activate(handle)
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
                        self.activate(handle)
                        self.config_status(
                            "failed",
                            revision,
                            reason="Provider confirmation failed. Restored the previous revision.",
                        )
                    else:
                        self.configuration = config
                        self.revision = revision
                        self.activate(handle, reset=reset)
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


@dataclass(slots=True)
class RoomHuman:
    person: Participant
    capability_digest: bytes
    deadline: float | None
    connected: bool = False
    muted: bool = False


class GroupRoomRuntime(ConversationRuntime):
    def __init__(self, session, capability, media, settings, factory):
        super().__init__(session, capability, media, settings, factory)
        self.invite = secrets.token_urlsafe(24)
        self.humans: dict[str, RoomHuman] = {}
        self.add(self.human, capability)
        self.coordinator = None
        self.router = None
        self.context_revision = 0
        self.history_entries: deque[Payload] = deque(maxlen=120)
        self.departures: set[asyncio.Task] = set()
        self.retiring_humans: set[asyncio.Task] = set()

    @property
    def human_slots(self) -> int:
        return len(self.humans) + sum(not task.done() for task in self.retiring_humans)

    @property
    def telemetry_limit(self) -> int:
        return 2 * self.settings.max_group_participants + 1

    def add(self, person: Participant, capability: str):
        self.humans[person.id] = RoomHuman(
            person,
            hashlib.sha256(capability.encode()).digest(),
            time.monotonic() + self.settings.session_join_timeout_seconds,
        )
        self.emit("room.admitted", participant=person.id)

    def participant_for(self, capability: str) -> RoomHuman | None:
        if not capability or len(capability) > 128:
            return None
        digest = hashlib.sha256(capability.encode()).digest()
        return next(
            (
                entry
                for entry in self.humans.values()
                if hmac.compare_digest(entry.capability_digest, digest)
            ),
            None,
        )

    def authorized(self, capability: str) -> bool:
        return self.participant_for(capability) is not None

    def media_participant(self, identity: str, connected: bool):
        entry = self.humans.get(identity)
        if entry is None or entry.connected == connected:
            return
        now = time.monotonic()
        entry.connected = connected
        entry.deadline = None if connected else now + self.settings.reconnect_grace_seconds
        if connected:
            self.last_activity = now
        self.joined |= connected
        self.participant_connected = any(item.connected for item in self.humans.values())
        self.disconnected_at = None if self.participant_connected else now
        self.emit("media.participant", data={"connected": connected}, participant=identity)
        self.wake.set()

    def leave(self, identity: str, *, expired: bool = False):
        entry = self.humans.get(identity)
        if entry is None:
            return
        self.media_participant(identity, False)
        self.humans.pop(identity)
        if self.router:
            retiring = self.router.depart(identity)
            if retiring:
                self.retiring_humans.add(retiring)
                retiring.add_done_callback(self.retiring_humans.discard)
        self.emit("room.departed", participant=identity, data={"expired": expired})
        self.wake.set()
        if not expired or self.joined:
            task = asyncio.create_task(self._remove_media(identity))
            self.departures.add(task)
            task.add_done_callback(self.departures.discard)

    async def _remove_media(self, identity: str):
        try:
            await self.media.remove_participant(self.session.room.id, identity)
        except Exception as exc:  # noqa: BLE001 - media may already be disconnected
            log.debug("Participant media removal ended (%s)", type(exc).__name__)

    def expiry(self, now: float) -> str | None:
        for identity, entry in list(self.humans.items()):
            if entry.deadline is not None and now >= entry.deadline:
                self.leave(identity, expired=True)
        if now - self.created_at >= self.settings.max_session_duration_seconds:
            return "maximum_duration"
        if not self.humans:
            return "empty_room"
        if (
            self.participant_connected
            and now - self.last_activity >= self.settings.session_idle_timeout_seconds
        ):
            return "inactive"
        return None

    def activate(self, handle, *, reset=False):
        if reset:
            self.clear_assistant_draft()
            self.history_entries.clear()
            self.transcript.clear()
            self.context_revision += 1
            self.emit("conversation.reset")
        if hasattr(handle, "activate_group"):
            handle.activate_group()
            self.refresh_configuration()
        else:
            self.config_status("applied", self.revision)

    def refresh_configuration(self):
        if self.router is None or self.pending or self.router.revision != self.revision:
            return
        if (
            self.configuration_status["state"] == "applying"
            and self.configuration_status["revision"] != self.revision
        ):
            return
        waiting = self.pending_streams()
        state = "partial" if waiting else "applied"
        detail = {"pending_participants": waiting} if waiting else {}
        if self.configuration_status.get("state") not in ("failed", "rolling_back") and (
            self.configuration_status != {"state": state, "revision": self.revision, **detail}
        ):
            self.config_status(state, self.revision, **detail)

    def pending_streams(self):
        streams = self.coordinator.streams if self.coordinator else {}
        return [
            identity
            for identity, entry in self.humans.items()
            if entry.connected
            and (identity not in streams or streams[identity].status != "connected")
        ]

    def snapshot(self) -> Payload:
        result = super().snapshot()
        result["mode"] = "group"
        result["participants"] = [
            {
                **asdict(entry.person),
                "connected": entry.connected,
                "muted": entry.muted,
                "host": entry.person.id == self.human.id,
            }
            for entry in self.humans.values()
        ] + [
            {
                **asdict(self.agent),
                "name": (self.configuration or self.desired_configuration).group.agent_name,
            }
        ]
        result["group"] = self.coordinator.snapshot() if self.coordinator else None
        if self.pending_streams():
            result["effective_revision"] = None
        return result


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
        voice_catalog: CartesiaVoiceCatalog | None = None,
    ):
        self.settings, self.defaults, self.media, self.factory = settings, defaults, media, factory
        self.allocator = allocator or LocalSessionAllocator()
        self.voice_catalog = voice_catalog
        self.created: deque[tuple[float, str]] = deque()
        self.join_attempts: deque[tuple[float, str]] = deque()
        self.closed = False
        self.startups: set[asyncio.Task] = set()
        self.invites: dict[str, GroupRoomRuntime] = {}

    def validate(self, config: SessionConfiguration):
        try:
            self.settings.validate_llm(config)
        except ValueError as exc:
            raise SessionError(422, str(exc)) from None
        if (
            config.tts_voice_id or self.defaults.tts_voice_id
        ) and (
            config.tts_voice_id not in self.settings.voices(self.defaults)
            and (self.voice_catalog is None or config.tts_voice_id not in self.voice_catalog.voices)
        ):
            raise SessionError(422, "Choose a voice enabled for this deployment")

    async def _refresh_voice(self, voice: str):
        if self.voice_catalog and voice and voice not in self.settings.voices(self.defaults):
            await self.voice_catalog.refresh()

    def _check_stt_capacity(
        self, provider: STTProvider, current: ConversationRuntime | None = None, slots: int = 1
    ):
        missing = self.settings.missing_stt(provider)
        if missing:
            raise SessionError(503, f"{provider.title()} STT requires {missing[0]} on the server")
        used = sum(
            runtime.human_slots
            for runtime in self.allocator.sessions.values()
            if runtime is not current
            and (
                runtime.desired_configuration.stt.provider == provider
                or (
                    runtime.configuration is not None
                    and runtime.configuration.stt.provider == provider
                )
            )
        )
        if used + slots > self.settings.stt_limit(provider):
            raise SessionError(503, f"All {provider.title()} transcription slots are busy")

    async def configure(
        self, runtime: ConversationRuntime, config: SessionConfiguration, expected: int
    ):
        await self._refresh_voice(config.tts_voice_id)
        self.validate(config)
        self._check_stt_capacity(config.stt.provider, current=runtime, slots=runtime.human_slots)
        return runtime.stage(config, expected)

    def _rate(self, client: str, events: deque[tuple[float, str]], total: int, per_ip: int):
        now = time.monotonic()
        while events and now - events[0][0] >= 60:
            events.popleft()
        if len(events) >= total or sum(ip == client for _, ip in events) >= per_ip:
            raise SessionError(429, "Room admission rate limit reached. Try again in a minute.")
        return now, client

    def _admit_human(self):
        if (
            self.closed
            or sum(runtime.human_slots for runtime in self.allocator.sessions.values())
            >= self.settings.max_concurrent_humans
        ):
            raise SessionError(503, "All human participant slots are busy")

    def _admit(self, client: str, provider: STTProvider):
        created = self._rate(
            client,
            self.created,
            self.settings.session_creations_per_minute,
            self.settings.session_creations_per_minute_per_ip,
        )
        if self.closed or len(self.allocator.sessions) >= self.settings.room_limit:
            raise SessionError(503, "All voice sessions are busy. Try again shortly.")
        self._admit_human()
        self._check_stt_capacity(provider)
        self.created.append(created)

    async def create(
        self, client: str, config: SessionConfiguration, *, mode="direct", display_name="You"
    ) -> Payload:
        await self._refresh_voice(config.tts_voice_id)
        self.validate(config)
        self._admit(client, config.stt.provider)
        session_id = secrets.token_urlsafe(18)
        capability = secrets.token_urlsafe(32)
        group = mode == "group"
        human = Participant(f"human-{session_id}", "human", display_name if group else "You")
        agent = Participant(
            f"agent-{session_id}", "agent", config.group.agent_name if group else "Voice agent"
        )
        room = ConversationRoom(f"voice-{session_id}", (human, agent), mode)
        strategy = (
            GroupConversationStrategy(self.settings.max_group_participants)
            if group
            else DirectConversationStrategy()
        )
        strategy.validate(room)
        session = ConversationSession(session_id, room, AgentDefinition(agent, config))
        runtime_type = GroupRoomRuntime if group else ConversationRuntime
        runtime = runtime_type(session, capability, self.media, self.settings, self.factory)
        self.allocator.sessions[session_id] = runtime
        startup = asyncio.current_task()
        self.startups.add(startup)
        try:
            if group:
                await self.media.create_group(room.id, self.settings.max_group_participants)
            else:
                await self.media.create(room.id)
            if self.closed:
                raise SessionError(503, "The application is shutting down")
            token = self.media.token(room.id, human)
            runtime.task = asyncio.create_task(self._run(runtime), name=f"room-{session_id}")
            if group:
                self.invites[runtime.invite] = runtime
        except BaseException:
            await self._remove(runtime)
            raise
        finally:
            self.startups.discard(startup)
        return self.connection(runtime, human, capability, token=token)

    def connection(self, runtime, human, capability, *, token=None):
        group = isinstance(runtime, GroupRoomRuntime)
        return {
            "session_id": runtime.session.id,
            "capability": capability,
            "room": runtime.session.room.id,
            "url": self.settings.livekit_url,
            "token": token or self.media.token(runtime.session.room.id, human),
            "human_id": human.id,
            "agent_id": runtime.agent.id,
            "mode": runtime.session.room.mode,
            "host": human.id == runtime.human.id,
            **({"invite": runtime.invite} if group and human.id == runtime.human.id else {}),
        }

    def join(self, client: str, invite: str, name: str) -> Payload:
        self.join_attempts.append(
            self._rate(
                client,
                self.join_attempts,
                self.settings.group_joins_per_minute,
                self.settings.group_joins_per_minute_per_ip,
            )
        )
        runtime = self.invites.get(invite)
        if runtime is None or runtime.close_reason or runtime.state in ("failed", "closed"):
            raise SessionError(404, "Room invite unavailable")
        if runtime.human_slots >= self.settings.max_group_participants:
            raise SessionError(409, "The room is full")
        self._admit_human()
        providers = {runtime.desired_configuration.stt.provider}
        if runtime.configuration:
            providers.add(runtime.configuration.stt.provider)
        for provider in providers:
            self._check_stt_capacity(provider, current=runtime, slots=runtime.human_slots + 1)
        human = Participant(f"human-{secrets.token_urlsafe(18)}", "human", name)
        key = secrets.token_urlsafe(32)
        result = self.connection(runtime, human, key)
        runtime.add(human, key)
        return result

    def get(self, session_id: str, capability: str, *, host: bool = False) -> ConversationRuntime:
        runtime = self.allocator.sessions.get(session_id)
        if runtime is None or not runtime.authorized(capability):
            raise SessionError(404, "Session unavailable")
        if (
            host
            and isinstance(runtime, GroupRoomRuntime)
            and runtime.participant_for(capability).person.id != runtime.human.id
        ):
            raise SessionError(403, "This action requires the room host")
        return runtime

    async def _run(self, runtime: ConversationRuntime):
        try:
            await runtime.run()
        finally:
            await self._remove(runtime)

    async def _remove(self, runtime: ConversationRuntime):
        if isinstance(runtime, GroupRoomRuntime):
            self.invites.pop(runtime.invite, None)
            for task in runtime.departures:
                task.cancel()
            await asyncio.gather(*runtime.departures, return_exceptions=True)
            runtime.humans.clear()
            runtime.history_entries.clear()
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
