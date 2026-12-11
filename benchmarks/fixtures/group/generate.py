"""Generate group replay clips with eSpeak NG and ffmpeg."""

import json
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path

RATE = 16000
HERE = Path(__file__).resolve().parent
VOICES = {"alice": "en-us+f3", "bob": "en+m2", "chris": "en-us+m3"}
CLIPS = {
    "question": ("alice", "Alex, what is the capital of Japan?"),
    "ordinary-alice": (
        "alice",
        "Bob, I think we should use PostgreSQL for our new application.",
    ),
    "ordinary-bob": (
        "bob",
        "Alice, we also need to support distributed writes across multiple regions.",
    ),
    "recall": ("alice", "Alex, what did Bob say we need to support?"),
    "follow-up": ("alice", "And what about its population?"),
    "recent-change": (
        "bob",
        "I have new information. The system must run in three regions with no shared disk.",
    ),
    "second-question": ("bob", "Alex, can you also suggest a suitable caching layer?"),
    "long-request": (
        "alice",
        "Alex, tell a long story about two explorers crossing a desert.",
    ),
    "interjection": ("bob", "Alex, stop, please pause the story right there."),
    "unfinished": (
        "bob",
        "Alice, I was going to tell you something about the new database, because",
    ),
    "returned": ("bob", "Alex, what is the largest ocean on Earth?"),
    "open-question": ("chris", "Where should we meet tomorrow?"),
}


def clip_audio(voice, text, root):
    source, pcm = root / "speech.wav", root / "speech.pcm"
    subprocess.run(
        ["espeak-ng", "-v", voice, "-s", "175", "-w", str(source), text], check=True
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "s16le",
            str(pcm),
        ],
        check=True,
    )
    samples = array("h", pcm.read_bytes())
    loud = [index for index, sample in enumerate(samples) if abs(sample) > 125]
    if not loud:
        raise RuntimeError(f"{voice} produced no speech")
    return samples[max(0, loud[0] - 80) : min(len(samples), loud[-1] + 81)]


def main():
    clips = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, (person, text) in CLIPS.items():
            samples = clip_audio(VOICES[person], text, Path(directory))
            with wave.open(str(HERE / f"{name}.wav"), "wb") as file:
                file.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                file.writeframes(samples.tobytes())
            clips[name] = {
                "audio": f"{name}.wav",
                "participant": person,
                "reference": text,
                "duration_samples": len(samples),
            }

    def turn(clip, start_ms, expected=False, **values):
        start = round(start_ms * RATE / 1000)
        return {
            **clips[clip],
            "start_sample": start,
            "end_sample": start + clips[clip]["duration_samples"],
            "expected_response": expected,
            **values,
        }

    def scene(name, turns, **values):
        humans = sorted({item["participant"] for item in turns} | {"alice", "bob"})
        return {
            "id": name,
            "participants": {person: person.title() for person in humans},
            "turns": turns,
            **values,
        }

    def end(clip, start_ms):
        return start_ms + round(clips[clip]["duration_samples"] * 1000 / RATE)

    question_end = end("question", 300)
    long_end = end("long-request", 300)
    unfinished_end = end("unfinished", 300)
    scenes = [
        scene("agent-question", [turn("question", 300, True)], direct_comparison=True),
        scene(
            "human-discussion",
            [
                turn("ordinary-alice", 300),
                turn("ordinary-bob", end("ordinary-alice", 300) + 1400),
            ],
        ),
        scene(
            "shared-context",
            [
                turn("ordinary-bob", 300),
                turn("recall", end("ordinary-bob", 300) + 1800, True),
            ],
            expected_answer_fragments=[
                ["distributed writes", "distributed rights"],
                ["region", "regions"],
            ],
        ),
        scene(
            "follow-up",
            [
                turn("question", 300, True),
                turn("follow-up", question_end + 5600, ["contextual", "open"]),
            ],
        ),
        scene(
            "overlap",
            [
                turn("question", 300, True, response_group="overlap"),
                turn("recent-change", 650, response_group="overlap"),
            ],
        ),
        scene(
            "speculation-context-change",
            [
                turn("question", 300, True, response_group="context-change"),
                turn(
                    "recent-change", question_end + 180, response_group="context-change"
                ),
            ],
            race="A second participant starts near the first participant's eager boundary.",
        ),
        scene(
            "other-participant-end",
            [
                turn("ordinary-bob", 300, response_group="different-eot"),
                turn(
                    "question",
                    end("ordinary-bob", 300) - 2200,
                    True,
                    response_group="different-eot",
                ),
            ],
            race="The other participant's final may arrive before the directed turn's final.",
        ),
        scene(
            "nearly-simultaneous-requests",
            [
                turn("question", 300, True, response_group="coalesced"),
                turn("second-question", 460, True, response_group="coalesced"),
            ],
        ),
        scene(
            "playback-interruption",
            [
                turn("long-request", 300, True),
                turn("interjection", long_end + 3800, True),
            ],
            expected_interruption=True,
        ),
        scene(
            "open-turn-reconnect",
            [
                turn("unfinished", 300, abort_expected=True),
                turn("returned", unfinished_end + 3500, True),
            ],
            actions=[
                {
                    "participant": "bob",
                    "at_ms": unfinished_end - 250,
                    "action": "disconnect",
                },
                {
                    "participant": "bob",
                    "at_ms": unfinished_end + 1100,
                    "action": "reconnect",
                },
            ],
        ),
        scene("concurrent-rooms", [turn("question", 300, True)], rooms=2),
        scene("open-policy", [turn("open-question", 300, ["open"])]),
    ]
    (HERE / "manifest.json").write_text(
        json.dumps(
            {
                "sample_rate": RATE,
                "fixture_source": "Synthetic eSpeak NG 1.52.0 en-us+f3, en+m2 and en-us+m3",
                "scenes": scenes,
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
