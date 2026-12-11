import json
import os

import pytest

from voice_platform.benchmark import MANIFEST, livekit_replay, load_audio, pipeline_replay
from voice_platform.config import SessionConfiguration, SessionDefaults, Settings, default_stt


@pytest.mark.provider
@pytest.mark.parametrize("stt_provider", ["cartesia", "deepgram"])
@pytest.mark.parametrize("eager_enabled", [False, True])
async def test_streamed_provider_response(eager_enabled, stt_provider):
    if os.getenv("VOICE_PROVIDER_SMOKE") != "1":
        pytest.skip("Set VOICE_PROVIDER_SMOKE=1 to authorize provider requests")
    defaults = SessionDefaults()
    stt = defaults.stt if defaults.stt.provider == stt_provider else default_stt(stt_provider)
    config = SessionConfiguration.model_validate(
        {
            **defaults.model_dump(),
            "stt": stt,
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


@pytest.mark.provider
async def test_openrouter_pinned_stream():
    from pipecat.processors.aggregators.llm_context import LLMContext
    from test_pipeline import runtime_for

    from voice_platform.pipeline import TurnState, make_llm

    if os.getenv("VOICE_PROVIDER_SMOKE") != "1":
        pytest.skip("Set VOICE_PROVIDER_SMOKE=1 to authorize provider requests")
    settings = Settings()
    if settings.llm_backend != "openrouter" or not settings.openrouter_api_key.get_secret_value():
        pytest.skip("OpenRouter backend and API key are required")
    config = SessionConfiguration(
        llm_upstream_provider=settings.openrouter_providers[0],
        llm_allow_fallbacks=False,
        llm_max_completion_tokens=128,
        system_prompt="Reply concisely in plain text.",
    )
    runtime = runtime_for(config)
    runtime.settings = settings
    llm = make_llm(TurnState(runtime, config, 1))
    answer = []
    try:
        await llm.verify_route()
        assert runtime.providers["openrouter"] == "ready"
        stream = await llm.get_chat_completions(
            LLMContext([{"role": "user", "content": "Reply with the word OK."}])
        )
        async with stream:
            async for chunk in stream:
                for choice in chunk.choices:
                    delta = choice.delta
                    assert not getattr(delta, "reasoning", None)
                    assert not getattr(delta, "reasoning_details", None)
                    if delta.content:
                        answer.append(delta.content)
    except AssertionError:
        raise
    except Exception as exc:  # noqa: BLE001 - hide provider response bodies from test output
        pytest.fail(
            f"Pinned OpenRouter streaming request failed ({type(exc).__name__})", pytrace=False
        )
    finally:
        await llm._client.close()
    assert "".join(answer).strip()
