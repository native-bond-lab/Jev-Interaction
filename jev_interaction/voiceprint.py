"""Who is talking: the caller's voiceprint, built from the call itself.

On a speakerphone in a busy room most of what reaches the recognizer can be other people, and the agent's own voice
coming back. Each stretch of the user's voice gets a speaker embedding (an `Embedder`, e.g. ECAPA-TDNN on the CPU) and
is compared with the caller's voiceprint. The print starts empty, or from a few seconds the caller says before the call
(`Session.enroll_sample`); the words the agent answers are averaged in, so the check grows surer as the call goes on. It
lives only as long as the call: `Session.close` clears it. Loudness is the second cue: the
caller's mouth is at the microphone, the room is not.

On the owner's own machine the print can be kept instead (`save`, `load`: the embeddings, never the audio). A kept print
is the owner's from the first word: its entries are never pushed out by what a call hears, and a call teaches it only
with a voice it already knows as theirs, so a colleague who talks first does not become the caller.

The verdict is evidence, not a switch: a clear stranger is not answered and does not stop the agent's line; a doubtful
voice is treated as before. A thin print or a short clip can say "caller", never "someone else".
"""
from __future__ import annotations

import os

import numpy as np

ENROLL_MAX = 12              # embeddings kept for the print (the oldest drop out)
MIN_ENROLL = 2               # entries the print needs before any voice can be called someone else (one short sample
                             # once made the caller a stranger for the rest of a call)


class Voiceprint:
    """The caller's voice as the call has heard it: a running mean of unit embeddings and how loud they speak."""

    def __init__(self, same: float = 0.45, other: float = 0.25, far_db: float = 10.0, verdict_ms: int = 1500):
        self.same, self.other, self.far_db, self.verdict_ms = same, other, far_db, verdict_ms
        self.entries: list[tuple[int, np.ndarray, float | None]] = []   # (utterance id, embedding, level dB)
        self.mean: np.ndarray | None = None
        self.level: float | None = None
        self.owner = False                        # a kept print (load): entries below zero are theirs and stay

    def add(self, uid: int, emb: np.ndarray, level: float | None) -> None:
        entries = [e for e in self.entries if e[0] != uid] + [(uid, emb, level)]
        kept = [e for e in entries if e[0] < 0] if self.owner else []
        self.entries = kept + [e for e in entries if e not in kept][-ENROLL_MAX:] if self.owner else entries[-ENROLL_MAX:]
        m = np.mean([e[1] for e in self.entries], axis=0)
        n = float(np.linalg.norm(m))
        self.mean = m / n if n > 0 else None
        levels = [e[2] for e in self.entries if e[2] is not None]
        self.level = float(np.median(levels)) if levels else None

    def clear(self) -> None:
        """Forget the caller's voice (the call has ended): nothing of it is kept anywhere."""
        self.entries, self.mean, self.level = [], None, None

    def save(self, path) -> None:
        """Keep the sample's entries (those below zero) on this machine: embeddings and a level, never audio."""
        mine = [e for e in self.entries if e[0] < 0]
        with open(path, "wb") as f:
            np.savez(f, emb=np.stack([e[1] for e in mine]), level=np.array([np.nan if e[2] is None else e[2] for e in mine]))
        os.chmod(path, 0o600)

    def load(self, path) -> bool:
        """The owner's kept print, if there is one that reads: from here on the print is theirs (`owner`)."""
        try:
            with np.load(path) as data:
                embs, levels = data["emb"], data["level"]
        except (OSError, ValueError, KeyError):
            return False
        if len(embs) < MIN_ENROLL:
            return False
        self.entries, self.owner = [], True
        for k, (emb, level) in enumerate(zip(embs, levels)):
            self.add(-1 - k, emb.astype(np.float32), None if np.isnan(level) else float(level))
        return True

    def judge(self, emb: np.ndarray | None, level: float | None, audio_ms: int) -> dict:
        """label caller | other | unknown, with the numbers behind it. A quiet voice that does not match well is the
        room, not the caller."""
        sim = None if self.mean is None or emb is None else float(np.dot(self.mean, emb))
        far = self.level is not None and level is not None and level < self.level - self.far_db
        sure_enough = len(self.entries) >= MIN_ENROLL and audio_ms >= self.verdict_ms
        if sim is None:
            label = "unknown"
        elif sim >= self.same:
            label = "caller"
        elif sure_enough and (sim <= self.other or (far and sim < (self.same + self.other) / 2)):
            label = "other"
        else:
            label = "unknown"
        return {"label": label, "sim": None if sim is None else round(sim, 3), "far": bool(far), "n": len(self.entries)}


def voiced_parts(pcm: bytes, sample_rate: int = 16000, frame_ms: int = 20, seconds_per_part: int = 4) -> tuple[list[bytes], float, float]:
    """A read-aloud sample cut for the print: only the frames with voice in them (reading starts late and stops to
    breathe), in 2 to 4 pieces. (pieces, level dB, voiced seconds); no pieces when there is no audio."""
    frame = sample_rate * 2 * frame_ms // 1000
    frames = [pcm[i:i + frame] for i in range(0, len(pcm) - frame + 1, frame)]
    if not frames:
        return [], 0.0, 0.0
    from .utterance import frame_db
    dbs = [frame_db(f) for f in frames]
    loud = sorted(dbs)[len(dbs) // 2:]
    level = sum(loud) / len(loud)
    voiced = b"".join(f for f, d in zip(frames, dbs) if d >= max(level - 20.0, -55.0))
    seconds = len(voiced) / (sample_rate * 2)
    parts = max(2, min(4, int(seconds // seconds_per_part)))
    step = len(voiced) // parts // 2 * 2
    return [voiced[k * step:(k + 1) * step] for k in range(parts)], level, seconds
