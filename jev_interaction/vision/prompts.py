"""Packaged prompt loader for call vision and character actions."""
from __future__ import annotations

import json
import pathlib
from functools import lru_cache

PROMPT_DIR = pathlib.Path(__file__).resolve().parents[1] / "prompts" / "vision"

PROMPT_NAMES = (
    "action-live",
    "action-reaction",
    "action-turn",
    "after-whistle",
    "attention",
    "camera",
    "camera-invitation",
    "camera-opened",
    "focus",
    "idle-choice",
    "look",
    "notice",
    "present",
    "quiet-camera",
    "relate",
    "vision",
    "visual-floor",
    "visual-moves",
    "visual-strategy",
    "whistle-reaction",
)


@lru_cache(maxsize=64)
def prompt_text(name: str) -> str:
    """Read a packaged vision prompt by stem name."""
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


def prompt_json(name: str) -> dict:
    """Parse a JSON-formatted packaged vision prompt (returned as a fresh copy)."""
    return json.loads(prompt_text(name))
