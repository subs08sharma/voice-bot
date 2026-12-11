import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_sessions import Media, Pipelines, settings

from voice_platform.config import (
    DEFAULT_CARTESIA_VOICE,
    DeepgramSTTConfiguration,
    GroupConfiguration,
    SessionConfiguration,
    SessionDefaults,
)
from voice_platform.group import ResponsePolicy
from voice_platform.main import create_app
from voice_platform.voices import CartesiaVoiceCatalog


def entry(voice_id, **fields):
    return {
        "id": voice_id,
        "name": f"Voice {voice_id}",
        "access": "public",
        "visibility": "all",
        "status": "active",
        "language": "en",
        "accents": [{"locale": "en-US"}, {"locale": "hi-IN"}],
        "preview_file_url": "https://files.cartesia.ai/preview.mp3",
        **fields,
    }


async def test_voice_catalog_paginates_deduplicates_and_survives_an_outage():
    requests = []
    outage = False

    def respond(request):
        requests.append(request.url.params.get("starting_after"))
        assert request.url.params["expand[]"] == "preview_file_url"
        if outage:
            return httpx.Response(503)
        if requests[-1] is None:
            data = [entry("first"), entry("archived", status="archived")]
        else:
            data = [entry("second"), entry("private", access="private")]
        return httpx.Response(
            200, json={"data": data, "has_more": requests[-1] is None, "next_page": "first"}
        )

    catalog = CartesiaVoiceCatalog("test", httpx.MockTransport(respond))
    await asyncio.gather(catalog.refresh(), catalog.refresh())
    assert requests == [None, "first"]
    assert set(catalog.voices) == {"first", "second"}
    assert catalog.voices["first"].locales == ("en-US", "hi-IN")
    assert catalog.voices["second"].preview_url == "https://files.cartesia.ai/preview.mp3"
    outage = True
    catalog.refresh_at = 0
    await catalog.refresh()
    assert catalog.status == "stale" and len(catalog.voices) == 2


def test_discovered_voices_are_selectable_without_an_environment_allowlist():
    def respond(request):
        if request.url.host == "files.cartesia.ai":
            assert request.headers["Authorization"] == "Bearer test"
            return httpx.Response(200, content=b"audio", headers={"Content-Type": "audio/mpeg"})
        assert request.url.host == "api.cartesia.ai"
        return httpx.Response(
            200,
            json={
                "data": [
                    entry("public"),
                    entry("private", access="private"),
                    entry("no-preview", preview_file_url="https://example.com/untrusted.mp3"),
                ],
                "has_more": False,
            },
        )

    catalog = CartesiaVoiceCatalog("test", httpx.MockTransport(respond))
    config = SessionConfiguration(tts_voice_id="test")
    with TestClient(create_app(settings(), config, Media(), Pipelines(), catalog)) as client:
        result = client.get("/api/config/voices").json()
        assert result["status"] == "ready"
        assert {voice["id"] for voice in result["voices"]} == {"test", "public", "no-preview"}
        public = next(voice for voice in result["voices"] if voice["id"] == "public")
        assert public["preview_url"] == "/api/config/voices/public/preview"
        preview = client.get(public["preview_url"])
        assert preview.status_code == 200 and preview.content == b"audio"
        assert client.get("/api/config/voices/private/preview").status_code == 404
        assert client.get("/api/config/voices/no-preview/preview").status_code == 404
        accepted = client.post(
            "/api/sessions",
            json={"configuration": config.model_dump() | {"tts_voice_id": "public"}},
        )
        assert accepted.status_code == 201
        denied = client.post(
            "/api/sessions",
            json={"configuration": config.model_dump() | {"tts_voice_id": "private"}},
        )
        assert denied.status_code == 422


def test_hindi_reply_configuration_and_spoken_addressing():
    config = SessionConfiguration(tts_language="hi")
    assert "Reply in Hindi." in config.reply_instruction()
    assert "Devanagari" in config.reply_instruction()
    assert SessionDefaults(tts_voice_id="").tts_voice_id == DEFAULT_CARTESIA_VOICE
    with pytest.raises(ValidationError, match="Flux Multilingual"):
        SessionConfiguration(tts_language="hi", stt=DeepgramSTTConfiguration())
    policy = ResponsePolicy(GroupConfiguration())
    assert policy.decide("एलेक्स क्या आप समझा सकते हैं", (), False, False, False).eligible
    assert policy.decide("एलेक्स भारत की राजधानी क्या है", (), False, False, False).eligible
    assert policy.decide("और क्यों", (), False, True, False).eligible
    assert not policy.decide("और क्यों", (), False, False, False).eligible
    assert not policy.decide("प्रिया आप क्या सोचती हैं", ("प्रिया",), False, True, False).eligible
