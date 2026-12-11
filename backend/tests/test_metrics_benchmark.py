import asyncio
import json
from pathlib import Path

import pytest

from voice_platform.benchmark import (
    MANIFEST,
    Onsets,
    load_audio,
    observation_tail,
    paced_replay,
    turn_rows,
    write_reports,
)
from voice_platform.config import SessionConfiguration, SessionDefaults, Settings
from voice_platform.telemetry import EventLog, distribution, duration


def test_configuration_combinations_and_safe_limits():
    with pytest.raises(ValueError, match="Eager threshold"):
        SessionConfiguration(eager_eot_threshold=0.9)
    with pytest.raises(ValueError, match="does not support"):
        SessionConfiguration(llm_reasoning_effort="none")
    with pytest.raises(ValueError, match="positive"):
        SessionConfiguration(tts_text_aggregation="token")
    with pytest.raises(ValueError, match="approved phrases"):
        SessionConfiguration(acknowledgement_phrases=("arbitrary text",))


def test_metrics_use_explicit_intervals_and_valid_samples():
    log = EventLog("session", True, capacity=4)
    common = {"revision": 3, "turn": "turn", "generation": "gen"}
    log.emit("speech.end_estimated", at_ms=100, **common)
    log.emit("llm.started", at_ms=150, data={"speculative": True, "mode": "eager"}, **common)
    log.emit("llm.first_speakable", at_ms=270, **common)
    log.emit("stt.end", at_ms=220, **common)
    log.emit("speculation.committed", at_ms=221, **common)
    log.emit("output.published", at_ms=410, **common)
    log.emit("turn.completed", at_ms=600, **common)
    result = log.metrics.snapshot()
    assert result["server"]["p95"] == 310
    assert result["turns"][0]["eager_lead_ms"] == 70
    assert result["turns"][0]["llm_first_speakable_ms"] == 120
    assert len(log.events) == 4
    assert duration(None, 5) is None
    assert duration(5, 4) is None
    assert duration(float("nan"), 9) is None
    assert distribution([])["p50"] is None


async def test_replay_pacing_and_report(tmp_path: Path):
    frames = []

    async def sink(chunk):
        assert len(chunk) == 640
        frames.append(chunk)

    start = asyncio.get_running_loop().time()
    signal = b"\x01\x00" * 320
    anchor, _ = await paced_replay(signal * 6, sink, silence_seconds=0.04)
    assert asyncio.get_running_loop().time() - start >= 0.13
    assert frames == [signal] * 6 + [bytes(640)] * 2
    assert observation_tail({"tail_seconds": 3}, 8) == 11
    onsets = Onsets()
    onsets.points = [(anchor + 0.31, "ack"), (anchor + 0.62, "substantive")]
    scene = {"turns": [{"start_sample": 0, "end_sample": 3200}]}
    rows = turn_rows(scene, anchor, onsets, measurable=True)
    assert rows[0]["first_response_ms"] == 420
    assert rows[0]["first_ack_ms"] == 110
    write_reports(
        tmp_path,
        [
            {
                "id": "test",
                "preset": "baseline",
                "scene": "short",
                "mode": "pipeline",
                "warm": False,
                "rows": rows,
            }
        ],
    )
    assert json.loads((tmp_path / "summary.json").read_text())[0]["samples"] == 1


def test_fixture_audio_contract():
    manifest = json.loads(MANIFEST.read_text())
    for scene in manifest["scenes"]:
        frames = len(load_audio(MANIFEST.parent / scene["audio"])) // 2
        for turn in scene["turns"]:
            assert 0 <= turn["start_sample"] < turn["end_sample"] <= frames


def test_annotated_transcript_error_uses_reference_word_count():
    from voice_platform.benchmark import transcript_error

    scene = {"turns": [{"reference": "Please say green."}]}
    events = [{"type": "transcript.final", "data": {"text": "Please say blue"}}]
    assert transcript_error(scene, events) == {"reference_words": 3, "edit_errors": 1, "wer": 1 / 3}
    assert transcript_error({"turns": []}, events)["wer"] is None


def test_report_retains_slow_missed_failed_and_premature_turns(tmp_path):
    scene = {
        "turns": [
            {"start_sample": 0, "end_sample": 1600},
            {"start_sample": 20000, "end_sample": 21500},
            {"start_sample": 40000, "end_sample": 41500},
        ]
    }
    clock = 10.0
    onsets = Onsets()
    onsets.points = [(clock + 0.9, "substantive"), (clock + 2.55, "substantive")]
    rows = turn_rows(scene, clock, onsets, measurable=True)
    failed = turn_rows({"turns": [scene["turns"][0]]}, clock, Onsets(), measurable=False)
    failed[0]["outcome"] = "failed"
    common = {"preset": "balanced", "scene": "short", "mode": "livekit", "warm": False}
    write_reports(
        tmp_path,
        [
            {
                **common,
                "id": "ok",
                "rows": rows,
                "metrics": {
                    "attempts": 2,
                    "commits": 1,
                    "cancellations": 1,
                    "requests": 3,
                    "observed_endings": 4,
                    "excess_endings": 1,
                },
            },
            {**common, "id": "failed", "rows": failed, "error": "TimeoutError"},
        ],
    )
    report = json.loads((tmp_path / "summary.json").read_text())[0]
    assert report["p50"] == 800
    assert report["below_500_percent"] == 0
    assert (
        report["missed_responses"] == report["premature_responses"] == report["failed_turns"] == 1
    )
    assert report["expected_responses"] == 4
    assert report["cancellation_rate"] == 0.5
    assert report["extra_inference_requests"] == report["excess_endings"] == 1


def test_cartesia_thresholds_presets_and_legacy_flux_are_distinct():
    from voice_platform.config import CARTESIA_TURN_PRESETS, CartesiaSTTConfiguration

    assert SessionConfiguration().stt == CartesiaSTTConfiguration(
        **CARTESIA_TURN_PRESETS["balanced"]
    )
    for preset in CARTESIA_TURN_PRESETS.values():
        assert CartesiaSTTConfiguration(**preset).model == "ink-2"
    with pytest.raises(ValueError, match="start > eager end > end"):
        CartesiaSTTConfiguration(turn_start_threshold=0.6)
    with pytest.raises(ValueError, match="Extra inputs"):
        SessionConfiguration(stt={"provider": "cartesia", "eot_timeout_ms": 1000})
    legacy = SessionConfiguration(stt_model="flux-general-en", eot_timeout_ms=2000)
    assert legacy.stt.provider == "deepgram"
    assert legacy.stt.eot_timeout_ms == 2000


def test_stt_environment_defaults_and_sample_rates(monkeypatch):
    monkeypatch.setenv("STT_SAMPLE_RATE", "16000")
    monkeypatch.setenv("TTS_SAMPLE_RATE", "24000")
    monkeypatch.setenv("STT__PROVIDER", "cartesia")
    monkeypatch.setenv("STT__TURN_END_TIMEOUT_MS", "4500")
    settings = Settings(_env_file=None)
    assert (settings.stt_sample_rate, settings.tts_sample_rate) == (16000, 24000)
    assert SessionDefaults(_env_file=None).stt.turn_end_timeout_ms == 4500
    monkeypatch.delenv("STT__TURN_END_TIMEOUT_MS")
    monkeypatch.setenv("STT__PROVIDER", "deepgram")
    monkeypatch.setenv("STT__MODEL", "flux-general-multi")
    defaults = SessionDefaults(_env_file=None)
    assert defaults.stt.provider == "deepgram"
    assert defaults.stt.model == "flux-general-multi"
