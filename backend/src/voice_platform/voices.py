import asyncio
import logging
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)
MAX_PREVIEW_BYTES = 2 * 1024 * 1024


class Voice(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    locales: tuple[str, ...] = ()
    preview_url: str | None = None


class CartesiaVoiceCatalog:
    """Refresh the public catalog as one snapshot and retain it during temporary outages."""

    def __init__(self, api_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.api_key = api_key
        self.transport = transport
        self.voices: dict[str, Voice] = {}
        self.status = "unavailable"
        self.refresh_at = 0.0
        self.lock = asyncio.Lock()
        self.preview_slots = asyncio.Semaphore(4)
        self.previews: OrderedDict[str, tuple[str, bytes]] = OrderedDict()

    async def refresh(self) -> None:
        if not self.api_key or time.monotonic() < self.refresh_at:
            return
        async with self.lock:
            if time.monotonic() < self.refresh_at:
                return
            try:
                async with asyncio.timeout(12):
                    voices = await self._fetch()
            except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
                self.status = "stale" if self.voices else "unavailable"
                self.refresh_at = time.monotonic() + 30
                log.warning("Cartesia voice catalog refresh failed (%s)", type(exc).__name__)
            else:
                self.voices = voices
                self.status = "ready"
                self.refresh_at = time.monotonic() + 900

    async def _fetch(self) -> dict[str, Voice]:
        voices: dict[str, Voice] = {}
        params = {"limit": "100", "expand[]": "preview_file_url"}
        cursors = set()
        async with httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Cartesia-Version": "2026-08-14",
            },
            transport=self.transport,
            timeout=4,
        ) as client:
            while True:
                response = await client.get("https://api.cartesia.ai/voices", params=params)
                response.raise_for_status()
                page = response.json()
                if (
                    not isinstance(page, dict)
                    or not isinstance(page.get("data"), list)
                    or not isinstance(page.get("has_more"), bool)
                ):
                    raise TypeError("Invalid Cartesia voice page")
                for entry in page["data"]:
                    voice = self._public_voice(entry)
                    if voice:
                        voices[voice.id] = voice
                if not page["has_more"]:
                    return voices
                cursor = page.get("next_page")
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    raise ValueError("Invalid Cartesia catalog cursor")
                cursors.add(cursor)
                params["starting_after"] = cursor

    async def preview(self, voice_id: str) -> tuple[str, bytes] | None:
        await self.refresh()
        voice = self.voices.get(voice_id)
        if not voice or not voice.preview_url:
            return None
        url = voice.preview_url
        async with asyncio.timeout(8), self.preview_slots:
            if url in self.previews:
                self.previews.move_to_end(url)
                return self.previews[url]

            # Cartesia requires the same authorization for its preview files.
            # Only its own HTTPS files origin is accepted and redirects are disabled.
            async with (
                httpx.AsyncClient(
                    transport=self.transport, timeout=5, follow_redirects=False
                ) as client,
                client.stream(
                    "GET", url, headers={"Authorization": f"Bearer {self.api_key}"}
                ) as response,
            ):
                response.raise_for_status()
                media_type = response.headers.get("content-type", "").partition(";")[0]
                if not media_type.startswith("audio/"):
                    raise ValueError("Invalid preview content type")
                sample = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(sample) + len(chunk) > MAX_PREVIEW_BYTES:
                        raise ValueError("Preview exceeds its audio size limit")
                    sample.extend(chunk)
                if not sample:
                    raise ValueError("Empty preview")
            preview = media_type, bytes(sample)
            self.previews[url] = preview
            if len(self.previews) > 24:
                self.previews.popitem(last=False)
            return preview

    @staticmethod
    def _public_voice(entry) -> Voice | None:
        if (
            not isinstance(entry, dict)
            or entry.get("status") != "active"
            or entry.get("access") != "public"
            or entry.get("visibility", "all") != "all"
        ):
            return None
        accents = entry.get("accents")
        locales = {
            accent["locale"]
            for accent in (accents if isinstance(accents, list) else [])
            if isinstance(accent, dict) and isinstance(accent.get("locale"), str)
        }
        language = entry.get("language")
        if isinstance(language, str) and not any(
            locale.split("-")[0] == language for locale in locales
        ):
            locales.add(language)
        preview = entry.get("preview_file_url")
        try:
            parsed = urlsplit(preview) if isinstance(preview, str) else None
            if not parsed or (parsed.scheme, parsed.netloc) != ("https", "files.cartesia.ai"):
                preview = None
            return Voice(
                id=entry.get("id"),
                name=entry.get("name"),
                locales=tuple(sorted(locales)),
                preview_url=preview,
            )
        except (ValidationError, ValueError):
            return None
