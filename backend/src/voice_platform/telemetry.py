import math
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

type Payload = dict[str, Any]


@dataclass(frozen=True, slots=True)
class ConversationEvent:
    seq: int
    session_id: str
    type: str
    at_ms: float
    revision: int
    participant_id: str | None
    turn_id: str | None
    generation_id: str | None
    data: Payload
    version: int = 1
    clock: str = "server_monotonic"


def duration(start: float | None, end: float | None) -> float | None:
    if (
        start is None
        or end is None
        or not math.isfinite(start)
        or not math.isfinite(end)
        or end < start
    ):
        return None
    return round(end - start, 2)


def distribution(values: list[float]) -> Payload:
    ordered = sorted(values)
    count = len(ordered)

    def percentile(fraction: float) -> float | None:
        if not count:
            return None
        rank = fraction * (count - 1)
        index = int(rank)
        return round(
            ordered[index] + (ordered[min(index + 1, count - 1)] - ordered[index]) * (rank - index),
            2,
        )

    return {
        "samples": count,
        "p50": percentile(0.5),
        "p95": percentile(0.95),
        "p99": percentile(0.99),
        "below_500_percent": round(100 * sum(value < 500 for value in ordered) / count, 2)
        if count
        else None,
    }


@dataclass
class SessionMetrics:
    enabled: bool
    turns: dict[str, Payload] = field(default_factory=dict)
    attempts: int = 0
    commits: int = 0
    cancellations: int = 0
    requests: int = 0
    interruptions: int = 0
    usage_tokens: int = 0

    def observe(self, event: ConversationEvent) -> None:
        if not self.enabled:
            return
        kind = event.type
        if kind == "llm.started":
            self.requests += 1
            self.attempts += bool(event.data.get("speculative"))
        elif kind == "speculation.committed":
            self.commits += 1
        elif kind == "speculation.cancelled":
            self.cancellations += 1
        elif kind == "output.interrupted":
            self.interruptions += 1
        elif kind == "llm.usage":
            self.usage_tokens += int(event.data.get("total_tokens") or 0)
        if not event.turn_id or not kind.startswith(
            (
                "speech.",
                "stt.",
                "llm.",
                "speculation.",
                "tts.",
                "output.",
                "ack.",
                "turn.",
                "floor.",
                "response.",
            )
        ):
            return
        if event.turn_id not in self.turns and len(self.turns) >= 100:
            self.turns.pop(next(iter(self.turns)))
        row = self.turns.setdefault(
            event.turn_id,
            {"id": event.turn_id, "revision": event.revision, "times": {}, "generations": {}},
        )
        times = row["times"]
        if kind not in ("stt.update", "llm.text", "tts.text"):
            times.setdefault(kind, event.at_ms)
        if kind == "stt.start":
            row["participant_id"] = event.participant_id
            row["stt_provider"] = event.data.get("provider")
            row["stt_model"] = event.data.get("model")
        elif kind == "floor.granted":
            row["floor_wait_ms"] = round(event.data["wait_ms"], 2)
        elif kind == "response.decision":
            row["response_eligible"] = event.data["eligible"]
            row["response_reason"] = event.data["reason"]
            row["classification_ms"] = event.data.get("classification_ms")
        if event.generation_id:
            generations = row["generations"]
            if event.generation_id not in generations and len(generations) >= 20:
                generations.pop(next(iter(generations)))
            generation = generations.setdefault(event.generation_id, {})
            if kind != "llm.text":
                generation.setdefault(kind, event.at_ms)
            if kind == "llm.started":
                generation["speculative"] = bool(event.data.get("speculative"))
                generation["backend"] = event.data.get("backend")
                row["mode"] = event.data.get("mode")
            if kind == "llm.usage":
                generation["usage"] = event.data
            if kind == "tts.completed":
                generation["tts_real_time_factor"] = event.data.get("real_time_factor")
            if kind == "output.published":
                row["published_generation"] = event.generation_id
        if kind == "speech.end_estimated":
            row["speech_end_source"] = event.data.get("source")
        if kind == "output.interrupted":
            row["barge_in_start_ms"] = event.data.get("speech_started_at_ms")
        if kind in ("turn.completed", "turn.interrupted", "turn.aborted"):
            row["outcome"] = kind.split(".")[1]
        selected = row["generations"].get(row.get("published_generation"))
        if selected is None:
            selected = next(reversed(row["generations"].values()), {})
        row["server_ms"] = duration(
            times.get("speech.end_estimated"), times.get("output.published")
        )
        row["confirmed_to_publish_ms"] = duration(
            times.get("stt.end"), times.get("output.published")
        )
        row["eot_ms"] = duration(times.get("speech.end_estimated"), times.get("stt.end"))
        row["llm_ttfb_ms"] = duration(selected.get("llm.started"), selected.get("llm.first_byte"))
        row["llm_first_speakable_ms"] = duration(
            selected.get("llm.started"), selected.get("llm.first_speakable")
        )
        row["llm_duration_ms"] = duration(
            selected.get("llm.started"), selected.get("llm.completed")
        )
        row["aggregation_ms"] = duration(
            selected.get("llm.released"), selected.get("tts.submitted")
        )
        row["tts_ms"] = duration(selected.get("tts.submitted"), selected.get("tts.audio"))
        row["ack_ms"] = duration(times.get("speech.end_estimated"), times.get("ack.published"))
        row["barge_in_ms"] = duration(row.get("barge_in_start_ms"), times.get("output.stopped"))
        row["tts_real_time_factor"] = selected.get("tts_real_time_factor")
        usage = selected.get("usage", {})
        row["tokens"] = usage.get("total_tokens")
        token_interval = duration(selected.get("llm.first_byte"), selected.get("llm.completed"))
        completion_tokens = usage.get("completion_tokens")
        row["tokens_per_second"] = (
            round(completion_tokens * 1000 / token_interval, 1)
            if completion_tokens is not None and token_interval
            else None
        )
        row["eager_lead_ms"] = (
            duration(selected.get("llm.started"), times.get("stt.end"))
            if selected.get("speculative")
            else None
        )

    def snapshot(self) -> Payload:
        rows = list(self.turns.values())
        completed = [row for row in rows if row.get("outcome") == "completed"]
        by_mode = {
            mode: distribution(
                [
                    row["server_ms"]
                    for row in completed
                    if row.get("mode") == mode and row["server_ms"] is not None
                ]
            )
            for mode in ("baseline", "eager")
        }
        return {
            "enabled": self.enabled,
            "turns": rows,
            "completed": len(completed),
            "attempts": self.attempts,
            "commits": self.commits,
            "cancellations": self.cancellations,
            "requests": self.requests,
            "interruptions": self.interruptions,
            "hit_rate": self.commits / self.attempts if self.attempts else None,
            "usage_tokens": self.usage_tokens,
            "additional_requests": self.cancellations,
            "by_mode": by_mode,
            "server": distribution(
                [row["server_ms"] for row in completed if row["server_ms"] is not None]
            ),
            "confirmed": distribution(
                [
                    row["confirmed_to_publish_ms"]
                    for row in completed
                    if row["confirmed_to_publish_ms"] is not None
                ]
            ),
        }


class EventLog:
    def __init__(self, session_id: str, metrics: bool, capacity: int = 512):
        self.session_id = session_id
        self.events: deque[ConversationEvent] = deque(maxlen=capacity)
        self.seq = 0
        self.metrics = SessionMetrics(metrics)

    def emit(
        self,
        kind: str,
        revision: int,
        *,
        data: Payload | None = None,
        turn: str | None = None,
        generation: str | None = None,
        participant: str | None = None,
        at_ms: float | None = None,
    ) -> None:
        self.seq += 1
        event = ConversationEvent(
            self.seq,
            self.session_id,
            kind,
            time.monotonic() * 1000 if at_ms is None else at_ms,
            revision,
            participant,
            turn,
            generation,
            data or {},
        )
        self.events.append(event)
        self.metrics.observe(event)

    def after(self, cursor: int) -> list[Payload]:
        return [asdict(event) for event in self.events if event.seq > cursor]
