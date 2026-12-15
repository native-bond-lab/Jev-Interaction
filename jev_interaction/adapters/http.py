"""One HTTPS client per provider, kept open for the life of the adapter.

A client made for each request pays a TCP and TLS handshake every time: about 0.3 s to a nearby host, over a second
through a proxy, on every line the agent says. Kept open, a request is only the request. The connection is held well
past httpx's own 5 s, so the first words after a pause in the talk do not pay for it again either.

Where a provider is reached from is the deployment's to say, per provider (`JUDGE_PROXY`, `LLM_PROXY`, `TTS_PROXY`):

    (not set)    the provider's own default: the system's proxy settings, or direct for the judge
    direct       never through a proxy, whatever the system says
    <url>        through this proxy, e.g. http://127.0.0.1:1087
"""
from __future__ import annotations

import os

import httpx

KEEP_S = 300.0


def client(setting: str, *, timeout: float | httpx.Timeout = 30, system_default: bool = True) -> httpx.AsyncClient:
    where = (os.getenv(setting) or "").strip()
    limits = httpx.Limits(max_keepalive_connections=4, keepalive_expiry=KEEP_S)
    if where.lower() == "direct":
        return httpx.AsyncClient(timeout=timeout, trust_env=False, limits=limits)
    if where:
        return httpx.AsyncClient(timeout=timeout, trust_env=False, proxy=where, limits=limits)
    return httpx.AsyncClient(timeout=timeout, trust_env=system_default, limits=limits)
