"""Bounded in-memory rolling camera frame buffer with grayscale motion pre-filtering.

Design:
- Keeps ~5 FPS (190 ms minimum interval), at most 42 frames / 8 s of JPEG frames in RAM.
- Clears immediately on camera off (`reset`), session teardown (`close`), or >1.5 s stream stall.
- Computes an 80x45 grayscale grid per frame to detect local scene changes (>5% of pixels shifted by >20):
  - Increments `revision` on every detected scene change, even during the 8 s observation cooldown, so
    cached answers about a previous scene are invalidated.
  - Refreshes the baseline at least once per second so slow leans cross the change threshold too.
- Samples up to 6 frames for active glimpses (after 800 ms of motion, 8 s cooldown) and up to 9 frames
  for passive / focused looks spanning the last ~7.6 s.
"""
from __future__ import annotations

import io
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .types import CameraFrame

ACTIVE_AGES_MS = (2800, 2200, 1600, 1000, 500, 0)
PASSIVE_AGES_MS = (7600, 5400, 3800, 2600, 1800, 1200, 800, 400, 0)
VALID_ROTATIONS = frozenset((0, 90, 180, 270))
GRAY_SIZE = (80, 45)


def _jpeg_gray(jpeg: bytes) -> bytes | None:
    """Decode JPEG bytes into an 80x45 8-bit grayscale grid, or None if invalid/unavailable."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as img:
            if max(img.size) > 1280 or min(img.size) < 8 or img.width * img.height > 921600:
                return None
            return img.convert("L").resize(GRAY_SIZE).tobytes()
    except Exception:  # noqa: BLE001 - corrupt or truncated frames are dropped silently
        return None


@dataclass
class _Sample:
    at: float
    frame: CameraFrame


class FrameBuffer:
    """Thread-safe RAM-only rolling buffer scoped to one live camera epoch."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        min_interval_s: float = 0.19,
        stall_s: float = 1.5,
        retention_s: float = 8.0,
        max_frames: int = 42,
        max_jpeg_bytes: int = 96000,
        motion_settle_s: float = 0.8,
        cooldown_s: float = 8.0,
    ):
        self._clock = clock
        self._min_interval_s = min_interval_s
        self._stall_s = stall_s
        self._retention_s = retention_s
        self._max_frames = max_frames
        self._max_jpeg_bytes = max_jpeg_bytes
        self._motion_settle_s = motion_settle_s
        self._cooldown_s = cooldown_s

        self._lock = threading.Lock()
        self._epoch: int = 0
        self._revision: int = 0
        self._frames: list[_Sample] = []
        self._gray: bytes | None = None
        self._baseline: float = 0.0
        self._last: float = 0.0
        self._motion: float = 0.0
        self._next: float = 0.0
        self._closed: bool = False

    def _reset_locked(self) -> None:
        self._epoch += 1
        self._frames.clear()
        self._gray = None
        self._baseline = 0.0
        self._last = 0.0
        self._motion = 0.0

    def reset(self) -> None:
        """Clear all buffered frames and advance the camera epoch (e.g. camera toggled off)."""
        with self._lock:
            self._reset_locked()

    def close(self) -> None:
        """Permanently close the buffer and wipe all frames from memory (e.g. call hangup)."""
        with self._lock:
            self._closed = True
            self._reset_locked()

    def push(self, jpeg: bytes, rotation: int = 0, *, gray: bytes | None = None, now: float | None = None) -> bool:
        """Ingest one JPEG frame if valid and within rate/size bounds. Returns True when stored."""
        if not jpeg or len(jpeg) > self._max_jpeg_bytes or rotation not in VALID_ROTATIONS:
            return False
        ts = self._clock() if now is None else now
        with self._lock:
            if self._closed:
                return False
            if self._last and ts - self._last < self._min_interval_s:
                return False
            if self._last and ts - self._last > self._stall_s:
                self._reset_locked()
            elif self._epoch == 0:
                self._epoch = 1
            self._last = ts
            epoch = self._epoch

        grid = gray if (gray is not None and len(gray) == GRAY_SIZE[0] * GRAY_SIZE[1]) else _jpeg_gray(jpeg)

        with self._lock:
            if self._closed or epoch != self._epoch:
                return False
            if grid is not None:
                if self._gray is not None and len(self._gray) == len(grid):
                    changed = sum(1 for a, b in zip(grid, self._gray) if abs(a - b) > 20)
                    if changed > len(grid) // 20:
                        # Bump revision even during cooldown so stale observations are not reused.
                        self._revision += 1
                        if not self._motion and ts >= self._next:
                            self._motion = ts
                if self._gray is None or ts - self._baseline >= 1.0 or self._motion:
                    self._gray = grid
                    self._baseline = ts
            while self._frames and (len(self._frames) >= self._max_frames or ts - self._frames[0].at > self._retention_s):
                self._frames.pop(0)
            self._frames.append(_Sample(ts, CameraFrame(jpeg=jpeg, rotation=rotation, revision=self._revision)))
            return True

    def _live_locked(self, ts: float) -> bool:
        if self._frames and ts - self._frames[-1].at > self._stall_s:
            self._reset_locked()
        return bool(self._frames)

    def current(self, *, now: float | None = None) -> int:
        """Return the active camera epoch, or 0 if no live frames are available."""
        ts = self._clock() if now is None else now
        with self._lock:
            if not self._live_locked(ts):
                return 0
            return self._epoch

    def take(self, active: bool = False, *, now: float | None = None) -> tuple[int, list[CameraFrame]]:
        """Sample oldest-first frames for an active glimpse (<=6) or passive/focused look (<=9)."""
        ts = self._clock() if now is None else now
        with self._lock:
            if not self._live_locked(ts):
                return 0, []
            ages = ACTIVE_AGES_MS if active else PASSIVE_AGES_MS
            if active:
                if not self._motion or ts - self._motion < self._motion_settle_s or len(self._frames) < 3:
                    return 0, []
                self._next = ts + self._cooldown_s
            self._motion = 0.0
            out: list[CameraFrame] = []
            idx = 0
            n = len(self._frames)
            for target_age in ages:
                while idx < n - 1 and int((ts - self._frames[idx].at) * 1000) > target_age:
                    idx += 1
                if idx >= n:
                    break
                actual_age = max(0, int((ts - self._frames[idx].at) * 1000))
                if target_age > 0 and target_age - actual_age > 300:
                    continue
                src = self._frames[idx].frame
                out.append(CameraFrame(jpeg=src.jpeg, age_ms=actual_age, rotation=src.rotation, revision=src.revision))
                idx += 1
            return self._epoch, out

    def latest(self, *, now: float | None = None) -> tuple[int, CameraFrame | None]:
        """Return the newest frame without consuming the active motion trigger."""
        ts = self._clock() if now is None else now
        with self._lock:
            if not self._live_locked(ts):
                return 0, None
            sample = self._frames[-1]
            age_ms = max(0, int((ts - sample.at) * 1000))
            src = sample.frame
            return self._epoch, CameraFrame(jpeg=src.jpeg, age_ms=age_ms, rotation=src.rotation, revision=src.revision)
