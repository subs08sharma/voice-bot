import json
import os

import pytest

from voice_platform.benchmark import MANIFEST, RATE, livekit_replay, load_audio, pipeline_replay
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


@pytest.mark.provider
async def test_group_livekit_perception_and_substantive_response():
    from voice_platform.group_benchmark import GROUP_MANIFEST, livekit_group_replay

    if os.getenv("VOICE_PROVIDER_SMOKE") != "1":
        pytest.skip("Set VOICE_PROVIDER_SMOKE=1 to authorize provider requests")
    base_url = os.getenv("VOICE_SMOKE_APP_URL")
    if not base_url:
        pytest.skip("Set VOICE_SMOKE_APP_URL to a provider-enabled deployment")
    config = SessionConfiguration.model_validate(
        {
            **SessionDefaults().model_dump(),
            "enable_cached_acknowledgements": False,
        }
    )
    fixture = next(
        row
        for row in json.loads(GROUP_MANIFEST.read_text())["scenes"]
        if row["id"] == "shared-context"
    )
    # Verify context recall and the UI invitation independently of how the
    # recognizer spells the agent's name in synthetic speech.
    question = fixture["turns"][-1]
    fixture["actions"] = [
        {
            "participant": question["participant"],
            "at_ms": question["start_sample"] * 1000 / RATE - 700,
            "action": "address_agent",
        }
    ]
    outcome = await livekit_group_replay(fixture, GROUP_MANIFEST.parent, config, base_url)
    assert outcome["event_coverage_complete"]
    assert [row["outcome"] for row in outcome["rows"]] == ["ignored", "measured"], outcome["rows"]
    assert outcome["rows"][-1]["decision"] == "ui_invitation"
    assert outcome["expected_answer_fragments_present"], [
        event["data"]["text"]
        for event in outcome["events"]
        if event["type"] in ("transcript.final", "transcript.assistant")
    ]
    assert outcome["human_audio_observed"] == {"alice": ["bob"], "bob": ["alice"]}
