"""Generate the checked-in synthetic replay fixtures with eSpeak NG and ffmpeg."""

import json
import random
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path

RATE = 16000
HERE = Path(__file__).resolve().parent
SCENES = {
    "short": [[("What is the capital of Japan?", 0)]],
    "long": [[("Explain why the Moon looks different throughout a month. Give two examples and keep each example to one sentence.", 0)]],
    "pause": [[("What is the difference", 0.42), ("between a solar eclipse and a lunar eclipse?", 0)]],
    "incomplete": [[("When I was making that, um", 1.1), ("how do you tell when bread dough has risen enough?", 0)]],
    "correction": [[("What is the capital of Sweden", 0.37), ("actually, what is the capital of Norway?", 0)]],
    "silence": [],
    "interruption": [[("Tell me a long story about two explorers crossing a desert.", 1.65)],
                     [("Stop. Summarize the story in one sentence.", 0)]],
    "multi-turn": [[("My favorite color is green. Can you suggest a matching color?", 3.5)],
                   [("What color did I say I liked?", 0)]],
    "noise": [[("Where does the Danube River end?", 0)]],
}


def phrase(text, root):
    binary = root / "phrase.wav"
    output = root / "phrase.pcm"
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "175", "-w", str(binary), text], check=True)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(binary),
                    "-ac", "1", "-ar", str(RATE), "-f", "s16le", str(output)], check=True)
    samples = array("h", output.read_bytes())
    loud = [index for index, sample in enumerate(samples) if abs(sample) > 125]
    if not loud:
        raise RuntimeError("Generated fixture contained no speech")
    return samples[max(0, loud[0] - 80):min(len(samples), loud[-1] + 81)]


def silence(seconds):
    return array("h", [0]) * int(seconds * RATE)


def main():
    manifest = {"sample_rate": RATE, "fixture_source": "synthetic eSpeak NG 1.52.0 en-us",
                "warmup": "short.wav", "scenes": []}
    rng = random.Random(120)
    with tempfile.TemporaryDirectory() as directory:
        for scene, turns in SCENES.items():
            samples = silence(0.2)
            annotations = []
            for fragments in turns:
                start = len(samples)
                for text, pause in fragments:
                    samples.extend(phrase(text, Path(directory)))
                    end = len(samples)
                    samples.extend(silence(pause))
                annotations.append({"start_sample": start, "end_sample": end,
                                    "reference": " ".join(text for text, _ in fragments)})
            samples.extend(silence(2))
            if scene == "noise":
                samples = array("h", (max(-32768, min(32767, sample + rng.randint(-320, 320)))
                                      for sample in samples))
            with wave.open(str(HERE / f"{scene}.wav"), "wb") as file:
                file.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                file.writeframes(samples.tobytes())
            manifest["scenes"].append({"id": scene, "audio": f"{scene}.wav", "turns": annotations,
                                       "tail_seconds": 3})
    (HERE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
