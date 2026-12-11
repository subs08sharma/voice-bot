import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from voice_platform.config import (
    CARTESIA_TURN_PRESETS,
    CartesiaSTTConfiguration,
    SessionConfiguration,
    Settings,
)
from voice_platform.main import create_app
from voice_platform.sessions import SessionError, SessionManager


class Media:
    def __init__(self):
        self.rooms = set()

    async def create(self, room):
        self.rooms.add(room)
        await asyncio.sleep(0)

    async def create_group(self, room, _maximum):
        await self.create(room)

    async def remove_participant(self, _room, _identity):
        pass

    async def delete(self, room):
        self.rooms.discard(room)

    def token(self, room, participant):
        return f"join-{participant.id}"


class Handle:
    def __init__(self, history):
        self.task = asyncio.create_task(asyncio.Event().wait())
        self.idle = True
        self.messages = history
        self.stopped = False

    async def ready(self):
        pass

    async def stop(self):
        self.stopped = True
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    def history(self):
        return self.messages.copy()


class Pipelines:
    def __init__(self):
        self.handles = {}
        self.fail_revision = None

    async def __call__(self, runtime, _config, revision, history):
        if revision == self.fail_revision:
            raise ConnectionError("synthetic provider failure")
        handle = Handle(history)
        self.handles[runtime.session.id] = handle
        return handle


def settings(**kwargs):
    return Settings(
        livekit_url="wss://example.invalid",
        livekit_api_key="fake",
        livekit_api_secret="fake-signing-key-32-characters-long",
        deepgram_api_key="fake",
        openrouter_api_key="fake",
        cartesia_api_key="fake",
        **kwargs,
    )


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_concurrent_isolation_admission_and_cleanup():
    media, pipelines = Media(), Pipelines()
    config = SessionConfiguration(tts_voice_id="test")
    manager = SessionManager(settings(max_concurrent_sessions=2), config, media, pipelines)
    results = await asyncio.gather(
        *(manager.create("local", config) for _ in range(3)), return_exceptions=True
    )
    first, second, failure = results
    assert isinstance(failure, SessionError) and failure.status == 503
    assert first["room"] != second["room"]
    assert first["human_id"] != second["human_id"]
    with pytest.raises(SessionError, match="Session unavailable"):
        manager.get(first["session_id"], second["capability"])
    a, b = [manager.get(item["session_id"], item["capability"]) for item in (first, second)]
    await until(lambda: a.state == b.state == "active")
    pipelines.handles[a.session.id].messages.append({"role": "user", "content": "private"})
    assert not pipelines.handles[b.session.id].messages
    a.created_at -= 901
    a.wake.set()
    await until(lambda: a.session.id not in manager.allocator.sessions)
    assert a.session.room.id not in media.rooms
    await manager.shutdown()
    assert pipelines.handles[b.session.id].stopped and not media.rooms


async def test_revision_waits_then_applies_and_failing_update_rolls_back():
    media, pipelines = Media(), Pipelines()
    config = SessionConfiguration(tts_voice_id="test")
    manager = SessionManager(settings(), config, media, pipelines)
    result = await manager.create("local", config)
    runtime = manager.get(result["session_id"], result["capability"])
    try:
        await until(lambda: runtime.state == "active")
        initial = pipelines.handles[runtime.session.id]
        initial.messages.append({"role": "user", "content": "keep me"})
        initial.idle = False
        second = config.model_copy(
            update={
                "eager_enabled": False,
                "stt": CartesiaSTTConfiguration(**CARTESIA_TURN_PRESETS["responsive"]),
            }
        )
        assert runtime.stage(second, 1)["state"] == "pending"
        await asyncio.sleep(0.25)
        assert runtime.revision == 1
        assert runtime.configuration.stt == config.stt
        assert runtime.desired_configuration.stt == second.stt
        initial.idle = True
        await until(lambda: runtime.revision == 2)
        assert initial.stopped
        assert runtime.configuration.stt == second.stt
        assert pipelines.handles[runtime.session.id].messages == initial.messages
        with pytest.raises(SessionError, match="already pending"):
            runtime.stage(config, 1)
        pipelines.fail_revision = 3
        runtime.stage(config, 2)
        await until(lambda: runtime.configuration_status["state"] == "failed")
        assert runtime.revision == 2 and runtime.configuration == second
        runtime.stage(second, 2, reset=True)
        await until(lambda: runtime.revision == 4)
        assert not pipelines.handles[runtime.session.id].messages
    finally:
        await manager.shutdown()


def test_api_capabilities_websocket_and_cross_session_isolation():
    media, pipelines = Media(), Pipelines()
    config = SessionConfiguration(tts_voice_id="test")
    app = create_app(settings(enable_event_stream=False), config, media, pipelines)
    with TestClient(app) as client:
        assert client.get("/ready").status_code == 200
        assert client.get("/api/config/capabilities").json()["modes"] == ["direct", "group"]
        assert client.post("/api/sessions", content=b"x" * 17000).status_code == 413
        session = client.post("/api/sessions", json={}).json()
        url = f"/api/sessions/{session['session_id']}"
        assert client.get(url).status_code == 404
        assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 404
        headers = {"Authorization": f"Bearer {session['capability']}"}
        assert client.get(url, headers=headers).status_code == 200
        with client.websocket_connect(url + "/events") as websocket:
            websocket.send_json({"capability": session["capability"]})
            envelope = websocket.receive_json()
            assert envelope["version"] == 1
            assert envelope["snapshot"]["session_id"] == session["session_id"]
            assert "capability" not in envelope["snapshot"]
            runtime = app.state.manager.get(session["session_id"], session["capability"])
            client.portal.call(runtime.append_assistant_draft, "generation-1", "turn-1", "Hello")
            for _ in range(3):
                envelope = websocket.receive_json()
                if envelope["snapshot"]["assistant_draft"]:
                    break
            assert envelope["events"] == []
            assert envelope["snapshot"]["assistant_draft"]["text"] == "Hello"
            assert envelope["snapshot"]["transcript"] == []
            client.portal.call(runtime.clear_assistant_draft, "generation-1")
            assert websocket.receive_json()["snapshot"]["assistant_draft"] is None
        assert client.delete(url, headers=headers).status_code == 202
    assert not media.rooms


def test_rate_limit_and_missing_keys():
    config = SessionConfiguration(tts_voice_id="test")
    with TestClient(
        create_app(settings(session_creations_per_minute_per_ip=1), config, Media(), Pipelines())
    ) as client:
        assert client.post("/api/sessions").status_code == 201
        assert client.post("/api/sessions").status_code == 429
    with TestClient(create_app(Settings(), SessionConfiguration(), Media(), Pipelines())) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503
        assert client.post("/api/sessions").status_code == 503


def test_livekit_join_grants_have_no_cross_room_permissions():
    from livekit import api

    from voice_platform.domain import Participant
    from voice_platform.sessions import LiveKitMedia

    config = settings()
    token = LiveKitMedia(config).token(
        "isolated-room", Participant("participant", "human", "Tester")
    )
    claims = api.TokenVerifier("fake", "fake-signing-key-32-characters-long").verify(token)
    grant = claims.video
    assert claims.identity == "participant"
    assert grant.room == "isolated-room" and grant.room_join
    assert grant.can_publish_sources == ["microphone"]
    assert grant.can_publish_data is False
    assert not grant.room_admin and not grant.room_record and not grant.room_create


def test_openrouter_primary_credential_and_optional_direct_groq():
    config = SessionConfiguration(tts_voice_id="test")
    primary = Settings(
        llm_backend="openrouter", openrouter_api_key="", groq_api_key="", _env_file=None
    )
    assert "GROQ_API_KEY" not in primary.missing(config)
    assert "OPENROUTER_API_KEY" in primary.missing(config)
    direct = Settings(llm_backend="groq", groq_api_key="", _env_file=None)
    assert "GROQ_API_KEY" in direct.missing(config)
    assert "OPENROUTER_API_KEY" not in direct.missing(config)
    routed = SessionConfiguration(llm_upstream_provider="groq")
    with pytest.raises(ValueError, match="require the OpenRouter backend"):
        direct.validate_llm(routed)


async def test_requested_revision_remains_pending_until_provider_confirms():
    initial_ready = asyncio.Event()
    replacement_ready = asyncio.Event()

    async def factory(_runtime, _config, revision, history):
        handle = Handle(history)
        handle.ready = (initial_ready if revision == 1 else replacement_ready).wait
        return handle

    config = SessionConfiguration(tts_voice_id="test")
    manager = SessionManager(settings(), config, Media(), factory)
    session = await manager.create("local", config)
    runtime = manager.get(session["session_id"], session["capability"])
    try:
        await until(lambda: runtime.configuration_status["state"] == "applying")
        assert runtime.snapshot()["effective_revision"] is None
        initial_ready.set()
        await until(lambda: runtime.state == "active")
        requested = SessionConfiguration(tts_voice_id="test", llm_upstream_provider="groq")
        runtime.stage(requested, 1)
        await until(lambda: runtime.configuration_status["state"] == "applying")
        snapshot = runtime.snapshot()
        assert snapshot["effective_revision"] == 1 and snapshot["desired_revision"] == 2
        assert snapshot["configuration"]["llm_upstream_provider"] is None
        assert snapshot["desired_configuration"]["llm_upstream_provider"] == "groq"
        replacement_ready.set()
        await until(lambda: runtime.configuration_status["state"] == "applied")
        assert runtime.revision == 2
    finally:
        await manager.shutdown()


def test_cartesia_default_readiness_and_provider_specific_admission():
    config = SessionConfiguration(tts_voice_id="test")
    cfg = settings().model_copy(update={"deepgram_api_key": SecretStr("")})
    with TestClient(create_app(cfg, config, Media(), Pipelines())) as client:
        assert client.get("/ready").status_code == 200
        caps = client.get("/api/config/capabilities").json()
        assert (
            caps["stt_providers"]["cartesia"]["presets"]["balanced"]["turn_end_timeout_ms"] == 5600
        )
        assert caps["stt_providers"]["deepgram"]["missing"] == ["DEEPGRAM_API_KEY"]
        assert client.post("/api/sessions").status_code == 201
        request = config.model_dump() | {"stt": {"provider": "deepgram"}}
        response = client.post("/api/sessions", json={"configuration": request})
        assert response.status_code == 503
        assert "DEEPGRAM_API_KEY" in response.json()["detail"]


async def test_room_and_stt_slots_stay_reserved_during_provider_switch():
    from voice_platform.config import DeepgramSTTConfiguration

    media, pipelines = Media(), Pipelines()
    config = SessionConfiguration(tts_voice_id="test")
    deepgram = config.model_copy(update={"stt": DeepgramSTTConfiguration()})
    manager = SessionManager(
        settings(
            cartesia_tts_concurrency=2, cartesia_stt_concurrency=1, deepgram_stt_concurrency=1
        ),
        config,
        media,
        pipelines,
    )
    first = await manager.create("local", config)
    runtime = manager.get(first["session_id"], first["capability"])
    try:
        await until(lambda: runtime.state == "active")
        pipelines.handles[runtime.session.id].idle = False
        await manager.configure(runtime, deepgram, 1)
        with pytest.raises(SessionError, match="Deepgram transcription slots"):
            await manager.create("local", deepgram)
        with pytest.raises(SessionError, match="Cartesia transcription slots"):
            await manager.create("local", config)
        pipelines.handles[runtime.session.id].idle = True
        await until(lambda: runtime.revision == 2)
        await manager.create("local", config)
        with pytest.raises(SessionError, match="All voice sessions"):
            await manager.create("local", deepgram)
    finally:
        await manager.shutdown()
