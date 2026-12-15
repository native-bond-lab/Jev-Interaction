"""Doubao Voice shared authentication; the speech API key is separate from a ModelArk LLM key.

Both the new console's API key and the old console's app ID/access token are supported. Fixed official origins
keep credentials off arbitrary URLs. Environment proxy behavior remains unchanged.
"""
from __future__ import annotations

import os

from ..env import ASR_KEYS, TTS_KEYS, env


def auth_headers(*, asr=False):
    key = env(*(ASR_KEYS if asr else TTS_KEYS)["volcengine"])
    if key:
        return {"X-Api-Key": key}
    app, token = os.getenv("DOUBAO_APP_ID", ""), os.getenv("DOUBAO_ACCESS_TOKEN", "")
    if not app or not token:
        raise ValueError(f"set {'ASR' if asr else 'TTS'}_API_KEY, or both DOUBAO_APP_ID and DOUBAO_ACCESS_TOKEN")
    return {"X-Api-App-Key" if asr else "X-Api-App-Id": app, "X-Api-Access-Key": token}
