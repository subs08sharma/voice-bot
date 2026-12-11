import json
import os

import pytest

from voice_platform.benchmark import MANIFEST, livekit_replay, load_audio, pipeline_replay
from voice_platform.config import SessionConfiguration, SessionDefaults, Settings


@pytest.mark.provider
@pytest.mark.parametrize("eager_enabled", [False, True])
async def test_streamed_provider_response(eager_enabled):
    if os.getenv("VOICE_PROVIDER_SMOKE") != "1":
        pytest.skip("Set VOICE_PROVIDER_SMOKE=1 to authorize provider requests")
    config = SessionConfiguration.model_validate(
        {
            **SessionDefaults().model_dump(),
            "eager_enabled": eager_enabled,
            "enable_cached_acknowledgements": False,
        }
    )
    missing = Settings().missing(config)
    base_url = os.getenv("VOICE_SMOKE_APP_URL")
    required = missing if base_url else [name for name in missing if not name.startswith("LIVEKIT")]
    if required:
        pytest.skip("Missing provider settings: " + ", ".join(required))
    scenes = json.loads(MANIFEST.read_text())["scenes"]
    fixture = next(scene for scene in scenes if scene["id"] == "short")
    audio = load_audio(MANIFEST.parent / fixture["audio"])
    if base_url:
        outcome = await livekit_replay(fixture, audio, config, None, base_url)
    else:
        outcome = await pipeline_replay(fixture, audio, config, None)
    assert outcome["rows"][0]["first_response_ms"] is not None
    assert outcome["rows"][0]["premature_audio"] is False
    assert any(event["type"] == "transcript.final" for event in outcome["events"])
    assert any(event["type"] == "output.published" for event in outcome["events"])
