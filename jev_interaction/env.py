"""Settings by the role they play, not by who serves them.

A setting the user gives is named NODE_FIELD: JUDGE_, LLM_, ASR_, TTS_ and then PROVIDER, API_KEY, BASE_URL / URL,
MODEL, VOICE, PROXY. Every provider of a node reads the node's own name first. The names a setting had before
(JEV_API_KEY, DASHSCOPE_API_KEY, ELEVENLABS_API_KEY, ...) are still read after it, so nothing already deployed breaks;
they are never written back.
"""
from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit


def env(*names: str, default: str = "") -> str:
    """The first of these names that is set to something."""
    for name in names:
        value = (os.getenv(name) or "").strip()
        if value and not value.startswith("${"):      # "${user_config.x}": a plugin option the user left empty
            return value
    return default


def is_local(url: str) -> bool:
    """A service on this machine or this network: a model the user runs themselves, which asks for no key."""
    host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith((".local", ".localhost", ".internal")):
        return True
    if "." not in host and ":" not in host:           # a bare name: a compose service, a machine on the LAN
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_unspecified or ip.is_link_local


# Who answers a node's key when the node's own name is not set: the names it had before, newest first.
JUDGE_KEY = ("JUDGE_API_KEY", "JEV_API_KEY")
ASR_KEYS = {"elevenlabs": ("ASR_API_KEY", "TTS_API_KEY", "ELEVENLABS_API_KEY"),
            "dashscope": ("ASR_API_KEY", "DASHSCOPE_API_KEY"),
            "volcengine": ("ASR_API_KEY", "DOUBAO_ASR_API_KEY", "DOUBAO_API_KEY", "VOLC_SPEECH_API_KEY"),
            "openai-compatible": ("ASR_API_KEY",)}
TTS_KEYS = {"elevenlabs": ("TTS_API_KEY", "ELEVENLABS_API_KEY"),
            "dashscope": ("TTS_API_KEY", "DASHSCOPE_API_KEY"),
            "volcengine": ("TTS_API_KEY", "DOUBAO_TTS_API_KEY", "DOUBAO_API_KEY", "VOLC_SPEECH_API_KEY"),
            "openai-compatible": ("TTS_API_KEY",)}

# A setting given under the name it had before is kept under the name it has now (the setup page, a plugin's command).
RENAMED = {"JEV_API_KEY": "JUDGE_API_KEY", "JEV_MODEL": "JUDGE_MODEL", "JEV_URL": "JUDGE_URL", "JEV_HEADERS": "JUDGE_HEADERS",
           "JEV_PROXY": "JUDGE_PROXY", "JEV_TURN_QUESTION": "JUDGE_TURN_QUESTION", "JEV_PROVIDER": "JUDGE_QUESTIONS",
           "ELEVENLABS_API_KEY": "TTS_API_KEY", "ELEVENLABS_VOICE_ID": "TTS_VOICE_ID"}
