"""Playback-reference acoustic echo cancellation for the local microphone and speaker path."""
from __future__ import annotations

import collections
import os
import threading

import numpy as np

OUTPUT_RATE = 24000
INPUT_RATE = 16000
FRAME_MS = 10
OUTPUT_SAMPLES = OUTPUT_RATE * FRAME_MS // 1000
INPUT_SAMPLES = INPUT_RATE * FRAME_MS // 1000
_OUTPUT_BYTES = OUTPUT_SAMPLES * 2
REFERENCE_FRAME_BYTES = INPUT_SAMPLES * 2
_MAX_REFERENCE_FRAMES = 500
_PREFILTER_MAX_LAG_SAMPLES = INPUT_RATE // 5
_PREFILTER_DECIMATION = 4
_PREFILTER_PATHS = 3
_PREFILTER_MIN_CORRELATION = 0.72


def resample_pcm16(pcm: bytes, source_rate: int, target_rate: int) -> bytes:
    """Linearly resample a short PCM16 frame without adding an audio dependency."""
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    if source_rate == target_rate or not len(samples):
        return samples.tobytes()
    count = round(len(samples) * target_rate / source_rate)
    positions = np.arange(count, dtype=np.float64) * source_rate / target_rate
    converted = np.interp(positions, np.arange(len(samples)), samples).round()
    return np.clip(converted, -32768, 32767).astype(np.int16).tobytes()


class PlaybackReference:
    """The PCM sent to the speakers, downsampled into 10 ms frames for WebRTC AEC."""

    def __init__(self):
        self._frames: collections.deque[bytes] = collections.deque()
        self._pending = bytearray()
        self._generation = 0
        self._lock = threading.Lock()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def reset(self) -> None:
        with self._lock:
            self._frames.clear()
            self._pending.clear()
            self._generation += 1

    def feed(self, rendered_pcm: bytes) -> None:
        """Queue actual rendered samples, including silence returned on underrun."""
        with self._lock:
            self._pending.extend(rendered_pcm[: len(rendered_pcm) // 2 * 2])
            while len(self._pending) >= _OUTPUT_BYTES:
                output = bytes(self._pending[:_OUTPUT_BYTES])
                del self._pending[:_OUTPUT_BYTES]
                frame = resample_pcm16(output, OUTPUT_RATE, INPUT_RATE)
                if len(self._frames) >= _MAX_REFERENCE_FRAMES:
                    self._frames.clear()
                    self._generation += 1
                self._frames.append(frame)

    def take(self, count: int) -> tuple[bytes, int]:
        """Return the next rendered interval, or silence if capture has briefly run ahead."""
        with self._lock:
            frames = [self._frames.popleft() if self._frames else b"\x00" * REFERENCE_FRAME_BYTES
                      for _ in range(count)]
            return b"".join(frames), self._generation


def make_echo_processor():
    try:
        from pywebrtc_audio import AudioProcessor
    except ImportError as exc:
        raise RuntimeError(
            'Local speaker-and-microphone audio needs WebRTC echo cancellation. '
            'Install it with: pip install "jev-interaction[local]"'
        ) from exc
    # JEV_LOCAL_NS=1: WebRTC's own noise suppression on the same pass (steady noise: a fan, an air conditioner). Off
    # until it has been compared on recorded calls: a recognizer trained on noisy speech can lose words to it.
    suppress = (os.getenv("JEV_LOCAL_NS") or "").strip().lower() in ("1", "true", "yes", "on")
    return AudioProcessor(sample_rate=INPUT_RATE, num_channels=1, echo_cancellation=True,
                          noise_suppression=suppress, auto_gain_control=False, stream_delay_ms=60)


def cancel_echo(processor, near_pcm: bytes, far_pcm: bytes) -> bytes:
    """Remove the rendered reference from one matching microphone interval."""
    near = np.frombuffer(near_pcm[: len(near_pcm) // 2 * 2], dtype=np.int16)
    far = np.frombuffer(far_pcm[: len(far_pcm) // 2 * 2], dtype=np.int16)
    if near.shape != far.shape:
        raise ValueError("microphone and playback reference frames must have the same sample count")
    return processor.process(near, far).astype(np.int16, copy=False).tobytes()


class CorrelatedEchoFilter:
    """Subtract only microphone energy that strongly matches recent rendered speaker audio.

    This conservative linear prefilter covers AEC's short adaptation period. Uncorrelated near-end speech is not gated,
    so a person can still talk over the line.
    """

    def __init__(self):
        self._history = np.zeros(_PREFILTER_MAX_LAG_SAMPLES, dtype=np.int16)

    def reset(self) -> None:
        self._history.fill(0)

    def process(self, near_pcm: bytes, far_pcm: bytes) -> bytes:
        near = np.frombuffer(near_pcm[: len(near_pcm) // 2 * 2], dtype=np.int16)
        far = np.frombuffer(far_pcm[: len(far_pcm) // 2 * 2], dtype=np.int16)
        if near.shape != far.shape:
            raise ValueError("microphone and playback reference frames must have the same sample count")
        if not len(near):
            return near.tobytes()

        reference = np.concatenate((self._history, far))
        self._history = reference[-_PREFILTER_MAX_LAG_SAMPLES:].copy()
        residual = near.astype(np.float64)
        stride = _PREFILTER_DECIMATION
        reference_small = reference[::stride].astype(np.float64)
        near_small = residual[::stride]
        near_energy = float(np.dot(near_small, near_small))
        if near_energy < 1.0:
            return near.tobytes()

        # Iteratively remove up to three correlated room paths (direct sound and early reflections). A high
        # normalized correlation is required before any subtraction; unrelated speech stays in the residual.
        for _ in range(_PREFILTER_PATHS):
            products = np.correlate(reference_small, near_small, mode="valid")
            cumulative = np.concatenate(([0.0], np.cumsum(reference_small * reference_small)))
            ref_energy = cumulative[len(near_small):] - cumulative[:-len(near_small)]
            scores = np.abs(products) / np.sqrt(near_energy * ref_energy + 1e-12)
            best = int(np.argmax(scores))
            if float(scores[best]) < _PREFILTER_MIN_CORRELATION:
                break

            lag = (len(scores) - 1 - best) * stride
            end = len(reference) - lag
            start = end - len(near)
            if start < 0:
                break
            path = reference[start:end].astype(np.float64)
            path_energy = float(np.dot(path, path))
            if path_energy < 1.0:
                break
            scale = float(np.dot(residual, path) / path_energy)
            residual -= scale * path
            near_small = residual[::stride]
            near_energy = float(np.dot(near_small, near_small))
            if near_energy < 1.0:
                break

        return np.clip(np.rint(residual), -32768, 32767).astype(np.int16).tobytes()
