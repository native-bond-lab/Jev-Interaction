"""Data types shared by the camera buffer, vision observer, and call session."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CameraFrame:
    """One sampled JPEG frame kept only in memory for the live camera session."""

    jpeg: bytes
    age_ms: int = 0
    rotation: int = 0
    revision: int = 0


@dataclass
class VisionRequest:
    """Stateless observation request sent to a VisionObserver."""

    frames: list[CameraFrame] = field(default_factory=list)
    question: str = ""
    focus_context: str = ""
    presence_only: bool = False


@dataclass
class VisionResult:
    """Structured result returned by a VisionObserver and enriched by Jev attention."""

    status: str  # "observed" | "ignored" | "unclear" | "present" | "unknown" | "history"
    observation: str = ""
    needs_detail: bool = False
    use: str = ""  # "ignore" | "hold" | "blend" | "speak" | "inspect" | "relate" | "opened"
    strategy: str = ""  # "answer" | "play" | "callback" | "share" | "space" | ""
