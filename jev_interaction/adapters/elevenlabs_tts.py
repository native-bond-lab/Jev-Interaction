from __future__ import annotations

import os

from .http import client


class ElevenLabsTTS:
    media_type = "audio/mpeg"

    def __init__(self, voice_id: str | None = None, model: str | None = None, api_key: str | None = None):
        self.voice = voice_id or os.getenv("TTS_VOICE_ID") or os.getenv("ELEVENLABS_VOICE_ID", "")
        self.model = model or os.getenv("ELEVENLABS_TTS_MODEL", "eleven_v4_turbo")
        self.key = api_key or os.getenv("TTS_API_KEY") or os.getenv("ELEVENLABS_API_KEY", "")
        self._http = client("TTS_PROXY")          # kept open: every line would otherwise pay a handshake (http.py)

    async def audio(self, text: str):
        async with self._http.stream("POST", f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice}/stream?output_format=mp3_44100_128",
                                     headers={"xi-api-key": self.key}, json={"text": text, "model_id": self.model}) as r:
            r.raise_for_status()
            async for chunk in r.aiter_bytes(4096):
                yield chunk

    async def aclose(self):
        await self._http.aclose()
