import asyncio
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    EagerTranscriptionFrame,
    LLMTextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    UserTurnResponseCancelFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.turns.user_stop.eager_match_policy import ExactMatch
from pipecat.turns.user_turn_strategies import EagerUserTurnStrategies
from pipecat.workers.runner import WorkerRunner
from test_sessions import Media, settings, until

from voice_platform.config import SessionConfiguration
from voice_platform.domain import (
    AgentDefinition,
    ConversationRoom,
    ConversationSession,
    Participant,
)
from voice_platform.pipeline import (
    AcknowledgementAudioFrame,
    ContextPolicy,
    InstrumentedOpenRouter,
    OutputCoordinator,
    ReasoningFilter,
    RunningPipeline,
    TurnState,
)
from voice_platform.sessions import ConversationRuntime


def runtime_for(config):
    human, agent = Participant("human", "human", "Tester"), Participant("agent", "agent", "Agent")
    session = ConversationSession(
        "test", ConversationRoom("test", (human, agent)), AgentDefinition(agent, config)
    )
    return ConversationRuntime(session, "test", Media(), settings(), None)


class FakeOpenRouter(InstrumentedOpenRouter):
    def __init__(self, state):
        super().__init__(state, api_key="test")
        self.calls = []
        self.holds = []

    async def _process_context(self, context):
        self.calls.append(context.messages.copy())
        await self._push_llm_text(f"response {len(self.calls)}")
        if self.holds:
            await self.holds.pop(0).wait()


class Probe(FrameProcessor):
    def __init__(self):
        super().__init__()
        self.texts = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMTextFrame) and direction is FrameDirection.DOWNSTREAM:
            self.texts.append(frame.text)
        await self.push_frame(frame, direction)


@pytest.fixture
async def eager_pipeline():
    config = SessionConfiguration()
    state = TurnState(runtime_for(config), config, 1)
    context = LLMContext()
    user, _ = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=EagerUserTurnStrategies(
                match_policy=ExactMatch(), speculation_timeout=0.5
            )
        ),
    )
    llm, probe = FakeOpenRouter(state), Probe()
    worker = PipelineWorker(Pipeline([user, ContextPolicy(state), llm, probe]))
    runner = WorkerRunner(handle_sigint=False, check_dangling_tasks=False)
    await runner.add_workers(worker)
    started = asyncio.Event()

    @worker.event_handler("on_pipeline_started")
    async def on_start(*_):
        started.set()

    handle = RunningPipeline(worker, runner, context, state, [started])
    await handle.ready()
    try:
        state.start()
        await worker.queue_frame(ProposedUserStartedSpeakingFrame())
        yield worker, llm, probe, state
    finally:
        await handle.stop()


def prediction(text):
    return EagerTranscriptionFrame(text=text, user_id="human", timestamp="")


async def confirm(worker, text, state):
    state.finish_user(text)
    await worker.queue_frames(
        [
            TranscriptionFrame(text=text, user_id="human", timestamp="", finalized=True),
            ProposedUserStoppedSpeakingFrame(),
        ]
    )


async def test_native_speculation_is_held_and_reused(eager_pipeline):
    worker, llm, probe, state = eager_pipeline
    await worker.queue_frame(prediction("hello"))
    await until(lambda: len(llm.calls) == 1)
    await asyncio.sleep(0.02)
    assert not probe.texts
    assert not llm.calls[0][:-1]
    await confirm(worker, "hello", state)
    await until(lambda: probe.texts)
    assert probe.texts == ["response 1"]
    assert len(llm.calls) == 1
    assert state.runtime.log.metrics.commits == 1


async def test_native_resume_cancels_and_final_uses_fresh_context(eager_pipeline):
    worker, llm, probe, state = eager_pipeline
    llm.holds.append(asyncio.Event())
    await worker.queue_frame(prediction("provisional"))
    await until(lambda: len(llm.calls) == 1)
    abandoned = state.generation
    await worker.queue_frame(UserTurnResponseCancelFrame())
    await until(lambda: abandoned.cancelled)
    await confirm(worker, "complete question", state)
    await until(lambda: probe.texts)
    assert probe.texts == ["response 2"]
    assert llm.calls[1] == [{"role": "user", "content": "complete question"}]
    assert state.runtime.log.metrics.cancellations == 1


async def test_native_transcript_mismatch_discards_finished_speculation(eager_pipeline):
    worker, llm, probe, state = eager_pipeline
    await worker.queue_frame(prediction("original"))
    await until(lambda: len(llm.calls) == 1)
    await confirm(worker, "corrected", state)
    await until(lambda: probe.texts)
    assert probe.texts == ["response 2"]
    assert state.runtime.log.metrics.commits == 0


async def test_acknowledgement_preempted_by_audio_and_interruption():
    config = SessionConfiguration(acknowledgement_delay_ms=200)
    state = TurnState(runtime_for(config), config, 1)
    turn = state.start()
    generation = state.begin_generation(turn.id, False)
    coordinator = OutputCoordinator(state, {"Okay.": b"a" * 1920})
    coordinator.push_frame = AsyncMock()
    coordinator.create_task = asyncio.create_task
    state.ack = coordinator
    coordinator.schedule_ack(generation)
    generation.audio_ready = True
    await asyncio.sleep(0.22)
    coordinator.push_frame.assert_not_called()
    generation = state.begin_generation(turn.id, False)
    coordinator.schedule_ack(generation)
    state.cancel()
    await asyncio.sleep(0.22)
    coordinator.push_frame.assert_not_called()
    assert generation.cancelled
    generation = state.begin_generation(turn.id, False)
    coordinator.schedule_ack(generation)
    task = coordinator.ack_task
    await task
    assert all(
        isinstance(call.args[0], AcknowledgementAudioFrame)
        for call in coordinator.push_frame.call_args_list
    )
    assert coordinator.push_frame.call_count == 2


def test_thinking_fragments_never_reach_spoken_text():
    reason = ReasoningFilter()
    parts = ["<th", "ink>private", " reasoning</t", "hink>", "Hello ", "there."]
    assert "".join(reason.feed(part) for part in parts) == "Hello there."


@pytest.mark.parametrize("provider", ["cartesia", "deepgram"])
@pytest.mark.parametrize(
    "resolution",
    ["baseline", "commit", "resumed", "mismatch", "disconnect", "disconnect_partial", "teardown"],
)
async def test_openrouter_pipeline_synthesizes_only_committed_answer(
    monkeypatch, resolution, provider
):
    from openai.types.chat import ChatCompletionChunk
    from pipecat.frames.frames import TTSAudioRawFrame, TTSStoppedFrame
    from pipecat.services.cartesia.tts import CartesiaTTSService

    from voice_platform.benchmark import Onsets, ReplayTransport
    from voice_platform.config import default_stt
    from voice_platform.pipeline import AcknowledgementCache, build_pipeline
    from voice_platform.stt import TaggedCartesia, TaggedFlux

    config = SessionConfiguration(
        tts_voice_id="test", stt=default_stt(provider), eager_enabled=resolution != "baseline"
    )
    runtime = runtime_for(config)
    transport = ReplayTransport(Onsets())
    submitted = []
    generated = []
    stt = None

    async def online(self):
        nonlocal stt
        if isinstance(self, (TaggedCartesia, TaggedFlux)):
            stt = self
            await reconnect()
        await self._call_event_handler("on_connected")

    async def reconnect():
        if provider == "cartesia":
            await stt._handle_message({"type": "connected", "request_id": "test"})
        else:
            await stt._handle_connection_established({"request_id": "test"})

    async def closed_messages():
        for message in ():
            yield message

    async def chunks(self, context):
        generated.append(context.messages.copy())
        count = len(generated)

        async def stream():
            for delta in (
                {
                    "reasoning": "separate hidden reasoning",
                    "reasoning_details": [{"text": "hidden details"}],
                },
                {"content": "<th"},
                {"content": "ink>inline hidden data</think>"},
                {"content": f"Spoken answer {count}."},
            ):
                yield ChatCompletionChunk.model_validate(
                    {
                        "id": "test",
                        "created": 0,
                        "model": "openai/gpt-oss-20b",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": delta}],
                    }
                )

        return stream()

    async def synthesize(self, text, context_id):
        draft = runtime.snapshot()["assistant_draft"]
        assert draft and text in draft["text"]
        assert "hidden" not in draft["text"]
        submitted.append(text)
        await self.append_to_audio_context(
            context_id,
            TTSAudioRawFrame(
                audio=b"\x00\x30" * 960, sample_rate=24000, num_channels=1, context_id=context_id
            ),
        )
        yield None

    async def flush(self, context_id=None):
        if context_id:
            await self.append_to_audio_context(context_id, TTSStoppedFrame(context_id))
            await self.remove_audio_context(context_id)

    monkeypatch.setattr(TaggedCartesia, "_connect", online)
    monkeypatch.setattr(TaggedFlux, "_connect", online)
    monkeypatch.setattr(CartesiaTTSService, "_connect", online)
    monkeypatch.setattr(CartesiaTTSService, "run_tts", synthesize)
    monkeypatch.setattr(CartesiaTTSService, "flush_audio", flush)
    monkeypatch.setattr(InstrumentedOpenRouter, "get_chat_completions", chunks)
    monkeypatch.setattr(InstrumentedOpenRouter, "verify_route", AsyncMock())
    monkeypatch.setattr(AcknowledgementCache, "prepare", AsyncMock(return_value={}))
    handle = await build_pipeline(
        runtime, config, 1, [], AcknowledgementCache(), transport=transport
    )

    async def event(name, content="", index=0):
        if provider == "cartesia":
            cartesia_events = {
                "StartOfTurn": "turn.start",
                "Update": "turn.update",
                "EagerEndOfTurn": "turn.eager_end",
                "TurnResumed": "turn.resume",
                "EndOfTurn": "turn.end",
            }
            await stt._handle_message({"type": cartesia_events[name], "transcript": content})
        else:
            await stt._handle_turn_info({"event": name, "transcript": content, "turn_index": index})

    try:
        await asyncio.wait_for(handle.ready(), 3)
        await event("StartOfTurn")
        await event("Update", "uncommitted prefix")
        assert runtime.partial == "uncommitted prefix"
        abandoned = None
        if resolution == "baseline":
            await event("EagerEndOfTurn", "tell me something")
        elif resolution != "disconnect_partial":
            await event("EagerEndOfTurn", "tell me something")
            await until(lambda: len(generated) == 1)
            abandoned = handle.state.generation
            await until(lambda: abandoned.first_text)
        assert not submitted and not transport.onsets.points
        assert runtime.snapshot()["assistant_draft"] is None

        if resolution == "teardown":
            await handle.stop()
            assert abandoned.cancelled
            assert not submitted
            return
        if resolution == "resumed":
            await event("TurnResumed")
            await event("EndOfTurn", "tell me a longer story")
        elif resolution in ("disconnect", "disconnect_partial"):
            stale_epoch = handle.state.stt_epoch
            # A confirmed fake socket closes before it sends a final turn.
            # Exercise the pinned adapter's receive-loop cleanup.
            with monkeypatch.context() as wire:
                socket = AsyncMock()
                socket.__aiter__.side_effect = closed_messages
                wire.setattr(stt, "_websocket", socket)
                await stt._receive_messages()
            assert runtime.partial == ""
            assert not runtime.transcript
            if abandoned is not None:
                assert abandoned.cancelled
                assert any(
                    event.type == "speculation.cancelled"
                    and event.data["reason"] == "stt_disconnected"
                    for event in runtime.log.events
                )
            assert any(event.type == "turn.aborted" for event in runtime.log.events)

            await reconnect()
            await event("StartOfTurn", index=1)
            stale_transcript = TranscriptionFrame(
                text="old stream text", user_id="human", timestamp="", finalized=True
            )
            stale_stop = ProposedUserStoppedSpeakingFrame()
            for frame in (stale_transcript, stale_stop):
                frame.metadata["stt_epoch"] = stale_epoch
                await stt.push_frame(frame)
            await event("EndOfTurn", "new stream text", index=1)
        elif resolution == "mismatch":
            await event("EndOfTurn", "what is the weather")
        else:
            await event("EndOfTurn", "tell me something")

        await until(lambda: transport.onsets.points)
        await until(lambda: runtime.log.metrics.snapshot()["completed"] == 1)
        expected = 1 if resolution in ("baseline", "commit", "disconnect_partial") else 2
        assert len(generated) == expected
        assert submitted == [f"Spoken answer {expected}."]
        assert transport.onsets.points[0][1] == "substantive"
        if resolution in ("disconnect", "disconnect_partial"):
            assert generated[-1] == [{"role": "user", "content": "new stream text"}]
            assert all(
                line["text"] not in ("old stream text", "uncommitted prefix")
                for line in runtime.transcript
            )
    finally:
        await handle.stop()


async def test_speculation_timeout_allows_final_response(eager_pipeline):
    worker, llm, probe, state = eager_pipeline
    await worker.queue_frame(prediction("same words"))
    await until(lambda: len(llm.calls) == 1)
    abandoned = state.generation
    await until(lambda: abandoned.cancelled)
    assert not probe.texts
    await confirm(worker, "same words", state)
    await until(lambda: probe.texts)
    assert probe.texts == ["response 2"]


async def test_native_barge_in_rejects_late_committed_text(eager_pipeline):
    worker, llm, probe, state = eager_pipeline
    llm.holds.append(asyncio.Event())
    await confirm(worker, "first", state)
    await until(lambda: bool(probe.texts))
    first = state.generation
    state.start()
    await worker.queue_frame(ProposedUserStartedSpeakingFrame())
    await until(lambda: first.cancelled)
    await llm._push_llm_text("late old text")
    await confirm(worker, "correction", state)
    await until(lambda: len(probe.texts) == 2)
    assert probe.texts == ["response 1", "response 2"]
    assert state.runtime.log.metrics.interruptions == 1


async def test_cancelled_tts_context_cannot_publish_late_pcm():
    from pipecat.frames.frames import TTSAudioRawFrame

    config = SessionConfiguration()
    state = TurnState(runtime_for(config), config, 1)
    turn = state.start()
    generation = state.begin_generation(turn.id, False)
    state.contexts["tts-old"] = generation
    coordinator = OutputCoordinator(state, {})
    coordinator.push_frame = AsyncMock()
    state.cancel()
    await coordinator.process_frame(
        TTSAudioRawFrame(
            audio=b"\x01\x00", sample_rate=24000, num_channels=1, context_id="tts-old"
        ),
        FrameDirection.DOWNSTREAM,
    )
    coordinator.push_frame.assert_not_called()


async def test_openrouter_strict_provider_payload_excludes_reasoning():
    from pipecat.services.openrouter.llm import OpenRouterLLMService

    from voice_platform.pipeline import make_llm

    config = SessionConfiguration(llm_upstream_provider="groq", llm_allow_fallbacks=False)
    llm = make_llm(TurnState(runtime_for(config), config, 1))
    try:
        assert isinstance(llm, OpenRouterLLMService)
        params = llm.build_chat_completion_params({"messages": [{"role": "user", "content": "hi"}]})
        assert params["model"] == "openai/gpt-oss-20b"
        assert params["max_tokens"] == 512
        assert params["extra_body"]["provider"] == {
            "order": ["groq"],
            "only": ["groq"],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
        assert params["extra_body"]["reasoning"] == {"effort": "low", "exclude": True}
    finally:
        await llm._client.close()


async def test_delayed_openrouter_output_keeps_original_generation(eager_pipeline, monkeypatch):
    worker, llm, probe, state = eager_pipeline
    let_late_token_through = asyncio.Event()
    late_worker = None

    async def infer(context):
        nonlocal late_worker
        llm.calls.append(context.messages.copy())
        if len(llm.calls) == 1:

            async def late():
                await let_late_token_through.wait()
                await llm._push_llm_text("stale answer")

            late_worker = asyncio.create_task(late())
            await llm._push_llm_text("speculative answer")
            await asyncio.Future()
        else:
            await llm._push_llm_text("fresh answer")

    monkeypatch.setattr(llm, "_process_context", infer)
    try:
        await worker.queue_frame(prediction("partial"))
        await until(lambda: late_worker is not None)
        await worker.queue_frame(UserTurnResponseCancelFrame())
        await until(lambda: state.generation.cancelled)
        await confirm(worker, "finished", state)
        await until(lambda: probe.texts == ["fresh answer"])
        let_late_token_through.set()
        await late_worker
        assert probe.texts == ["fresh answer"]
    finally:
        if late_worker is not None and not late_worker.done():
            late_worker.cancel()
            await asyncio.gather(late_worker, return_exceptions=True)
