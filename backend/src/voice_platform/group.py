"""Participant events and the single writer for conversational state in a room."""

import asyncio
import json
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from unicodedata import category
from unicodedata import normalize as unicode_normalize
from uuid import uuid4

from .config import GroupConfiguration, SessionConfiguration
from .sessions import GroupRoomRuntime


def now_ms() -> float:
    return time.monotonic() * 1000


class Signal(StrEnum):
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    DEGRADED = "degraded"
    START = "start"
    PARTIAL = "update"
    EAGER = "eager"
    RESUME = "resumed"
    END = "end"
    SPEECH_START = "speech_started"
    SPEECH_ACTIVITY = "speech_activity"
    SPEECH_STOP = "speech_stopped"
    ESTIMATED_END = "speech_end_estimated"
    INVITE = "address"


@dataclass(frozen=True, slots=True)
class ParticipantEvent:
    room_id: str
    participant_id: str
    stream_epoch: int
    revision: int
    signal: Signal
    at_ms: float
    sequence: int
    turn_id: str | None = None
    text: str = ""
    source: str = ""
    clock: str = "server_monotonic"


@dataclass(slots=True)
class OpenTurn:
    id: str
    started: float
    text: str = ""
    eager_text: str = ""
    speech_end: float | None = None
    acoustic_start: float | None = None
    interruption_due: float | None = None


@dataclass(slots=True)
class Stream:
    epoch: int
    status: str
    sequence: int = 0
    turn: OpenTurn | None = None
    last_turn: str | None = None
    invite_until: float = 0
    vad_speaking: bool = False
    vad_started: float | None = None
    vad_last_audio: float | None = None
    started_at: float | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    eligible: bool
    addressee: str
    reason: str


QUESTION = re.compile(
    r"\?|^(?:(?:and|but|so)\s+)?(?:what|why|how|when|where|who|which|can|could|would|should|"
    r"will|do|does|did|is|are|have|has)\b",
    re.IGNORECASE,
)
FOLLOW_UP = re.compile(
    r"^(?:and\b|but\b|why\b|how so\b|what about\b|can you (?:elaborate|explain|clarify|"
    r"summarize|expand|give)\b|could you (?:explain|clarify|expand)\b)",
    re.IGNORECASE,
)
DIRECTED = re.compile(r"^(?:(?:hey|hi|okay|ok|thanks|हे|नमस्ते|सुनो)\s+)?(.+)", re.IGNORECASE)
BACKCHANNEL = re.compile(
    r"^(?:uh huh|mm hmm|mhm|yeah|yep|right|okay|ok|sure|thanks|yes|no|हाँ|हां|जी|ठीक है)$"
)
HINDI_QUESTION = re.compile(
    r"(?:^|\s)(?:क्या|क्यों|कैसे|कब|कहाँ|कहां|कौन|कितना|कितने|कितनी|किसने)(?:\s|$)"
)
HINDI_FOLLOW_UP = re.compile(
    r"^(?:(?:और|तो|लेकिन) )?(?:क्यों|कैसे|उसका क्या|इसके बारे में|इसका मतलब क्या)"
    r"(?: |$)|^(?:और |तो )?(?:थोड़ा और बताइए|और समझाइए|और बताओ)(?: |$)"
)
HINDI_ADDRESS = re.compile(
    r"^(?:क्या|क्यों|कैसे|कब|कहाँ|कहां|कौन|कितना|कितने|कितनी|आप|तुम|बताओ|बताइए|"
    r"समझाओ|समझाइए|रुको|रुकिए|सुनो|सुनिए|कृपया)(?: |$)"
)
SPOKEN_ALIASES = {"alex": ("एलेक्स", "अलेक्स"), "assistant": ("असिस्टेंट",)}
INVITATION = re.compile(
    r"^(?:(?:what|how) (?:do you|about you)|any (?:thoughts|ideas)|"
    r"does anyone|can anyone|what (?:does everyone|should we))\b",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    value = unicode_normalize("NFC", text.casefold())
    return " ".join(
        "".join(
            character if character.isalnum() or category(character).startswith("M") else " "
            for character in value
            if character not in "\u200c\u200d"
        ).split()
    )


def is_question(text: str) -> bool:
    return bool(QUESTION.search(text.strip()) or HINDI_QUESTION.search(normalize(text)))


def matching_transcripts(eager: str, final: str) -> bool:
    def canonical(text):
        return " ".join(unicode_normalize("NFC", text.casefold()).split()).rstrip(" .?!।")

    return canonical(eager) == canonical(final)


class AddresseeDetector:
    def named(self, text: str, names: tuple[str, ...]) -> bool:
        normalized = normalize(text)
        leading = DIRECTED.match(normalized)
        leading = leading[1] if leading else ""
        for name in map(normalize, names):
            if not name:
                continue
            escaped = re.escape(name).replace(r"\ ", r"[\s,]+")
            if re.search(rf"(?:^|[,!?]\s*){escaped}\s*[,!:?](?:\s|$)", text, re.IGNORECASE):
                return True
            if leading == name or normalized.endswith(" " + name) and re.search(r"[,?!]", text):
                return True
            if leading.startswith(name + " "):
                remainder = leading[len(name) + 1 :]
                if HINDI_ADDRESS.match(remainder) or HINDI_QUESTION.search(remainder):
                    return True
            if re.match(
                rf"{re.escape(name)}\s+(?:can|could|would|should|will|please|what|how|why|"
                r"when|where|tell|explain|summarize|stop|wait|hold|actually|give|do)\b",
                leading,
            ):
                return True
            if re.match(rf"^(?:ask|over to|question for) {re.escape(name)}\b", normalized):
                return True
        return False


class ResponsePolicy:
    def __init__(self, config: GroupConfiguration, detector: AddresseeDetector | None = None):
        self.config = config
        self.detector = detector or AddresseeDetector()
        configured = (config.agent_name, *config.agent_aliases)
        self.agent_names = configured + tuple(
            alias for name in configured for alias in SPOKEN_ALIASES.get(normalize(name), ())
        )

    def decide(self, text, other_names, invited, recent, asked_question) -> Decision:
        if not normalize(text):
            return Decision(False, "unknown", "empty_transcript")
        if invited:
            return Decision(True, "agent", "ui_invitation")
        agent = self.detector.named(text, self.agent_names)
        human = self.detector.named(text, other_names)
        if agent and human:
            return Decision(False, "unknown", "conflicting_names")
        if human:
            return Decision(False, "human", "human_addressed")
        if agent:
            return Decision(True, "agent", "agent_named")
        if self.config.response_policy == "explicit":
            return Decision(False, "unknown", "explicit_address_required")
        question = is_question(text)
        follow_up = (question and FOLLOW_UP.search(text.strip())) or HINDI_FOLLOW_UP.search(
            normalize(text)
        )
        if recent and (follow_up or asked_question and not question):
            return Decision(True, "agent", "contextual_follow_up")
        if self.config.response_policy == "open" and question:
            return Decision(True, "room", "open_room_question")
        if question or INVITATION.search(text.strip()):
            return Decision(False, "unknown", "ambiguous_question")
        return Decision(False, "unknown", "ordinary_conversation")

    def directed(self, text, other_names, invited):
        return invited or (
            self.detector.named(text, self.agent_names)
            and not self.detector.named(text, other_names)
        )


@dataclass(frozen=True, slots=True)
class Intent:
    participant: str
    turn: str
    epoch: int
    text: str
    at: float
    decision: Decision
    invited: bool = False


@dataclass(frozen=True, slots=True)
class Request:
    id: str
    intents: tuple[Intent, ...]
    messages: tuple[tuple[str, str], ...]
    context_revision: int
    revision: int
    speculative: bool
    started: float

    @property
    def origin(self):
        return self.intents[-1]


@dataclass(frozen=True, slots=True)
class AgentCommand:
    action: str
    request: Request
    reason: str = ""


@dataclass(frozen=True, slots=True)
class AgentEvent:
    action: str
    request_id: str
    text: str = ""
    at_ms: float = field(default_factory=now_ms)


@dataclass(frozen=True, slots=True)
class ClassifierResult:
    intent: Intent
    context_revision: int
    decision: Decision
    latency_ms: float


class FloorPolicy:
    def __init__(self, settling_ms: int):
        self.settling_ms = settling_ms
        self.settle_until = 0.0
        self.contested = False

    def observe(self, count: int, at: float):
        if count >= 2:
            self.contested = True
        if count == 0 and self.contested:
            self.settle_until = at + self.settling_ms
            self.contested = False

    def available(self, active: set[str], at: float):
        return not active and at >= self.settle_until


class GroupConversationCoordinator:
    """Runs decisions in queue-arrival order using monotonic deadlines.

    Media may arrive concurrently. The ingress sequence is per stream, and the
    history sequence is assigned here when a final turn is accepted.
    """

    def __init__(
        self,
        runtime: GroupRoomRuntime,
        config: SessionConfiguration,
        revision: int,
        command: Callable[[AgentCommand], None],
        classify: Callable[[str], Awaitable[Decision]] | None = None,
    ):
        self.runtime, self.config, self.revision = runtime, config, revision
        self.policy = ResponsePolicy(config.group)
        self.floor = FloorPolicy(config.group.floor_settling_ms)
        self.command, self.classify = command, classify
        self.streams: dict[str, Stream] = {}
        self.pending: list[Intent] = []
        self.request: Request | None = None
        self.committed = False
        self.stopping = False
        self.published = False
        self.playing_ack = False
        self.generated = ""
        self.synthesized = ""
        self.delivered = ""
        self.recent: tuple[str, float, bool] | None = None
        self.history = runtime.history_entries
        self.queue: asyncio.Queue[ParticipantEvent | AgentEvent | ClassifierResult] = asyncio.Queue(
            256
        )
        self.overflow: set[tuple[str, int]] = set()
        self.stats: Counter = Counter()
        self.participant_stats: dict[str, Counter] = {}
        self.decisions: dict[str, dict] = {}
        self.overlap_since: float | None = None
        self.overlap_ms = 0.0
        self.peak_speakers = 0
        self.classifier_task: asyncio.Task | None = None
        self.task: asyncio.Task | None = None
        self.accepting = False

    @property
    def idle(self) -> bool:
        return not self.active and self.request is None and not self.pending and self.queue.empty()

    @property
    def active(self) -> set[str]:
        return {
            person for person, stream in self.streams.items() if stream.turn or stream.vad_speaking
        }

    def start(self):
        self.accepting = True
        self.task = asyncio.create_task(self.run(), name=f"coordinator-{self.runtime.session.id}")

    def put(self, event: ParticipantEvent | AgentEvent | ClassifierResult) -> bool:
        if not self.accepting:
            return False
        if isinstance(event, ParticipantEvent) and self.queue.qsize() >= 240:
            self.stats["dropped_events"] += 1
            self.count_participant(event.participant_id, "dropped_events")
            self.overflow.add((event.participant_id, event.stream_epoch))
            return False
        # The reserved tail accommodates agent lifecycle events and the
        # single classifier result even when participant ingress is saturated.
        self.queue.put_nowait(event)
        return True

    def invite(self, person: str) -> bool:
        stream = self.streams.get(person)
        if stream is None or stream.status != "connected":
            return False
        return self.put(
            ParticipantEvent(
                self.runtime.session.room.id,
                person,
                stream.epoch,
                self.revision,
                Signal.INVITE,
                now_ms(),
                0,
            )
        )

    async def close(self):
        self.accepting = False
        tasks = [task for task in (self.task, self.classifier_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.request and not self.stopping:
            self.withdraw("room_stopped", now_ms())
        self.streams.clear()
        self.pending.clear()

    async def run(self):
        while True:
            deadline = self.next_deadline()
            try:
                async with asyncio.timeout(
                    None if deadline is None else max(0, (deadline - now_ms()) / 1000)
                ):
                    event = await self.queue.get()
            except TimeoutError:
                event = None
            self.step(event)

    def next_deadline(self) -> float | None:
        deadlines = [intent.at + self.config.group.response_intent_ms for intent in self.pending]
        if self.request and not self.committed and not self.stopping:
            deadlines.append(self.request.started + self.config.speculation_timeout_ms)
        if not self.active and self.floor.settle_until > 0:
            deadlines.append(self.floor.settle_until)
        for stream in self.streams.values():
            if stream.vad_speaking and stream.vad_last_audio is not None:
                deadlines.append(stream.vad_last_audio + 2000)
            if stream.turn and stream.turn.interruption_due is not None:
                deadlines.append(stream.turn.interruption_due)
            if stream.turn:
                stt = self.config.stt
                timeout = (
                    stt.turn_end_timeout_ms if stt.provider == "cartesia" else stt.eot_timeout_ms
                )
                deadlines.append(stream.turn.started + max(30000, timeout * 2))
        return min(deadlines, default=None)

    def step(self, event, *, at=None):
        at = now_ms() if at is None else at
        for person, epoch in self.overflow:
            stream = self.streams.get(person)
            if stream and stream.epoch == epoch:
                self.lose_stream(person, stream, "queue_overflow", at)
        self.overflow.clear()
        if isinstance(event, ParticipantEvent):
            self.observe(event, at)
        elif isinstance(event, AgentEvent):
            self.observe_agent(event)
        elif isinstance(event, ClassifierResult):
            self.observe_classifier(event, at)
        self.expire(at)
        self.observe_floor(at)
        if self.queue.empty():
            self.maybe_respond(at)
        self.runtime.refresh_configuration()

    def count_participant(self, person: str, key: str):
        if person in self.runtime.humans:
            self.participant_stats.setdefault(person, Counter())[key] += 1

    def stale(self, person: str):
        self.stats["stale_events"] += 1
        self.count_participant(person, "stale_events")

    def record(
        self, kind, *, intent=None, participant=None, turn=None, data=None, at=None, generation=None
    ):
        self.runtime.emit(
            kind,
            data=data,
            participant=intent.participant if intent else participant,
            turn=intent.turn if intent else turn,
            generation=generation,
            at_ms=at,
            revision=self.revision,
        )

    def observe(self, event: ParticipantEvent, at: float):
        person = event.participant_id
        signal = event.signal
        stream = self.streams.get(person)
        if (
            event.room_id != self.runtime.session.room.id
            or event.revision != self.revision
            or person not in self.runtime.humans
            and signal not in (Signal.DISCONNECTED, Signal.DEGRADED)
        ):
            self.stale(person)
            return
        if signal in (Signal.CONNECTING, Signal.CONNECTED) and (
            stream is None or stream.epoch < event.stream_epoch
        ):
            started_at = (
                stream.started_at if stream and stream.status == "connecting" else event.at_ms
            )
            if stream:
                self.lose_stream(person, stream, "stream_replaced", at)
            stream = self.streams[person] = Stream(
                event.stream_epoch, Signal.CONNECTING.value, started_at=started_at
            )
            self.stats["stream_starts"] += 1
        if (
            not stream
            or stream.epoch != event.stream_epoch
            or (signal != Signal.INVITE and event.sequence <= stream.sequence)
        ):
            self.stale(person)
            return
        if signal != Signal.INVITE:
            stream.sequence = event.sequence
        details = {"epoch": stream.epoch, "source": event.source}
        if signal in (Signal.CONNECTING, Signal.CONNECTED, Signal.DISCONNECTED, Signal.DEGRADED):
            previous = stream.status
            stream.status = signal.value
            if signal in (Signal.DEGRADED, Signal.DISCONNECTED):
                self.lose_stream(person, stream, event.source or signal.value, at)
                stream.status = signal.value
                if person not in self.runtime.humans:
                    self.streams.pop(person, None)
                    self.decisions.pop(person, None)
                    self.participant_stats.pop(person, None)
            if signal == Signal.CONNECTED and previous != Signal.CONNECTED:
                self.stats["stream_connections"] += 1
                self.count_participant(person, "connections")
            if signal == Signal.CONNECTED and stream.started_at is not None:
                details["connection_ms"] = max(0, event.at_ms - stream.started_at)
            self.record(
                "stt.stream",
                participant=person,
                data={**details, "state": signal.value},
                at=event.at_ms,
            )
            return
        if stream.status != "connected":
            self.stale(person)
            return
        if signal == Signal.INVITE:
            stream.invite_until = at + 12000
            self.record("response.invited", participant=person, at=at)
            return
        before = self.active
        if signal == Signal.SPEECH_ACTIVITY:
            stream.vad_speaking = True
            stream.vad_last_audio = event.at_ms
            if person not in before:
                stream.vad_started = event.at_ms
                self.take_floor(person, at)
            return
        if signal in (Signal.SPEECH_START, Signal.SPEECH_STOP):
            stream.vad_speaking = signal == Signal.SPEECH_START
            if stream.vad_speaking:
                stream.vad_started = event.at_ms
                stream.vad_last_audio = event.at_ms
                if stream.turn:
                    stream.turn.acoustic_start = event.at_ms
            else:
                if stream.turn:
                    stream.turn.speech_end = event.at_ms
                    stream.turn.interruption_due = None
                    self.record(
                        "speech.end_estimated",
                        participant=person,
                        turn=stream.turn.id,
                        data={"source": "silero_input"},
                        at=event.at_ms,
                    )
            self.record(
                f"speech.{signal.value.removeprefix('speech_')}",
                participant=person,
                turn=event.turn_id,
                data=details,
                at=event.at_ms,
            )
        elif signal == Signal.START:
            if not event.turn_id or stream.turn or event.turn_id == stream.last_turn:
                self.stale(person)
                return
            self.runtime.last_activity = at / 1000
            stream.turn = OpenTurn(event.turn_id, event.at_ms, event.text)
            stream.turn.acoustic_start = stream.vad_started if stream.vad_speaking else event.at_ms
            stream.turn.interruption_due = max(
                at, stream.turn.acoustic_start + self.config.group.interruption_speech_ms
            )
            self.record("speech.started", participant=person, turn=event.turn_id, at=event.at_ms)
            self.record(
                "stt.start",
                participant=person,
                turn=event.turn_id,
                at=event.at_ms,
                data={
                    **details,
                    "provider": self.config.stt.provider,
                    "model": self.config.stt.model,
                },
            )
        elif not stream.turn or stream.turn.id != event.turn_id:
            self.stale(person)
            return
        else:
            turn = stream.turn
            if signal == Signal.ESTIMATED_END:
                turn.speech_end = event.at_ms
                self.record(
                    "speech.end_estimated",
                    participant=person,
                    turn=turn.id,
                    data={"source": event.source},
                    at=event.at_ms,
                )
                return
            self.record(
                f"stt.{signal.value}",
                participant=person,
                turn=turn.id,
                data={**details, "text": event.text},
                at=event.at_ms,
            )
            if signal in (Signal.PARTIAL, Signal.EAGER, Signal.END):
                turn.text = event.text
            if signal == Signal.RESUME:
                turn.eager_text = ""
                turn.speech_end = None
                turn.interruption_due = at + self.config.group.interruption_speech_ms
                if self.is_candidate(person, turn.id):
                    self.withdraw("speech_resumed", at)
            elif signal == Signal.EAGER:
                turn.eager_text = event.text
                turn.interruption_due = None
                self.maybe_interrupt(person, stream, turn, at)
                self.eager(person, stream, turn, at)
            elif signal == Signal.END:
                self.maybe_interrupt(person, stream, turn, at, final=True)
                stream.last_turn, stream.turn = turn.id, None
                self.finish_turn(person, stream, turn, event, at)
        if person in self.active and person not in before:
            self.take_floor(person, at)
        if signal in (Signal.PARTIAL, Signal.RESUME):
            self.maybe_interrupt(person, stream, stream.turn, at)

    def is_candidate(self, person: str, turn: str | None = None) -> bool:
        return bool(
            self.request
            and not self.committed
            and not self.stopping
            and person == self.request.origin.participant
            and (turn is None or self.request.origin.turn == turn)
        )

    def lose_stream(self, person, stream, reason, at):
        if stream.turn:
            self.record(
                "turn.aborted",
                participant=person,
                turn=stream.turn.id,
                data={"reason": reason},
                at=at,
            )
        stream.turn = None
        stream.vad_speaking = False
        stream.invite_until = 0
        stream.status = "disconnected"
        self.pending = [intent for intent in self.pending if intent.participant != person]
        if self.is_candidate(person):
            self.withdraw(reason, at)

    def take_floor(self, person, at):
        if not self.request or self.stopping:
            return
        if not self.committed and self.request.origin.participant != person:
            self.stats["cross_participant_invalidations"] += 1
            self.withdraw("other_speaker_started", at)
        elif self.committed:
            self.command(AgentCommand("cancel_ack", self.request, "human_floor"))
            self.playing_ack = False
            if not self.published:
                self.pending.extend(self.request.intents)
                self.withdraw("floor_taken_before_audio", at)

    def names(self, person):
        return tuple(
            entry.person.name for key, entry in self.runtime.humans.items() if key != person
        )

    def decision(self, person, text, invited, at):
        recent = self.recent
        in_context = bool(recent and recent[0] == person and at - recent[1] <= 20000)
        return self.policy.decide(
            text, self.names(person), invited, in_context, in_context and recent[2]
        )

    def eager(self, person, stream, turn, at):
        if (
            self.request
            or self.pending
            or self.active - {person}
            or at < self.floor.settle_until
            or not self.config.eager_enabled
            or not self.config.group.speculation_enabled
        ):
            return
        invited = stream.invite_until > at
        decision = self.decision(person, turn.text, invited, at)
        if decision.eligible:
            intent = Intent(person, turn.id, stream.epoch, turn.text, at, decision, invited)
            self.start_request((intent,), at, speculative=True)

    def finish_turn(self, person, stream, turn, event, at):
        text = event.text.strip()
        candidate = self.is_candidate(person, turn.id)
        if not text:
            if candidate:
                self.withdraw("empty_transcript", at)
            return
        invited = stream.invite_until > at
        stream.invite_until = 0
        decision = self.decision(person, text, invited, at)
        intent = Intent(person, turn.id, stream.epoch, text, at, decision, invited)
        revision_before = self.runtime.context_revision
        name = self.runtime.humans[person].person.name
        self.record(
            "transcript.final",
            intent=intent,
            data={"text": text, "display_name": name},
            at=event.at_ms,
        )
        entry = {
            "speaker": "human",
            "participant_id": person,
            "display_name": name,
            "text": text,
            "turn_id": turn.id,
            "started_at_ms": turn.acoustic_start or turn.started,
            "ended_at_ms": turn.speech_end or event.at_ms,
            "committed_at_ms": event.at_ms,
            "clock": event.clock,
            "seq": self.runtime.log.seq,
            "stream_epoch": stream.epoch,
            "revision": self.revision,
        }
        self.append(entry)
        classification_pending = (
            decision.reason == "ambiguous_question"
            and self.classify
            and self.config.group.ambiguous_classifier_enabled
            and (not self.classifier_task or self.classifier_task.done())
        )
        if classification_pending:
            self.classifier_task = asyncio.create_task(
                self.classify_turn(intent, self.runtime.context_revision), name="group-addressee"
            )
        else:
            self.log_decision(intent)
        if (
            not decision.eligible
            and not classification_pending
            and self.recent
            and (self.recent[0] != person or decision.addressee == "human")
        ):
            self.recent = None
        if self.request and not self.committed and not self.stopping:
            origin = self.request.origin
            valid = (
                candidate
                and origin.epoch == stream.epoch
                and origin.decision == decision
                and self.request.context_revision == revision_before
                and self.request.revision == self.revision
                and matching_transcripts(origin.text, text)
                and at < self.request.started + self.config.speculation_timeout_ms
            )
            if not valid:
                if not candidate:
                    self.stats["cross_participant_invalidations"] += 1
                self.withdraw(
                    "transcript_or_policy_changed" if candidate else "shared_context_changed", at
                )
        if decision.eligible:
            self.pending.append(intent)
            # Only a small recent set can remain relevant after overlap.
            if len(self.pending) > 8:
                self.expire_intent(self.pending.pop(0), "pending_capacity", at)

    def append(self, entry):
        self.runtime.context_revision += 1
        self.history.append(entry)
        self.runtime.transcript.append(entry)
        self.runtime.last_activity = now_ms() / 1000

    def log_decision(self, intent, latency=None):
        detail = {
            **asdict(intent.decision),
            "turn_id": intent.turn,
            "participant_id": intent.participant,
        }
        if latency is not None:
            detail["classification_ms"] = latency
        self.decisions[intent.participant] = detail
        self.stats["eligible_turns" if intent.decision.eligible else "ignored_turns"] += 1
        self.record("response.decision", intent=intent, data=detail, at=intent.at)

    async def classify_turn(self, intent, revision):
        if revision != self.runtime.context_revision:
            self.put(
                ClassifierResult(
                    intent, revision, Decision(False, "unknown", "classifier_result_stale"), 0
                )
            )
            return
        started = now_ms()
        row = {
            "speaker": intent.participant,
            "candidate": intent.text,
            "participants": {key: entry.person.name for key, entry in self.runtime.humans.items()},
            "agent_names": [self.config.group.agent_name, *self.config.group.agent_aliases],
            "recent_conversation": list(self.history)[-5:],
        }
        try:
            async with asyncio.timeout(2):
                decision = await self.classify(json.dumps(row, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - ambiguous addressing fails closed
            decision = Decision(False, "unknown", "classifier_unavailable")
        self.put(ClassifierResult(intent, revision, decision, now_ms() - started))

    def observe_classifier(self, result, at):
        intent = result.intent
        stream = self.streams.get(intent.participant)
        if (
            result.context_revision != self.runtime.context_revision
            or not stream
            or stream.epoch != intent.epoch
            or at - intent.at >= self.config.group.response_intent_ms
        ):
            decision = Decision(False, "unknown", "classifier_result_stale")
        else:
            decision = result.decision
        classified = Intent(
            intent.participant,
            intent.turn,
            intent.epoch,
            intent.text,
            intent.at,
            decision,
            intent.invited,
        )
        self.log_decision(classified, result.latency_ms)
        if decision.eligible:
            self.pending.append(classified)

    def observe_floor(self, at):
        count = len(self.active)
        self.peak_speakers = max(count, self.peak_speakers)
        self.floor.observe(count, at)
        if count == 0 and 0 < self.floor.settle_until <= at:
            self.floor.settle_until = 0
            self.record("floor.settled", at=at)
        if count > 1 and self.overlap_since is None:
            self.overlap_since = at
            self.record("floor.overlap_started", data={"speakers": sorted(self.active)}, at=at)
        elif count < 2 and self.overlap_since is not None:
            elapsed = at - self.overlap_since
            self.overlap_since = None
            self.overlap_ms += elapsed
            self.record("floor.overlap_ended", data={"duration_ms": elapsed}, at=at)

    def maybe_interrupt(self, person, stream, turn, at, *, final=False):
        policy = self.config.group.interruption_policy
        if (
            not turn
            or not self.request
            or not self.committed
            or self.stopping
            or not self.published
            or policy == "disabled"
        ):
            return
        end = turn.speech_end or at
        elapsed = end - (turn.acoustic_start or turn.started)
        if elapsed < self.config.group.interruption_speech_ms or BACKCHANNEL.fullmatch(
            normalize(turn.text)
        ):
            return
        directed = self.policy.directed(turn.text, self.names(person), stream.invite_until > at)
        if policy == "directed" and not directed:
            return
        # Without independent VAD, require lexical evidence alongside a
        # provider turn to avoid classifying an empty noise turn as speech.
        if not directed and not turn.text.strip() and (not stream.vad_speaking or final):
            return
        self.stats["interruptions"] += 1
        self.record(
            "floor.interruption",
            participant=person,
            turn=turn.id,
            at=at,
            generation=self.request.id,
            data={"policy": policy, "speech_ms": elapsed, "directed": directed},
        )
        self.withdraw("human_interruption", at, speech_started=turn.acoustic_start or turn.started)

    def expire_intent(self, intent, reason, at):
        self.stats["unanswered_eligible"] += 1
        self.record("response.unanswered", intent=intent, data={"reason": reason}, at=at)

    def expire(self, at):
        for person, stream in self.streams.items():
            if (
                stream.vad_speaking
                and stream.vad_last_audio is not None
                and at - stream.vad_last_audio >= 2000
            ):
                stream.vad_speaking = False
                self.record("speech.activity_expired", participant=person, at=at)
            turn = stream.turn
            if not turn:
                continue
            if turn.interruption_due is not None and at >= turn.interruption_due:
                turn.interruption_due = None
                self.maybe_interrupt(person, stream, turn, at)
            stt = self.config.stt
            timeout = stt.turn_end_timeout_ms if stt.provider == "cartesia" else stt.eot_timeout_ms
            if at >= turn.started + max(30000, timeout * 2):
                stream.last_turn, stream.turn = turn.id, None
                self.record(
                    "turn.aborted",
                    participant=person,
                    turn=turn.id,
                    data={"reason": "turn_timeout"},
                    at=at,
                )
                if self.is_candidate(person, turn.id):
                    self.withdraw("turn_timeout", at)
        if (
            self.request
            and not self.committed
            and not self.stopping
            and at >= self.request.started + self.config.speculation_timeout_ms
        ):
            self.withdraw("speculation_timeout", at)
        kept = []
        for intent in self.pending:
            if at - intent.at >= self.config.group.response_intent_ms:
                self.expire_intent(intent, "floor_timeout", at)
            else:
                kept.append(intent)
        self.pending = kept

    def maybe_respond(self, at):
        if not self.pending or self.stopping or not self.floor.available(self.active, at):
            return
        if self.request and self.committed:
            return
        last_human = next(
            (row for row in reversed(self.history) if row["speaker"] == "human"), None
        )
        if (
            last_human
            and last_human["turn_id"] != self.pending[-1].turn
            and (
                last_human["started_at_ms"] - self.pending[-1].at
                > max(250, self.config.group.floor_settling_ms)
            )
        ):
            for intent in self.pending:
                self.expire_intent(intent, "conversation_moved_on", at)
            self.pending.clear()
            if self.request:
                self.withdraw("conversation_moved_on", at)
            return
        # Contextual eligibility can expire while the floor is held. Explicit
        # invitations and validated classifier results remain bound to their turns.
        kept = []
        for intent in self.pending:
            if (
                intent.decision.reason == "contextual_follow_up"
                and not self.decision(intent.participant, intent.text, intent.invited, at).eligible
            ):
                self.expire_intent(intent, "contextual_address_changed", at)
            else:
                kept.append(intent)
        self.pending = kept
        if not self.pending:
            if self.request:
                self.withdraw("response_policy_changed", at)
            return
        if self.request:
            if len(self.pending) != 1 or self.pending[0].turn != self.request.origin.turn:
                self.withdraw("response_intents_changed", at)
                return
            self.committed = True
            self.pending.clear()
            self.set_agent("thinking")
            self.command(AgentCommand("confirm", self.request))
            self.floor_granted(self.request, at)
        else:
            intents = tuple(self.pending)
            self.pending.clear()
            self.start_request(intents, at, speculative=False)

    def messages(self, intents, speculative):
        messages = []
        selected = [entry for entry in self.history if entry["text"]][
            -self.config.history_turns * 2 :
        ]
        for entry in selected:
            if entry["speaker"] == "agent":
                messages.append(("assistant", entry["text"]))
            else:
                label = json.dumps(entry["display_name"], ensure_ascii=False)
                messages.append(("user", f"[{label} ({entry['participant_id']})]: {entry['text']}"))
        if speculative:
            origin = intents[-1]
            name = json.dumps(
                self.runtime.humans[origin.participant].person.name, ensure_ascii=False
            )
            messages.append(("user", f"[{name} ({origin.participant})]: {origin.text}"))
        roster = {key: entry.person.name for key, entry in self.runtime.humans.items()}
        request = [
            {"speaker": item.participant, "turn": item.turn, "text": item.text} for item in intents
        ]
        messages.append(
            (
                "user",
                "Room data and requests selected for a response: "
                + json.dumps(
                    {
                        "agent_name": self.config.group.agent_name,
                        "participants": roster,
                        "requests": request,
                    },
                    ensure_ascii=False,
                ),
            )
        )
        return tuple(messages)

    def start_request(self, intents, at, *, speculative):
        self.request = Request(
            uuid4().hex,
            intents,
            self.messages(intents, speculative),
            self.runtime.context_revision,
            self.revision,
            speculative,
            at,
        )
        self.committed = not speculative
        self.published = self.playing_ack = False
        self.generated = self.synthesized = self.delivered = ""
        self.set_agent("speculating" if speculative else "thinking")
        self.command(AgentCommand("start", self.request))
        if self.committed:
            self.floor_granted(self.request, at)

    def floor_granted(self, request, at):
        for intent in request.intents:
            self.record(
                "floor.granted",
                intent=intent,
                generation=request.id,
                at=at,
                data={"wait_ms": max(0, at - intent.at), "coalesced": len(request.intents)},
            )

    def withdraw(self, reason, at, *, speech_started=None):
        request = self.request
        if not request or self.stopping:
            return
        self.stopping = True
        self.command(AgentCommand("interrupt" if self.committed else "cancel", request, reason))
        if self.committed:
            self.record(
                "output.interrupted" if self.published or self.playing_ack else "output.withdrawn",
                intent=request.origin,
                generation=request.id,
                at=at,
                data={"reason": reason, "speech_started_at_ms": speech_started},
            )
        else:
            self.record(
                "speculation.cancelled",
                intent=request.origin,
                generation=request.id,
                data={"reason": reason},
                at=at,
            )
        self.stats[f"cancel_{reason}"] += 1

    def set_agent(self, state):
        self.runtime.agent_state = state
        self.record("agent.state", data={"state": state})

    def observe_agent(self, event: AgentEvent):
        request = self.request
        if not request or request.id != event.request_id:
            self.stats["stale_agent_events"] += 1
            return
        if event.action == "published" and self.committed:
            self.published = True
            if not self.stopping:
                self.set_agent("speaking")
        elif event.action == "ack_published" and self.committed:
            self.playing_ack = True
        elif event.action == "generated":
            self.generated = event.text[:6000]
        elif event.action == "synthesized":
            self.synthesized = event.text[:6000]
        elif event.action in ("finished", "stopped"):
            self.delivered = event.text[:6000]
            interrupted = self.stopping
            if self.committed:
                entry = {
                    "speaker": "agent",
                    "participant_id": self.runtime.agent.id,
                    "display_name": self.config.group.agent_name,
                    "turn_id": request.origin.turn,
                    "generation_id": request.id,
                    "text": self.delivered,
                    "interrupted": interrupted,
                    "generated_text": self.generated,
                    "synthesized_text": self.synthesized,
                    "committed_at_ms": event.at_ms,
                    "clock": "server_monotonic",
                    "seq": self.runtime.log.seq + 1,
                    "revision": self.revision,
                }
                self.record(
                    "transcript.assistant",
                    intent=request.origin,
                    generation=request.id,
                    data={"text": self.delivered, "interrupted": interrupted},
                    at=event.at_ms,
                )
                self.append(entry)
                if self.delivered and not interrupted:
                    self.recent = (request.origin.participant, event.at_ms, is_question(self.delivered))
                kind = (
                    "turn.interrupted"
                    if interrupted
                    else "turn.completed"
                    if self.published
                    else "turn.aborted"
                )
                self.record(kind, intent=request.origin, generation=request.id, at=event.at_ms)
                if not self.published and not interrupted:
                    for intent in request.intents:
                        self.expire_intent(intent, "no_agent_audio", event.at_ms)
            self.request = None
            self.stopping = self.committed = self.published = self.playing_ack = False
            self.set_agent("listening")

    def may_play(self, request_id: str, *, acknowledgement=False) -> bool:
        return bool(
            self.accepting
            and self.request
            and self.request.id == request_id
            and self.committed
            and not self.stopping
            and (
                (self.published and not acknowledgement)
                or self.floor.available(self.active, now_ms())
            )
        )

    def snapshot(self):
        at = now_ms()
        return {
            "context_revision": self.runtime.context_revision,
            "active_speakers": sorted(self.active),
            "connected_humans": sum(entry.connected for entry in self.runtime.humans.values()),
            "connected_stt_streams": sum(
                stream.status == "connected" for stream in self.streams.values()
            ),
            "floor": "human"
            if self.active
            else "agent"
            if self.published or self.playing_ack
            else "settling"
            if at < self.floor.settle_until
            else "quiet",
            "response_eligible": bool(self.pending)
            or bool(self.request and self.committed and not self.stopping),
            "pending_intents": [
                {"participant_id": item.participant, "turn_id": item.turn} for item in self.pending
            ],
            "decisions": list(self.decisions.values()),
            "streams": {
                person: {
                    "state": stream.status,
                    "epoch": stream.epoch,
                    "desired_revision": self.runtime.desired_revision,
                    "effective_revision": self.revision if stream.status == "connected" else None,
                    "turn_id": stream.turn.id if stream.turn else None,
                    "partial": stream.turn.text if stream.turn else "",
                    "eager": stream.turn.eager_text if stream.turn else "",
                    "reconnects": max(
                        0, self.participant_stats.get(person, {}).get("connections", 0) - 1
                    ),
                    "stale_events": self.participant_stats.get(person, {}).get("stale_events", 0),
                    "dropped_events": self.participant_stats.get(person, {}).get(
                        "dropped_events", 0
                    ),
                }
                for person, stream in self.streams.items()
            },
            "overlap_ms": self.overlap_ms + (at - self.overlap_since if self.overlap_since else 0),
            "peak_speakers": self.peak_speakers,
            "counters": dict(self.stats),
        }
