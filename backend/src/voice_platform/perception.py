"""Raw LiveKit microphone routing and independently supervised Pipecat STT workers."""

import asyncio
import contextlib
import itertools
from dataclasses import dataclass, field
from uuid import uuid4

from livekit import rtc
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.frames.frames import UserAudioRawFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.workers.runner import WorkerRunner

from .group import ParticipantEvent, Signal, now_ms
from .stt import make_stt


class ParticipantPerceptionRuntime:
    """One track incarnation, with a new epoch for each provider connection."""

    participant_stream = True

    def __init__(self, router, identity, current):
        self.router, self.identity, self.current = router, identity, current
        self.runtime, self.config, self.revision = router.runtime, router.config, router.revision
        self.stt_epoch = next(router.epochs)
        self.sequence = 0
        self.turn_id = None
        self.ready = asyncio.Event()
        self.vad_active = False
        self.last_vad_report = 0.0
        self.overloaded = False

    def report(self, signal, *, text="", at_ms=None, source="", force=False):
        if not force and not self.current():
            return
        self.sequence += 1
        accepted = self.router.coordinator.put(
            ParticipantEvent(
                self.runtime.session.room.id,
                self.identity,
                self.stt_epoch,
                self.revision,
                signal,
                now_ms() if at_ms is None else at_ms,
                self.sequence,
                self.turn_id,
                text,
                source,
            )
        )
        if not accepted:
            self.overloaded = True

    def connected(self):
        if self.ready.is_set():
            return
        self.stt_epoch = next(self.router.epochs)
        self.turn_id = None
        self.report(Signal.CONNECTED, source=self.config.stt.provider)
        self.ready.set()
        if self.vad_active:
            self.report(Signal.SPEECH_START, source="silero_input")

    def disconnected(self, *, source="provider_disconnected", force=False):
        self.report(Signal.DISCONNECTED, source=source, force=force)
        self.ready.clear()
        self.turn_id = None

    def observe_turn(self, event, text, data):
        if not self.ready.is_set() or not self.current():
            return
        if event == "start":
            if self.turn_id is not None:
                return
            self.turn_id = uuid4().hex
        if self.turn_id is None:
            return
        self.report(
            Signal(event),
            text=text,
            source=str(data.get("trigger") or self.config.stt.provider)[:80],
        )
        if event == "end":
            self.turn_id = None

    def emit(self, kind, *, data=None, at_ms=None, **_):
        # Shared Flux adapter translates provider sample offsets into the
        # monotonic input clock for its own socket.
        if kind == "speech.end_estimated" and self.turn_id:
            self.report(Signal.ESTIMATED_END, at_ms=at_ms, source=data["source"])

    async def run(self, audio):
        settings = self.runtime.settings
        self.report(Signal.CONNECTING, source=self.config.stt.provider)
        stt = make_stt(self)
        vad = None
        if self.config.enable_silero_vad:
            vad = await asyncio.to_thread(
                SileroVADAnalyzer,
                sample_rate=settings.stt_sample_rate,
                params=VADParams(
                    confidence=self.config.vad_confidence,
                    start_secs=self.config.vad_start_secs,
                    stop_secs=self.config.vad_stop_secs,
                    min_volume=self.config.vad_min_volume,
                ),
            )
            vad.set_sample_rate(settings.stt_sample_rate)
        # Native provider frames end in this worker. Only report() enters the room.
        worker = PipelineWorker(
            Pipeline([stt]),
            params=PipelineParams(audio_in_sample_rate=settings.stt_sample_rate),
            processor_unusable_policy=ProcessorUnusablePolicy.END,
            enable_rtvi=False,
        )
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False, check_dangling_tasks=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run(), name=f"stt-{self.identity}")
        pump = None
        try:
            async with asyncio.timeout(settings.provider_timeout_seconds):
                pending_ready = asyncio.create_task(self.ready.wait())
                try:
                    done, _ = await asyncio.wait(
                        (task, pending_ready), return_when=asyncio.FIRST_COMPLETED
                    )
                    if task in done:
                        task.result()
                        raise ConnectionError("Participant STT ended during setup")
                finally:
                    pending_ready.cancel()
                    await asyncio.gather(pending_ready, return_exceptions=True)
            pump = asyncio.create_task(
                self.pump(audio, stt, vad), name=f"microphone-{self.identity}"
            )
            done, _ = await asyncio.wait((task, pump), return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                finished.result()
        finally:
            self.ready.clear()
            if pump is not None:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
            if not task.done():
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(3):
                        await worker.cancel()
                        await asyncio.shield(task)
                if not task.done():
                    task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def pump(self, audio, stt, vad):
        async for event in audio:
            if not self.current():
                return
            if self.overloaded:
                raise ConnectionError("Participant event queue saturated")
            frame = event.frame
            pcm = frame.data.tobytes()
            if vad is not None:
                state = await vad.analyze_audio(pcm)
                if state == VADState.SPEAKING and not self.vad_active:
                    self.vad_active = True
                    self.last_vad_report = now_ms()
                    self.report(Signal.SPEECH_START, source="silero_input")
                elif state == VADState.SPEAKING and now_ms() - self.last_vad_report >= 750:
                    self.last_vad_report = now_ms()
                    self.report(
                        Signal.SPEECH_ACTIVITY, at_ms=self.last_vad_report, source="silero_input"
                    )
                elif state == VADState.QUIET and self.vad_active:
                    self.vad_active = False
                    self.report(Signal.SPEECH_STOP, source="silero_input")
            if not self.ready.is_set() or not self.current():
                continue
            data = UserAudioRawFrame(
                user_id=self.identity,
                audio=pcm,
                sample_rate=frame.sample_rate,
                num_channels=frame.num_channels,
            )
            consumed = asyncio.Event()

            async def processed(*_, completion=consumed):
                completion.set()

            await stt.queue_frame(data, callback=processed)
            # At most one queued audio frame per worker. The RTC ring owns the
            # rest of the bounded buffer if the provider falls behind.
            async with asyncio.timeout(self.runtime.settings.provider_timeout_seconds):
                await consumed.wait()


@dataclass(slots=True)
class TrackBinding:
    identity: str
    sid: str
    track: rtc.Track
    runtime: ParticipantPerceptionRuntime | None = None
    task: asyncio.Task | None = None
    retired: asyncio.Event = field(default_factory=asyncio.Event)


class ParticipantAudioRouter:
    def __init__(self, runtime, config, revision, coordinator, audio_factory=rtc.AudioStream):
        self.runtime, self.config, self.revision = runtime, config, revision
        self.coordinator = coordinator
        self.audio_factory = audio_factory
        self.epochs = itertools.count(1)
        self.bindings: dict[str, TrackBinding] = {}
        self.tasks: set[asyncio.Task] = set()
        self.retiring: dict[str, asyncio.Task] = {}
        self.room: rtc.Room | None = None
        self.active = False
        self.closed = False

    def attach(self, room: rtc.Room):
        if self.room is room or self.closed:
            return
        self.room = room
        room.on("participant_connected", self.participant_connected)
        room.on("participant_disconnected", self.participant_disconnected)
        room.on("track_subscribed", self.track_subscribed)
        room.on("track_unsubscribed", self.track_unsubscribed)
        room.on("track_muted", self.track_muted)
        room.on("track_unmuted", self.track_unmuted)
        room.on("reconnected", self.reconcile)
        room.on("reconnecting", self.reconnecting)
        if self.active:
            self.reconcile()

    def activate(self):
        self.active = True
        if self.room:
            self.reconcile()

    def allowed(self, identity):
        return self.active and not self.closed and identity in self.runtime.humans

    def participant_connected(self, participant):
        if self.allowed(participant.identity):
            self.runtime.media_participant(participant.identity, True)
            self.runtime.refresh_configuration()

    def participant_disconnected(self, participant):
        identity = participant.identity
        if not self.allowed(identity):
            return
        # SDK duplicates or a delayed departure for a previous connection must
        # not remove the identity now represented by a new participant SID.
        current = self.room.remote_participants.get(identity)
        if current is not None and current.sid != participant.sid:
            return
        self.runtime.media_participant(identity, False)
        self.revoke(identity, "media_disconnected")
        self.runtime.refresh_configuration()

    def reconnecting(self):
        for identity in tuple(self.bindings):
            self.revoke(identity, "room_media_reconnecting")

    def reconcile(self):
        if not self.active or not self.room:
            return
        remote = self.room.remote_participants
        for identity in tuple(self.runtime.humans):
            if identity not in remote:
                self.runtime.media_participant(identity, False)
                self.revoke(identity, "media_disconnected")
        for participant in remote.values():
            self.participant_connected(participant)
            for publication in participant.track_publications.values():
                if publication.track:
                    self.track_subscribed(publication.track, publication, participant)
        self.runtime.refresh_configuration()

    def microphone(self, publication):
        return (
            publication.kind == rtc.TrackKind.KIND_AUDIO
            and publication.source == rtc.TrackSource.SOURCE_MICROPHONE
        )

    def track_subscribed(self, track, publication, participant):
        identity = participant.identity
        if not self.active or self.closed:
            return
        if not self.allowed(identity) or not self.microphone(publication):
            publication.set_subscribed(False)
            return
        self.participant_connected(participant)
        head = self.bindings.get(identity)
        if head and head.sid == publication.sid and head.track is track:
            return
        if publication.muted:
            if not head:
                self.set_muted(identity, True)
            return
        self.set_muted(identity, False)
        self.revoke(identity, "track_replaced")
        binding = self.bindings[identity] = TrackBinding(identity, publication.sid, track)
        previous = self.retiring.get(identity)
        binding.task = asyncio.create_task(
            self.supervise(binding, previous), name=f"track-{identity}"
        )
        self.tasks.add(binding.task)
        binding.task.add_done_callback(self.tasks.discard)

    def track_unsubscribed(self, track, publication, participant):
        head = self.bindings.get(participant.identity)
        if head and head.sid == publication.sid and head.track is track:
            self.revoke(participant.identity, "track_unsubscribed")

    def track_muted(self, participant, publication):
        identity = participant.identity
        head = self.bindings.get(identity)
        if (
            self.allowed(identity)
            and self.microphone(publication)
            and (not head or head.sid == publication.sid)
        ):
            self.set_muted(identity, True)
            self.revoke(identity, "microphone_muted")

    def track_unmuted(self, participant, publication):
        if (
            publication.track
            and self.allowed(participant.identity)
            and self.microphone(publication)
        ):
            self.track_subscribed(publication.track, publication, participant)

    def set_muted(self, identity, muted):
        human = self.runtime.humans[identity]
        if human.muted != muted:
            human.muted = muted
            self.runtime.emit("media.muted", data={"muted": muted}, participant=identity)
            self.runtime.refresh_configuration()

    def depart(self, identity):
        retiring = self.revoke(identity, "participant_left")
        stream = self.coordinator.streams.get(identity)
        if stream:
            self.coordinator.put(
                ParticipantEvent(
                    self.runtime.session.room.id,
                    identity,
                    stream.epoch,
                    self.revision,
                    Signal.DISCONNECTED,
                    now_ms(),
                    stream.sequence + 1,
                    source="participant_left",
                )
            )
        return retiring or self.retiring.get(identity)

    def revoke(self, identity, reason):
        binding = self.bindings.pop(identity, None)
        if not binding:
            return
        binding.retired.set()
        if binding.runtime:
            binding.runtime.disconnected(source=reason, force=True)
        # Cancellation starts immediately. Successive replacements chain their
        # cleanup before creating a new socket against the same reserved slot.
        if binding.task and binding.runtime:
            self.retiring[identity] = binding.task
            binding.task.cancel()

            def released(task):
                if self.retiring.get(identity) is task:
                    self.retiring.pop(identity, None)

            binding.task.add_done_callback(released)
            return binding.task

    async def supervise(self, binding, previous):
        if previous:
            await asyncio.gather(asyncio.shield(previous), return_exceptions=True)

        def current():
            return (
                not binding.retired.is_set()
                and self.bindings.get(binding.identity) is binding
                and self.allowed(binding.identity)
            )

        retry = 0.25
        while current():
            perception = binding.runtime = ParticipantPerceptionRuntime(
                self, binding.identity, current
            )
            audio = None
            try:
                audio = self.audio_factory(
                    binding.track,
                    sample_rate=self.runtime.settings.stt_sample_rate,
                    num_channels=1,
                    capacity=24,
                    frame_size_ms=20,
                )
                await perception.run(audio)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - degradation is isolated to this track
                perception.report(Signal.DEGRADED, source=type(exc).__name__)
            else:
                perception.disconnected(source="audio_reader_ended")
            finally:
                if audio is not None:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(2):
                            await audio.aclose()
            if current():
                await asyncio.sleep(retry)
                retry = min(retry * 2, 4)

    async def close(self):
        self.active = False
        self.closed = True
        self.bindings.clear()
        if self.room:
            handlers = {
                "participant_connected": self.participant_connected,
                "participant_disconnected": self.participant_disconnected,
                "track_subscribed": self.track_subscribed,
                "track_unsubscribed": self.track_unsubscribed,
                "track_muted": self.track_muted,
                "track_unmuted": self.track_unmuted,
                "reconnected": self.reconcile,
                "reconnecting": self.reconnecting,
            }
            for name, handler in handlers.items():
                self.room.off(name, handler)
        tasks = tuple(self.tasks)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
