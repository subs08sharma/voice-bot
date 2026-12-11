import asyncio
import contextlib
import time
from collections import OrderedDict, deque
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

import httpx
from openai import AsyncOpenAI
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    EagerTranscriptionFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMTextFrame,
    MetricsFrame,
    OutputAudioRawFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    UserAudioRawFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    UserTurnResponseCancelFrame,
)
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.cartesia.tts import CartesiaTTSService, GenerationConfig
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.groq.llm import GroqLLMService
from pipecat.services.openrouter.llm import OpenRouterLLMService
from pipecat.services.tts_service import TextAggregationMode
from pipecat.transports.livekit.transport import LiveKitParams, LiveKitTransport
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop.eager_match_policy import ExactMatch
from pipecat.turns.user_turn_strategies import EagerUserTurnStrategies, ExternalUserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from .config import FLUX_HOSTS, SessionConfiguration
from .domain import ConversationTurn, GenerationIdentity
from .sessions import ConversationRuntime, History


@dataclass(slots=True)
class Generation:
    identity: GenerationIdentity
    speculative: bool
    committed: bool
    stt_epoch: int
    cancelled: bool = False
    published: bool = False
    first_text: bool = False
    first_byte: bool = False
    released: bool = False
    submitted: bool = False
    audio_ready: bool = False
    synthesis_ms: float = 0.0
    pcm_bytes: int = 0


class TurnState:
    def __init__(self, runtime: ConversationRuntime, config: SessionConfiguration, revision: int):
        self.runtime, self.config, self.revision = runtime, config, revision
        self.turn: ConversationTurn | None = None
        self.generation: Generation | None = None
        self.open_turn = False
        self.speech_started_at_ms: float | None = None
        self.last_transition = time.monotonic()
        self.output_drained = asyncio.Event()
        self.output_drained.set()
        self.cancel_reason = "withdrawn"
        self.contexts: OrderedDict[str, Generation] = OrderedDict()
        self.confirmed_turns: deque[str] = deque(maxlen=16)
        self.stt_epoch = 0
        self.accept_input = True
        self.ack: OutputCoordinator | None = None

    def emit(self, kind, *, data=None, generation=None, turn=None, at_ms=None, human=False):
        turn_id = turn or (self.turn.id if self.turn else None)
        if generation:
            turn_id = generation.identity.turn_id
        self.runtime.emit(
            kind,
            data=data,
            turn=turn_id,
            generation=generation.identity.id if generation else None,
            revision=self.revision,
            at_ms=at_ms,
            participant=self.runtime.human.id if human else self.runtime.agent.id,
        )

    def state(self, value):
        self.last_transition = time.monotonic()
        self.runtime.agent_state = value
        self.emit("agent.state", data={"state": value})

    def start(self):
        if not self.open_turn:
            self.turn = ConversationTurn(uuid4().hex, self.runtime.human.id, self.revision)
            self.open_turn = True
            self.runtime.last_activity = self.last_transition = time.monotonic()
            self.speech_started_at_ms = self.last_transition * 1000
            self.emit("speech.started", human=True)
        return self.turn

    def finish_user(self, text: str):
        self.open_turn = False
        self.runtime.partial = ""
        if text:
            self.confirmed_turns.append(self.turn.id)
            self.runtime.transcript.append(
                {"speaker": "human", "text": text[:4000], "turn_id": self.turn.id}
            )
            self.emit("transcript.final", data={"text": text[:4000]}, human=True)

    def begin_generation(self, turn_id: str, speculation: bool):
        generation = Generation(
            GenerationIdentity(uuid4().hex, turn_id, self.revision),
            speculation,
            not speculation,
            self.stt_epoch,
        )
        self.generation = generation
        self.output_drained.clear()
        self.emit(
            "llm.started",
            generation=generation,
            data={
                "speculative": speculation,
                "mode": "eager" if self.config.eager_enabled else "baseline",
                "model": self.config.llm_model,
                "backend": self.runtime.settings.llm_backend,
                "upstream_preference": self.config.llm_upstream_provider,
            },
        )
        self.state("speculating" if speculation else "thinking")
        return generation

    def cancel(self, *, speculation_only=False):
        generation = self.generation
        if not generation or generation.cancelled or self.output_drained.is_set():
            return
        if speculation_only and (not generation.speculative or generation.committed):
            return
        generation.cancelled = True
        if generation.speculative and not generation.committed:
            self.emit(
                "speculation.cancelled", generation=generation, data={"reason": self.cancel_reason}
            )
        else:
            self.emit(
                "output.interrupted",
                generation=generation,
                data={"speech_started_at_ms": self.speech_started_at_ms},
            )
            self.emit("turn.interrupted", generation=generation)
        if self.ack:
            self.ack.cancel_ack()
        self.output_drained.set()
        self.state("listening" if speculation_only else "interrupted")

    def complete(self, generation):
        if (
            generation is not self.generation
            or generation.cancelled
            or self.output_drained.is_set()
        ):
            return
        self.emit(
            "turn.completed" if generation.published else "turn.aborted", generation=generation
        )
        if self.ack:
            self.ack.cancel_ack()
        self.output_drained.set()
        self.state("listening")

    @property
    def idle(self):
        return (
            not self.open_turn
            and self.output_drained.is_set()
            and time.monotonic() - self.last_transition > 0.25
        )


class TaggedFlux(DeepgramFluxSTTService):
    def __init__(self, state: TurnState, **kwargs):
        self.state = state
        self.samples = 0
        self.turn_index: int | None = None
        self.stream_open = False
        self.event_epoch = ContextVar("flux_event_epoch", default=None)
        self.receive_socket = ContextVar("flux_receive_socket", default=None)
        self.audio_clock: deque[tuple[int, int, float]] = deque(maxlen=400)
        super().__init__(**kwargs)

    async def _transport_send_audio(self, audio):
        start = self.samples
        self.samples += len(audio) // 2
        self.audio_clock.append((start, self.samples, time.monotonic() * 1000))
        await super()._transport_send_audio(audio)

    async def _handle_connection_established(self, data):
        await self._end_turn_cut_short()
        self.stream_open = True
        self.samples = 0
        self.audio_clock.clear()
        await super()._handle_connection_established(data)

    async def _receive_messages(self):
        token = self.receive_socket.set(self._get_websocket())
        try:
            await super()._receive_messages()
        finally:
            self.receive_socket.reset(token)

    async def _process_message(self, message):
        socket = self.receive_socket.get()
        if socket is None or socket is self._websocket:
            await super()._process_message(message)

    async def _handle_turn_info(self, data):
        index = data.get("turn_index")
        if data.get("event") == "StartOfTurn":
            self.turn_index = index
        elif self.turn_index is None or index != self.turn_index:
            return
        token = self.event_epoch.set(self.state.stt_epoch)
        try:
            await self._dispatch_turn_info(data)
        finally:
            self.event_epoch.reset(token)

    async def _dispatch_turn_info(self, data):
        event = data.get("event")
        text = (data.get("transcript") or "")[:4000]
        if event == "StartOfTurn":
            self.state.start()
            self.state.emit("flux.start", human=True)
        elif event == "Update":
            self.state.runtime.partial = text
            self.state.emit("flux.update", human=True, data={"text": text})
        elif event == "EagerEndOfTurn":
            self.state.start()
            self.state.emit("flux.eager", human=True, data={"text": text})
        elif event == "TurnResumed":
            self.state.cancel_reason = "speech_resumed"
            self.state.cancel(speculation_only=True)
            self.state.emit("flux.resumed", human=True)
        elif event == "EndOfTurn":
            self.state.start()
            words = data.get("words") or []
            if words and isinstance(words[-1].get("end"), (int, float)):
                offset = words[-1]["end"] * self.sample_rate
                for first, last, at in reversed(self.audio_clock):
                    if first <= offset <= last:
                        self.state.emit(
                            "speech.end_estimated",
                            at_ms=at - (last - offset) * 1000 / self.sample_rate,
                            data={"source": "flux_word_end_at_stt_input"},
                            human=True,
                        )
                        break
            self.state.emit("flux.end", human=True, data={"trigger": data.get("trigger")})
            self.state.cancel_reason = "transcript_changed"
            self.state.finish_user(text)
            self.turn_index = None
        await super()._handle_turn_info({**data, "transcript": text})

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        epoch = self.event_epoch.get()
        if epoch is not None and isinstance(
            frame,
            (
                EagerTranscriptionFrame,
                InterimTranscriptionFrame,
                TranscriptionFrame,
                ProposedUserStartedSpeakingFrame,
                ProposedUserStoppedSpeakingFrame,
                UserTurnResponseCancelFrame,
            ),
        ):
            frame.metadata["flux_epoch"] = epoch
        await super().push_frame(frame, direction)

    async def _end_turn_cut_short(self):
        if not (self.stream_open or self.turn_index is not None or self.state.open_turn):
            return
        self.stream_open = False
        was_speaking = self._user_is_speaking
        self.turn_index = None
        self.state.stt_epoch += 1
        self.state.confirmed_turns.clear()
        self.state.cancel_reason = "stt_disconnected"
        self.state.cancel(speculation_only=True)
        await self._cancel_eager_end_of_turn()
        if self._user_is_speaking or self.state.open_turn:
            self.state.open_turn = False
            self.state.runtime.partial = ""
            self.state.emit("turn.aborted", data={"reason": "stt_disconnected"})
        # Preserve Pipecat's terminal stop signal while dropping unconfirmed text.
        self._turn_transcript = ""
        await super()._end_turn_cut_short()
        if not was_speaking and self.state.turn is not None:
            # An old EOT may already be queued and will be dropped by the epoch check.
            await self.broadcast_frame(ProposedUserStoppedSpeakingFrame)


class InputPolicy(FrameProcessor):
    def __init__(self, state: TurnState, *, before_stt: bool):
        super().__init__()
        self.state = state
        self.before_stt = before_stt

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if (
            self.before_stt
            and isinstance(frame, UserAudioRawFrame)
            and (frame.user_id != self.state.runtime.human.id or not self.state.accept_input)
        ):
            return
        epoch = frame.metadata.get("flux_epoch")
        if not self.before_stt and epoch is not None and epoch != self.state.stt_epoch:
            return
        if (
            not self.before_stt
            and isinstance(frame, EagerTranscriptionFrame)
            and not self.state.config.enable_interruption
            and not self.state.output_drained.is_set()
        ):
            return
        await self.push_frame(frame, direction)


class ReasoningFilter:
    """Remove inline thinking blocks even when delimiters straddle stream chunks."""

    def __init__(self):
        self.pending = ""
        self.hidden = False

    def feed(self, text: str) -> str:
        remaining = self.pending + text
        self.pending = ""
        output = []
        while remaining:
            lower = remaining.lower()
            markers = ("</think>",) if self.hidden else ("<think>", "</think>")
            matches = [(lower.find(marker), marker) for marker in markers if marker in lower]
            if matches:
                at, marker = min(matches)
                if not self.hidden:
                    output.append(remaining[:at])
                self.hidden = marker == "<think>"
                remaining = remaining[at + len(marker) :]
                continue
            carry = max(
                (
                    size
                    for marker in markers
                    for size in range(1, len(marker))
                    if lower.endswith(marker[:size])
                ),
                default=0,
            )
            if not self.hidden:
                output.append(remaining[:-carry] if carry else remaining)
            self.pending = remaining[-carry:] if carry else ""
            break
        return "".join(output)


class VoiceLLMInstrumentation:
    def __init__(self, state: TurnState, **kwargs):
        self.state = state
        self.request: Generation | None = None
        self.request_context: ContextVar[tuple[Generation, ReasoningFilter] | None] = ContextVar(
            "llm_request", default=None
        )
        super().__init__(**kwargs)

    def create_client(self, api_key=None, base_url=None, **kwargs):
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=float(self.state.runtime.settings.provider_timeout_seconds),
        )

    async def process_frame(self, frame, direction):
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, LLMContextFrame):
                turn_id = frame.metadata.get("voice_turn")
                if (
                    not turn_id
                    or frame.metadata.get("flux_epoch") != self.state.stt_epoch
                    or (not frame.speculation and turn_id not in self.state.confirmed_turns)
                ):
                    return
                self.request = self.state.begin_generation(turn_id, frame.speculation)
                if self.request.committed and self.state.ack:
                    self.state.ack.schedule_ack(self.request)
                token = self.request_context.set((self.request, ReasoningFilter()))
                try:
                    await super().process_frame(frame, direction)
                finally:
                    self.request_context.reset(token)
                return
            elif isinstance(frame, UserTurnResponseCancelFrame):
                epoch = frame.metadata.get("flux_epoch")
                if epoch is not None and epoch != self.state.stt_epoch:
                    return
                self.state.cancel(speculation_only=True)
                self.state.cancel_reason = "withdrawn_or_timeout"
            elif isinstance(frame, UserStoppedSpeakingFrame):
                generation = self.state.generation
                if (
                    generation
                    and generation.speculative
                    and not generation.cancelled
                    and not generation.committed
                ):
                    if (
                        generation.stt_epoch == self.state.stt_epoch
                        and generation.identity.turn_id in self.state.confirmed_turns
                    ):
                        generation.committed = True
                        self.state.emit("speculation.committed", generation=generation)
                        self.state.state("thinking")
                        if self.state.ack:
                            self.state.ack.schedule_ack(generation)
                    else:
                        self.state.cancel_reason = "unconfirmed_turn_stop"
                        self.state.cancel(speculation_only=True)
                        await super().process_frame(UserTurnResponseCancelFrame(), direction)
            elif isinstance(frame, InterruptionFrame):
                self.state.cancel()
        await super().process_frame(frame, direction)

    async def _process_context(self, context):
        generation = self.request
        try:
            async with asyncio.timeout(self.state.runtime.settings.provider_timeout_seconds):
                await super()._process_context(context)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.state.emit("llm.failed", generation=generation)
            raise
        else:
            self.state.emit("llm.completed", generation=generation)

    async def stop_ttfb_metrics(self, *, end_time=None):
        request = self.request_context.get()
        if request and not request[0].cancelled and not request[0].first_byte:
            request[0].first_byte = True
            self.state.emit("llm.first_byte", generation=request[0])
        await super().stop_ttfb_metrics(end_time=end_time)

    async def _push_llm_text(self, text):
        request = self.request_context.get()
        if request is None or request[0].cancelled:
            return
        generation, reasoning = request
        speakable = reasoning.feed(text)
        if speakable.strip() and not generation.first_text:
            generation.first_text = True
            self.state.emit("llm.first_speakable", generation=generation)
        if speakable:
            await super()._push_llm_text(speakable)

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        request = self.request_context.get()
        generation = request[0] if request else self.request
        if generation and isinstance(frame, (LLMTextFrame, LLMFullResponseEndFrame)):
            frame.metadata["voice_generation"] = generation
        if generation and isinstance(frame, MetricsFrame):
            for metric in frame.data:
                if isinstance(metric, LLMUsageMetricsData):
                    self.state.emit(
                        "llm.usage", generation=generation, data=metric.value.model_dump()
                    )
        await super().push_frame(frame, direction)

    async def verify_route(self):
        backend = self.state.runtime.settings.llm_backend
        self.state.runtime.providers[backend] = "checking"
        self.state.emit(
            "llm.route_probe", data={"backend": backend, "model": self.state.config.llm_model}
        )
        context = LLMContext([{"role": "user", "content": "Reply OK."}])
        try:
            await self.run_inference(context, max_tokens=32, system_instruction="Reply with OK.")
        except Exception:
            self.state.runtime.providers[backend] = "rejected"
            raise
        self.state.runtime.providers[backend] = "ready"


class InstrumentedOpenRouter(VoiceLLMInstrumentation, OpenRouterLLMService):
    pass


class InstrumentedGroq(VoiceLLMInstrumentation, GroqLLMService):
    pass


def make_llm(state: TurnState):
    config, settings = state.config, state.runtime.settings
    common = {
        "model": config.llm_model,
        "system_instruction": config.system_prompt,
        "temperature": config.llm_temperature,
    }
    if settings.llm_backend == "groq":
        return InstrumentedGroq(
            state,
            api_key=settings.groq_api_key.get_secret_value(),
            settings=GroqLLMService.Settings(
                **common,
                max_completion_tokens=config.llm_max_completion_tokens,
                reasoning_effort=config.llm_reasoning_effort,
                extra={
                    "extra_body": {"include_reasoning": False}
                    if config.llm_model.startswith("openai/")
                    else {"reasoning_format": "hidden"}
                },
            ),
        )

    upstream = config.llm_upstream_provider
    reasoning = {"exclude": True}
    if config.llm_reasoning_effort != "default":
        reasoning["effort"] = config.llm_reasoning_effort
    routing = OpenRouterLLMService.ProviderPreferences(
        order=[upstream] if upstream else None,
        only=[upstream]
        if upstream and not config.llm_allow_fallbacks
        else list(settings.openrouter_providers),
        sort=None
        if upstream or config.llm_routing_priority == "default"
        else config.llm_routing_priority,
        allow_fallbacks=config.llm_allow_fallbacks,
        require_parameters=True,
    )
    return InstrumentedOpenRouter(
        state,
        api_key=settings.openrouter_api_key.get_secret_value(),
        settings=OpenRouterLLMService.Settings(
            **common,
            max_tokens=config.llm_max_completion_tokens,
            provider=routing,
            extra={"extra_body": {"reasoning": reasoning}},
        ),
    )


class ContextPolicy(FrameProcessor):
    def __init__(self, state: TurnState):
        super().__init__()
        self.state = state

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, UserStartedSpeakingFrame):
            self.state.start()
        if isinstance(frame, LLMContextFrame) and direction is FrameDirection.DOWNSTREAM:
            if self.state.turn is None:
                return
            frame.metadata["voice_turn"] = self.state.turn.id
            frame.metadata["flux_epoch"] = self.state.stt_epoch
            if not self.state.config.enable_interruption and not self.state.output_drained.is_set():
                try:
                    await asyncio.wait_for(
                        self.state.output_drained.wait(),
                        self.state.runtime.settings.provider_timeout_seconds,
                    )
                except TimeoutError:
                    self.state.emit(
                        "turn.aborted",
                        turn=frame.metadata["voice_turn"],
                        data={"reason": "previous_output_timeout"},
                    )
                    return
            messages = frame.context.messages[-self.state.config.history_turns * 2 :]
            frame.context.set_messages(messages)
        await self.push_frame(frame, direction)


class InstrumentedCartesia(CartesiaTTSService):
    def __init__(self, state: TurnState, **kwargs):
        self.state = state
        super().__init__(**kwargs)

    async def process_frame(self, frame, direction):
        if direction is FrameDirection.DOWNSTREAM and isinstance(
            frame, (LLMTextFrame, LLMFullResponseEndFrame)
        ):
            generation = frame.metadata.get("voice_generation")
            if (
                generation is None
                or generation.cancelled
                or generation is not self.state.generation
            ):
                return
            if isinstance(frame, LLMTextFrame) and frame.text.strip() and not generation.released:
                generation.released = True
                self.state.emit("llm.released", generation=generation)
        await super().process_frame(frame, direction)

    async def run_tts(self, text, context_id):
        generation = self.state.generation
        if not generation or generation.cancelled or not generation.committed:
            return
        self.state.contexts[context_id] = generation
        if len(self.state.contexts) > 64:
            self.state.contexts.popitem(last=False)
        if not generation.submitted:
            generation.submitted = True
            generation.synthesis_ms = time.monotonic() * 1000
            self.state.emit(
                "tts.submitted", generation=generation, data={"model": self.state.config.tts_model}
            )
            self.state.state("synthesizing")
        async for frame in super().run_tts(text, context_id):
            yield frame

    async def append_to_audio_context(self, context_id, frame):
        generation = self.state.contexts.get(context_id)
        if generation is not None:
            if generation.cancelled:
                if isinstance(frame, TTSAudioRawFrame):
                    return
            elif isinstance(frame, TTSAudioRawFrame):
                generation.pcm_bytes += len(frame.audio)
                if not generation.audio_ready:
                    generation.audio_ready = True
                    self.state.emit("tts.audio", generation=generation)
                    if self.state.ack:
                        self.state.ack.cancel_ack()
            elif isinstance(frame, TTSStoppedFrame) and generation.pcm_bytes:
                audio_ms = generation.pcm_bytes * 1000 / (self.sample_rate * 2)
                synthesis_ms = time.monotonic() * 1000 - generation.synthesis_ms
                self.state.emit(
                    "tts.completed",
                    generation=generation,
                    data={"audio_ms": audio_ms, "real_time_factor": synthesis_ms / audio_ms},
                )
        await super().append_to_audio_context(context_id, frame)


@dataclass
class AcknowledgementAudioFrame(OutputAudioRawFrame):
    pass


class AcknowledgementCache:
    def __init__(self):
        self.entries: OrderedDict[tuple, bytes] = OrderedDict()
        self.prepare_lock = asyncio.Lock()

    async def prepare(self, runtime, config):
        # The same synthesis call confirms the voice route even when fillers are disabled.
        phrases = (
            config.acknowledgement_phrases if config.enable_cached_acknowledgements else ("Okay.",)
        )
        output = {}
        async with self.prepare_lock, httpx.AsyncClient(timeout=5) as client:
            for phrase in phrases:
                key = (
                    phrase,
                    config.tts_voice_id,
                    config.tts_model,
                    config.tts_language,
                    config.tts_speed,
                    runtime.settings.tts_sample_rate,
                    "pcm_s16le",
                )
                if key not in self.entries:
                    response = await client.post(
                        "https://api.cartesia.ai/tts/bytes",
                        headers={
                            "X-API-Key": runtime.settings.cartesia_api_key.get_secret_value(),
                            "Cartesia-Version": "2026-03-01",
                        },
                        json={
                            "model_id": key[2],
                            "transcript": phrase,
                            "voice": {"mode": "id", "id": key[1]},
                            "language": key[3],
                            "generation_config": {"speed": key[4]},
                            "output_format": {
                                "container": "raw",
                                "encoding": key[6],
                                "sample_rate": key[5],
                            },
                        },
                    )
                    response.raise_for_status()
                    if not 0 < len(response.content) <= key[5] * 2 * 3:
                        raise ValueError("Acknowledgement clip exceeded its PCM bound")
                    self.entries[key] = response.content
                    if len(self.entries) > 48:
                        self.entries.popitem(last=False)
                self.entries.move_to_end(key)
                output[phrase] = self.entries[key]
        return output if config.enable_cached_acknowledgements else {}


class OutputCoordinator(FrameProcessor):
    def __init__(self, state: TurnState, clips: dict[str, bytes]):
        super().__init__()
        self.state, self.clips = state, clips
        self.ack_task: asyncio.Task | None = None
        self.ack_generation: Generation | None = None
        self.last_phrase = None
        self.ack_published = False

    def cancel_ack(self):
        if self.ack_task and not self.ack_task.done():
            self.ack_task.cancel()
        self.ack_task = None

    async def cleanup(self):
        task = self.ack_task
        self.cancel_ack()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await super().cleanup()

    def schedule_ack(self, generation):
        if not self.clips or self.ack_generation is generation:
            return
        self.cancel_ack()
        self.ack_generation = generation
        self.ack_published = False
        self.ack_task = self.create_task(self.play_ack(generation))

    async def play_ack(self, generation):
        await asyncio.sleep(self.state.config.acknowledgement_delay_ms / 1000)
        if (
            generation.cancelled
            or generation.audio_ready
            or self.state.generation is not generation
        ):
            return
        choices = list(self.clips)
        phrase = (
            choices[(choices.index(self.last_phrase) + 1) % len(choices)]
            if self.last_phrase in choices
            else choices[0]
        )
        self.last_phrase = phrase
        self.state.emit("ack.started", generation=generation, data={"phrase": phrase})
        rate = self.state.runtime.settings.tts_sample_rate
        chunk_bytes = rate * 2 // 50
        clip = self.clips[phrase]
        for start in range(0, len(clip), chunk_bytes):
            if generation.cancelled or generation.audio_ready:
                break
            audio = clip[start : start + chunk_bytes].ljust(chunk_bytes, b"\0")
            await self.push_frame(AcknowledgementAudioFrame(audio, rate, 1))
            await asyncio.sleep(0.02)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            generation = self.state.generation
            tagged = frame.metadata.get("voice_generation")
            if (
                tagged is not None
                and tagged.cancelled
                and isinstance(frame, (LLMTextFrame, LLMFullResponseEndFrame))
            ):
                return
            if (
                isinstance(frame, (InterruptionFrame, UserStartedSpeakingFrame))
                and self.state.config.enable_interruption
            ):
                self.cancel_ack()
            if isinstance(frame, TTSAudioRawFrame):
                generation = self.state.contexts.get(frame.context_id)
                if not generation or generation.cancelled or not generation.committed:
                    return
        await self.push_frame(frame, direction)


class PublishedAudio(FrameProcessor):
    def __init__(self, state: TurnState, coordinator: OutputCoordinator):
        super().__init__()
        self.state, self.coordinator = state, coordinator

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        generation = self.state.generation
        if direction is FrameDirection.DOWNSTREAM and generation:
            if isinstance(frame, AcknowledgementAudioFrame):
                if not self.coordinator.ack_published:
                    self.coordinator.ack_published = True
                    self.state.emit("ack.published", generation=self.coordinator.ack_generation)
            elif (
                isinstance(frame, TTSAudioRawFrame)
                and not generation.cancelled
                and not generation.published
            ):
                generation.published = True
                self.state.emit("output.published", generation=generation)
                self.state.state("speaking")
            elif isinstance(frame, LLMFullResponseEndFrame):
                completed = frame.metadata.get("voice_generation")
                if completed is not None:
                    self.state.complete(completed)
            if isinstance(frame, BotStoppedSpeakingFrame):
                self.state.emit("output.stopped", generation=generation)
        await self.push_frame(frame, direction)


class RunningPipeline:
    def __init__(self, worker, runner, context, state, ready_events, llm=None):
        self.worker, self.runner, self.context = worker, runner, context
        self.state, self.ready_events = state, ready_events
        self.llm = llm
        self.task = asyncio.create_task(runner.run(), name=f"pipe-{state.runtime.session.id}")

    @property
    def idle(self):
        return self.state.idle

    async def ready(self):
        readiness = asyncio.ensure_future(
            asyncio.gather(*(event.wait() for event in self.ready_events))
        )
        try:
            done, _ = await asyncio.wait(
                (readiness, self.task), return_when=asyncio.FIRST_COMPLETED
            )
            if self.task in done:
                self.task.result()
                raise RuntimeError("Pipeline ended during startup")
            if self.llm:
                await self.llm.verify_route()
            if self.task.done():
                raise RuntimeError("Pipeline ended during provider confirmation")
            self.state.accept_input = True
        finally:
            readiness.cancel()
            await asyncio.gather(readiness, return_exceptions=True)

    async def stop(self):
        self.state.accept_input = False
        self.state.cancel_reason = "pipeline_stopped"
        self.state.cancel(speculation_only=True)
        if not self.task.done():
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(4):
                    await self.worker.cancel()
                    await asyncio.shield(self.task)
            if not self.task.done():
                self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    def history(self) -> History:
        return [
            dict(message)
            for message in self.context.messages
            if isinstance(message, dict)
            and isinstance(message.get("content"), str)
            and message.get("role") in ("user", "assistant")
        ]


async def build_pipeline(
    runtime: ConversationRuntime,
    config: SessionConfiguration,
    revision: int,
    history: History,
    cache: AcknowledgementCache,
    *,
    transport=None,
):
    settings = runtime.settings
    state = TurnState(runtime, config, revision)
    state.accept_input = False
    clips = await cache.prepare(runtime, config)
    if transport is None:
        transport = LiveKitTransport(
            url=settings.livekit_url,
            token=runtime.media.token(runtime.session.room.id, runtime.agent),
            room_name=runtime.session.room.id,
            params=LiveKitParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                audio_in_sample_rate=settings.stt_sample_rate,
                audio_out_sample_rate=settings.tts_sample_rate,
                audio_in_channels=1,
                audio_out_channels=1,
                audio_in_user_tracks=True,
                audio_out_queue_size_ms=120,
                audio_out_10ms_chunks=2,
            ),
        )
    stt = TaggedFlux(
        state,
        api_key=settings.deepgram_api_key.get_secret_value(),
        sample_rate=settings.stt_sample_rate,
        url=f"wss://{FLUX_HOSTS[settings.stt_region]}/v2/listen",
        enable_eager_end_of_turn=config.eager_enabled,
        should_interrupt=config.enable_interruption,
        mip_opt_out=True,
        settings=DeepgramFluxSTTService.Settings(
            model=config.stt_model,
            eager_eot_threshold=config.eager_eot_threshold if config.eager_enabled else None,
            eot_threshold=config.eot_threshold,
            eot_timeout_ms=config.eot_timeout_ms,
        ),
    )
    llm = make_llm(state)
    tts = InstrumentedCartesia(
        state,
        api_key=settings.cartesia_api_key.get_secret_value(),
        sample_rate=settings.tts_sample_rate,
        encoding="pcm_s16le",
        container="raw",
        text_aggregation_mode=TextAggregationMode(config.tts_text_aggregation),
        max_buffer_delay_ms=config.tts_buffer_ms,
        settings=CartesiaTTSService.Settings(
            voice=config.tts_voice_id,
            model=config.tts_model,
            language=config.tts_language,
            generation_config=GenerationConfig(speed=config.tts_speed),
        ),
    )
    policy = (
        EagerUserTurnStrategies(
            enable_interruptions=config.enable_interruption,
            match_policy=ExactMatch(),
            speculation_timeout=config.speculation_timeout_ms / 1000,
        )
        if config.eager_enabled
        else ExternalUserTurnStrategies(enable_interruptions=config.enable_interruption)
    )
    vad = None
    if config.enable_silero_vad:
        vad = await asyncio.to_thread(
            SileroVADAnalyzer,
            sample_rate=settings.stt_sample_rate,
            params=VADParams(
                confidence=config.vad_confidence,
                start_secs=config.vad_start_secs,
                stop_secs=config.vad_stop_secs,
                min_volume=config.vad_min_volume,
            ),
        )
        policy.start.insert(
            0, VADUserTurnStartStrategy(enable_interruptions=config.enable_interruption)
        )
    context = LLMContext(history[-config.history_turns * 2 :])
    user, assistant = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=policy,
            vad_analyzer=vad,
        ),
    )

    @assistant.event_handler("on_assistant_turn_stopped")
    async def assistant_stopped(_aggregator, message):
        if message.content:
            generation = state.generation
            text = message.content[:6000]
            runtime.transcript.append(
                {
                    "speaker": "agent",
                    "text": text,
                    "turn_id": generation.identity.turn_id if generation else None,
                    "interrupted": message.interrupted,
                }
            )
            state.emit(
                "transcript.assistant",
                generation=generation,
                data={"text": text, "interrupted": message.interrupted},
            )

    @user.event_handler("on_user_turn_stop_timeout")
    async def turn_timeout(_aggregator):
        state.open_turn = False
        state.emit("turn.aborted", data={"reason": "turn_stop_timeout"})

    coordinator = OutputCoordinator(state, clips)
    state.ack = coordinator
    worker = PipelineWorker(
        Pipeline(
            [
                transport.input(),
                InputPolicy(state, before_stt=True),
                stt,
                InputPolicy(state, before_stt=False),
                user,
                ContextPolicy(state),
                llm,
                tts,
                coordinator,
                transport.output(),
                PublishedAudio(state, coordinator),
                assistant,
            ]
        ),
        params=PipelineParams(
            audio_in_sample_rate=settings.stt_sample_rate,
            audio_out_sample_rate=settings.tts_sample_rate,
            enable_metrics=settings.enable_metrics,
            enable_usage_metrics=settings.enable_metrics,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.END,
    )
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False, check_dangling_tasks=False)
    await runner.add_workers(worker)
    started = asyncio.Event()

    @worker.event_handler("on_pipeline_started")
    async def pipeline_started(_worker, _frame):
        started.set()

    @worker.event_handler("on_pipeline_error")
    async def provider_error(_worker, frame):
        state.emit(
            "provider.error",
            data={
                "message": "A provider or media operation failed.",
                "provider": getattr(frame.processor, "name", None),
                "fatal": frame.fatal,
            },
        )

    readiness = [started]
    for name, service in (("livekit", transport), ("deepgram", stt), ("cartesia", tts)):
        ready = asyncio.Event()
        readiness.append(ready)

        def connected_handler(provider, signal):
            async def connected(_service, *_args):
                runtime.providers[provider] = "connected"
                state.emit("provider.status", data={"provider": provider, "state": "connected"})
                signal.set()

            return connected

        def disconnected_handler(provider):
            async def disconnected(_service, *_args):
                runtime.providers[provider] = "disconnected"
                state.emit("provider.status", data={"provider": provider, "state": "disconnected"})

            return disconnected

        service.event_handler("on_connected")(connected_handler(name, ready))
        service.event_handler("on_disconnected")(disconnected_handler(name))

    @transport.event_handler("on_participant_connected")
    async def joined(_transport, participant):
        if participant == runtime.human.id:
            runtime.on_participant(True)

    @transport.event_handler("on_participant_disconnected")
    async def departed(_transport, participant):
        if participant == runtime.human.id:
            runtime.on_participant(False)

    return RunningPipeline(worker, runner, context, state, readiness, llm)
