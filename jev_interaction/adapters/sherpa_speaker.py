"""Speaker embeddings on the CPU with sherpa-onnx: the voiceprint a desk can run, with no torch.

    pip install "jev-interaction[speaker]"          # sherpa-onnx (about 20 MB)

The model is 3D-Speaker's CAM++ for Chinese and English (about 28 MB), taken once from the sherpa-onnx releases into
`~/.jev-interaction/models/` and loaded in a background thread; until it is ready `ready` is False and every check says
"unknown". `JEV_SPEAKER_MODEL` names another file (any model sherpa-onnx's speaker extractor reads).

Its cosines sit apart from ECAPA's, so it carries its own lines (`same`, `other`): the session uses them in place of
the configured ones.
"""
from __future__ import annotations

import logging
import os
import pathlib
import threading

import numpy as np

log = logging.getLogger(__name__)
NAME = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/" + NAME
MIN_MS = 500                 # shorter clips give unstable embeddings
WINDOW_MS = 4000             # the last 4 s of a clip are embedded


def model_path() -> pathlib.Path:
    chosen = os.getenv("JEV_SPEAKER_MODEL", "").strip()
    return pathlib.Path(chosen).expanduser() if chosen else pathlib.Path.home() / ".jev-interaction" / "models" / NAME


class SherpaSpeakerEmbedder:
    same, other = 0.50, 0.30                      # measured on this model (docs/voiceprint.md)

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = pathlib.Path(path) if path else model_path()
        self.model = None
        self.error = ""
        self._lock = threading.Lock()
        self._started = False

    def warm(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._load, name="speaker-model", daemon=True).start()

    def _fetch(self) -> None:
        import httpx
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        with httpx.stream("GET", URL, follow_redirects=True, timeout=120) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    f.write(chunk)
        part.replace(self.path)

    def _load(self) -> None:
        try:
            import sherpa_onnx
            if not self.path.exists():
                if os.getenv("JEV_SPEAKER_MODEL"):
                    raise FileNotFoundError(str(self.path))
                self._fetch()
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(self.path), num_threads=2, provider="cpu")
            self.model = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            log.info("speaker model ready: %s", self.path.name)
        except Exception as exc:  # noqa: BLE001 - calls run without the check
            self.error = f"{type(exc).__name__}: {str(exc)[:120]}"
            log.warning("speaker model unavailable: %s", self.error)

    @property
    def ready(self) -> bool:
        return self.model is not None

    def embed(self, pcm: bytes) -> np.ndarray | None:
        """A unit-length embedding of 16 kHz PCM16, or None when the model is not ready or the clip is too short."""
        if self.model is None or len(pcm) < MIN_MS * 32:
            return None
        x = np.frombuffer(pcm[-WINDOW_MS * 32:], dtype=np.int16).astype(np.float32) / 32768
        with self._lock:                          # one stream at a time: the extractor is not ours to share across threads
            stream = self.model.create_stream()
            stream.accept_waveform(16000, x)
            stream.input_finished()
            emb = np.asarray(self.model.compute(stream), dtype=np.float32)
        n = float(np.linalg.norm(emb))
        return emb / n if n > 0 else None
