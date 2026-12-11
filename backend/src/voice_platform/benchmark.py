"""Replay annotated PCM through the production pipeline or a LiveKit test participant."""

import argparse
import asyncio
import csv
import json
import math
import re
import time
import wave
from array import array
from collections import deque
from pathlib import Path
from uuid import uuid4

import httpx
from livekit import rtc
from loguru import logger
from pipecat.frames.frames import UserAudioRawFrame
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .config import (
    LEGACY_FLUX_FIELDS,
    TURN_PRESETS,
    SessionConfiguration,
    SessionDefaults,
    Settings,
    STTConfiguration,
    default_stt,
)
from .domain import AgentDefinition, ConversationRoom, ConversationSession, Participant
from .pipeline import AcknowledgementAudioFrame, AcknowledgementCache, build_pipeline
from .sessions import ConversationRuntime, LiveKitMedia
from .telemetry import distribution

RATE = 16000
FRAME = RATE // 50
MANIFEST = Path(__file__).resolve().parents[3] / "benchmarks/fixtures/manifest.json"


class Onsets:
    def __init__(self):
        self.points: list[tuple[float, str]] = []
        self.last_sound: dict[str, float] = {}

    def observe(self, pcm, kind="unclassified"):
        data = array("h")
        data.frombytes(bytes(pcm))
        if not data or math.sqrt(sum(sample * sample for sample in data) / len(data)) < 160:
            return
        now = time.monotonic()
        if now - self.last_sound.get(kind, -1) > 0.24:
            self.points.append((now, kind))
        self.last_sound[kind] = now


class ReplayInput(BaseInputTransport):
    async def start(self, frame):
        await super().start(frame)
        await self.set_transport_ready(frame)


class ReplayOutput(BaseOutputTransport):
    def __init__(self, params, transport):
        super().__init__(params)
        self.transport = transport
        self.next_frame = 0.0

    async def start(self, frame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        await self.transport._call_event_handler("on_connected")

    async def write_audio_frame(self, frame):
        now = time.monotonic()
        await asyncio.sleep(max(0, self.next_frame - now))
        now = time.monotonic()
        self.next_frame = now + len(frame.audio) / (2 * frame.sample_rate * frame.num_channels)
        self.transport.onsets.observe(
            frame.audio, "ack" if isinstance(frame, AcknowledgementAudioFrame) else "substantive"
        )
        return True


class ReplayTransport(BaseTransport):
    def __init__(self, onsets):
        super().__init__()
        self.onsets = onsets
        self._input = ReplayInput(TransportParams(audio_in_enabled=True, audio_in_sample_rate=RATE))
        self._output = ReplayOutput(
            TransportParams(
                audio_out_enabled=True, audio_out_sample_rate=24000, audio_out_10ms_chunks=2
            ),
            self,
        )
        for name in (
            "on_connected",
            "on_disconnected",
            "on_participant_connected",
            "on_participant_disconnected",
        ):
            self._register_event_handler(name)

    def input(self):
        return self._input

    def output(self):
        return self._output


def load_audio(path: Path) -> bytes:
    with wave.open(str(path), "rb") as file:
        if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{path} must be mono 16-bit PCM at {RATE} Hz")
        return file.readframes(file.getnframes())


def stt_timeout_seconds(stt: STTConfiguration) -> float:
    timeout = stt.turn_end_timeout_ms if stt.provider == "cartesia" else stt.eot_timeout_ms
    return timeout / 1000


def observation_tail(scene, stt_timeout: float) -> float:
    return max(scene.get("tail_seconds", 2.5), stt_timeout + 3)


async def paced_replay(audio: bytes, publish, *, silence_seconds: float = 0):
    anchor = time.monotonic()
    worst_slip = 0.0
    total_bytes = len(audio) + round(silence_seconds * RATE) * 2
    for offset in range(0, total_bytes, FRAME * 2):
        due = anchor + offset / (RATE * 2)
        await asyncio.sleep(max(0, due - time.monotonic()))
        worst_slip = max(worst_slip, time.monotonic() - due)
        await publish(audio[offset : offset + FRAME * 2].ljust(FRAME * 2, b"\0"))
    return anchor, worst_slip * 1000


def turn_rows(scene, anchor, onsets, *, measurable: bool):
    rows = []
    annotations = scene["turns"]
    points = [(at, kind) for at, kind in onsets.points if at >= anchor]
    for index, turn in enumerate(annotations):
        start = anchor + turn["start_sample"] / RATE
        end = anchor + turn["end_sample"] / RATE
        next_start = (
            anchor + annotations[index + 1]["start_sample"] / RATE
            if index + 1 < len(annotations)
            else math.inf
        )
        in_window = [(at, kind) for at, kind in points if start <= at < next_start]
        first = next((at for at, kind in in_window if measurable and kind != "ack"), None)
        acknowledgement = next((at for at, kind in in_window if kind == "ack"), None)
        expected = turn.get("expected_reply", True)
        result = "unattributed"
        if measurable:
            if first is None:
                result = "missed" if expected else "silent"
            elif not expected:
                result = "unexpected_response"
            else:
                result = "premature" if first < end else "measured"
        rows.append(
            {
                "turn": index + 1,
                "reference": turn.get("reference"),
                "expected_reply": expected,
                "outcome": result,
                "speech_end_sample": turn["end_sample"],
                "first_response_ms": round((first - end) * 1000, 2) if first is not None else None,
                "first_ack_ms": round((acknowledgement - end) * 1000, 2)
                if acknowledgement is not None
                else None,
                "premature_audio": first is not None and first < end,
                "onsets": len(in_window),
            }
        )
    return rows


def trial_counts(scene, events):
    expected = len(scene["turns"])
    endings = sum(event["type"] == "stt.end" for event in events)
    requests = [event for event in events if event["type"] == "llm.started"]
    return {
        "observed_endings": endings,
        "excess_endings": max(0, endings - expected),
        "attempts": sum(bool(event["data"].get("speculative")) for event in requests),
        "commits": sum(event["type"] == "speculation.committed" for event in events),
        "cancellations": sum(event["type"] == "speculation.cancelled" for event in events),
        "requests": len(requests),
    }


def transcript_error(scene, events):
    references = [turn.get("reference") for turn in scene["turns"]]
    if any(text is None for text in references):
        return None
    expected = re.findall(r"\w+", " ".join(references).casefold())
    received = re.findall(
        r"\w+",
        " ".join(
            event["data"]["text"] for event in events if event["type"] == "transcript.final"
        ).casefold(),
    )
    previous = list(range(len(received) + 1))
    for index, word in enumerate(expected, 1):
        current = [index]
        for offset, other in enumerate(received, 1):
            current.append(
                min(current[-1] + 1, previous[offset] + 1, previous[offset - 1] + (word != other))
            )
        previous = current
    return {
        "reference_words": len(expected),
        "edit_errors": previous[-1],
        "wer": previous[-1] / len(expected) if expected else None,
    }


async def pipeline_replay(scene, audio, config, warmup, *, tail_seconds=None):
    settings = Settings()
    missing = [name for name in settings.missing(config) if not name.startswith("LIVEKIT")]
    if missing:
        raise ValueError("Configure " + ", ".join(missing))
    session_id = uuid4().hex
    human, agent = (
        Participant(f"human-{session_id}", "human", "Replay"),
        Participant(f"agent-{session_id}", "agent", "Agent"),
    )
    session = ConversationSession(
        session_id, ConversationRoom(session_id, (human, agent)), AgentDefinition(agent, config)
    )
    runtime = ConversationRuntime(session, "", LiveKitMedia(settings), settings, build_pipeline)
    runtime.log.events = deque(maxlen=8000)
    onsets = Onsets()
    transport = ReplayTransport(onsets)
    started = time.monotonic()
    if tail_seconds is None:
        tail_seconds = observation_tail(scene, stt_timeout_seconds(config.stt))
    replay_duration = len(audio) / (RATE * 2) + tail_seconds
    if warmup:
        replay_duration += len(warmup) / (RATE * 2) + tail_seconds + 10
    async with asyncio.timeout(settings.provider_timeout_seconds + replay_duration + 2):
        handle = await build_pipeline(
            runtime, config, 1, [], AcknowledgementCache(), transport=transport
        )
        try:
            await handle.ready()
            setup_ms = (time.monotonic() - started) * 1000

            async def publish(data):
                await transport.input().push_audio_frame(
                    UserAudioRawFrame(data, RATE, 1, user_id=human.id)
                )

            if warmup:
                await paced_replay(warmup, publish, silence_seconds=tail_seconds)
                async with asyncio.timeout(10):
                    while not (handle.idle and onsets.points):
                        await asyncio.sleep(0.1)
            cursor = runtime.log.seq
            anchor, slip = await paced_replay(audio, publish, silence_seconds=tail_seconds)
            events = runtime.log.after(cursor)
            premature_eot = sum(
                any(
                    anchor * 1000 + turn["start_sample"] * 1000 / RATE
                    <= event["at_ms"]
                    < anchor * 1000 + turn["end_sample"] * 1000 / RATE
                    for turn in scene["turns"]
                )
                for event in events
                if event["type"] == "stt.end"
            )
            return {
                "rows": turn_rows(scene, anchor, onsets, measurable=True),
                "pacing_max_ms": round(slip, 2),
                "startup_ms": round(setup_ms, 2),
                "events": events,
                "metrics": trial_counts(scene, events),
                "unexpected_audio_onsets": len([1 for at, _ in onsets.points if at >= anchor])
                if not scene["turns"]
                else 0,
                "recognition": transcript_error(scene, events),
                "premature_eot": premature_eot,
            }
        finally:
            await handle.stop()


async def livekit_replay(scene, audio, config, warmup, base_url, *, tail_seconds=None):
    onsets = Onsets()
    if tail_seconds is None:
        tail_seconds = observation_tail(scene, stt_timeout_seconds(config.stt))
    room = rtc.Room()
    tasks = set()
    events = {}
    media_source = None

    @room.on("track_subscribed")
    def subscribed(track, _publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and participant.identity == session["agent_id"]:

            async def receive():
                stream = rtc.AudioStream.from_track(
                    track=track, sample_rate=24000, num_channels=1, capacity=100
                )
                try:
                    async for event in stream:
                        onsets.observe(event.frame.data)
                finally:
                    await stream.aclose()

            task = asyncio.create_task(receive())
            tasks.add(task)

    async with httpx.AsyncClient(base_url=base_url, timeout=12) as http:
        started = time.monotonic()
        response = await http.post(
            "/api/sessions", json={"configuration": config.model_dump(mode="json")}
        )
        response.raise_for_status()
        session = response.json()
        url = f"/api/sessions/{session['session_id']}"
        headers = {"Authorization": f"Bearer {session['capability']}"}

        async def collect_events():
            socket_url = (
                base_url.rstrip("/").replace("https://", "wss://", 1).replace("http://", "ws://", 1)
            )
            try:
                async with connect(
                    socket_url + url + "/events", open_timeout=5, max_size=4 * 1024 * 1024
                ) as socket:
                    await socket.send(json.dumps({"capability": session["capability"]}))
                    async for payload in socket:
                        packet = json.loads(payload)
                        for event in packet.get("events", []):
                            if len(events) < 8000:
                                events[event["seq"]] = event
            except (OSError, ValueError, TimeoutError, WebSocketException):
                return

        tasks.add(asyncio.create_task(collect_events()))
        try:
            await room.connect(session["url"], session["token"])
            source = rtc.AudioSource(RATE, 1, queue_size_ms=40)
            media_source = source
            track = rtc.LocalAudioTrack.create_audio_track("annotated-replay", source)
            await room.local_participant.publish_track(
                track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            )
            async with asyncio.timeout(18):
                while True:
                    state = await http.get(url, headers=headers)
                    state.raise_for_status()
                    snapshot = state.json()
                    if snapshot["state"] == "active":
                        if snapshot["configuration"] != config.model_dump(mode="json"):
                            raise ValueError(
                                "The server did not activate the requested benchmark configuration"
                            )
                        break
                    if snapshot["state"] in ("failed", "closed"):
                        raise RuntimeError("Agent pipeline failed during startup")
                    await asyncio.sleep(0.15)
            setup_ms = (time.monotonic() - started) * 1000

            async def publish(data):
                await source.capture_frame(rtc.AudioFrame(data, RATE, 1, FRAME))

            if warmup:
                await paced_replay(warmup, publish, silence_seconds=tail_seconds)
                async with asyncio.timeout(10):
                    while True:
                        state = await http.get(url, headers=headers)
                        state.raise_for_status()
                        snapshot = state.json()
                        if onsets.points and snapshot["agent_state"] == "listening":
                            break
                        await asyncio.sleep(0.15)
            cursor = snapshot["cursor"]
            anchor, slip = await paced_replay(audio, publish, silence_seconds=tail_seconds)
            status = await http.get(url, headers=headers)
            status.raise_for_status()
            end_cursor = status.json()["cursor"]
            if end_cursor > cursor and max(events, default=0) < end_cursor:
                # Allow the independently polled event channel to deliver the final snapshot.
                try:
                    async with asyncio.timeout(1):
                        while max(events, default=0) < end_cursor:
                            await asyncio.sleep(0.05)
                except TimeoutError:
                    pass
            recorded = [
                event for seq, event in sorted(events.items()) if cursor < seq <= end_cursor
            ]
            complete_events = len(recorded) == end_cursor - cursor
            return {
                "rows": turn_rows(
                    scene, anchor, onsets, measurable=not config.enable_cached_acknowledgements
                ),
                "pacing_max_ms": round(slip, 2),
                "startup_ms": round(setup_ms, 2),
                "events": recorded,
                "metrics": trial_counts(scene, recorded) if complete_events else None,
                "event_coverage_complete": complete_events,
                "unexpected_audio_onsets": len([1 for at, _ in onsets.points if at >= anchor])
                if not scene["turns"]
                else 0,
                "media_clock": "harness_monotonic",
                "recognition": transcript_error(scene, recorded) if complete_events else None,
            }
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await room.disconnect()
            if media_source:
                await media_source.aclose()
            await http.delete(url, headers=headers)


def write_reports(output: Path, records: list[dict]):
    output.mkdir(exist_ok=True, parents=True)
    (output / "runs.json").write_text(json.dumps(records, indent=2) + "\n")
    rows = []
    with (output / "events.jsonl").open("w") as file:
        for run in records:
            for event in run.get("events", []):
                file.write(json.dumps({"run": run["id"], **event}) + "\n")
            for row in run.get("rows", []):
                rows.append(
                    {
                        **row,
                        "run": run["id"],
                        "scene": run["scene"],
                        "preset": run["preset"],
                        "stt_provider": run.get("stt_provider"),
                        "stt_model": run.get("stt_model"),
                        "observation_tail_seconds": run.get("observation_tail_seconds"),
                        "mode": run["mode"],
                        "warm": run["warm"],
                    }
                )
    aggregates = []
    report = [
        "# Voice replay results",
        "",
        "Latency runs from annotated speech end to the first detected substantive PCM onset.",
        "LiveKit receiver onset does not include hardware speaker playout. Warm-up runs share the session with the measured fixture.",
        "",
        "| Preset | Runs | Errors | Measured | Missed | Failed turns | Premature replies | Unattributed | P50 ms | P95 ms | P99 ms | Below 500 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for preset in sorted({run["preset"] for run in records}):
        runs = [run for run in records if run["preset"] == preset]
        matched = [row for row in rows if row["preset"] == preset and row["expected_reply"]]
        values = [row["first_response_ms"] for row in matched if row["outcome"] == "measured"]
        stats = distribution(values)
        errors = sum("error" in run for run in runs)
        observed = [run["metrics"] for run in runs if run.get("metrics") is not None]
        totals = {
            field: sum(run.get(field, 0) for run in observed) if observed else None
            for field in (
                "attempts",
                "commits",
                "cancellations",
                "requests",
                "observed_endings",
                "excess_endings",
            )
        }
        cancellations, attempts = totals["cancellations"], totals["attempts"]
        rate = round(cancellations / attempts, 4) if attempts else None
        missed = sum(row["outcome"] == "missed" for row in matched)
        failed = sum(row["outcome"] == "failed" for row in matched)
        premature = sum(row["outcome"] == "premature" for row in matched)
        unattributed = sum(row["outcome"] == "unattributed" for row in matched)
        premature_eot = [run["premature_eot"] for run in runs if "premature_eot" in run]
        aggregates.append(
            {
                "preset": preset,
                "stt_provider": runs[0].get("stt_provider"),
                "stt_model": runs[0].get("stt_model"),
                "runs": len(runs),
                "errors": errors,
                "expected_responses": len(matched),
                "missed_responses": missed,
                "failed_turns": failed,
                "premature_responses": premature,
                "unattributed_responses": unattributed,
                "premature_eot": sum(premature_eot) if premature_eot else None,
                "unexpected_audio_onsets": sum(
                    run.get("unexpected_audio_onsets", 0) for run in runs
                ),
                "cancellation_rate": rate,
                "extra_inference_requests": cancellations,
                "event_coverage_runs": len(observed),
                **stats,
                **totals,
            }
        )
        report.append(
            "| "
            + " | ".join(
                str(value) if value is not None else "N/A"
                for value in (
                    preset,
                    len(runs),
                    errors,
                    stats["samples"],
                    missed,
                    failed,
                    premature,
                    unattributed,
                    stats["p50"],
                    stats["p95"],
                    stats["p99"],
                    stats["below_500_percent"],
                )
            )
            + " |"
        )
    report.extend(
        [
            "",
            "Latency percentiles include every attributable, non-premature reply, including slow replies. Failed and missed replies remain in the expected-response counts.",
            "Only runs with captured turn events contribute to the following counters. Excess endings are a lower bound on over-segmentation against the fixture's annotated turn count.",
            "",
            "| Preset | Event coverage | Excess endings | Premature EOT | LLM requests | Speculations | Cancelled | Cancellation rate | Extra inference requests |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in aggregates:
        report.append(
            "| "
            + " | ".join(
                str(row[key]) if row[key] is not None else "N/A"
                for key in (
                    "preset",
                    "event_coverage_runs",
                    "excess_endings",
                    "premature_eot",
                    "requests",
                    "attempts",
                    "cancellations",
                    "cancellation_rate",
                    "extra_inference_requests",
                )
            )
            + " |"
        )
    (output / "report.md").write_text("\n".join(report))
    (output / "summary.json").write_text(json.dumps(aggregates, indent=2) + "\n")
    for name, entries in (("turns.csv", rows), ("summary.csv", aggregates)):
        with (output / name).open("w", newline="") as file:
            if entries:
                writer = csv.DictWriter(file, fieldnames=list(entries[0]))
                writer.writeheader()
                writer.writerows(entries)


async def run(args):
    if args.mode == "group":
        from .group_benchmark import run_group

        return await run_group(args)
    manifest = json.loads(args.manifest.read_text())
    scenes = [scene for scene in manifest["scenes"] if not args.scene or scene["id"] in args.scene]
    if not scenes:
        raise ValueError("Choose a scene ID from the manifest")
    baseline = SessionDefaults().model_dump()
    if args.config:
        exported = json.loads(args.config.read_text())
        if "stt" not in exported and LEGACY_FLUX_FIELDS.keys() & exported.keys():
            baseline.pop("stt")
        baseline.update(exported)
    baseline = SessionConfiguration.model_validate(baseline).model_dump()
    if args.stt_provider and args.stt_provider != baseline["stt"]["provider"]:
        baseline["stt"] = default_stt(args.stt_provider).model_dump()
    provider = baseline["stt"]["provider"]
    provider_presets = TURN_PRESETS[provider]
    if (
        args.preset not in ("baseline", "eager", "both", "all")
        and args.preset not in provider_presets
    ):
        raise ValueError(f"{args.preset} is not a {provider.title()} turn preset")
    presets = {"both": ("baseline", "eager"), "all": ("baseline", *provider_presets)}.get(
        args.preset, (args.preset,)
    )
    configurations = {
        preset: SessionConfiguration.model_validate(
            {
                **baseline,
                "stt": {**baseline["stt"], **provider_presets.get(preset, {})},
                "eager_enabled": preset != "baseline",
                "llm_upstream_provider": args.upstream_provider
                or baseline["llm_upstream_provider"]
                or "groq",
                "llm_routing_priority": "default",
                "llm_allow_fallbacks": False,
            }
        )
        for preset in presets
    }
    longest_timeout = max(stt_timeout_seconds(config.stt) for config in configurations.values())
    settings = Settings()
    if args.mode == "pipeline":
        limit = min(settings.room_limit, settings.stt_limit(provider))
        if args.concurrency > limit:
            raise ValueError(
                f"Pipeline concurrency exceeds the configured {provider.title()} and Sonic budget of {limit}"
            )
    slots = asyncio.Semaphore(args.concurrency)
    warmup = load_audio(args.manifest.parent / manifest["warmup"]) if args.warm else None

    async def measure(scene, preset, iteration):
        tail_seconds = observation_tail(scene, longest_timeout)
        config = configurations[preset]
        output = {
            "id": uuid4().hex,
            "preset": preset,
            "scene": scene["id"],
            "mode": args.mode,
            "repeat": iteration,
            "warm": args.warm,
            "concurrency": args.concurrency,
            "configuration": config.model_dump(mode="json"),
            "stt_provider": provider,
            "stt_model": config.stt.model,
            "observation_tail_seconds": tail_seconds,
            "region": settings.stt_region
            if args.mode == "pipeline" and provider == "deepgram"
            else None,
        }
        async with slots:
            try:
                if args.mode == "pipeline":
                    settings.validate_llm(config)
                audio = load_audio(args.manifest.parent / scene["audio"])
                if args.mode == "pipeline":
                    outcome = await pipeline_replay(
                        scene, audio, config, warmup, tail_seconds=tail_seconds
                    )
                else:
                    outcome = await livekit_replay(
                        scene, audio, config, warmup, args.app_url, tail_seconds=tail_seconds
                    )
                output.update(outcome)
            except httpx.HTTPStatusError as exc:
                output["error"] = f"HTTP {exc.response.status_code}"
            except ValueError as exc:
                output["error"] = str(exc)
            except Exception as exc:  # noqa: BLE001 - keep individual failed runs in the report
                output["error"] = type(exc).__name__
            if "error" in output:
                output["rows"] = turn_rows(scene, 0, Onsets(), measurable=False)
                for row in output["rows"]:
                    row["outcome"] = "failed"
        return output

    records = await asyncio.gather(
        *(
            measure(scene, preset, index)
            for index in range(args.repeat)
            for scene in scenes
            for preset in presets
        )
    )
    write_reports(args.output, records)
    success = sum("error" not in run for run in records)
    print(f"{success}/{len(records)} runs completed. Reports in {args.output}")
    return 0 if success == len(records) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--mode", choices=("pipeline", "livekit", "group"), default="livekit")
    parser.add_argument("--app-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--stt-provider", choices=tuple(TURN_PRESETS), help="Override the configured STT provider"
    )
    parser.add_argument(
        "--preset",
        choices=(
            "baseline",
            "eager",
            "both",
            "all",
            *dict.fromkeys(preset for presets in TURN_PRESETS.values() for preset in presets),
        ),
        default="both",
    )
    parser.add_argument(
        "--upstream-provider",
        help="Exact OpenRouter provider slug. Defaults to the config or groq.",
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--scene", action="append")
    parser.add_argument("--warm", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--group-policy", choices=("explicit", "contextual", "open"), action="append"
    )
    parser.add_argument("--group-settling-ms", type=int, action="append")
    parser.add_argument(
        "--group-participants",
        type=int,
        action="append",
        help="Replay at least this many independent humans, padding with silent participants.",
    )
    parser.add_argument("--compare-direct", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("../benchmarks/reports"))
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 20 or not 1 <= args.repeat <= 20:
        parser.error("Concurrency and repeat must be 1–20")
    logger.disable("pipecat")
    try:
        raise SystemExit(asyncio.run(run(args)))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
