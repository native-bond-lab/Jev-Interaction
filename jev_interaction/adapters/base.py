from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Segment:
    """Words the recognizer closed after a short pause; or, with `final` False, the words so far of the piece the user
    is in the middle of (a recognizer that has them may send them; the session only uses them while the user talks over
    the agent's line, to ask Jev before the pause comes)."""
    text: str
    final: bool = True
    revises: bool = False        # the same sentence, said a little longer: replace the one held, do not add a new one


class VAD(Protocol):
    """`is_voice` is all a detector needs. One that also has `voiced_ms(pcm, playing) -> int` is asked that instead:
    how much of the frame is voice, with its bar raised while the agent's own line is playing."""
    def is_voice(self, pcm: bytes) -> bool: ...


class Recognizer(Protocol):
    async def connect(self) -> None: ...
    async def send(self, pcm: bytes) -> None: ...
    def segments(self) -> AsyncIterator[Segment]: ...
    async def close(self) -> None: ...


class Responder(Protocol):
    def lines(self, messages: list[dict], max_tokens: int) -> AsyncIterator[str]:
        """The agent's reply, one spoken line at a time, as soon as each line is complete."""
        ...


class Synthesizer(Protocol):
    media_type: str

    def audio(self, text: str) -> AsyncIterator[bytes]:
        """Yield encoded audio chunks as the provider produces them; never buffer a whole line before the first yield.

        The shared player feeds each chunk to its decoder as it arrives and starts output as soon as the decoder can
        produce PCM. A provider may pause between chunks, but each wait is bounded by the player's stream timeout.
        """
        ...


class SoundModel(Protocol):
    """Has the user finished, from the sound of their voice alone (adapters/smart_turn.py): `score` gets the last
    seconds of the line from the user (16 kHz PCM16, the pause so far included) and returns p(the turn is over), or
    None while the model is not ready. It runs in a worker thread, once per frame of a pause. The turn decision weighs
    it with the words (Config.sound_rule)."""
    @property
    def ready(self) -> bool: ...
    def warm(self) -> None: ...
    def score(self, pcm: bytes) -> float | None: ...


class Embedder(Protocol):
    """Speaker embeddings for the caller's voiceprint (voiceprint.py). `embed` runs in a worker thread; it returns a
    unit-length vector, or None while the model is not ready or the clip is too short."""
    @property
    def ready(self) -> bool: ...
    def warm(self) -> None: ...
    def embed(self, pcm: bytes): ...


class VisionObserver(Protocol):
    """Stateless camera frame observer (adapters/vision.py): inspects sampled JPEG frames for routine glimpses,
    focused answers, or presence-only checks without retaining image data."""
    async def observe(self, request) -> object: ...


_ENDS = "。！？!?…"
_CLOSERS = _ENDS + "\"'”’」』）)】] "


def first_sentence(buf: str, min_chars: int = 4) -> int | None:
    """Where the first sentence of a reply still being written ends (the index just past it), or None while it has
    not ended. A reply is usually one line, so waiting for its newline meant waiting for all of it before a word could
    be synthesized; its first sentence can be on its way while the rest is written. A line that is an action (it starts
    with a slash) or markup is left whole, and a sentence ends only once something follows it ("3.5", "?!" and a
    closing quote stay in one piece)."""
    head = buf.lstrip()
    if not head or head[0] in "/<`":
        return None
    for i, ch in enumerate(buf):
        if ch == "\n":
            return None                           # the line itself ended first: the caller's own split takes it
        if ch in _ENDS or (ch == "." and buf[i + 1:i + 2] == " "):
            j = i + 1
            while j < len(buf) and buf[j] in _CLOSERS and buf[j] != "\n":
                j += 1
            if j < len(buf) and buf[j] != "\n" and len(buf[:j].strip()) >= min_chars:
                return j
    return None
