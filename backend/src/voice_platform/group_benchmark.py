"""Annotated replay through independent LiveKit clients with one harness clock."""

import asyncio
import csv
import json
import time
from contextlib import AsyncExitStack
from difflib import SequenceMatcher
from uuid import uuid4

import httpx
from livekit import rtc
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .benchmark import FRAME, MANIFEST, RATE, Onsets, load_audio, stt_timeout_seconds
from .config import (
    LEGACY_FLUX_FIELDS,
    TURN_PRESETS,
    SessionConfiguration,
    SessionDefaults,
    default_stt,
)
from .group import normalize
from .telemetry import distribution

GROUP_MANIFEST = MANIFEST.parent / "group" / "manifest.json"


def expected(turn, policy):
    value = turn["expected_response"]
    return value if isinstance(value, bool) else policy in value


def answer_fragments_present(groups, reply):
    """Match each required phrase, allowing annotated transcription equivalents."""
    words = f" {normalize(reply)} "
    for group in groups:
        alternatives = (group,) if isinstance(group, str) else group
        if not any(f" {normalize(phrase)} " in words for phrase in alternatives):
            return False
    return True


def prepare_tracks(scene, fixture_dir):
    total = max(turn["end_sample"] for turn in scene["turns"])
    tracks = {person: bytearray(total * 2) for person in scene["participants"]}
    previous_end = {}
    for turn in sorted(scene["turns"], key=lambda row: row["start_sample"]):
        person = turn["participant"]
        start, end = turn["start_sample"], turn["end_sample"]
        clip = load_audio(fixture_dir / turn["audio"])
        if end - start != len(clip) // 2 or start < previous_end.get(person, 0):
            raise ValueError("Invalid speech annotations or overlapping clips for one participant")
        tracks[person][start * 2 : end * 2] = clip
        previous_end[person] = end
    return tracks, total


def score(scene, events, people, onsets, anchor, server_to_local_ms, uncertainty_ms, policy):
    transcripts = {}
    decisions = {}
    grants = {}
    published = []
    stopped = {}
    for event in events:
        kind = event["type"]
        turn = event.get("turn_id")
        generation = event.get("generation_id")
        if kind == "transcript.final":
            transcripts[turn] = event
        elif kind == "response.decision":
            decisions[turn] = event["data"]
        elif kind == "floor.granted":
            grants.setdefault(generation, {})[turn] = event["data"]["wait_ms"]
        elif kind == "output.published":
            published.append(event)
        elif kind == "output.stopped":
            stopped[generation] = event["at_ms"] + server_to_local_ms

    timestamps = [at * 1000 for at, _ in onsets if at >= anchor]
    indexed_onsets = {}
    used_onsets = set()
    for event in published:
        generation = event["generation_id"]
        at = event["at_ms"] + server_to_local_ms
        # Use the first observed edge within the publication window. A second
        # burst from the same response never becomes a new reply.
        lower = at - uncertainty_ms
        upper = min(at + 1500, stopped.get(generation, float("inf")) + 500 + uncertainty_ms)
        onset = next(
            (value for value in timestamps if value not in used_onsets and lower <= value <= upper),
            None,
        )
        if onset is not None:
            used_onsets.add(onset)
            indexed_onsets[generation] = onset
    onset_windows = [
        (
            event["at_ms"] + server_to_local_ms - uncertainty_ms,
            stopped.get(event["generation_id"], event["at_ms"] + server_to_local_ms + 1500)
            + 500
            + uncertainty_ms,
        )
        for event in published
    ]
    unattributed_onsets = sum(
        value not in used_onsets
        and not any(first <= value <= last for first, last in onset_windows)
        for value in timestamps
    )

    rows = []
    matched_turns = set()
    for item in scene["turns"]:
        person = item["participant"]
        answer_expected = expected(item, policy)
        boundary_sample = item["end_sample"]
        if item.get("response_group"):
            boundary_sample = max(
                sibling["end_sample"]
                for sibling in scene["turns"]
                if sibling.get("response_group") == item["response_group"]
            )
        end = anchor * 1000 + item["end_sample"] * 1000 / RATE
        boundary = anchor * 1000 + boundary_sample * 1000 / RATE
        reference = normalize(item["reference"])
        candidates = {}
        for turn, event in transcripts.items():
            if turn in matched_turns or event["participant_id"] != people[person]:
                continue
            lag = event["at_ms"] + server_to_local_ms - end
            if -350 - uncertainty_ms <= lag <= 14000:
                ratio = SequenceMatcher(None, reference, normalize(event["data"]["text"])).ratio()
                if ratio >= 0.45:
                    candidates[turn] = ratio
        turn_id = max(candidates, key=candidates.get, default=None)
        if turn_id:
            matched_turns.add(turn_id)
        replies = [
            event["generation_id"]
            for event in published
            if turn_id and turn_id in grants.get(event["generation_id"], {event["turn_id"]: None})
        ]
        generation = replies[0] if replies else None
        onset = indexed_onsets.get(generation)
        published_at = next(
            (
                event["at_ms"] + server_to_local_ms
                for event in published
                if event["generation_id"] == generation
            ),
            None,
        )
        premature = published_at is not None and published_at < boundary - uncertainty_ms
        if onset is not None:
            premature |= onset < boundary
        if not answer_expected:
            outcome = (
                "inappropriate"
                if generation
                else "unexpected_final"
                if turn_id and item.get("abort_expected")
                else "ignored"
            )
        elif premature:
            outcome = "premature"
        elif onset is not None:
            outcome = "measured"
        elif generation:
            outcome = "unattributed"
        else:
            outcome = "missed"
        rows.append(
            {
                "participant": person,
                "reference": item["reference"],
                "expected_reply": answer_expected,
                "reference_end_sample": boundary_sample,
                "own_speech_end_sample": item["end_sample"],
                "turn_id": turn_id,
                "generation_id": generation,
                "outcome": outcome,
                "first_response_ms": round(onset - boundary, 2) if outcome == "measured" else None,
                "floor_wait_ms": grants.get(generation, {}).get(turn_id),
                "classification_ms": decisions.get(turn_id, {}).get("classification_ms"),
                "decision": decisions.get(turn_id, {}).get("reason"),
                "duplicates": max(0, len(replies) - 1),
            }
        )
    unclassified = sum(
        not any(row["generation_id"] == event["generation_id"] for row in rows)
        for event in published
    )
    return rows, unattributed_onsets, unclassified


class ReplayParticipant:
    def __init__(self, http, connection, *, observe):
        self.http, self.connection = http, connection
        self.observe = observe
        self.room = None
        self.source = None
        self.tasks = set()
        self.onsets = Onsets()
        self.heard = set()
        self.headers = {"Authorization": f"Bearer {connection['capability']}"}
        self.path = f"/api/sessions/{connection['session_id']}"

    async def open(self):
        self.room = room = rtc.Room()

        @room.on("track_subscribed")
        def track_subscribed(track, _publication, remote):
            if self.room is room and track.kind == rtc.TrackKind.KIND_AUDIO:
                task = asyncio.create_task(self.receive(track, remote.identity))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)

        try:
            await room.connect(self.connection["url"], self.connection["token"])
            self.source = rtc.AudioSource(RATE, 1, queue_size_ms=40)
            track = rtc.LocalAudioTrack.create_audio_track("group-replay", self.source)
            await room.local_participant.publish_track(
                track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            )
        except BaseException:
            await self.close()
            raise

    async def close(self):
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.room:
            room, self.room = self.room, None
            await room.disconnect()
        if self.source:
            source, self.source = self.source, None
            await source.aclose()

    async def reconnect(self):
        result = await self.http.post(self.path + "/reconnect", headers=self.headers)
        result.raise_for_status()
        self.connection.update(result.json())
        await self.open()

    async def receive(self, track, identity):
        agent = identity == self.connection["agent_id"]
        if agent and not self.observe:
            return
        stream = rtc.AudioStream.from_track(
            track=track, sample_rate=24000, num_channels=1, capacity=64
        )
        try:
            async for event in stream:
                if agent:
                    self.onsets.observe(event.frame.data)
                elif identity not in self.heard and any(
                    abs(value) > 500 for value in event.frame.data
                ):
                    self.heard.add(identity)
        finally:
            await stream.aclose()

    async def replay(self, pcm, anchor, end_sample, actions):
        next_action = 0
        slip = 0.0
        for sample in range(0, end_sample, FRAME):
            due = anchor + sample / RATE
            await asyncio.sleep(max(0, due - time.monotonic()))
            if next_action < len(actions) and sample / RATE * 1000 >= actions[next_action]["at_ms"]:
                action = actions[next_action]["action"]
                if action == "disconnect":
                    await self.close()
                elif action == "reconnect":
                    await self.reconnect()
                elif action == "address_agent":
                    response = await self.http.post(self.path + "/address", headers=self.headers)
                    response.raise_for_status()
                else:
                    raise ValueError(f"Unknown group replay action: {action}")
                next_action += 1
            if self.source:
                slip = max(slip, (time.monotonic() - due) * 1000)
                chunk = pcm[sample * 2 : (sample + FRAME) * 2].ljust(FRAME * 2, b"\0")
                await self.source.capture_frame(rtc.AudioFrame(chunk, RATE, 1, FRAME))
        return round(slip, 2)


async def collect(base_url, session, events):
    scheme, _, rest = base_url.rstrip("/").partition("://")
    url = f"{'wss' if scheme == 'https' else 'ws'}://{rest}{session.path}/events"
    try:
        async with connect(url, open_timeout=5, max_size=4 * 1024 * 1024) as socket:
            await socket.send(json.dumps({"capability": session.connection["capability"]}))
            async for payload in socket:
                packet = json.loads(payload)
                for event in packet.get("events", []):
                    if len(events) < 12000:
                        events[event["seq"]] = event
    except (OSError, ValueError, TimeoutError, WebSocketException):
        return


async def livekit_group_replay(
    scene, fixture_dir, config, base_url, *, direct=False, participant_count=0
):
    tracks, total = prepare_tracks(scene, fixture_dir)
    roster = scene["participants"].copy()
    if direct:
        if not scene.get("direct_comparison"):
            raise ValueError("Direct replay requires a single-speaker comparison scene")
        speaker = scene["turns"][0]["participant"]
        roster = {speaker: roster[speaker]}
    else:
        for count in range(len(roster), participant_count):
            roster[f"silent-{count}"] = f"Observer {count + 1}"

    async with httpx.AsyncClient(base_url=base_url, timeout=12) as http, AsyncExitStack() as stack:
        host_person = next(iter(roster))
        started = time.monotonic()
        result = await http.post(
            "/api/sessions",
            json={
                "configuration": config.model_dump(mode="json"),
                "mode": "direct" if direct else "group",
                "display_name": roster[host_person],
            },
        )
        result.raise_for_status()
        host_connection = result.json()
        host = ReplayParticipant(http, host_connection, observe=True)
        stack.push_async_callback(http.delete, host.path, headers=host.headers)
        events = {}
        collect_task = asyncio.create_task(collect(base_url, host, events))

        async def stop_collection():
            collect_task.cancel()
            await asyncio.gather(collect_task, return_exceptions=True)

        stack.push_async_callback(stop_collection)
        clients = {host_person: host}
        for person, name in roster.items():
            if person == host_person:
                continue
            result = await http.post(
                "/api/sessions/join",
                json={"invite": host_connection["invite"], "display_name": name},
            )
            result.raise_for_status()
            clients[person] = ReplayParticipant(http, result.json(), observe=False)
        for client in clients.values():
            stack.push_async_callback(client.close)
        await asyncio.gather(*(client.open() for client in clients.values()))

        async def snapshot():
            response = await http.get(host.path, headers=host.headers)
            response.raise_for_status()
            return response.json()

        async with asyncio.timeout(25):
            while True:
                state = await snapshot()
                if state["state"] == "active" and (
                    direct or state.get("group", {}).get("connected_stt_streams") == len(clients)
                ):
                    if state["configuration"] != config.model_dump(mode="json"):
                        raise ValueError("The server did not activate the requested configuration")
                    break
                if state["state"] in ("failed", "closed"):
                    raise RuntimeError("The shared agent failed during startup")
                await asyncio.sleep(0.12)
        setup = (time.monotonic() - started) * 1000
        clocks = []
        for _ in range(5):
            before = time.monotonic() * 1000
            state = await snapshot()
            after = time.monotonic() * 1000
            clocks.append((after - before, (before + after) / 2 - state["server_at_ms"]))
        rtt, offset = min(clocks)
        cursor = state["cursor"]
        anchor = time.monotonic() + 0.3
        tail = max(6, stt_timeout_seconds(config.stt) + 4)
        samples = total + round(tail * RATE)
        pacing = await asyncio.gather(
            *(
                client.replay(
                    tracks.get(person, b""),
                    anchor,
                    samples,
                    sorted(
                        (
                            action
                            for action in scene.get("actions", [])
                            if action["participant"] == person
                        ),
                        key=lambda item: item["at_ms"],
                    ),
                )
                for person, client in clients.items()
            )
        )
        final = await snapshot()
        end_cursor = final["cursor"]
        if end_cursor > cursor:
            try:
                async with asyncio.timeout(2):
                    while max(events, default=0) < end_cursor:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                pass
        recorded = [event for seq, event in sorted(events.items()) if cursor < seq <= end_cursor]
        complete = len(recorded) == end_cursor - cursor
        people = {person: client.connection["human_id"] for person, client in clients.items()}
        policy = config.group.response_policy
        rows, unexpected, unclassified = score(
            scene,
            recorded,
            people,
            host.onsets.points,
            anchor,
            offset,
            rtt / 2,
            policy,
        )
        if not complete:
            for row in rows:
                row.update(outcome="events_incomplete", first_response_ms=None)
        expected_fragments = scene.get("expected_answer_fragments")
        reply_text = " ".join(
            line["text"].lower() for line in final["transcript"] if line["speaker"] == "agent"
        )
        return {
            "rows": rows,
            "events": recorded,
            "event_coverage_complete": complete,
            "clock_alignment_rtt_ms": round(rtt, 2),
            "unexpected_audio_onsets": unexpected,
            "unclassified_agent_responses": unclassified,
            "pacing_max_ms": max(pacing),
            "startup_ms": round(setup, 2),
            "participant_count": len(clients),
            "speculative_attempts": sum(
                event["type"] == "llm.started" and event["data"].get("speculative", False)
                for event in recorded
            ),
            "speculative_commits": sum(
                event["type"] == "speculation.committed" for event in recorded
            ),
            "speculative_withdrawals": sum(
                event["type"] == "speculation.cancelled" for event in recorded
            ),
            "interruptions": sum(event["type"] == "output.interrupted" for event in recorded),
            "expected_interruption": scene.get("expected_interruption", False),
            "expected_answer_fragments_present": answer_fragments_present(
                expected_fragments, reply_text
            )
            if expected_fragments
            else None,
            "human_audio_observed": {
                listener: sorted(person for person in people if people[person] in client.heard)
                for listener, client in clients.items()
            },
        }


def write_group_reports(output, records):
    output.mkdir(exist_ok=True, parents=True)
    (output / "group-runs.json").write_text(json.dumps(records, indent=2) + "\n")
    variants = {}
    for trial in records:
        variants.setdefault(trial["variant"], []).append(trial)
    report = []
    for name, trials in variants.items():
        valid = [run for run in trials if run.get("event_coverage_complete")]
        rows = [row for trial in valid for row in trial["rows"]]
        response_samples = {
            row["generation_id"]: row["first_response_ms"]
            for row in rows
            if row["first_response_ms"] is not None and row["generation_id"]
        }
        # Generation IDs are room-local random IDs, so one coalesced reply
        # contributes one latency sample even if it answered several humans.
        report.append(
            {
                "variant": name,
                "runs": len(trials),
                "complete": len(valid),
                "missed_eligible": sum(row["outcome"] == "missed" for row in rows),
                "inappropriate": sum(row["outcome"] == "inappropriate" for row in rows),
                "premature": sum(row["outcome"] == "premature" for row in rows),
                "unattributed_reply": sum(row["outcome"] == "unattributed" for row in rows),
                "ignored": sum(row["outcome"] == "ignored" for row in rows),
                "unclassified_agent_responses": sum(
                    run["unclassified_agent_responses"] for run in valid
                ),
                "unexpected_audio_onsets": sum(run["unexpected_audio_onsets"] for run in valid),
                "speculative_attempts": sum(run["speculative_attempts"] for run in valid),
                "speculative_commits": sum(run["speculative_commits"] for run in valid),
                "speculative_withdrawals": sum(run["speculative_withdrawals"] for run in valid),
                "expected_interruptions_missed": sum(
                    run["expected_interruption"] and not run["interruptions"] for run in valid
                ),
                "answer_fragment_failures": sum(
                    run["expected_answer_fragments_present"] is False for run in valid
                ),
                **distribution(list(response_samples.values())),
                "floor_wait_p50": distribution(
                    [row["floor_wait_ms"] for row in rows if row["floor_wait_ms"] is not None]
                )["p50"],
                "classification_p50": distribution(
                    [
                        row["classification_ms"]
                        for row in rows
                        if row["classification_ms"] is not None
                    ]
                )["p50"],
            }
        )
    (output / "group-summary.json").write_text(json.dumps(report, indent=2) + "\n")
    if report:
        with (output / "group-summary.csv").open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(report[0]))
            writer.writeheader()
            writer.writerows(report)


async def run_group(args):
    if args.warm:
        raise ValueError("Group replay starts with empty shared context")
    manifest_path = GROUP_MANIFEST if args.manifest == MANIFEST else args.manifest
    manifest = json.loads(manifest_path.read_text())
    scenes = [scene for scene in manifest["scenes"] if not args.scene or scene["id"] in args.scene]
    if not scenes:
        raise ValueError("Choose a group scene ID from the manifest")
    defaults = SessionDefaults().model_dump()
    if args.config:
        exported = json.loads(args.config.read_text())
        if "stt" not in exported and LEGACY_FLUX_FIELDS.keys() & exported.keys():
            defaults.pop("stt")
        defaults.update(exported)
    baseline = SessionConfiguration.model_validate(defaults)
    if args.stt_provider and args.stt_provider != baseline.stt.provider:
        baseline = baseline.model_copy(update={"stt": default_stt(args.stt_provider)})
    presets = TURN_PRESETS[baseline.stt.provider]
    variants = {"both": ("baseline", "eager"), "all": ("baseline", *presets)}.get(
        args.preset, (args.preset,)
    )
    if any(preset not in ("baseline", "eager") and preset not in presets for preset in variants):
        raise ValueError("Choose a preset supported by the configured STT provider")
    counts = args.group_participants or [0]
    if any(count < 0 or count > 16 for count in counts):
        raise ValueError("Participant counts must be between 0 and 16")
    slots = asyncio.Semaphore(args.concurrency)

    async def trial(scene, preset, policy, settling, count, repeat, *, direct=False):
        config = SessionConfiguration.model_validate(
            {
                **baseline.model_dump(),
                "stt": {**baseline.stt.model_dump(), **presets.get(preset, {})},
                # Keep provider eagerness enabled when comparing group speculation.
                "eager_enabled": preset != "baseline" or not direct,
                "enable_cached_acknowledgements": False,
                "llm_upstream_provider": args.upstream_provider or baseline.llm_upstream_provider,
                "group": {
                    **baseline.group.model_dump(),
                    "agent_name": "Alex",
                    "response_policy": policy,
                    "floor_settling_ms": settling,
                    "speculation_enabled": preset != "baseline",
                },
            }
        )
        participants = 1 if direct else max(count, len(scene["participants"]))
        variant = f"{'direct' if direct else 'group'} / {preset} / {policy} / {settling} ms / {participants} humans"
        count_rooms = 1 if direct else scene.get("rooms", 1)

        async def room_trial():
            record = {
                "id": uuid4().hex,
                "scene": scene["id"],
                "variant": variant,
                "repeat": repeat,
                "direct": direct,
                "configuration": config.model_dump(mode="json"),
            }
            try:
                result = await livekit_group_replay(
                    scene,
                    manifest_path.parent,
                    config,
                    args.app_url,
                    direct=direct,
                    participant_count=count,
                )
            except httpx.HTTPStatusError as exc:
                record["error"] = f"HTTP {exc.response.status_code}"
            except Exception as exc:  # noqa: BLE001 - preserve partial benchmark reports
                record["error"] = type(exc).__name__
            else:
                record.update(result)
            return record

        async with slots:
            return await asyncio.gather(*(room_trial() for _ in range(count_rooms)))

    work = [
        trial(scene, preset, policy, settling, count, repeat)
        for repeat in range(args.repeat)
        for scene in scenes
        for preset in variants
        for policy in args.group_policy or [baseline.group.response_policy]
        for settling in args.group_settling_ms or [baseline.group.floor_settling_ms]
        for count in counts
    ]
    if args.compare_direct:
        work.extend(
            trial(scene, preset, "explicit", 0, 1, repeat, direct=True)
            for repeat in range(args.repeat)
            for scene in scenes
            if scene.get("direct_comparison")
            for preset in variants
        )
    outcomes = await asyncio.gather(*work)
    records = [record for batch in outcomes for record in batch]
    write_group_reports(args.output, records)
    complete = sum(record.get("event_coverage_complete", False) for record in records)
    print(
        f"{complete}/{len(records)} group comparison runs captured complete events. Reports in {args.output}"
    )
    return 0 if complete == len(records) else 1
