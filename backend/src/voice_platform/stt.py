"""Thin turn-aware adapters for the pinned Pipecat transports."""

import asyncio
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from pipecat.frames.frames import (
    ControlFrame,
    EagerTranscriptionFrame,
    InterimTranscriptionFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    UserTurnResponseCancelFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.cartesia.turns.stt import CartesiaTurnsSTTService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

from .config import FLUX_HOSTS

if TYPE_CHECKING:
    from .pipeline import TurnState


TURN_FRAMES = (
    EagerTranscriptionFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    UserTurnResponseCancelFrame,
)


@dataclass
class STTTurnBoundaryFrame(ControlFrame):
    processed: asyncio.Event


class TurnStreamInstrumentation:
    """Fence queued provider frames without changing Pipecat's turn strategies."""

    def __init__(self, state: "TurnState", **kwargs):
        self.state = state
        self.stream_open = False
        self.provider_turn_open = False
        self.turn_boundary: asyncio.Event | None = None
        self.event_epoch = ContextVar("stt_event_epoch", default=None)
        self.receive_socket = ContextVar("stt_receive_socket", default=None)
        super().__init__(**kwargs)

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

    async def _stream_connected(self):
        if getattr(self.state, "participant_stream", False):
            await self._end_turn_cut_short()
            self.stream_open = True
            self.state.connected()
            return
        await self._end_turn_cut_short()
        if self.turn_boundary is not None:
            async with asyncio.timeout(2):
                await self.turn_boundary.wait()
            self.turn_boundary = None
        self.state.stt_draining = False
        self.stream_open = True

    async def _dispatch_turn(self, event, data, native_handler):
        if event == "start":
            self.provider_turn_open = True
        elif not self.provider_turn_open:
            return

        text = (data.get("transcript") or "")[:4000]
        token = self.event_epoch.set(self.state.stt_epoch)
        try:
            self._observe_turn(event, text, data)
            await native_handler({**data, "transcript": text})
        finally:
            self.event_epoch.reset(token)

    def _observe_turn(self, event, text, data):
        if getattr(self.state, "participant_stream", False):
            self.state.observe_turn(event, text, data)
            self.provider_turn_open = event != "end"
            return
        details = {"provider": self.state.config.stt.provider, "model": self.state.config.stt.model}
        if event == "start":
            self.state.start()
        elif event == "update":
            self.state.runtime.partial = text
            details["text"] = text
        elif event == "eager":
            details["text"] = text
        elif event == "resumed":
            self.state.cancel_reason = "speech_resumed"
            self.state.cancel(speculation_only=True)
        elif event == "end":
            self.provider_turn_open = False
            self.state.cancel_reason = "transcript_changed" if text else "empty_transcript"
            if not text:
                self.state.cancel(speculation_only=True)
            self.state.finish_user(text)
            if data.get("trigger") is not None:
                details["trigger"] = data["trigger"]
        self.state.emit(f"stt.{event}", human=True, data=details)

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        epoch = self.event_epoch.get()
        if epoch is not None and isinstance(frame, TURN_FRAMES):
            frame.metadata["stt_epoch"] = epoch
        await super().push_frame(frame, direction)

    async def _end_turn_cut_short(self):
        if getattr(self.state, "participant_stream", False):
            if self.stream_open:
                self.state.disconnected()
            self.stream_open = self.provider_turn_open = False
            self._turn_transcript = ""
            await self._cancel_eager_end_of_turn()
            await super()._end_turn_cut_short()
            return
        if not (self.stream_open or self.provider_turn_open or self.state.open_turn):
            return

        self.stream_open = False
        self.provider_turn_open = False
        self.state.stt_draining = True
        was_speaking = self._user_is_speaking
        self.state.stt_epoch += 1
        self.state.confirmed_turns.clear()
        self.state.cancel_reason = "stt_disconnected"
        self.state.cancel(speculation_only=True)
        await self._cancel_eager_end_of_turn()
        if was_speaking or self.state.open_turn:
            self.state.open_turn = False
            self.state.runtime.partial = ""
            self.state.emit(
                "turn.aborted",
                data={
                    "reason": "stt_disconnected",
                    "provider": self.state.config.stt.provider,
                },
            )

        # Both adapters normally emit unfinalized text at disconnect. End the
        # native turn without letting that text enter the conversation history.
        self._turn_transcript = ""
        await super()._end_turn_cut_short()
        if not was_speaking and self.state.turn is not None:
            # An EOT might already be queued on the now-invalid epoch.
            await self.broadcast_frame(ProposedUserStoppedSpeakingFrame)
        if not was_speaking and self.state.turn is None:
            return
        # A new start is a system frame and would otherwise overtake the old
        # control-frame stop. Wait for the native aggregator to drain it.
        self.turn_boundary = asyncio.Event()
        await self.push_frame(STTTurnBoundaryFrame(self.turn_boundary))


class TaggedFlux(TurnStreamInstrumentation, DeepgramFluxSTTService):
    turn_events: ClassVar[dict[str, str]] = {
        "StartOfTurn": "start",
        "Update": "update",
        "EagerEndOfTurn": "eager",
        "TurnResumed": "resumed",
        "EndOfTurn": "end",
    }

    def __init__(self, state: "TurnState", **kwargs):
        self.samples = 0
        self.turn_index: int | None = None
        self.audio_clock: deque[tuple[int, int, float]] = deque(maxlen=400)
        super().__init__(state, **kwargs)

    async def _transport_send_audio(self, audio):
        start = self.samples
        self.samples += len(audio) // 2
        self.audio_clock.append((start, self.samples, time.monotonic() * 1000))
        await super()._transport_send_audio(audio)

    async def _handle_connection_established(self, data):
        await self._stream_connected()
        self.turn_index = None
        self.samples = 0
        self.audio_clock.clear()
        await super()._handle_connection_established(data)

    async def _handle_turn_info(self, data):
        event = self.turn_events.get(data.get("event"))
        if event is None:
            await super()._handle_turn_info(data)
            return
        index = data.get("turn_index")
        if event == "start":
            self.turn_index = index
        elif self.turn_index is None or index != self.turn_index:
            return
        await self._dispatch_turn(event, data, super()._handle_turn_info)

    def _observe_turn(self, event, text, data):
        if event == "end":
            self.turn_index = None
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
        super()._observe_turn(event, text, data)

    async def _end_turn_cut_short(self):
        self.turn_index = None
        await super()._end_turn_cut_short()


class TaggedCartesia(TurnStreamInstrumentation, CartesiaTurnsSTTService):
    turn_events: ClassVar[dict[str, str]] = {
        "turn.start": "start",
        "turn.update": "update",
        "turn.eager_end": "eager",
        "turn.resume": "resumed",
        "turn.end": "end",
    }

    async def _handle_connected(self, data):
        await self._stream_connected()
        await super()._handle_connected(data)

    async def _handle_message(self, data):
        event = self.turn_events.get(data.get("type")) if isinstance(data, dict) else None
        if event is None:
            await super()._handle_message(data)
        else:
            await self._dispatch_turn(event, data, super()._handle_message)


def make_stt(state: "TurnState") -> TaggedCartesia | TaggedFlux:
    config, settings = state.config, state.runtime.settings
    stt = config.stt
    common = {
        "sample_rate": settings.stt_sample_rate,
        "enable_eager_end_of_turn": config.eager_enabled,
        "should_interrupt": config.enable_interruption
        and not getattr(state, "participant_stream", False),
    }
    if stt.provider == "deepgram":
        return TaggedFlux(
            state,
            api_key=settings.deepgram_api_key.get_secret_value(),
            url=f"wss://{FLUX_HOSTS[settings.stt_region]}/v2/listen",
            mip_opt_out=True,
            settings=DeepgramFluxSTTService.Settings(
                model=stt.model,
                eager_eot_threshold=stt.eager_eot_threshold if config.eager_enabled else None,
                eot_threshold=stt.eot_threshold,
                eot_timeout_ms=stt.eot_timeout_ms,
            ),
            **common,
        )
    return TaggedCartesia(
        state,
        api_key=settings.cartesia_api_key.get_secret_value(),
        settings=CartesiaTurnsSTTService.Settings(
            model=stt.model,
            turn_start_threshold=stt.turn_start_threshold,
            turn_eager_end_threshold=stt.turn_eager_end_threshold,
            turn_end_threshold=stt.turn_end_threshold,
            turn_end_timeout_ms=stt.turn_end_timeout_ms,
        ),
        **common,
    )
