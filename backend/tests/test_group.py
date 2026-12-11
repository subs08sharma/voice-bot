import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from livekit import rtc
from pipecat.frames.frames import (
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMTextFrame,
    TTSAudioRawFrame,
    UserStoppedSpeakingFrame,
    UserTurnResponseCancelFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner
from test_sessions import Media, Pipelines, settings, until

from voice_platform.config import GroupConfiguration, SessionConfiguration
from voice_platform.domain import (
    AgentDefinition,
    ConversationRoom,
    ConversationSession,
    Participant,
)
from voice_platform.group import (
    AgentEvent,
    GroupConversationCoordinator,
    ParticipantEvent,
    ResponsePolicy,
    Signal,
    now_ms,
)
from voice_platform.group_pipeline import (
    GroupAcknowledgements,
    GroupAgentExecutor,
    GroupOpenRouter,
    GroupTurnState,
)
from voice_platform.main import create_app
from voice_platform.perception import ParticipantAudioRouter, ParticipantPerceptionRuntime
from voice_platform.pipeline import OutputCoordinator, RunningPipeline
from voice_platform.sessions import GroupRoomRuntime, SessionError, SessionManager

ALICE = Participant("alice", "human", "Alice")
BOB = Participant("bob", "human", "Bob")
AGENT = Participant("agent", "agent", "Alex")
QUESTION = "Alex, should we use PostgreSQL?"


def group_room(config=None):
    config = config or SessionConfiguration()
    session = ConversationSession(
        "test", ConversationRoom("room", (ALICE, AGENT), "group"), AgentDefinition(AGENT, config)
    )
    runtime = GroupRoomRuntime(session, "host", Media(), settings(), None)
    runtime.add(BOB, "guest")
    runtime.revision = 1
    return runtime


class Scene:
    def __init__(self, config=None, coordinator=None):
        self.runtime = coordinator.runtime if coordinator else group_room(config)
        self.commands = []
        self.coordinator = coordinator or GroupConversationCoordinator(
            self.runtime, self.runtime.desired_configuration, 1, self.commands.append
        )
        self.base = now_ms()
        self.sequence = 0

    def event(
        self, person, signal, offset, text="", *, turn=None, epoch=1, revision=1, queued=False
    ):
        self.sequence += 1
        stamp = self.base + offset
        event = ParticipantEvent(
            "room",
            person,
            epoch,
            revision,
            signal,
            stamp,
            self.sequence,
            turn or person + "-turn",
            text,
        )
        if queued:
            self.coordinator.put(event)
        else:
            self.coordinator.step(event, at=stamp)

    def connect(self, *, queued=False):
        for person in ("alice", "bob"):
            self.event(person, Signal.CONNECTED, 0, queued=queued)

    def tick(self, offset, agent=None):
        self.coordinator.step(agent, at=self.base + offset)

    def actions(self):
        return [command.action for command in self.commands]


def test_addressees_name_vocatives_human_names_and_backchannels():
    contextual = ResponsePolicy(GroupConfiguration())
    explicit = ResponsePolicy(GroupConfiguration(response_policy="explicit"))
    open_room = ResponsePolicy(GroupConfiguration(response_policy="open"))
    assert contextual.decide(
        "Hey Alex what would you pick?", ("Bob",), False, False, False
    ).eligible
    assert (
        contextual.decide("Is the meeting on Monday?", (), False, False, False).reason
        == "ambiguous_question"
    )
    assert contextual.decide("And what about writes?", (), False, True, False).eligible
    assert not explicit.decide("And what about writes?", (), False, True, False).eligible
    assert (
        explicit.decide("What do you think?", ("Bob",), True, False, False).reason
        == "ui_invitation"
    )
    assert open_room.decide("Where should we meet?", ("Bob",), False, False, False).eligible
    assert not open_room.decide(
        "Bob, where should we meet?", ("Bob",), False, False, False
    ).eligible
    assert not contextual.decide(
        "Bob told Alex that we use MySQL.", ("Bob",), False, False, False
    ).eligible
    assert not contextual.decide("Alex can you answer?", ("Alex",), False, False, False).eligible


def test_shared_context_keeps_speaker_labels_and_never_commits_partials():
    scene = Scene()
    scene.connect()
    scene.event("bob", Signal.START, 5)
    scene.event("bob", Signal.PARTIAL, 10, "discard this")
    assert not scene.runtime.history_entries
    scene.event("bob", Signal.END, 20, "We also need distributed writes.")
    assert not scene.commands
    scene.event("alice", Signal.START, 25)
    scene.event("alice", Signal.END, 30, QUESTION)
    request = scene.commands[0].request
    assert scene.actions() == ["start"]
    assert request.messages[0] == ("user", '["Bob" (bob)]: We also need distributed writes.')
    assert request.messages[1] == ("user", f'["Alice" (alice)]: {QUESTION}')
    rows = list(scene.runtime.history_entries)
    assert [row["participant_id"] for row in rows] == ["bob", "alice"]
    assert rows[0]["seq"] < rows[1]["seq"]


def test_overlap_settles_and_coalesces_eligible_turns():
    scene = Scene()
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("bob", Signal.START, 60)
    scene.event("alice", Signal.END, 200, QUESTION)
    scene.event("bob", Signal.END, 300, "Alex, can you compare the options?")
    assert scene.coordinator.snapshot()["peak_speakers"] == 2
    assert not scene.commands
    scene.tick(399)
    assert not scene.commands
    scene.tick(400)
    assert len(scene.commands[0].request.intents) == 2
    assert scene.coordinator.overlap_ms == pytest.approx(140)


def test_expired_request_is_reported_without_marking_human_discussion_failed():
    scene = Scene(SessionConfiguration(group=GroupConfiguration(response_intent_ms=500)))
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("bob", Signal.START, 11)
    scene.event("alice", Signal.END, 100, QUESTION)
    scene.tick(601)
    scene.event("bob", Signal.END, 700, "I prefer the proposal.")
    assert not scene.commands
    assert scene.coordinator.stats["unanswered_eligible"] == 1
    assert scene.coordinator.stats["ignored_turns"] == 1


def test_replacement_epoch_rejects_delayed_turns_and_duplicate_finals():
    scene = Scene()
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("alice", Signal.EAGER, 20, QUESTION)
    scene.event("alice", Signal.CONNECTED, 30, epoch=2)
    scene.event("alice", Signal.END, 40, QUESTION)
    scene.event("alice", Signal.START, 50, turn="new", epoch=2)
    scene.event("alice", Signal.START, 52, turn="new", epoch=2)
    scene.event("alice", Signal.END, 55, "This is the new microphone.", turn="new", epoch=2)
    scene.event("alice", Signal.END, 56, "duplicate", turn="new", epoch=2)
    scene.event("alice", Signal.END, 57, "old config", turn="new", epoch=2, revision=0)
    assert scene.actions() == ["start", "cancel"]
    assert [entry["text"] for entry in scene.runtime.history_entries] == [
        "This is the new microphone."
    ]
    assert scene.coordinator.stats["stale_events"] == 4


@pytest.mark.parametrize(
    "policy,expected", [("sustained", True), ("directed", False), ("disabled", False)]
)
def test_other_humans_interrupt_according_to_policy(policy, expected):
    scene = Scene(SessionConfiguration(group=GroupConfiguration(interruption_policy=policy)))
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("alice", Signal.END, 20, QUESTION)
    request = scene.commands[0].request
    scene.tick(50, AgentEvent("published", request.id, at_ms=scene.base + 50))
    scene.event("bob", Signal.START, 60)
    scene.event("bob", Signal.PARTIAL, 100, "Yeah")
    scene.event("bob", Signal.END, 150, "Yeah")
    assert scene.actions() == ["start", "cancel_ack"]
    scene.event("bob", Signal.START, 160, turn="interrupt")
    scene.event("bob", Signal.PARTIAL, 200, "I have something important to add.", turn="interrupt")
    scene.tick(620)
    assert ("interrupt" in scene.actions()) is expected
    if expected:
        scene.event("bob", Signal.END, 650, "I have something important to add.", turn="interrupt")
        scene.tick(700, AgentEvent("stopped", request.id, "I would pick", scene.base + 700))
        assert scene.actions().count("interrupt") == 1
        reply = scene.runtime.history_entries[-1]
        assert reply["interrupted"] and reply["text"] == "I would pick"


async def test_ambiguous_classifier_runs_only_for_ambiguous_questions():
    config = SessionConfiguration(group=GroupConfiguration(ambiguous_classifier_enabled=True))
    runtime = group_room(config)
    classify = AsyncMock(
        return_value=ResponsePolicy(config.group).decide(QUESTION, (), False, False, False)
    )
    commands = []
    coordinator = GroupConversationCoordinator(runtime, config, 1, commands.append, classify)
    coordinator.start()
    scene = Scene(coordinator=coordinator)
    try:
        scene.connect(queued=True)
        scene.event("alice", Signal.START, 5, queued=True)
        scene.event("alice", Signal.END, 7, "I prefer the first option.", queued=True)
        scene.event("bob", Signal.START, 10, queued=True)
        scene.event("bob", Signal.END, 11, "How long will it take?", queued=True)
        await until(lambda: commands)
        classify.assert_awaited_once()
        decision = coordinator.decisions["bob"]
        assert decision["classification_ms"] >= 0 and decision["eligible"]
    finally:
        await coordinator.close()


class FakeGroupLLM(GroupOpenRouter):
    def __init__(self, state):
        super().__init__(state, api_key="test")
        self.calls = []
        self.late = None
        self.allow_late = asyncio.Event()
        self.allow_second = asyncio.Event()
        self.block_first = False

    async def _process_context(self, context):
        self.state.playback.entered.set()
        self.calls.append(context.messages.copy())
        index = len(self.calls)
        if index == 2 and self.block_first:
            await self.allow_second.wait()
        await self._push_llm_text(f"answer {index}")
        if index == 1 and self.block_first:

            async def late():
                await self.allow_late.wait()
                await self._push_llm_text("stale provider response")

            self.late = asyncio.create_task(late())
            await asyncio.Future()


class NativeGateProbe(FrameProcessor):
    def __init__(self, state):
        super().__init__()
        self.state = state
        self.submitted = []
        self.delay_cancel = False
        self.cancel_arrived = asyncio.Event()
        self.allow_cancel = asyncio.Event()

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, LLMTextFrame):
                generation = frame.metadata["voice_generation"]
                if generation.committed and not generation.cancelled:
                    self.submitted.append(frame.text)
            elif isinstance(frame, LLMFullResponseEndFrame):
                generation = frame.metadata["voice_generation"]
                if generation.committed and not generation.cancelled:
                    self.state.finish(self.state.playback)
            elif isinstance(frame, (UserTurnResponseCancelFrame, InterruptionFrame)):
                self.cancel_arrived.set()
                if self.delay_cancel:
                    await self.allow_cancel.wait()
            barrier = frame.metadata.get("group_output_barrier")
            if barrier:
                barrier.set()
        await self.push_frame(frame, direction)


@pytest.fixture
async def native_group():
    runtime = group_room()
    config = runtime.desired_configuration
    state = GroupTurnState(runtime, config, 1)
    state.ack = OutputCoordinator(state, {})
    llm = FakeGroupLLM(state)
    executor = GroupAgentExecutor(state, llm)
    coordinator = state.coordinator = GroupConversationCoordinator(
        runtime, config, 1, executor.submit
    )
    probe = NativeGateProbe(state)
    worker = PipelineWorker(Pipeline([llm, probe]), enable_rtvi=False)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False, check_dangling_tasks=False)
    await runner.add_workers(worker)
    started = asyncio.Event()

    @worker.event_handler("on_pipeline_started")
    async def ready(*_):
        started.set()

    pipe = RunningPipeline(worker, runner, LLMContext(), state, [started])
    await pipe.ready()
    coordinator.start()
    controls = asyncio.create_task(executor.run())
    scene = Scene(coordinator=coordinator)
    scene.connect(queued=True)
    try:
        yield scene, llm, probe
    finally:
        controls.cancel()
        await asyncio.gather(controls, return_exceptions=True)
        await coordinator.close()
        await pipe.stop()
        if llm.late:
            llm.late.cancel()
            await asyncio.gather(llm.late, return_exceptions=True)


async def test_native_group_gate_reuses_original_inference(native_group):
    scene, llm, probe = native_group
    scene.event("alice", Signal.START, 10, queued=True)
    scene.event("alice", Signal.EAGER, 20, QUESTION, queued=True)
    await until(lambda: llm.calls)
    assert not probe.submitted
    await llm.queue_frame(UserStoppedSpeakingFrame())
    scene.event("bob", Signal.END, 25, "Unknown delayed EOT", queued=True)
    await until(lambda: scene.coordinator.stats["stale_events"] == 1)
    assert not probe.submitted
    scene.event("alice", Signal.END, 30, QUESTION, queued=True)
    await until(lambda: probe.submitted)
    assert probe.submitted == ["answer 1"]
    assert len(llm.calls) == 1
    assert scene.runtime.log.metrics.commits == 1


async def test_cross_speaker_withdrawal_fences_old_llm_until_output_barrier(native_group):
    scene, llm, probe = native_group
    llm.block_first = probe.delay_cancel = True
    scene.event("alice", Signal.START, 10, queued=True)
    scene.event("alice", Signal.EAGER, 20, QUESTION, queued=True)
    await until(lambda: llm.late is not None)
    scene.event("bob", Signal.START, 25, queued=True)
    scene.event("bob", Signal.END, 30, "We also need distributed writes.", queued=True)
    scene.event("alice", Signal.END, 35, QUESTION, queued=True)
    await until(probe.cancel_arrived.is_set)
    assert not probe.submitted and len(llm.calls) == 1
    await asyncio.sleep(0.12)
    assert len(llm.calls) == 1
    probe.allow_cancel.set()
    await until(lambda: len(llm.calls) == 2)
    llm.allow_late.set()
    await llm.late
    llm.allow_second.set()
    await until(lambda: probe.submitted)
    assert probe.submitted == ["answer 2"]
    assert scene.coordinator.stats["cross_participant_invalidations"] == 1
    assert scene.runtime.log.metrics.commits == 0
    assert any("distributed writes" in text["content"] for text in llm.calls[1])


async def test_group_acknowledgement_cancel_clears_queued_clip_and_filters_stale_tts():
    config = SessionConfiguration(acknowledgement_delay_ms=200)
    state = GroupTurnState(group_room(config), config, 1)
    clear = Mock()
    ack = GroupAcknowledgements(state, {"Okay.": b"a" * 1920}, clear)
    ack.create_task = asyncio.create_task
    ack.push_frame = AsyncMock()
    state.ack = ack
    scene = Scene(config)
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("alice", Signal.END, 30, QUESTION)
    request = scene.commands[0].request
    from voice_platform.domain import GenerationIdentity
    from voice_platform.group_pipeline import Playback
    from voice_platform.pipeline import Generation

    generation = Generation(GenerationIdentity(request.id, request.origin.turn, 1), False, True, 1)
    state.generation = generation
    state.playback = Playback(generation)
    ack.schedule_ack(generation)
    task = ack.ack_task
    await asyncio.sleep(0)
    ack.cancel_ack()
    await asyncio.gather(task, return_exceptions=True)
    ack.push_frame.assert_not_called()
    clear.assert_called_once()
    state.contexts["old"] = generation
    generation.cancelled = True
    await ack.process_frame(
        TTSAudioRawFrame(b"aa", 24000, 1, context_id="old"), FrameDirection.DOWNSTREAM
    )
    ack.push_frame.assert_not_called()


async def test_router_isolates_simultaneous_tracks_and_fences_replacements(monkeypatch):
    runtime = group_room()
    config = runtime.desired_configuration
    coordinator = GroupConversationCoordinator(runtime, config, 1, lambda _: None)
    observed = []
    opened = []
    closed = []

    class Audio:
        def __init__(self, track, **kwargs):
            assert kwargs == {
                "sample_rate": 16000,
                "num_channels": 1,
                "capacity": 24,
                "frame_size_ms": 20,
            }
            self.track = track
            opened.append(track.sid)
            self.queue = track.queue

        async def __aiter__(self):
            while True:
                yield await self.queue.get()

        async def aclose(self):
            closed.append(self.track.sid)

    async def run(perception, audio):
        perception.connected()
        async for sample in audio:
            observed.append((perception.identity, audio.track.sid, sample))

    monkeypatch.setattr(ParticipantPerceptionRuntime, "run", run)
    router = ParticipantAudioRouter(runtime, config, 1, coordinator, audio_factory=Audio)
    coordinator.start()
    router.activate()
    runtime.coordinator, runtime.router = coordinator, router

    def mic(person, sid, source=rtc.TrackSource.SOURCE_MICROPHONE):
        track = SimpleNamespace(sid=sid, queue=asyncio.Queue())
        publication = SimpleNamespace(
            sid=sid,
            kind=rtc.TrackKind.KIND_AUDIO,
            source=source,
            muted=False,
            track=track,
            set_subscribed=Mock(),
        )
        participant = SimpleNamespace(identity=person)
        router.track_subscribed(track, publication, participant)
        return track, publication, participant

    try:
        alice, pub_a, person_a = mic("alice", "a1")
        bob, _, _ = mic("bob", "b1")
        _, unauthorized, _ = mic("agent", "agent-output")
        _, screen, _ = mic("alice", "screen", rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO)
        unauthorized.set_subscribed.assert_called_once_with(False)
        screen.set_subscribed.assert_called_once_with(False)
        router.track_subscribed(alice, pub_a, person_a)
        await asyncio.gather(alice.queue.put(b"alice"), bob.queue.put(b"bob"))
        await until(lambda: len(observed) == 2)
        first = router.bindings["alice"].runtime
        assert sorted(observed) == [("alice", "a1", b"alice"), ("bob", "b1", b"bob")]
        assert opened.count("a1") == 1
        replacement, _, _ = mic("alice", "a2")
        router.track_unsubscribed(alice, pub_a, person_a)
        first.observe_turn("start", "", {})
        first.observe_turn("end", "stale", {})
        await replacement.queue.put(b"fresh")
        await until(lambda: len(observed) == 3)
        assert observed[-1] == ("alice", "a2", b"fresh") and "a1" in closed
        assert not runtime.transcript and coordinator.streams["alice"].epoch > first.stt_epoch
        runtime.leave("bob")
        await until(lambda: "b1" in closed and "bob" not in coordinator.streams)
    finally:
        await router.close()
        await coordinator.close()
    assert sorted(closed) == ["a1", "a2", "b1"]


def test_group_api_authorizes_capabilities_and_keeps_other_humans_after_host_leaves():
    media, factory = Media(), Pipelines()
    config = SessionConfiguration(tts_voice_id="test")
    deployment = settings(session_creations_per_minute_per_ip=20, max_group_participants=2)
    with TestClient(create_app(deployment, config, media, factory)) as client:

        def auth(connection):
            return {"Authorization": f"Bearer {connection['capability']}"}

        host = client.post("/api/sessions", json={"mode": "group", "display_name": "Alice"}).json()
        url = f"/api/sessions/{host['session_id']}"
        bad = client.post(
            "/api/sessions/join", json={"invite": host["session_id"], "display_name": "Bad"}
        )
        assert bad.status_code == 404
        guest = client.post(
            "/api/sessions/join", json={"invite": host["invite"], "display_name": "Bob"}
        ).json()
        assert host["room"] == guest["room"] and host["agent_id"] == guest["agent_id"]
        assert host["human_id"] != guest["human_id"] and host["capability"] != guest["capability"]
        assert guest["host"] is False and "invite" not in guest
        assert (
            client.post(
                "/api/sessions/join", json={"invite": host["invite"], "display_name": "Full"}
            ).status_code
            == 409
        )
        assert client.get(url, headers=auth(guest)).status_code == 200
        assert (
            client.patch(
                url + "/config",
                headers=auth(guest),
                json={"expected_revision": 1, "configuration": config.model_dump(mode="json")},
            ).status_code
            == 403
        )
        assert (
            client.post(
                url + "/reset", headers=auth(guest), json={"expected_revision": 1}
            ).status_code
            == 403
        )
        assert client.delete(url, headers=auth(guest)).status_code == 403
        assert (
            client.post(url + "/reconnect", headers=auth(guest)).json()["human_id"]
            == guest["human_id"]
        )
        assert client.delete(url + "/participant", headers=auth(host)).status_code == 202
        assert client.get(url, headers=auth(host)).status_code == 404
        assert client.get(url, headers=auth(guest)).status_code == 200
        assert len(factory.handles) == 1
        assert client.delete(url + "/participant", headers=auth(guest)).status_code == 202
    assert not media.rooms


async def test_group_concurrent_admission_provider_quota_room_isolation_and_cleanup():
    config = SessionConfiguration(tts_voice_id="test")
    media, factory = Media(), Pipelines()
    manager = SessionManager(
        settings(cartesia_stt_concurrency=3, max_concurrent_humans=3), config, media, factory
    )
    try:
        first, second = await asyncio.gather(
            manager.create("local", config, mode="group", display_name="First"),
            manager.create("local", config, mode="group", display_name="Second"),
        )

        async def join(invite):
            return manager.join("local", invite, "Guest")

        results = await asyncio.gather(
            join(first["invite"]), join(second["invite"]), return_exceptions=True
        )
        assert sum(isinstance(result, SessionError) for result in results) == 1
        assert first["agent_id"] != second["agent_id"]
        a = manager.get(first["session_id"], first["capability"])
        b = manager.get(second["session_id"], second["capability"])
        await until(lambda: a.state == b.state == "active")
        assert len(factory.handles) == 2
        a.history_entries.append({"text": "independent context"})
        assert not b.history_entries
        for runtime in (a, b):
            for entry in runtime.humans.values():
                runtime.media_participant(entry.person.id, True)
                runtime.media_participant(entry.person.id, False)
                entry.deadline -= 100
            runtime.wake.set()
        await until(lambda: not manager.allocator.sessions)
    finally:
        await manager.shutdown()
    assert not media.rooms and not manager.invites


async def test_shared_pipeline_synthesizes_and_publishes_only_the_confirmed_group_answer(
    monkeypatch,
):
    from openai.types.chat import ChatCompletionChunk
    from pipecat.frames.frames import TTSStoppedFrame
    from pipecat.services.cartesia.tts import CartesiaTTSService
    from pipecat.transports.livekit.transport import LiveKitTransportClient

    from voice_platform.group_pipeline import build_group_pipeline
    from voice_platform.pipeline import AcknowledgementCache

    runtime = group_room()
    generated, submitted, audio = [], [], []
    audio_source = SimpleNamespace(
        queued_duration=0, clear_queue=Mock(), wait_for_playout=AsyncMock()
    )

    async def connect_media(client):
        client._audio_source = audio_source
        await client._callbacks.on_connected()

    async def publish(_client, frame):
        audio.append(bytes(frame.data))
        return True

    async def route(_llm, context):
        generated.append(context.messages.copy())
        number = len(generated)

        async def stream():
            yield ChatCompletionChunk.model_validate(
                {
                    "id": "test",
                    "created": 0,
                    "model": "fake",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": f"Use option {number}."}}],
                }
            )

        return stream()

    async def tts_connected(service):
        await service._call_event_handler("on_connected")

    async def synthesize(service, text, context_id):
        draft = runtime.snapshot()["assistant_draft"]
        assert draft and text in draft["text"] and not audio
        submitted.append(text)
        await service.append_to_audio_context(
            context_id,
            TTSAudioRawFrame(b"\x00\x30" * 960, 24000, 1, context_id=context_id),
        )
        yield None

    async def flush(service, context_id=None):
        if context_id:
            await service.append_to_audio_context(context_id, TTSStoppedFrame(context_id))
            await service.remove_audio_context(context_id)

    monkeypatch.setattr(LiveKitTransportClient, "connect", connect_media)
    monkeypatch.setattr(LiveKitTransportClient, "disconnect", AsyncMock())
    monkeypatch.setattr(LiveKitTransportClient, "publish_audio", publish)
    monkeypatch.setattr(GroupOpenRouter, "get_chat_completions", route)
    monkeypatch.setattr(GroupOpenRouter, "verify_route", AsyncMock())
    monkeypatch.setattr(CartesiaTTSService, "_connect", tts_connected)
    monkeypatch.setattr(CartesiaTTSService, "run_tts", synthesize)
    monkeypatch.setattr(CartesiaTTSService, "flush_audio", flush)
    monkeypatch.setattr(AcknowledgementCache, "prepare", AsyncMock(return_value={}))

    handle = await build_group_pipeline(
        runtime, runtime.desired_configuration, 1, AcknowledgementCache()
    )
    try:
        async with asyncio.timeout(3):
            await handle.ready()
        handle.activate_group()
        scene = Scene(coordinator=handle.coordinator)
        scene.connect(queued=True)
        scene.event("alice", Signal.START, 10, queued=True)
        scene.event("alice", Signal.EAGER, 20, QUESTION, queued=True)
        await until(lambda: generated)
        assert not submitted and not audio
        assert runtime.snapshot()["assistant_draft"] is None
        scene.event("alice", Signal.END, 30, QUESTION, queued=True)
        await until(lambda: runtime.log.metrics.snapshot()["completed"] == 1)
        assert len(generated) == 1
        assert submitted == ["Use option 1."] and audio
        reply = runtime.history_entries[-1]
        assert runtime.snapshot()["assistant_draft"] is None
        assert (
            reply["generated_text"] == reply["synthesized_text"] == reply["text"] == "Use option 1."
        )
        assert runtime.log.metrics.commits == 1
    finally:
        await handle.stop()
    assert handle.pipeline.task.done() and handle.executor_task.done()


@pytest.mark.parametrize("provider", ["cartesia", "deepgram"])
async def test_independent_perception_workers_deliver_only_owned_pcm(monkeypatch, provider):
    from array import array

    from voice_platform.config import default_stt
    from voice_platform.stt import TaggedCartesia, TaggedFlux

    config = SessionConfiguration(stt=default_stt(provider))
    scene = Scene(config)
    router = ParticipantAudioRouter(scene.runtime, config, 1, scene.coordinator)
    scene.coordinator.start()
    adapter = TaggedCartesia if provider == "cartesia" else TaggedFlux
    received = {}

    async def connected(service):
        if provider == "cartesia":
            await service._handle_message(
                {"type": "connected", "request_id": service.state.identity}
            )
        else:
            await service._handle_connection_established({"request_id": service.state.identity})

    async def recognize(service, audio):
        received.setdefault(service.state.identity, bytearray()).extend(audio)
        yield None

    monkeypatch.setattr(adapter, "_connect", connected)
    monkeypatch.setattr(adapter, "run_stt", recognize)

    class Audio:
        def __init__(self, sample):
            self.sample = sample

        async def __aiter__(self):
            for _ in range(3):
                yield SimpleNamespace(
                    frame=SimpleNamespace(
                        data=array("h", [self.sample] * 320),
                        sample_rate=16000,
                        num_channels=1,
                    )
                )

    alice = ParticipantPerceptionRuntime(router, "alice", lambda: True)
    bob = ParticipantPerceptionRuntime(router, "bob", lambda: True)
    try:
        async with asyncio.timeout(3):
            await asyncio.gather(alice.run(Audio(1)), bob.run(Audio(2)))
        assert received == {"alice": b"\x01\x00" * 960, "bob": b"\x02\x00" * 960}
        assert alice.stt_epoch != bob.stt_epoch
    finally:
        await scene.coordinator.close()


def test_group_effective_revision_tracks_each_connected_stream():
    scene = Scene()
    runtime = scene.runtime
    runtime.configuration = runtime.desired_configuration
    runtime.coordinator = scene.coordinator
    runtime.router = SimpleNamespace(revision=1)
    for human in ("alice", "bob"):
        runtime.media_participant(human, True)
    scene.event("alice", Signal.CONNECTED, 0)
    scene.event("bob", Signal.CONNECTING, 0)
    snapshot = runtime.snapshot()
    assert snapshot["configuration_status"] == {
        "state": "partial",
        "revision": 1,
        "pending_participants": ["bob"],
    }
    assert snapshot["effective_revision"] is None
    assert snapshot["group"]["streams"]["alice"]["effective_revision"] == 1
    assert snapshot["group"]["streams"]["bob"]["effective_revision"] is None
    scene.event("bob", Signal.CONNECTED, 5, epoch=2)
    assert runtime.snapshot()["effective_revision"] == 1
    assert runtime.configuration_status["state"] == "applied"
    scene.event("bob", Signal.DISCONNECTED, 6, epoch=2)
    assert runtime.snapshot()["effective_revision"] is None


def test_group_overlap_with_ordinary_speech_still_answers_after_settling():
    scene = Scene()
    scene.connect()
    scene.event("alice", Signal.START, 10)
    scene.event("bob", Signal.START, 20)
    scene.event("alice", Signal.END, 200, QUESTION)
    scene.event("bob", Signal.END, 1300, "We also need distributed writes.")
    scene.tick(1400)
    assert scene.actions() == ["start"]
    assert "distributed writes" in repr(scene.commands[0].request.messages)
    assert scene.coordinator.stats["ignored_turns"] == 1
