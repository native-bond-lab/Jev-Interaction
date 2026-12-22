"""Local-PCM character micro-actions (idle whistle, etc.) and playback receipt tracking.

Design:
- Synthesizes a 710 ms breathy whistle locally as 16-bit mono PCM (no external TTS or media lookup).
- Whitelists action kinds (`whistle` built-in; `sip`/`yawn` only when local PCM is supplied by the scheduler).
- Tracks onset (`playing`), speech cut (`interrupted`), and full completion (`completed`) keyed by internal
  receipt ID so late receipts from old actions never overwrite a newer action.
- Exposes a validated snapshot for Jev and the responder with a 15 s post-completion TTL, consumed once used
  and never persisted into replay history.
"""
from __future__ import annotations

import io
import math
import struct
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass

IDLE_WHISTLE = "whistle"
WHISTLE_MS = 710
ACTION_TTL_S = 15.0

INLINE_TAGS: dict[str, str] = {
    "yawns": "yawn",
    "yawning": "yawn",
    "yawn": "yawn",
    "drinks water": "sip",
    "takes a sip": "sip",
    "sips": "sip",
    "chuckles": "chuckle",
    "laughs": "laugh",
    "sighs": "sigh",
    "clears throat": "clear_throat",
    "soft exhale": "exhale",
    "door closes": "door_close",
    "door clicks shut": "door_close",
    "soft door click": "door_close",
}
ALLOWED_ACTIONS = frozenset((IDLE_WHISTLE, *INLINE_TAGS.values()))
VALID_PHASES = frozenset(("playing", "interrupted", "completed"))
VALID_REACTIONS = frozenset(("caught", "stop", "other"))


def breath_whistle(sample_rate: int = 16000) -> bytes:
    """Generate a 710 ms breathy whistle as little-endian PCM16 mono bytes (port of Go `breathWhistle`)."""
    n = sample_rate * WHISTLE_MS // 1000
    seed = 1799
    pressure = 0.0
    phase = 0.0
    rustle = 0.0
    samples = bytearray(2 * n)
    for i in range(n):
        t = i / n
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        air = seed / 2147483648.0 - 1.0
        pressure += 0.003 * (air - pressure)
        rustle += 0.32 * (air - rustle)
        flow = math.sin(math.pi * t)
        hz = 1020.0 + 345.0 * math.sin(math.pi * (t + 0.08)) - 95.0 * t + 100.0 * pressure
        phase += 2.0 * math.pi * hz / sample_rate
        val = flow * (0.017 * rustle + flow * (0.112 + pressure * 0.22) * math.sin(phase + 0.045 * rustle))
        clamped = max(-32768, min(32767, int(val * 32767)))
        struct.pack_into("<h", samples, i * 2, clamped)
    return bytes(samples)


def pcm_to_wav(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap 16-bit mono PCM bytes in a minimal WAV container for HTTP/browser playback."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


@dataclass
class CharacterAction:
    """Validated playback state of a standalone character micro-action."""

    kind: str
    phase: str  # "playing" | "interrupted" | "completed"
    duration_ms: int
    elapsed_ms: int = 0
    user_started_during: bool = False
    reaction: str = ""

    def to_dict(self) -> dict:
        out = {
            "kind": self.kind,
            "phase": self.phase,
            "duration_ms": self.duration_ms,
            "elapsed_ms": self.elapsed_ms,
            "user_started_during": self.user_started_during,
        }
        if self.reaction in VALID_REACTIONS:
            out["reaction"] = self.reaction
        return out


def validate_action_payload(raw: dict | None, *, recent_action: str = "") -> dict | None:
    """Sanitize a `character_action` dict from state (port of `app/call/actions.py:playback`)."""
    if raw is None and recent_action == IDLE_WHISTLE:
        return {"kind": IDLE_WHISTLE, "phase": "completed"}
    if not isinstance(raw, dict) or raw.get("kind") not in ALLOWED_ACTIONS:
        return None
    if raw.get("phase") not in VALID_PHASES:
        return None
    duration, elapsed = raw.get("duration_ms"), raw.get("elapsed_ms")
    if type(duration) is not int or type(elapsed) is not int or not (0 <= elapsed <= duration <= 60000) or not duration:
        return None
    out = {
        "kind": raw["kind"],
        "phase": raw["phase"],
        "elapsed_ms": elapsed,
        "duration_ms": duration,
        "user_started_during": raw.get("user_started_during") is True,
    }
    if raw.get("reaction") in VALID_REACTIONS:
        out["reaction"] = raw["reaction"]
    return out


class ActionTracker:
    """Owns receipt-matched CharacterAction lifecycle inside a Session."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, ttl_s: float = ACTION_TTL_S):
        self._clock = clock
        self._ttl_s = ttl_s
        self.pending: bool = False
        self.action_id: str = ""
        self.action: CharacterAction | None = None
        self.started_at: float = 0.0
        self.ended_at: float = 0.0
        self.sound_until: float = 0.0
        self.consumed: bool = False
        self.seq: int = 0

    def begin(self, kind: str, action_id: str, *, pcm: bytes | None = None, sample_rate: int = 16000) -> bytes | None:
        """Reserve an action slot and return local PCM bytes if valid, else None."""
        if self.pending:
            return None
        if kind == IDLE_WHISTLE:
            clip = breath_whistle(sample_rate) if pcm is None else pcm
        elif kind in ("sip", "yawn"):
            if pcm is None:
                return None
            clip = pcm
        else:
            return None
        if not clip or len(clip) % 2 != 0:
            return None
        self.action_id = action_id
        self.pending = True
        return clip

    def on_playback(
        self,
        *,
        action_id: str,
        kind: str,
        state: str,
        duration_ms: int,
        elapsed_ms: int | None = None,
        user_active: bool = False,
        now: float | None = None,
    ) -> bool:
        """Process a playback receipt matching the current action ID. Returns True when state updated."""
        if not kind or action_id != self.action_id or type(duration_ms) is not int:
            return False
        ts = self._clock() if now is None else now
        if state == "playing":
            if not self.pending or duration_ms <= 0 or (self.action is not None and self.action.phase == "playing"):
                return False
            self.seq += 1
            self.started_at = ts
            self.ended_at = 0.0
            self.consumed = False
            self.action = CharacterAction(
                kind=kind,
                phase="playing",
                duration_ms=duration_ms,
                elapsed_ms=0,
                user_started_during=user_active,
            )
            self.sound_until = ts + duration_ms / 1000.0
            return True
        if state in ("interrupted", "completed"):
            if not self.pending:
                return False
            self.pending = False
            self.sound_until = ts
            if self.action is None or self.action.phase != "playing" or self.action.kind != kind:
                return False
            self.action.phase = state
            ms = duration_ms if state == "completed" else (elapsed_ms if type(elapsed_ms) is int else duration_ms)
            self.action.elapsed_ms = min(self.action.duration_ms, max(0, ms))
            self.ended_at = ts
            return True
        return False

    def mark_user_overlap(self) -> str:
        """Record that the user started speaking during an active action; returns action_id to stop if any."""
        if self.action is not None and self.action.phase == "playing":
            self.action.user_started_during = True
            return self.action_id
        if self.pending:
            return self.action_id
        return ""

    def set_reaction(self, reaction: str, seq: int) -> None:
        """Backfill Jev's `action_link` only if it matches the exact action instance."""
        if self.action is not None and self.seq == seq and reaction in VALID_REACTIONS:
            self.action.reaction = reaction

    def consume(self) -> None:
        """Mark a finished action as consumed once surfaced to the responder."""
        if self.action is not None and self.action.phase != "playing":
            self.consumed = True

    def snapshot(self, *, now: float | None = None) -> dict | None:
        """Return the active or recently ended action dict (<=15 s TTL), or None."""
        if self.action is None or self.consumed:
            return None
        ts = self._clock() if now is None else now
        act = self.action
        if act.phase == "playing":
            elapsed = min(act.duration_ms, max(0, round((ts - self.started_at) * 1000)))
            return CharacterAction(
                kind=act.kind,
                phase="playing",
                duration_ms=act.duration_ms,
                elapsed_ms=elapsed,
                user_started_during=act.user_started_during,
                reaction=act.reaction,
            ).to_dict()
        if not self.ended_at or ts - self.ended_at >= self._ttl_s:
            return None
        return act.to_dict()

    def clear(self) -> None:
        self.pending = False
        self.action_id = ""
        self.action = None
        self.started_at = 0.0
        self.ended_at = 0.0
        self.sound_until = 0.0
        self.consumed = False
